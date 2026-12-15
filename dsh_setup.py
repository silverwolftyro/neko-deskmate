"""DSH observer detection, read-only status, and confirmed one-click setup.

Stdlib-only. Host paths come from ``host``; process helpers are injectable so
tests never touch a real DSH. Public status is an allow-list of safe fields:
never paths, token, config body, command line, or CLI output.
"""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import struct
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .hooksetup import atomic_write_bytes

CREATE_NO_WINDOW = 0x08000000
DSH_EXE_NAME = "DeepSeek Harness.exe"
DSH_CLI_REL = "resources/runtime/cli/bin/dsh.cmd"
DSH_CLI_JS_REL = (
    "resources/app.asar/dsh/node_modules/"
    "@deepseek-ai/dsh-desktop-host/lib/cli.js"
)
DEFAULT_PORT = 48921
RELAY_TOKEN_NAME = ".agent_deskmate-relay-token"
BUNDLE_VERSION = "0.1.6"
BUNDLE_FILES = ("package.json", "cordis.patch.yml", "index.mjs", "mapper.mjs")
BACKUP_FILES = (
    "package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "cordis.patch.yml",
)
_PROFILE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_BLOCK_RE = re.compile(r"^\s*-\s+id:\s*deskmate-observer\s*$")
_ROW_RE = re.compile(r"^\s*-\s+")
_PROCESS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_PROCESS_LOCK = threading.Lock()
_VERSION_CACHE: dict[str, tuple[int, str | None]] = {}


class DshSetupError(RuntimeError):
    """Safe-to-report failure; messages contain no secrets or paths."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _hidden_flags() -> int:
    return CREATE_NO_WINDOW if os.name == "nt" else 0


def _kill_pid_tree(pid: int, *, force: bool = True) -> bool:
    cmd = ["taskkill", "/T", "/PID", str(pid)]
    if force:
        cmd.append("/F")
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=15, check=False,
            creationflags=_hidden_flags(),
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _default_kill_process(pid: int, *, force: bool = False) -> bool:
    return _kill_pid_tree(pid, force=force)


def _default_run_subprocess(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Run hidden and kill the whole process tree when the timeout expires."""
    timeout = kwargs.pop("timeout", 120)
    kwargs.setdefault("creationflags", 0)
    kwargs["creationflags"] |= _hidden_flags()
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", **kwargs,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        _kill_pid_tree(proc.pid, force=True)
        stdout, stderr = proc.communicate(timeout=15)
        return subprocess.CompletedProcess(cmd, 124, stdout, stderr)


def _default_run_subprocess_popen(cmd: list[str], **kwargs: Any) -> subprocess.Popen:
    kwargs.setdefault("creationflags", 0)
    kwargs["creationflags"] |= _hidden_flags()
    return subprocess.Popen(cmd, **kwargs)


def _creation_date(value: Any) -> float:
    text = str(value or "")
    match = re.search(r"Date\((\d+)", text)
    if match:
        return int(match.group(1)) / 1000.0
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _default_find_processes(name: str) -> list[dict[str, Any]]:
    """Query Windows process metadata without requiring psutil."""
    if os.name != "nt":
        return []
    now = time.monotonic()
    with _PROCESS_LOCK:
        cached = _PROCESS_CACHE.get(name)
        if cached and now - cached[0] < 3.0:
            return [dict(row) for row in cached[1]]
    script = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "Get-CimInstance Win32_Process -Filter \"Name='DeepSeek Harness.exe'\" | "
        "Select-Object ProcessId,ExecutablePath,CommandLine,CreationDate | "
        "ConvertTo-Json -Compress"
    )
    cmd = [
        os.environ.get("SystemRoot", r"C:\Windows")
        + r"\System32\WindowsPowerShell\v1.0\powershell.exe",
        "-NoProfile", "-NonInteractive", "-Command", script,
    ]
    rows: list[dict[str, Any]] = []
    try:
        proc = _default_run_subprocess(cmd, timeout=12)
        if proc.returncode == 0 and proc.stdout.strip():
            payload = json.loads(proc.stdout)
            items = payload if isinstance(payload, list) else [payload]
            for item in items:
                if not isinstance(item, dict):
                    continue
                rows.append({
                    "name": name,
                    "pid": int(item.get("ProcessId") or 0),
                    "exe": str(item.get("ExecutablePath") or ""),
                    "cmdline": str(item.get("CommandLine") or ""),
                    "create_time": _creation_date(item.get("CreationDate")),
                })
    except (OSError, ValueError, subprocess.SubprocessError):
        # tasklist still supplies PIDs for stop/restart when CIM is unavailable.
        try:
            proc = _default_run_subprocess(
                ["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
                timeout=10,
            )
            for line in proc.stdout.splitlines():
                parts = next(csv.reader([line]))
                if len(parts) >= 2 and parts[0].lower() == name.lower():
                    rows.append({
                        "name": name, "pid": int(parts[1]), "exe": "",
                        "cmdline": "", "create_time": 0.0,
                    })
        except (OSError, ValueError, StopIteration, subprocess.SubprocessError):
            rows = []
    with _PROCESS_LOCK:
        _PROCESS_CACHE[name] = (now, [dict(row) for row in rows])
    return rows


def _registry_install_roots() -> list[Path]:
    if os.name != "nt":
        return []
    import winreg
    roots: list[Path] = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
            try:
                with winreg.OpenKey(hive, path, 0, winreg.KEY_READ | view) as key:
                    for index in range(winreg.QueryInfoKey(key)[0]):
                        try:
                            subkey = winreg.EnumKey(key, index)
                            with winreg.OpenKey(key, subkey, 0, winreg.KEY_READ | view) as app:
                                display = str(winreg.QueryValueEx(app, "DisplayName")[0])
                                if "deepseek" not in display.lower() or "harness" not in display.lower():
                                    continue
                                for value in ("InstallLocation", "DisplayIcon"):
                                    try:
                                        raw = str(winreg.QueryValueEx(app, value)[0]).strip('"')
                                    except OSError:
                                        continue
                                    candidate = Path(raw)
                                    if candidate.name.lower() == DSH_EXE_NAME.lower():
                                        candidate = candidate.parent
                                    if candidate.is_dir():
                                        roots.append(candidate)
                                    break
                        except OSError:
                            continue
            except OSError:
                continue
    return roots


def _default_install_roots(env: dict[str, str]) -> list[Path]:
    roots: list[Path] = []
    for key in ("DSH_INSTALL_DIR", "DSH_ROOT"):
        value = env.get(key, "").strip()
        if value:
            roots.append(Path(value))
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = env.get(key, "").strip()
        if base:
            roots.append(Path(base) / "DeepSeek Harness")
            if key == "LOCALAPPDATA":
                roots.append(Path(base) / "Programs" / "DeepSeek Harness")
    roots.extend(_registry_install_roots())
    return roots


def _detect_dsh(
    find_processes: Callable[[str], list[dict[str, Any]]] = _default_find_processes,
    env: dict[str, str] | None = None,
    install_roots: Callable[[dict[str, str]], list[Path]] | None = None,
) -> dict[str, Any] | None:
    env = os.environ if env is None else env
    processes = find_processes(DSH_EXE_NAME)
    roots: list[Path] = []
    for proc in processes:
        exe = str(proc.get("exe") or "")
        if exe and Path(exe).name.lower() == DSH_EXE_NAME.lower():
            roots.append(Path(exe).parent)
    roots.extend((install_roots or _default_install_roots)(env))
    seen: set[str] = set()
    for root in roots:
        try:
            key = str(root.resolve()).lower()
        except OSError:
            key = str(root).lower()
        if key in seen:
            continue
        seen.add(key)
        exe = root / DSH_EXE_NAME
        cli = root / DSH_CLI_REL
        if exe.is_file() or cli.is_file():
            home = env.get("DSH_HOME", "").strip()
            return {
                "exe": str(exe), "root": str(root), "cli": str(cli),
                "dsh_home": home or str(Path.home() / ".dsh"),
                "processes": processes,
            }
    return None


def _read_version(root: str | Path) -> str | None:
    root = Path(root)
    for rel in ("resources/version.txt", "version.txt"):
        path = root / rel
        try:
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace").strip()
                return text[:64] if text else None
        except OSError:
            continue
    asar = root / "resources/app.asar"
    try:
        mtime = asar.stat().st_mtime_ns
        cached = _VERSION_CACHE.get(str(asar))
        if cached and cached[0] == mtime:
            return cached[1]
        with asar.open("rb") as handle:
            raw = handle.read(16)
            if len(raw) != 16:
                return None
            values = struct.unpack("<4I", raw)
            if values[0] != 4 or values[3] > 16 * 1024 * 1024:
                return None
            header = json.loads(handle.read(values[3]).decode("utf-8"))
            node = header["files"]["package.json"]
            size = int(node["size"])
            if not 0 < size <= 1024 * 1024:
                return None
            handle.seek(8 + values[1] + int(node["offset"]))
            package = json.loads(handle.read(size).decode("utf-8"))
            version = str(package.get("version") or "")[:64] or None
        _VERSION_CACHE[str(asar)] = (mtime, version)
        return version
    except (OSError, ValueError, KeyError, TypeError, struct.error):
        return None


def _version_supported(version: str | None) -> bool:
    match = re.match(r"^(\d+)\.(\d+)(?:\.|$)", version or "")
    return bool(match and int(match.group(1)) == 0 and int(match.group(2)) == 3)


def _profile_from_cmdline(processes: list[dict[str, Any]]) -> str | None:
    for proc in processes:
        argv = proc.get("cmdline") or []
        text = " ".join(str(item) for item in argv) if isinstance(argv, list) else str(argv)
        match = re.search(r"(?:^|\s)--profile(?:=|\s+)([^\s]+)", text)
        if match and _PROFILE_RE.fullmatch(match.group(1).strip('"')):
            return match.group(1).strip('"')
    return None


def _infer_profile(
    dsh_home: str | None,
    process_start_time: float | None,
    processes: list[dict[str, Any]] | None = None,
    list_dir: Callable[[str], list[str]] = os.listdir,
    stat: Callable[[str], os.stat_result] = os.stat,
    is_file: Callable[[Path], bool] = lambda path: path.is_file(),
) -> tuple[str | None, bool]:
    if not dsh_home:
        return None, False
    profiles_dir = Path(dsh_home) / "profiles"
    if not profiles_dir.is_dir():
        return None, False
    explicit = _profile_from_cmdline(processes or [])
    if explicit and (profiles_dir / explicit).is_dir():
        return explicit, False
    try:
        names = [name for name in list_dir(str(profiles_dir)) if _PROFILE_RE.fullmatch(name)]
    except OSError:
        return None, False
    names = [name for name in names if (profiles_dir / name).is_dir()]
    if not names:
        return None, False
    if process_start_time is None:
        if "desktop" in names:
            return "desktop", True
        return (names[0], True) if len(names) == 1 else (None, False)
    recent: list[str] = []
    for name in names:
        for filename in ("cordis.yml", "cordis.patch.yml"):
            path = profiles_dir / name / filename
            try:
                if is_file(path) and stat(str(path)).st_mtime > process_start_time:
                    recent.append(name)
                    break
            except OSError:
                continue
    if len(recent) == 1:
        return recent[0], False
    if len(recent) > 1:
        raise DshSetupError("ambiguous_profile")
    if "desktop" in names:
        return "desktop", True
    if len(names) == 1:
        return names[0], True
    raise DshSetupError("no_profile")


def _yaml_scalar(text: str) -> str:
    value = text.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1].replace("''", "'") if value[0] == "'" else value[1:-1]
    return value


def _observer_config_state(path: Path, port: int, expected_token: str) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not _BLOCK_RE.match(line):
            continue
        end = len(lines)
        for next_index in range(index + 1, len(lines)):
            if _ROW_RE.match(lines[next_index]):
                end = next_index
                break
        block = lines[index:end]
        values: dict[str, str] = {}
        in_config = False
        for row in block[1:]:
            if re.match(r"^\s*config:\s*$", row):
                in_config = True
                continue
            match = re.match(r"^\s+([A-Za-z_][A-Za-z0-9_]*):\s*(.*?)\s*$", row)
            if match and (in_config or match.group(1) == "name"):
                values[match.group(1)] = _yaml_scalar(match.group(2))
        endpoint = f"http://127.0.0.1:{port}/hook/agent-event"
        if (
            values.get("name") == "@deskmate/dsh-observer"
            and values.get("endpoint") == endpoint
            and values.get("agent") == "dsh"
            and bool(values.get("token"))
            and (not expected_token or values.get("token") == expected_token)
        ):
            return True
    return False


def _dependency_installed(profile_dir: Path) -> bool:
    try:
        package = json.loads((profile_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(package, dict):
        return False
    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        deps = package.get(section)
        if isinstance(deps, dict) and "@deskmate/dsh-observer" in deps:
            return True
    return False


def _read_token(host: Any) -> str:
    try:
        return Path(host.data_path(RELAY_TOKEN_NAME)).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError, AttributeError):
        return ""


def _status_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "state": "unavailable", "detected": False, "profile": None,
        "profile_inferred": False, "version": None, "installed": False,
        "configured": False, "restart_required": False,
        "reason": "no_dsh_detected", "message": "DeepSeek Harness not found.",
    }
    row.update(overrides)
    return row


def dsh_status(
    host: Any,
    *,
    port: int = DEFAULT_PORT,
    find_processes: Callable[[str], list[dict[str, Any]]] = _default_find_processes,
    env: dict[str, str] | None = None,
    install_roots: Callable[[dict[str, str]], list[Path]] | None = None,
) -> dict[str, Any]:
    detected = _detect_dsh(find_processes, env, install_roots)
    if detected is None:
        return _status_row()
    version = _read_version(detected["root"])
    if not Path(detected["cli"]).is_file():
        return _status_row(
            detected=True, version=version, reason="cli_missing",
            message="DSH was found, but its official CLI is missing.",
        )
    processes = detected["processes"]
    start_time = next((float(p["create_time"]) for p in processes if p.get("create_time")), None)
    try:
        profile, inferred = _infer_profile(detected["dsh_home"], start_time, processes)
    except DshSetupError as exc:
        return _status_row(
            state="blocked", detected=True, version=version,
            reason=exc.reason, message="The active DSH profile could not be confirmed.",
        )
    if not profile:
        return _status_row(
            state="blocked", detected=True, version=version,
            reason="no_profile", message="No DSH profile is available for setup.",
        )
    if not _version_supported(version):
        return _status_row(
            state="blocked", detected=True, profile=profile,
            profile_inferred=inferred, version=version,
            reason="version_unsupported", message="This DSH version is not supported yet.",
        )
    profile_dir = Path(detected["dsh_home"]) / "profiles" / profile
    installed = _dependency_installed(profile_dir)
    configured = _observer_config_state(
        profile_dir / "cordis.patch.yml", port, _read_token(host),
    )
    ready = installed and configured
    return _status_row(
        state="configured" if ready else "ready", detected=True,
        profile=profile, profile_inferred=inferred, version=version,
        installed=installed, configured=configured,
        reason="ok" if ready else "setup_required",
        message=("DSH observer is configured; verify with a real DSH task."
                 if ready else "DSH detected; one-click setup is available."),
    )


def _validate_bundle(bundle: Path) -> None:
    for name in BUNDLE_FILES:
        if not (bundle / name).is_file():
            raise DshSetupError("bundle_missing")
    try:
        package = json.loads((bundle / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        raise DshSetupError("bundle_invalid") from None
    if (
        not isinstance(package, dict)
        or package.get("name") != "@deskmate/dsh-observer"
        or package.get("version") != BUNDLE_VERSION
        or package.get("dsh", {}).get("bundle", {}).get("patch") != "./cordis.patch.yml"
        or package.get("peerDependencies", {}).get("@deepseek-ai/cordis") != "~4.2.0"
    ):
        raise DshSetupError("bundle_invalid")
    try:
        patch = (bundle / "cordis.patch.yml").read_text(encoding="utf-8")
    except OSError:
        raise DshSetupError("bundle_invalid") from None
    if "- id: deskmate-observer" not in patch or "@deskmate/dsh-observer" not in patch:
        raise DshSetupError("bundle_invalid")


def _snapshot_files(profile_dir: Path, backup_dir: Path) -> dict[str, bytes | None]:
    backup_dir.mkdir(parents=True, exist_ok=True)
    snapshot: dict[str, bytes | None] = {}
    for name in BACKUP_FILES:
        path = profile_dir / name
        if path.is_symlink():
            raise DshSetupError("backup_failed")
        if not path.exists():
            snapshot[name] = None
            continue
        if not path.is_file():
            raise DshSetupError("backup_failed")
        try:
            data = path.read_bytes()
            (backup_dir / name).write_bytes(data)
            snapshot[name] = data
        except OSError:
            raise DshSetupError("backup_failed") from None
    try:
        (backup_dir / "manifest.json").write_text(
            json.dumps({name: value is not None for name, value in snapshot.items()}, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        raise DshSetupError("backup_failed") from None
    return snapshot


def _rollback_files(profile_dir: Path, snapshot: dict[str, bytes | None]) -> None:
    for name, data in snapshot.items():
        path = profile_dir / name
        try:
            if data is None:
                if path.exists() or path.is_symlink():
                    path.unlink()
            else:
                atomic_write_bytes(path, data)
        except OSError:
            raise DshSetupError("rollback_failed") from None


def _stage_bundle(bundle: Path, stable: Path) -> None:
    if stable.is_symlink():
        raise DshSetupError("bundle_copy_failed")
    stable.parent.mkdir(parents=True, exist_ok=True)
    temporary = stable.with_name(f"{stable.name}.tmp-{time.time_ns()}")
    previous = stable.with_name(f"{stable.name}.old-{time.time_ns()}")
    try:
        temporary.mkdir()
        for name in BUNDLE_FILES:
            shutil.copy2(bundle / name, temporary / name)
        if stable.exists():
            os.replace(stable, previous)
        os.replace(temporary, stable)
        if previous.is_dir():
            shutil.rmtree(previous)
        elif previous.exists():
            previous.unlink()
    except OSError:
        if previous.exists() and not stable.exists():
            os.replace(previous, stable)
        if temporary.exists():
            shutil.rmtree(temporary)
        raise DshSetupError("bundle_copy_failed") from None


def _run_cli(
    root: str | Path, profile: str, observer_dir: str | Path,
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]] = _default_run_subprocess,
    *, action: str = "add",
) -> bool:
    root = Path(root)
    exe = root / DSH_EXE_NAME
    cli_js = root / DSH_CLI_JS_REL
    if not exe.is_file() or not cli_js.is_file():
        return False
    env = os.environ.copy()
    env["ELECTRON_RUN_AS_NODE"] = "1"
    cmd = [
        str(exe), "--expose-internals", str(cli_js),
        "plugin", "--profile", profile, action, str(observer_dir),
    ]
    try:
        proc = run_subprocess(cmd, timeout=120, env=env)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _patch_cordis(path: Path, port: int, token: str) -> bool:
    if not token:
        return False
    try:
        original = path.read_bytes() if path.exists() else b""
    except OSError:
        return False
    text = original.decode("utf-8")
    lines = text.splitlines(True)
    start = next((i for i, line in enumerate(lines) if _BLOCK_RE.match(line)), None)
    end = len(lines)
    if start is not None:
        end = next(
            (i for i in range(start + 1, len(lines)) if _ROW_RE.match(lines[i])),
            len(lines),
        )
    escaped = token.replace("'", "''")
    block = (
        "- id: deskmate-observer\n"
        "  name: '@deskmate/dsh-observer'\n"
        "  config:\n"
        f"    endpoint: 'http://127.0.0.1:{port}/hook/agent-event'\n"
        f"    token: '{escaped}'\n"
        "    agent: dsh\n"
    )
    if start is None:
        prefix = text
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        if prefix and not prefix.endswith("\n\n"):
            prefix += "\n"
        payload = (prefix + block).encode("utf-8")
    else:
        lines[start:end] = [block]
        payload = "".join(lines).encode("utf-8")
    try:
        atomic_write_bytes(path, payload, expected_bytes=original if original else None)
        return _observer_config_state(path, port, token)
    except (OSError, ValueError):
        return False


def _remove_patch_block(path: Path) -> bool:
    """Remove only the Deskmate-owned observer row, preserving other YAML."""
    try:
        original = path.read_bytes() if path.exists() else b""
    except OSError:
        return False
    lines = original.decode("utf-8").splitlines(True)
    start = next((i for i, line in enumerate(lines) if _BLOCK_RE.match(line)), None)
    if start is None:
        return True
    end = next((i for i in range(start + 1, len(lines)) if _ROW_RE.match(lines[i])), len(lines))
    payload = "".join(lines[:start] + lines[end:]).encode("utf-8")
    try:
        atomic_write_bytes(path, payload, expected_bytes=original if original else None)
        return not any(_BLOCK_RE.match(line) for line in payload.decode("utf-8").splitlines())
    except (OSError, ValueError):
        return False


def _stop_dsh(
    processes: list[dict[str, Any]], kill_process: Callable[..., bool],
    sleep: Callable[[float], Any] = time.sleep,
) -> None:
    pids = [int(p["pid"]) for p in processes if p.get("pid")]
    for pid in pids:
        kill_process(pid, force=False)
    if pids:
        sleep(2.0)
        for pid in pids:
            kill_process(pid, force=True)


def _launch_dsh(
    root: str | Path,
    run_popen: Callable[..., subprocess.Popen] = _default_run_subprocess_popen,
    sleep: Callable[[float], Any] = time.sleep,
) -> bool:
    exe = Path(root) / DSH_EXE_NAME
    if not exe.is_file():
        return False
    try:
        run_popen(
            [str(exe)], cwd=str(root), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
        )
        sleep(1.0)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def install_action(
    host: Any,
    *,
    user_initiated: bool = False,
    confirm: bool = False,
    port: int = DEFAULT_PORT,
    dry_run: bool = False,
    find_processes: Callable[[str], list[dict[str, Any]]] = _default_find_processes,
    kill_process: Callable[..., bool] = _default_kill_process,
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]] = _default_run_subprocess,
    run_popen: Callable[..., subprocess.Popen] = _default_run_subprocess_popen,
    sleep: Callable[[float], Any] = time.sleep,
    env: dict[str, str] | None = None,
    install_roots: Callable[[dict[str, str]], list[Path]] | None = None,
) -> dict[str, Any]:
    if not (user_initiated is True and confirm is True):
        raise DshSetupError("confirmation_required")
    detected = _detect_dsh(find_processes, env, install_roots)
    if detected is None:
        return {"ok": False, "action": "install", "reason": "no_dsh_detected"}
    if not Path(detected["cli"]).is_file():
        return {"ok": False, "action": "install", "reason": "cli_missing"}
    version = _read_version(detected["root"])
    if not _version_supported(version):
        return {"ok": False, "action": "install", "reason": "version_unsupported"}
    processes = detected["processes"]
    start_time = next((float(p["create_time"]) for p in processes if p.get("create_time")), None)
    try:
        profile, _inferred = _infer_profile(detected["dsh_home"], start_time, processes)
    except DshSetupError as exc:
        return {"ok": False, "action": "install", "reason": exc.reason}
    if not profile:
        return {"ok": False, "action": "install", "reason": "no_profile"}
    bundle = Path(host.plugin_dir) / "dsh_observer"
    try:
        _validate_bundle(bundle)
    except DshSetupError as exc:
        return {"ok": False, "action": "install", "reason": exc.reason}
    token = _read_token(host)
    if len(token) < 16 or any(char.isspace() for char in token):
        return {"ok": False, "action": "install", "reason": "token_missing"}
    profile_dir = Path(detected["dsh_home"]) / "profiles" / profile
    if dry_run:
        return {
            "ok": True, "action": "plan", "profile": profile,
            "reason": "ready", "message": "Ready to install; nothing was changed.",
        }
    backup_id = f"preinstall-{time.time_ns()}"
    backup_dir = Path(host.data_path("dsh-backups", backup_id))
    try:
        snapshot = _snapshot_files(profile_dir, backup_dir)
    except DshSetupError as exc:
        return {"ok": False, "action": "install", "reason": exc.reason}

    was_running = bool(processes)
    failure: str | None = None
    try:
        _stop_dsh(processes, kill_process, sleep=sleep)
        stable = Path(host.data_path("dsh-observer"))
        _stage_bundle(bundle, stable)
        if not _run_cli(detected["root"], profile, stable, run_subprocess):
            raise DshSetupError("cli_failed")
        if not _patch_cordis(profile_dir / "cordis.patch.yml", port, token):
            raise DshSetupError("patch_failed")
    except DshSetupError as exc:
        failure = exc.reason
        try:
            _rollback_files(profile_dir, snapshot)
        except DshSetupError:
            failure = "rollback_failed"
    except Exception:
        failure = "setup_failed"
        try:
            _rollback_files(profile_dir, snapshot)
        except DshSetupError:
            failure = "rollback_failed"

    should_launch = was_running or failure is None
    launched = _launch_dsh(detected["root"], run_popen=run_popen, sleep=sleep) if should_launch else True
    if failure:
        reason = "restart_failed" if not launched else failure
        return {
            "ok": False, "action": "install", "reason": reason,
            "state": "failed", "restart_required": not launched,
            "backup_id": backup_id, "message": "DSH setup failed; no token is shown.",
        }
    if not launched:
        return {
            "ok": False, "action": "install", "reason": "restart_failed",
            "state": "configured", "restart_required": True,
            "backup_id": backup_id,
            "message": "Observer configured, but DSH could not be relaunched.",
        }
    return {
        "ok": True, "action": "install", "profile": profile,
        "state": "configured", "restart_required": False,
        "backup_id": backup_id,
        "message": f"Observer installed for profile '{profile}'; verify with a real DSH task.",
    }


def uninstall_action(
    host: Any,
    *,
    user_initiated: bool = False,
    confirm: bool = False,
    find_processes: Callable[[str], list[dict[str, Any]]] = _default_find_processes,
    kill_process: Callable[..., bool] = _default_kill_process,
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]] = _default_run_subprocess,
    run_popen: Callable[..., subprocess.Popen] = _default_run_subprocess_popen,
    sleep: Callable[[float], Any] = time.sleep,
    env: dict[str, str] | None = None,
    install_roots: Callable[[dict[str, str]], list[Path]] | None = None,
) -> dict[str, Any]:
    """Remove the observer through the official CLI, with backup and rollback."""
    if not (user_initiated is True and confirm is True):
        raise DshSetupError("confirmation_required")
    detected = _detect_dsh(find_processes, env, install_roots)
    if detected is None:
        return {"ok": False, "action": "uninstall", "reason": "no_dsh_detected"}
    if not Path(detected["cli"]).is_file():
        return {"ok": False, "action": "uninstall", "reason": "cli_missing"}
    if not _version_supported(_read_version(detected["root"])):
        return {"ok": False, "action": "uninstall", "reason": "version_unsupported"}
    processes = detected["processes"]
    start_time = next((float(p["create_time"]) for p in processes if p.get("create_time")), None)
    try:
        profile, _inferred = _infer_profile(detected["dsh_home"], start_time, processes)
    except DshSetupError as exc:
        return {"ok": False, "action": "uninstall", "reason": exc.reason}
    if not profile:
        return {"ok": False, "action": "uninstall", "reason": "no_profile"}
    profile_dir = Path(detected["dsh_home"]) / "profiles" / profile
    backup_id = f"preuninstall-{time.time_ns()}"
    try:
        snapshot = _snapshot_files(profile_dir, Path(host.data_path("dsh-backups", backup_id)))
    except DshSetupError as exc:
        return {"ok": False, "action": "uninstall", "reason": exc.reason}

    was_running = bool(processes)
    failure: str | None = None
    try:
        _stop_dsh(processes, kill_process, sleep=sleep)
        if not _run_cli(
            detected["root"], profile, "@deskmate/dsh-observer",
            run_subprocess, action="remove",
        ):
            raise DshSetupError("cli_failed")
        if not _remove_patch_block(profile_dir / "cordis.patch.yml"):
            raise DshSetupError("patch_failed")
    except DshSetupError as exc:
        failure = exc.reason
        try:
            _rollback_files(profile_dir, snapshot)
        except DshSetupError:
            failure = "rollback_failed"
    except Exception:
        failure = "setup_failed"
        try:
            _rollback_files(profile_dir, snapshot)
        except DshSetupError:
            failure = "rollback_failed"

    if failure:
        launched = _launch_dsh(detected["root"], run_popen=run_popen, sleep=sleep) if was_running else True
        return {
            "ok": False, "action": "uninstall",
            "reason": "restart_failed" if not launched else failure,
            "state": "failed", "restart_required": not launched,
            "backup_id": backup_id,
            "message": "DSH observer removal failed; the previous configuration was restored.",
        }

    stable = Path(host.data_path("dsh-observer"))
    try:
        if stable.is_symlink() or stable.is_file():
            stable.unlink()
        elif stable.is_dir():
            shutil.rmtree(stable)
    except OSError:
        return {
            "ok": False, "action": "uninstall", "reason": "bundle_cleanup_failed",
            "state": "uninstalled", "restart_required": was_running,
            "backup_id": backup_id,
            "message": "Observer disabled, but its local bundle could not be removed.",
        }
    launched = _launch_dsh(detected["root"], run_popen=run_popen, sleep=sleep) if was_running else True
    return {
        "ok": launched, "action": "uninstall", "profile": profile,
        "state": "uninstalled", "restart_required": not launched,
        "reason": "ok" if launched else "restart_failed",
        "backup_id": backup_id,
        "message": ("DSH observer removed; verify with the DSH plugin page."
                    if launched else "Observer removed, but DSH could not be relaunched."),
    }

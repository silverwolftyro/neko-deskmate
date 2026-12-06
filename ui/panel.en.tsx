// English locale variant of panel.tsx.
//
// Translation is data-driven: every string goes through t() with a key that
// exists in i18n/en.json, so this file is byte-identical to panel.tsx on
// purpose. If you change one, change both -- they must stay in sync.
//
// (The host requires at least a <stem>.en.<ext> next to the unsuffixed
// zh-CN file; without it the surface falls back unpredictably.)
import {
  ActionButton,
  Alert,
  Button,
  Card,
  EmptyState,
  Field,
  Grid,
  Inline,
  Page,
  Stack,
  StatCard,
  StatusBadge,
  Tabs,
  Text,
  Textarea,
  useConfirm,
  useEffect,
  useLocalState,
  useState,
  useToast,
} from "@neko/plugin-ui"
import type { PluginSurfaceProps, Tone } from "@neko/plugin-ui"

type HookState = {
  state?: string
  tone?: string
  title?: string
  detail?: string
  action?: string | null
}

type AttentionItem = {
  ts?: number
  tone?: string
  title?: string
  detail?: string
  action?: string | null
}

type LogItem = { ts?: number; tone?: string; text?: string }

/** What the ``codex_hook_status`` entry returns. Fields follow the entry
 *  contract. ``state`` has exactly seven values — branch on the **name**,
 *  never on a number: a new backend value must get copy here on purpose
 *  instead of silently falling into "unknown". */
type CodexHookStatus = {
  state?: string
  config_file?: string
  script?: string
  reason?: string
  trust?: "trusted" | "untrusted" | "unknown"
}

/** What ``codex_hook_install`` returns. ``trust`` is the exact probed state;
 *  ``requires_restart`` means a running Codex holds the previous config snapshot
 *  and loads the grant on its next start. */
type CodexInstallResult = {
  installed?: boolean
  config_file?: string
  backup?: string | null
  relay_file?: string
  port?: number
  trust?: "trusted" | "untrusted" | "unknown"
  trust_config_file?: string
  trust_backup?: string | null
  requires_restart?: boolean
  message?: string
}

/** The seven states → tone. One entry per value returned by
 *  ``codex_hooksetup.status``. */
const CODEX_TONE: Record<string, Tone> = {
  ready: "success",
  not_configured: "warning",
  unreadable: "danger",
  missing_script: "danger",
  missing_source: "warning",
  outdated: "warning",
  selfcheck_failed: "danger",
}

type SessionRow = {
  agent?: string
  short?: string
  workspace?: string
  light?: string
  rounds?: number
  last_event_at?: number
}

/** 发现层的一个 Agent。字段与 ``adapters/discovery.py`` 的 ``as_dict`` 对齐。 */
type AgentRow = {
  badge?: string
  label?: string
  detail?: string
  state?: string
  session_total?: number
  session_live?: number
  sessions?: SessionGlance[]
  // Where this agent's local data lives (``data_markers`` in the discovery
  // registry). **When the backend does not forward them these are empty and
  // the panel renders nothing** — never pass "visible via the gateway" off
  // as a local path.
  home?: string
  data?: string
}

/** 一个会话的一瞥。字段与 ``adapters/sessions.py`` 的 ``as_dict`` 对齐。 */
type SessionGlance = {
  session?: string
  last_seen?: number
  size_bytes?: number
  where?: string
  live?: boolean
}

/** 徽标 key → 色调。key 来自 Python 的 ``AgentProbe.badge``：
 *  observable 时按观测深度细分（full / metadata），其余直接用 state。 */
const AGENT_TONE: Record<string, Tone> = {
  full: "success",
  metadata: "info",
  conditional: "warning",
  feasible: "info",
  blind: "default",
}

function agentTone(badge?: string): Tone {
  return AGENT_TONE[badge || ""] || "default"
}

function sizeText(bytes?: number): string {
  const n = bytes || 0
  if (n <= 0) return ""
  if (n < 1024) return n + " B"
  if (n < 1024 * 1024) return (n / 1024).toFixed(0) + " KB"
  return (n / 1048576).toFixed(1) + " MB"
}

type DeskmateState = {
  running?: boolean
  onboarding?: {
    received_request?: boolean
  }
  hook?: HookState
  roots?: string[]
  api_key_set?: boolean
  auto_review?: {
    enabled?: boolean
    signed?: boolean
    advice_signed?: boolean
    auto_signed?: boolean
  }
  explain_verbosity?: string
  explain_include_context?: boolean
  warning_emphasis?: string
  warning_first_n?: number
  // 播报方式。``speak_available`` 由后端算好——没配 key 时 respond 走不了，
  // 前端不该自己去推这个结论（推错了就是"能点、点了不生效"）。
  speak?: boolean
  speak_available?: boolean
  // B11: broadcast review. broadcast_review_available follows the same
  // reasoning as speak_available — the backend decides, the frontend does
  // not infer. Once enabled it stays available: deleting the key while it
  // is on must not grey the control out and suggest the setting was lost.
  broadcast_review?: boolean
  broadcast_review_available?: boolean
  broadcast_review_stats?: Record<string, number>
  session_count?: number
  last_broadcast_at?: number
  sessions?: SessionRow[]
  attention?: AttentionItem[]
  recent?: LogItem[]
  agents?: AgentRow[]
  agent_summary?: Record<string, number>
}

const TONE_OF: Record<string, Tone> = {
  success: "success",
  warning: "warning",
  danger: "danger",
  info: "info",
  default: "default",
}

function toneOf(value?: string): Tone {
  return TONE_OF[value || ""] || "default"
}

function whenText(ts?: number): string {
  if (!ts) return "—"
  const d = new Date(ts * 1000)
  const pad = (n: number) => (n < 10 ? "0" + n : "" + n)
  return (
    d.getFullYear() +
    "-" +
    pad(d.getMonth() + 1) +
    "-" +
    pad(d.getDate()) +
    " " +
    pad(d.getHours()) +
    ":" +
    pad(d.getMinutes())
  )
}

export default function DeskmatePanel(props: PluginSurfaceProps<DeskmateState>) {
  const t = props.t
  const state = props.state || {}
  const running = !!state.running
  const hook = state.hook || {}
  const receivedRequest = !!state.onboarding?.received_request
  const attention = state.attention || []
  const sessions = state.sessions || []
  const recent = state.recent || []
  const roots = state.roots || []
  const agents = state.agents || []
  const summary = state.agent_summary || {}
  // 磁盘上真实存在的会话数（绕开事件流水线单独盘的）。
  // 与上面的 ``sessions``（流水线读到的）是两回事，空状态文案要靠它区分。
  const diskSessions = agents.reduce(
    (sum: number, a: AgentRow) => sum + (a.session_total || 0), 0)
  const autoReview = state.auto_review || {}

  const toast = useToast()
  const confirm = useConfirm()
  const [rootsDraft, setRootsDraft] = useLocalState(
    "roots_draft",
    roots.join("\n"),
  )
  const [savingRoots, setSavingRoots] = useLocalState("saving_roots", false)
  const [savingSpeak, setSavingSpeak] = useLocalState("saving_speak", false)
  const [savingReview, setSavingReview] = useLocalState("saving_review", false)
  const [savingExplainContext, setSavingExplainContext] = useLocalState(
    "saving_explain_context",
    false,
  )
  const [speakDraft, setSpeakDraft] = useLocalState("speak_draft", "")
  const [speaking, setSpeaking] = useLocalState("speaking", false)
  // AgentHUD 视图探针（2026-11-27）。``probing`` 只防重复点——
  // 视图由宿主管，插件不记 view_id（视图不持久化，记了下次运行也对不上）。
  const [probing, setProbing] = useLocalState("probing", false)
  const [sendingTestCard, setSendingTestCard] = useState(false)
  // Tabs 的 activeId 是受控的：状态页的「去声明」要能把它切到设置页。
  // （原来用 querySelector 猜 data-neko-tab，Tabs 没这个属性，点了没反应。）
  const [tab, setTab] = useLocalState("tabs:deskmate", "status")

  const hasAction = (id: string): boolean =>
    (props.actions || []).some(
      (a: any) => a.id === id || a.entry_id === id,
    )

  // ── Codex approval hook ────────────────────────────────────────────────
  // Why the panel asks for this itself instead of waiting for panel_state:
  // the checkup is read-only, and folding it into state would make every
  // refresh touch two files; what the user wants is "the change shows up
  // the moment I click install". No guessing: when the answer does not
  // arrive (plugin stopped / entry not exposed) treat it as "not known
  // yet", grey the button by the same rule as the Claude Code one, and
  // never paint a fake "installed" on the screen.
  const [codexStatus, setCodexStatus] = useState<CodexHookStatus | null>(null)
  // The trust step has to stay on screen across panel remounts: installing
  // the hook only writes files, the trust grant happens inside the Codex
  // TUI, and the plugin cannot click it. It **can** probe for it now
  // (see loadCodexStatus), which is what sets this on load.
  const [codexTrustPending, setCodexTrustPending] = useLocalState(
    "codex_trust_pending",
    false,
  )
  const [installingCodex, setInstallingCodex] = useLocalState(
    "installing_codex",
    false,
  )
  const [uninstallingCodex, setUninstallingCodex] = useState(false)

  const loadCodexStatus = async () => {
    if (!hasAction("codex_hook_status")) return
    try {
      const res = await props.api.call("codex_hook_status", {}, {})
      if (res && typeof res === "object") {
        setCodexStatus(res as CodexHookStatus)
        // **Set the nag switch from the probe on load**: it used to only
        // turn true after clicking "Install", so anyone who installed and
        // then closed the panel never saw the "press t" step again —
        // and that is the step they had probably not done yet.
        setCodexTrustPending(
          (res as CodexHookStatus).trust === "untrusted",
        )
      }
    } catch (err) {
      setCodexStatus(null)
    }
  }

  // ``running`` is in the deps: the panel is usually mounted before the
  // plugin starts, so that first ask fails; ask again once it is up,
  // otherwise this card waits for a manual refresh to show up.
  useEffect(() => {
    loadCodexStatus()
  }, [running])

  const onSendTestCard = async () => {
    setSendingTestCard(true)
    try {
      await props.api.call("onboarding_test_card", {}, { userInitiated: true })
      await props.api.refresh()
      toast.success(t("panel.onboarding.test_sent", {
        defaultValue: "测试卡已发送；不会执行命令或创建待审批。",
      }))
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSendingTestCard(false)
    }
  }

  const onInstallHook = async () => {
    const ok = await confirm({
      title: "Connect Claude Code",
      message:
        "会写入 Claude Code 的 ~/.claude/settings.json（写之前先备份），" +
        "连接审批请求与会话关闭状态。重启 Claude Code 后生效；" +
        "插件没启动时会交还给 Claude Code 原生权限弹窗，不会卡住你。",
      confirmLabel: "Connect",
    })
    if (!ok) return
    try {
      const res = await props.api.call(
        "hook_install",
        {},
        { userInitiated: true },
      )
      await props.api.refresh()
      const msg =
        res && typeof res === "object" && "message" in res
          ? String((res as any).message)
          : "Connected. Restart Claude Code to apply."
      toast.success(msg)
    } catch (err: any) {
      toast.error(installErrorText(err, running))
    }
  }

  // Codex gets its own button next to the Claude Code one: two agents, two
  // files, two separate trust gates. Splitting them means the user never has
  // to guess which one "install" refers to.
  const onInstallCodex = async () => {
    const ok = await confirm({
      title: "Install and trust Codex hook",
      message:
        "Merges into Codex's ~/.codex/hooks.json (keeping other hooks, with a backup first), " +
        "syncs the relay scripts, and writes this hook's trust record into " +
        "~/.codex/config.toml. Confirming is your explicit trust grant here; " +
        "you do not need to press t inside Codex.",
      confirmLabel: "Install and trust",
    })
    if (!ok) return
    setInstallingCodex(true)
    try {
      const res: any = await props.api.call(
        "codex_hook_install",
        { trust: true },
        { userInitiated: true },
      )
      await props.api.refresh()
      await loadCodexStatus()
      if (res && typeof res === "object" && res.trust === "untrusted") {
        setCodexTrustPending(true)
      }
      const msg =
        res && typeof res === "object" && "message" in res
          ? String(res.message)
          : "Installed and trusted. Codex approval requests will come to you first."
      toast.success(msg)
    } catch (err: any) {
      toast.error(installErrorText(err, running))
    } finally {
      setInstallingCodex(false)
    }
  }

  const onUninstallCodex = async () => {
    const ok = await confirm({
      title: t("panel.codex.uninstall_title", {
        defaultValue: "Uninstall Codex approval hook",
      }),
      message: t("panel.codex.uninstall_confirm", {
        defaultValue:
          "Only Deskmate's hook and its matching trust record will be removed. "
          + "Other hooks and settings stay unchanged. Backups are made before "
          + "changes, and you must restart Codex.",
      }),
      confirmLabel: t("panel.codex.uninstall", { defaultValue: "Uninstall" }),
    })
    if (!ok) return
    setUninstallingCodex(true)
    try {
      const res: any = await props.api.call(
        "codex_hook_uninstall",
        {},
        { userInitiated: true },
      )
      await props.api.refresh()
      await loadCodexStatus()
      const msg =
        res && typeof res === "object" && "message" in res
          ? String(res.message)
          : t("panel.codex.uninstalled", {
              defaultValue:
                "Deskmate's Codex approval hook was uninstalled. Restart Codex.",
            })
      toast.success(msg)
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setUninstallingCodex(false)
    }
  }

  const onSaveRoots = async () => {
    const list = rootsDraft
      .split("\n")
      .map((s: string) => s.trim())
      .filter((s: string) => s.length > 0)
    setSavingRoots(true)
    try {
      await props.api.call(
        "settings_set_roots",
        { roots: list },
        { userInitiated: true },
      )
      await props.api.refresh()
      toast.success(t("panel.settings.saved", { defaultValue: "已保存" }))
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSavingRoots(false)
    }
  }

  const onSetBroadcastReview = async (want: boolean) => {
    setSavingReview(true)
    try {
      await props.api.call(
        "settings_set_broadcast_review",
        { enabled: want },
        { userInitiated: true },
      )
      await props.api.refresh()
      toast.success(t("panel.settings.saved", { defaultValue: "Saved" }))
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSavingReview(false)
    }
  }

  const onSetExplainContext = async (want: boolean) => {
    setSavingExplainContext(true)
    try {
      await props.api.call(
        "settings_set_explain_context",
        { enabled: want },
        { userInitiated: true },
      )
      await props.api.refresh()
      toast.success(t("panel.settings.saved", { defaultValue: "Saved" }))
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSavingExplainContext(false)
    }
  }

  const onSetSpeak = async (want: boolean) => {
    setSavingSpeak(true)
    try {
      await props.api.call(
        "settings_set_speak",
        { speak: want },
        { userInitiated: true },
      )
      await props.api.refresh()
      toast.success(t("panel.settings.saved", { defaultValue: "已保存" }))
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSavingSpeak(false)
    }
  }

  const onSpeakTest = async () => {
    const body = speakDraft.trim()
    if (!body) {
      toast.error(t("panel.settings.speak_test_empty", {
        defaultValue: "先写一句要她念的话。",
      }))
      return
    }
    setSpeaking(true)
    try {
      const res = await props.api.call(
        "speak_test",
        { text: body },
        { userInitiated: true },
      )
      const msg =
        res && typeof res === "object" && "message" in res
          ? String((res as any).message)
          : t("panel.settings.speak_test_done", { defaultValue: "发了。" })
      toast.success(msg)
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSpeaking(false)
    }
  }

  // AgentHUD view probe. Why the button exists: the host has no generic
  // "run an entry" list, and the probe only means anything when fired
  // repeatedly (test #2 is precisely "create again while a view exists").
  const onViewProbe = async () => {
    setProbing(true)
    try {
      const res = await props.api.call(
        "view_probe",
        {},
        { userInitiated: true },
      )
      const msg =
        res && typeof res === "object" && "message" in res
          ? String((res as any).message)
          : t("panel.settings.view_probe_done", { defaultValue: "Popped." })
      toast.success(msg)
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setProbing(false)
    }
  }

  // ── 状态页 ─────────────────────────────────────────────────────────────
  const statusStrip = (
    <Alert
      tone={running ? "success" : "danger"}
      message={
        running
          ? t("panel.status.running", { defaultValue: "观测中" }) +
            " · " +
            (state.session_count || 0) +
            " 个会话"
          : t("panel.status.stopped", { defaultValue: "已停止" })
      }
    />
  )

  const hookTone: Tone = hook.state === "ok" ? "success" : toneOf(hook.tone)
  // The Codex checkup arrives asynchronously; with no answer yet this card is
  // not rendered at all — parking a "needs install" badge there would be
  // passing a guess off as a fact (same reasoning as red line 3).
  const codexState = codexStatus ? codexStatus.state || "" : ""
  const codexTone: Tone = codexStatus
    ? CODEX_TONE[codexState] || "default"
    : "default"
  const cards = (
    <Grid cols={2}>
      <StatCard
        label={t("panel.card.approval", { defaultValue: "审批功能" })}
        value={
          <StatusBadge
            tone={hookTone}
            label={
              hook.state === "ok"
                ? t("panel.hook.ok", { defaultValue: "Connected" })
                : t("panel.hook.broken", { defaultValue: "需要装配" })
            }
          />
        }
      />
      {/* The card above is Claude Code's. Each agent has its own approval
          path; putting them side by side stops anyone from reading that one
          tile as covering both. */}
      {hasAction("codex_hook_status") && codexStatus ? (
        <StatCard
          label={t("panel.codex.card", { defaultValue: "Codex 审批" })}
          value={
            <StatusBadge
              tone={codexTone}
              label={t("panel.codex.state." + codexState, {
                defaultValue: "还没查到",
              })}
            />
          }
        />
      ) : null}
      <StatCard
        label={t("panel.card.roots", { defaultValue: "高危归因" })}
        value={
          <StatusBadge
            tone={roots.length > 0 ? "success" : "warning"}
            label={
              roots.length > 0
                ? "已声明 " + roots.length + " 个目录"
                : "未声明"
            }
          />
        }
      />
      <StatCard
        label={t("panel.card.sessions", { defaultValue: "观测会话" })}
        value={String(state.session_count || 0)}
      />
      <StatCard
        label={t("panel.card.last_broadcast", { defaultValue: "最近播报" })}
        value={whenText(state.last_broadcast_at)}
      />
    </Grid>
  )

  const actionRow = (
    <Inline gap="sm">
      {hasAction("hook_install") && hook.state !== "ok" ? (
        <Button tone="primary" onClick={onInstallHook} disabled={!running}>
          Connect Claude Code
        </Button>
      ) : null}
      {/* The Codex one sits next to it: each agent writes its own file and
          has its own trust gate, so two buttons mean the user never has to
          guess which one "install" means. When the checkup has not answered
          yet (status empty) the button still shows — what greys it out is
          the plugin being stopped, the same rule as the Claude Code one. */}
      {hasAction("codex_hook_install") &&
      (codexState !== "ready" || codexStatus.trust !== "trusted") ? (
        <Button
          tone="primary"
          onClick={onInstallCodex}
          disabled={!running || installingCodex || uninstallingCodex}
        >
          {installingCodex
            ? t("panel.codex.installing", { defaultValue: "装配中…" })
            : t("panel.codex.install", { defaultValue: "Install and trust" })}
        </Button>
      ) : null}
      {roots.length === 0 ? (
        <Button
          tone="primary"
          onClick={() => {
            setTab("settings")
          }}
        >
          {t("panel.action.declare", { defaultValue: "去声明" })}
        </Button>
      ) : null}
      <RefreshButton
        label={t("panel.action.refresh", { defaultValue: "刷新" })}
      />
    </Inline>
  )

  // One line per state. **Every line has to be actionable**: say where to
  // click and what clicking does, instead of "state abnormal", which only
  // leaves the user staring at it.
  const codexHint = (): string => {
    switch (codexState) {
      case "ready":
        return t("panel.codex.hint.ready", {
          defaultValue:
            "Installed: Codex approval requests now come to you first, and you click allow or deny.",
        })
      case "not_configured":
        return t("panel.codex.hint.not_configured", {
          defaultValue:
            "Codex approvals currently only use its own dialog — the plugin can neither see nor block them. Click \"Install Codex hook\" above and we write the file; you do not have to create anything yourself.",
        })
      case "unreadable":
        return t("panel.codex.hint.unreadable", {
          defaultValue:
            "The config file is not valid JSON. The plugin backed it up and refused to overwrite it. Repair or move the broken file, then click \"Install Codex hook\"; other hooks will not be deleted.",
        })
      case "missing_script":
        return t("panel.codex.hint.missing_script", {
          defaultValue:
            "The relay script the config points at is gone (a cleanup tool may have removed it). Click \"Install Codex hook\" to update only our hook — nothing to do by hand.",
        })
      case "missing_source":
        return t("panel.codex.hint.missing_source", {
          defaultValue:
            "The plugin directory has no relay source, so this install is incomplete. Reinstall or update the plugin, then click \"Install Codex hook\".",
        })
      case "outdated":
        return t("panel.codex.hint.outdated", {
          defaultValue:
            "The config points at an older relay, so the next approval would speak the old protocol. Click \"Install Codex hook\" to update it to the current one.",
        })
      case "selfcheck_failed":
        return t("panel.codex.hint.selfcheck_failed", {
          defaultValue:
            "The relay is there but does not pass its own self-check. Check the Log tab for which line failed; if that does not settle it, click \"Install Codex hook\" to update only our hook.",
        })
      default:
        return t("panel.codex.hint.unknown", {
          defaultValue:
            "The Codex approval status is not known yet. Take another look once the plugin is running; if it stays unknown, check the Log tab.",
        })
    }
  }

  const codexCard = hasAction("codex_hook_status") && codexStatus ? (
    <Card title={t("panel.codex.title", { defaultValue: "Codex 审批 hook" })}>
      <Stack gap="sm">
        <Inline gap="sm">
          <StatusBadge
            tone={codexTone}
            label={t("panel.codex.state." + codexState, {
              defaultValue: "还没查到",
            })}
          />
        </Inline>
        <Text>{codexHint()}</Text>
        {codexState !== "ready" ? (
          <Text>
            {t("panel.codex.badge_caveat", {
              defaultValue:
                "Until this is installed, the \"fully observed\" badge on the Codex row above only covers its session records — approvals reach you once the hook is in place.",
            })}
          </Text>
        ) : null}
        {codexStatus.config_file ? (
          <Text>
            {t("panel.codex.config_file", {
              defaultValue: "Config file: {path}",
              path: String(codexStatus.config_file),
            })}
          </Text>
        ) : null}
        {hasAction("codex_hook_uninstall") && codexStatus.config_file ? (
          <Button
            onClick={onUninstallCodex}
            disabled={!running || uninstallingCodex || installingCodex}
          >
            {uninstallingCodex
              ? t("panel.codex.uninstalling", { defaultValue: "Uninstalling…" })
              : t("panel.codex.uninstall", { defaultValue: "Uninstall" })}
          </Button>
        ) : null}
        {/* Untrusted must stay on screen rather than live one second inside
            the success toast. The condition is the exact probed `trust`:
            a present key with a different hash is still untrusted.
            `unknown` stays silent — no evidence is not evidence of no trust. */}
        {codexTrustPending && codexStatus.trust === "untrusted" ? (
          <Alert
            tone="info"
            message={t("panel.codex.needs_trust", {
              defaultValue:
                "This hook is not trusted yet. Click Install and trust above; "
                + "you do not need to press t inside Codex. A running Codex "
                + "loads the grant on its next start.",
            })}
          />
        ) : null}
        <Text>
          {t("panel.codex.no_retro", {
            defaultValue:
              "Sessions already running when you install will not get approvals backfilled — the hook only catches requests that happen afterwards. That is deliberate, not broken.",
          })}
        </Text>
      </Stack>
    </Card>
  ) : null

  const hookReady = hook.state === "ok" || codexStatus?.state === "ready"
  const onboardingCard = (
    <Card title={t("panel.onboarding.title", { defaultValue: "Get started in three steps" })}>
      <Stack gap="sm">
        <Text>
          {t("panel.onboarding.hint", {
            defaultValue: "Confirm the plugin is running and the approval connection is ready, then let your Agent trigger one real approval.",
          })}
        </Text>
        <Inline gap="sm">
          <StatusBadge
            tone={running ? "success" : "warning"}
            label={running
              ? t("panel.onboarding.done", { defaultValue: "Done" })
              : t("panel.onboarding.todo", { defaultValue: "To do" })}
          />
          <Text>{t("panel.onboarding.step_running", { defaultValue: "Plugin started" })}</Text>
        </Inline>
        <Text>
          {t("panel.onboarding.step_running_hint", {
            defaultValue: "If it is not running, start Deskmate from the plugin manager first.",
          })}
        </Text>
        <Inline gap="sm">
          <StatusBadge
            tone={hookReady ? "success" : "warning"}
            label={hookReady
              ? t("panel.onboarding.done", { defaultValue: "Done" })
              : t("panel.onboarding.todo", { defaultValue: "To do" })}
          />
          <Text>{t("panel.onboarding.step_hook", { defaultValue: "Approval connection ready" })}</Text>
        </Inline>
        <Text>
          {t("panel.onboarding.step_hook_hint", {
            defaultValue: "Use the connect button above. Codex needs its own authorization step and restart.",
          })}
        </Text>
        <Inline gap="sm">
          <StatusBadge
            tone={receivedRequest ? "success" : "warning"}
            label={receivedRequest
              ? t("panel.onboarding.done", { defaultValue: "Done" })
              : t("panel.onboarding.todo", { defaultValue: "To do" })}
          />
          <Text>{t("panel.onboarding.step_request", { defaultValue: "One real approval received" })}</Text>
        </Inline>
        <Text>
          {t("panel.onboarding.step_request_hint", {
            defaultValue: "Let your Agent trigger a normal permission request. A test card does not count.",
          })}
        </Text>
        {hasAction("onboarding_test_card") ? (
          <Button onClick={onSendTestCard} disabled={!running || sendingTestCard}>
            {sendingTestCard
              ? t("panel.onboarding.sending", { defaultValue: "Sending…" })
              : t("panel.onboarding.send_test", { defaultValue: "Show a test card" })}
          </Button>
        ) : null}
        <Text>
          {t("panel.onboarding.test_note", {
            defaultValue: "The test card only verifies chat-card display; it does not prove the Agent approval path works. Reloading the plugin resets the real-approval count.",
          })}
        </Text>
      </Stack>
    </Card>
  )

  const statusTab = (
    <Stack gap="md">
      {statusStrip}
      {onboardingCard}
      {cards}
      {actionRow}
      {codexCard}
      {agents.length > 0 ? (
        <Card title={t("panel.card.agents", { defaultValue: "本机 Agent" })}>
          <Stack gap="sm">
            <Text>
              {t("panel.card.agents_hint", {
                defaultValue:
                  "只列目录在不在，不读里面任何内容。「暂无数据源」不是坏，是还没接。",
              })}
            </Text>
            <Text>
              {t("panel.agents.summary", {
                defaultValue:
                  "共 {total} 个：完整观测 {full}，仅请求记录 {meta}，有条件 {cond}，数据在本机 {fea}，暂无数据源 {blind}",
                total: String(agents.length),
                full: String(summary.full || 0),
                meta: String(summary.metadata || 0),
                cond: String(summary.conditional || 0),
                fea: String(summary.feasible || 0),
                blind: String(summary.blind || 0),
              })}
            </Text>
            {/* The summary line describes badges, and a badge describes "what
                can be read". Codex's "fully observed" only connects to
                approvals once the hook is installed — without it that badge
                does not mean the same thing as everyone else's. This line is
                what keeps the summary from overclaiming. */}
            {summary.full > 0 && hasAction("codex_hook_status") ? (
              <Text>
                {t("panel.agents.summary_caveat", {
                  defaultValue:
                    "\"Fully observed\" only means this agent's records are readable and structured enough for approval cards; for Codex, approvals also need the hook installed — see \"Codex approval hook\" above.",
                })}
              </Text>
            ) : null}
            {agents.map((a: AgentRow, i: number) => (
              <Stack key={i} gap="sm">
                <Inline gap="sm">
                  <StatusBadge
                    tone={agentTone(a.badge)}
                    label={t("panel.agents.badge." + (a.badge || "unknown"), {
                      defaultValue: "状态未知",
                    })}
                  />
                  <Text>{a.label || "agent"}</Text>
                </Inline>
                {a.detail ? <Text>{a.detail}</Text> : null}
                {/* Where the data lives. Discovery already found it on its own
                    (the user should not have to know paths like
                    ~/.codex/sessions); when the backend does not forward
                    these, neither line renders — never pass "visible via the
                    gateway" off as a local path. */}
                {a.data ? (
                  <Text>
                    {t("panel.agents.data_at", {
                      defaultValue: "数据在 {path}",
                      path: String(a.data),
                    })}
                  </Text>
                ) : null}
                {a.home ? (
                  <Text>
                    {t("panel.agents.home_at", {
                      defaultValue: "家目录在 {path}",
                      path: String(a.home),
                    })}
                  </Text>
                ) : null}
                {a.session_total ? (
                  <Text>
                    {t("panel.agents.session_count", {
                      defaultValue: "{live} / {total} 个会话最近有活动",
                      live: String(a.session_live || 0),
                      total: String(a.session_total || 0),
                    })}
                  </Text>
                ) : null}
                {(a.sessions || []).map((s: SessionGlance, j: number) => (
                  <Inline key={j} gap="sm">
                    <StatusBadge
                      tone={s.live ? "success" : "default"}
                      label={s.live
                        ? t("panel.agents.session.live", {
                            defaultValue: "有活动",
                          })
                        : t("panel.agents.session.idle", {
                            defaultValue: "静默",
                          })}
                    />
                    <Text>{s.session ? s.session.slice(0, 8) : "—"}</Text>
                    <Text>{whenText(s.last_seen)}</Text>
                    <Text>{sizeText(s.size_bytes)}</Text>
                    <Text>{s.where || ""}</Text>
                  </Inline>
                ))}
              </Stack>
            ))}
          </Stack>
        </Card>
      ) : null}
      <Text>
        {t("panel.status.idle_hint", {
          defaultValue: "不响是正常的——它只在你需要决定时开口。",
        })}
      </Text>
      {sessions.length === 0 ? (
        /* 「还没看到任何会话」这句话原来的意思是"插件启动后没来新事件"，
           而用户读成的是"本机没有会话"——2026-11-25 真机：用户开着
           Claude Code 在跑，面板写这一句，直接被问"没在跑？"。
           所以这里必须分两种情况说，而且**磁盘上有会话时不许用前一种文案**。 */
        diskSessions > 0 ? (
          <EmptyState
            title={t("panel.status.no_event_session", {
              defaultValue: "磁盘上有 {n} 个会话，但插件还没读到它们的事件",
              n: String(diskSessions),
            })}
            description={t("panel.status.no_event_session_hint", {
              defaultValue:
                "上面「本机 Agent」里能看到它们。插件启动前就开始的会话按设计不回溯历史，"
                + "要等它产生新事件才会进观测——这是故意的，不是坏了。",
            })}
          />
        ) : (
          <EmptyState
            title={t("panel.status.no_session", {
              defaultValue: "还没看到任何会话",
            })}
            description={t("panel.status.no_session_hint", {
              defaultValue: "去跑一个 agent，它就会出现在这里。",
            })}
          />
        )
      ) : (
        <Card title={t("panel.card.sessions", { defaultValue: "观测会话" })}>
          <Stack gap="sm">
            {sessions.map((s: SessionRow, i: number) => {
              const lightTone: Tone = s.light === "idle" ? "default" : "info"
              return (
              <Inline key={i} gap="sm">
                <StatusBadge
                  tone={lightTone}
                  label={s.agent || "agent"}
                />
                <Text>{s.short || "—"}</Text>
                <Text>{s.workspace || ""}</Text>
                <Text>{whenText(s.last_event_at)}</Text>
              </Inline>
              )
            })}
          </Stack>
        </Card>
      )}
    </Stack>
  )

  // ── 设置页 ─────────────────────────────────────────────────────────────
  const settingsTab = (
    <Stack gap="md">
      <Card title={t("panel.settings.roots", { defaultValue: "你自己的目录" })}>
        <Stack gap="sm">
          <Field
            label={t("panel.settings.roots", { defaultValue: "你自己的目录" })}
            help={t("panel.settings.roots_help", {
              defaultValue:
                "落在这些目录里的会话，播报会说「你自己开的」。留空则高危通知显示「发起者未知」。一行一个。",
            })}
          >
            <Textarea
              value={rootsDraft}
              placeholder={t("panel.settings.roots_placeholder", {
                defaultValue: "D:\\demo",
              })}
              onChange={(v: string) => setRootsDraft(v)}
            />
          </Field>
          {hasAction("settings_set_roots") ? (
            <Button
              tone="primary"
              disabled={!running || savingRoots}
              onClick={onSaveRoots}
            >
              {t("panel.settings.save", { defaultValue: "保存" })}
            </Button>
          ) : null}
        </Stack>
      </Card>

      <Card title={t("panel.settings.speak", { defaultValue: "播报方式" })}>
        <Stack gap="sm">
          {/* 两个按钮而不是下拉：只有两个值，而且当前值要一眼看得出来。
              下拉默认显示当前值，用户分不清"这是设置"还是"这是状态"。 */}
          <Inline gap="sm">
            {hasAction("settings_set_speak") ? (
              <>
            <Button
              tone={state.speak ? "default" : "primary"}
              disabled={!running || savingSpeak || state.speak === true}
              onClick={() => {
                onSetSpeak(false)
              }}
            >
              {t("panel.settings.speak.off", { defaultValue: "只出文字" })}
            </Button>
            <Button
              tone={state.speak ? "primary" : "default"}
              disabled={!running || savingSpeak || !state.speak_available}
              onClick={() => {
                onSetSpeak(true)
              }}
            >
              {t("panel.settings.speak.on", { defaultValue: "让猫娘说一说" })}
            </Button>
              </>
            ) : null}
          </Inline>
          <StatusBadge
            tone={state.speak ? "success" : "default"}
            label={state.speak
              ? t("panel.settings.speak.on", { defaultValue: "让猫娘说一说" })
              : t("panel.settings.speak.off", { defaultValue: "只出文字" })}
          />
          <Text>
            {t("panel.settings.speak_help", {
              defaultValue:
                "「让猫娘说一说」= 每条播报让主模型接一轮，用她自己的话复述。"
                + "原文照旧上屏，所以语音漏了你也看得见。",
            })}
          </Text>
          {/* 没配 key 时必须说清为什么点不了——红线 3。 */}
          {!state.speak_available ? (
            <Alert
              tone="warning"
              message={t("panel.settings.speak_need_key", {
                defaultValue:
                  "没配 API key，只能用「只出文字」——让猫娘复述需要主模型接一轮。"
                  + "去上面填 key。",
              })}
            />
          ) : null}
          <Text>
            {t("panel.settings.speak_voice_note", {
              defaultValue:
                "它不保证语音：那一轮话会不会被念出来，取决于你在 N.E.K.O 里"
                + "有没有开角色语音。插件只能让她开口，不能让她出声。",
            })}
          </Text>
          {/* 30 秒限制必须写在明面上。2026-11-26 真机：用户连着点三次，
              后两次被静默挡下，聊天框里只剩文字没有声音，看着像"该说的没说"。
              用户的裁决是限制保留、但不许静默——所以它是常驻文案，不是注释。 */}
          <Alert
            tone="info"
            message={t("panel.settings.speak_cooldown", {
              defaultValue:
                "有 30 秒的时间限制：30 秒内不会重复让她说，只把文字留在聊天窗。"
                + "这是为了绕开宿主前端一个连发声响会弄坏音频的问题。",
            })}
          />
        </Stack>
      </Card>

      {hasAction("settings_set_explain_context") ? (
        <Card
          title={t("panel.settings.explain_context", {
            defaultValue: "Use task context in explanations",
          })}
        >
          <Stack gap="sm">
            <Inline gap="sm">
              <Button
                tone={state.explain_include_context ? "default" : "primary"}
                disabled={!running || savingExplainContext || state.explain_include_context !== true}
                onClick={() => onSetExplainContext(false)}
              >
                {t("panel.settings.explain_context.off", {
                  defaultValue: "Off, do not read conversation records",
                })}
              </Button>
              <Button
                tone={state.explain_include_context ? "primary" : "default"}
                disabled={!running || savingExplainContext || state.explain_include_context === true}
                onClick={() => onSetExplainContext(true)}
              >
                {t("panel.settings.explain_context.on", {
                  defaultValue: "On, use task context in explanations",
                })}
              </Button>
            </Inline>
            <StatusBadge
              tone={state.explain_include_context ? "success" : "default"}
              label={
                state.explain_include_context
                  ? t("panel.settings.explain_context.on", {
                      defaultValue: "On, use task context in explanations",
                    })
                  : t("panel.settings.explain_context.off", {
                      defaultValue: "Off, do not read conversation records",
                    })
              }
            />
            <Text>
              {t("panel.settings.explain_context_help", {
                defaultValue:
                  "Claude Code and Codex. When on, explanations can use your latest message and the agent's preceding explanation (up to 500 characters each). Nothing is saved or cached. When off, conversation records are not read.",
              })}
            </Text>
          </Stack>
        </Card>
      ) : null}

      {/* B11: let the model take one pass, and drop what is not worth
          mentioning. Design basis (measured 2026-11-26 over 120 delete
          hits): L0 called 69 of them warn, and 59 of those target
          relative paths inside the workspace — the agent cleaning up its
          own project. Each of those costs the user a look, and enough of
          them trains "see red, click confirm". Iron rule: only an
          explicit low+allow suppresses; any failure broadcasts; critical
          never goes to review. */}
      {hasAction("settings_set_broadcast_review") ? (
        <Card
          title={t("panel.settings.broadcast_review", {
            defaultValue: "Review before broadcasting",
          })}
        >
          <Stack gap="sm">
            <Inline gap="sm">
              <Button
                tone={state.broadcast_review ? "default" : "primary"}
                disabled={
                  !running ||
                  savingReview ||
                  state.broadcast_review === false
                }
                onClick={() => {
                  onSetBroadcastReview(false)
                }}
              >
                {t("panel.settings.broadcast_review.off", {
                  defaultValue: "Broadcast everything",
                })}
              </Button>
              <Button
                tone={state.broadcast_review ? "primary" : "default"}
                disabled={
                  !running ||
                  savingReview ||
                  !state.broadcast_review_available
                }
                onClick={() => {
                  onSetBroadcastReview(true)
                }}
              >
                {t("panel.settings.broadcast_review.on", {
                  defaultValue: "Let the model review first",
                })}
              </Button>
            </Inline>
            <StatusBadge
              tone={state.broadcast_review ? "success" : "default"}
              label={
                state.broadcast_review
                  ? t("panel.settings.broadcast_review.on", {
                      defaultValue: "Let the model review first",
                    })
                  : t("panel.settings.broadcast_review.off", {
                      defaultValue: "Broadcast everything",
                    })
              }
            />
            <Text>
              {t("panel.settings.broadcast_review_help", {
                defaultValue:
                  "When on, warn and notice items are sent to the model with"
                  + " one question: is this worth mentioning? The ones it"
                  + " calls not worth it are dropped; everything else is"
                  + " broadcast as before. Critical never goes to review.",
              })}
            </Text>
            {/* Three things that must be spelled out — miss one and this
                is a fake control. */}
            <Alert
              tone="info"
              message={t("panel.settings.broadcast_review_scope", {
                defaultValue:
                  "Only warn and notice can be suppressed. Critical is"
                  + " untouched — home directory, outside the workspace,"
                  + " unparseable targets all still get full red text.",
              })}
            />
            {/* State the only gate plainly: a key and connectivity. Cost is
                a fact, not a warning — whether it is worth it is the user's
                own trade-off, not something the plugin should fret about. */}
            <Alert
              tone="info"
              message={t("panel.settings.broadcast_review_cost", {
                defaultValue:
                  "Needs an API key: review goes through your own model"
                  + " endpoint, up to 5 items per batch and one request each."
                  + " With a key, most of the not-worth-mentioning broadcasts"
                  + " — the agent cleaning up inside its own project — get"
                  + " dropped instead of landing on you one by one. Without a"
                  + " key this path does not exist at all and everything is"
                  + " broadcast as before.",
              })}
            />
            <Alert
              tone="info"
              message={t("panel.settings.broadcast_review_failopen", {
                defaultValue:
                  "Any hiccup broadcasts as usual: no key, cannot reach the"
                  + " model, malformed answer, or a \"medium\"/\"high\""
                  + " verdict — all treated as \"no review happened\". A"
                  + " malformed answer is asked again as-is, up to 3 tries;"
                  + " if all 3 fail the items broadcast as usual. Only an"
                  + " explicit \"low risk + need not say\" suppresses. So"
                  + " turning it on never turns something that should be said"
                  + " into silence.",
              })}
            />
            {state.broadcast_review ? (
              <Text>
                {t("panel.settings.broadcast_review_stats", {
                  defaultValue:
                    "Since this start: {submitted} sent,"
                    + " {suppressed} dropped, {failed} not reviewed,"
                    + " {attempts} model calls in total.",
                  submitted: String(
                    (state.broadcast_review_stats || {}).submitted || 0,
                  ),
                  suppressed: String(
                    (state.broadcast_review_stats || {}).suppressed || 0,
                  ),
                  failed: String(
                    (state.broadcast_review_stats || {}).failed || 0,
                  ),
                  attempts: String(
                    (state.broadcast_review_stats || {}).attempts || 0,
                  ),
                })}
              </Text>
            ) : null}
            {!state.broadcast_review_available ? (
              <Alert
                tone="warning"
                message={t("panel.settings.broadcast_review_need_key", {
                  defaultValue:
                    "No API key yet — review goes through your own model"
                    + " endpoint. Fill one in below and most of the"
                    + " not-worth-mentioning broadcasts stop landing on you.",
                })}
              />
            ) : null}
          </Stack>
        </Card>
      ) : null}

      {/* 语音链调试入口。存在的理由：插件能自主触发的播报只有规则命中，
          那条路的文本永远是「事件报告：<命令>」形状，指示会被包在里面，
          她合理地当成命令文本——所以「让她按脚本说话」必须有一个能推
          任意文本的口子，这就是那个口子。 */}
      {hasAction("speak_test") ? (
        <Card
          title={t("panel.settings.speak_test", {
            defaultValue: "让她念一句（调试）",
          })}
        >
          <Stack gap="sm">
            <Text>
              {t("panel.settings.speak_test_help", {
                defaultValue:
                  "验证语音链用的。她会把这句话原样念出来，同时精确文字也留一份在聊天窗。"
                  + "有 30 秒的时间限制，30 秒内不会重复让她说。",
              })}
            </Text>
            <Field
              label={t("panel.settings.speak_test_label", {
                defaultValue: "要她念的话",
              })}
            >
              <Textarea
                value={speakDraft}
                placeholder={t("panel.settings.speak_test_placeholder", {
                  defaultValue: "例如：已自动放行，这条命令只是打印一句话，风险很低。",
                })}
                onChange={(v: string) => setSpeakDraft(v)}
              />
            </Field>
            <Button
              tone="primary"
              disabled={!running || !state.api_key_set || speaking}
              onClick={onSpeakTest}
            >
              {speaking
                ? t("panel.settings.speak_test_running", {
                    defaultValue: "在等她说完…",
                  })
                : t("panel.settings.speak_test_go", {
                    defaultValue: "让她念",
                  })}
            </Button>
            {!state.api_key_set ? (
              <Alert
                tone="warning"
                message={t("panel.settings.speak_need_key", {
                  defaultValue:
                    "没配 API key，只能用「只出文字」——让猫娘复述需要主模型接一轮。"
                    + "去上面填 key。",
                })}
              />
            ) : null}
          </Stack>
        </Card>
      ) : null}

      {/* AgentHUD view debug entry (2026-11-27, first use of ctx.create_view).
          Why it exists: the host has no generic "run an entry" list, and this
          probe only means anything when fired repeatedly — one of the things
          being verified is "what happens when you create again while a view
          already exists". Only by living in our own panel can that be tested.
          It is a different path from approval cards: those go to chat, a view
          goes to the AgentHUD plugin-content tab. */}
      {hasAction("view_probe") ? (
        <Card
          title={t("panel.settings.view_probe", {
            defaultValue: "AgentHUD view probe (debug)",
          })}
        >
          <Stack gap="sm">
            <Text>
              {t("panel.settings.view_probe_help", {
                defaultValue:
                  "Pops a fake approval card (allow / deny / close) in the "
                  + "Meow Task panel, to verify ctx.create_view: whether the "
                  + "view appears and whether the button callback receives args "
                  + "and can update the card. It maps to no real request; "
                  + "nothing you click affects Claude Code.",
              })}
            </Text>
            <Button onClick={onViewProbe} disabled={probing}>
              {probing
                ? t("panel.settings.view_probe_running", {
                    defaultValue: "Popping…",
                  })
                : t("panel.settings.view_probe_go", {
                    defaultValue: "Pop a probe view",
                  })}
            </Button>
          </Stack>
        </Card>
      ) : null}

      <Card title={t("panel.settings.api_key", { defaultValue: "API key" })}>
        <Stack gap="sm">
          <StatusBadge
            tone={state.api_key_set ? "success" : "warning"}
            label={
              state.api_key_set
                ? t("panel.settings.api_key_set", { defaultValue: "已设置" })
                : t("panel.settings.api_key_empty", { defaultValue: "未设置" })
            }
          />
          <Text>
            {t("panel.settings.api_key_help", {
              defaultValue:
                "只用于模型建议与自动审查。不写日志、不进卡片、不给模型看。要改请在插件管理器的「配置」页。",
            })}
          </Text>
        </Stack>
      </Card>

      <Card
        title={t("panel.settings.elsewhere", {
          defaultValue: "其他设置",
        })}
      >
        <Text>
          {t("panel.settings.elsewhere_help", {
            defaultValue:
              "讲解程度、警示强度、自动审查等都在插件管理器的「配置」页。"
              + "这里只放会直接影响「它看起来是否在工作」的那几项。",
          })}
        </Text>
      </Card>
    </Stack>
  )

  // ── 日志页 ─────────────────────────────────────────────────────────────
  const logTab = (
    <Stack gap="md">
      <Card title={t("panel.log.attention", { defaultValue: "需要你注意" })}>
        {attention.length === 0 ? (
          <EmptyState
            title={t("panel.log.empty", { defaultValue: "没有待处理的事。" })}
          />
        ) : (
          <Stack gap="sm">
            {attention.map((a: AttentionItem, i: number) => (
              <Stack key={i} gap="sm">
                <Text>
                  {whenText(a.ts)} · {a.title || ""}
                </Text>
                <Alert tone={toneOf(a.tone)} message={a.detail || ""} />
              </Stack>
            ))}
          </Stack>
        )}
      </Card>
      <Card title={t("panel.log.recent", { defaultValue: "最近发生" })}>
        {recent.length === 0 ? (
          <EmptyState
            title={t("panel.log.empty", { defaultValue: "还没有记录。" })}
          />
        ) : (
          <Stack gap="sm">
            {recent.map((item: LogItem, i: number) => (
              <Inline key={i} gap="sm">
                <Text>{whenText(item.ts)}</Text>
                <StatusBadge tone={toneOf(item.tone)} label="" />
                <Text>{item.text}</Text>
              </Inline>
            ))}
          </Stack>
        )}
      </Card>
      {/* B11's ledger also lives on this tab. The counters used to sit only on
          Settings, so "what got swallowed" was invisible here — 2026-11-26
          real run: the user opened this tab, saw "No records yet.", while the
          plugin had just silently dropped two delete broadcasts.
          Hidden when the switch is off and nothing was ever suppressed. */}
      {state.broadcast_review === true ||
      ((state.broadcast_review_stats || {}).suppressed || 0) > 0 ? (
        <Card
          title={t("panel.log.review_stats", {
            defaultValue: "Review before broadcasting (this run)",
          })}
        >
          <Stack gap="sm">
            <Text>
              {t("panel.log.review_stats.line", {
                defaultValue:
                  "Submitted {submitted}, suppressed {suppressed}, "
                  + "failed {failed}, asked the model {attempts} times.",
                submitted: String(
                  (state.broadcast_review_stats || {}).submitted || 0,
                ),
                suppressed: String(
                  (state.broadcast_review_stats || {}).suppressed || 0,
                ),
                failed: String(
                  (state.broadcast_review_stats || {}).failed || 0,
                ),
                attempts: String(
                  (state.broadcast_review_stats || {}).attempts || 0,
                ),
              })}
            </Text>
            <Text>
              {t("panel.log.review_hint", {
                defaultValue:
                  "Entries marked \"not broadcast\" above are the ones it "
                  + "swallowed — nothing went wrong; the model judged them "
                  + "low-risk and not worth your attention. Up to 20 are kept "
                  + "here, older ones fall off (the plugin log still has all "
                  + "of them). The switch is on the Settings tab.",
              })}
            </Text>
          </Stack>
        </Card>
      ) : null}
    </Stack>
  )

  return (
    <Page
      title={t("panel.title", { defaultValue: "同桌猫" })}
      subtitle={t("panel.subtitle", {
        defaultValue: "它在干活吗、缺什么、刚才说了什么",
      })}
    >
      <Tabs
        id="deskmate"
        activeId={tab}
        onChange={(id: string) => {
          setTab(id)
        }}
        items={[
          {
            id: "status",
            label: t("panel.tab.status", { defaultValue: "状态" }),
            content: statusTab,
          },
          {
            id: "settings",
            label: t("panel.tab.settings", { defaultValue: "设置" }),
            content: settingsTab,
          },
          {
            id: "log",
            label: t("panel.tab.log", { defaultValue: "日志" }),
            content: logTab,
          },
        ]}
      />
    </Page>
  )
}

function installErrorText(err: any, running: boolean): string {
  const msg = String(err && err.message ? err.message : err)
  if (/409/.test(msg) || !running) {
    return "插件没在运行，按钮点不动。先在插件管理器里启动它。"
  }
  if (/403/.test(msg)) {
    return "这个操作没有暴露给面板（403）。"
  }
  return "装配失败：" + msg
}

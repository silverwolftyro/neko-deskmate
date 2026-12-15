"""Model connection settings validation and persistence.

The plugin entry point resolves result constructors and model factories per call.
This module never sends model requests or changes approval state, and it never
logs or returns the API key.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class ModelConnectionSettingsDeps:
    """Entry-point globals resolved once per model connection save."""

    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]
    validate_http_url: Callable[[str], str]
    advisor_from_config: Callable[[dict[str, Any]], Any]
    reviewer_from_config: Callable[[dict[str, Any]], Any]


async def set_model_connection(host: Any, params: Any, deps: ModelConnectionSettingsDeps):
    """保存唯一模型连接；密钥不回显、不记日志。"""
    protocol = str(params.protocol or "openai").strip().lower()
    if protocol not in {"openai", "anthropic"}:
        return deps.err(deps.sdk_error("接口类型只能是 openai 或 anthropic"))
    try:
        base_url = deps.validate_http_url(str(params.base_url or "").strip())
    except ValueError as exc:
        return deps.err(deps.sdk_error(str(exc)))
    model = str(params.model or "").strip() or "deepseek-chat"
    key = str(params.api_key or "").strip()
    if params.clear_api_key and key:
        return deps.err(deps.sdk_error("不能同时填写新密钥和清除密钥"))
    if len(key) > 4096:
        return deps.err(deps.sdk_error("接口密钥过长"))

    try:
        await host.config.set("agent_deskmate.model.protocol", protocol, timeout=5.0)
        await host.config.set("agent_deskmate.model.base_url", base_url, timeout=5.0)
        await host.config.set("agent_deskmate.model.model", model, timeout=5.0)
        if params.clear_api_key:
            for path in (
                "agent_deskmate.model.api_key",
                "agent_deskmate.approval.api_key",
                "agent_deskmate.auto_review.api_key",
            ):
                await host.config.set(path, "", timeout=5.0)
        elif key:
            await host.config.set("agent_deskmate.model.api_key", key, timeout=5.0)
    except Exception as exc:
        host.logger.error("写模型连接失败：{}", type(exc).__name__)
        return deps.err(deps.sdk_error("保存失败：{}".format(type(exc).__name__)))

    config = getattr(host, "_last_config", {}) or {}
    model_cfg = config.get("model")
    if not isinstance(model_cfg, dict):
        model_cfg = {}
        config["model"] = model_cfg
    model_cfg.update({"protocol": protocol, "base_url": base_url, "model": model})
    if params.clear_api_key:
        model_cfg["api_key"] = ""
        for section_name in ("approval", "auto_review"):
            section = config.get(section_name)
            if isinstance(section, dict):
                section["api_key"] = ""
    elif key:
        model_cfg["api_key"] = key
    host._last_config = config
    host._advisor = deps.advisor_from_config(config)
    if host._approval is not None:
        host._approval.set_reviewer(deps.reviewer_from_config(config))
    configured = host._advisor.configured()
    host.logger.info("模型连接已保存：configured={} model={}",
                     configured, host._advisor.model)
    return deps.ok({
        "configured": configured,
        "message": ("已保存。建议、解释与审查共用这一份连接。"
                    if configured else "已保存地址与模型名；填写接口密钥后即可使用 AI 功能。"),
    })

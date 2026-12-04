# 同桌猫（agent_deskmate）

替你看着本机的编码 Agent：需要审批、完成、出错或卡住时，在 N.E.K.O 里提醒你，并直接完成同意/拒绝，不必切进 Agent 界面。

当前直接支持 Claude Code 与 Codex 的审批 hook；其他 Agent 是否可见，取决于本机网关或配置。

## 安装

1. 打开 N.E.K.O 的「插件中心 / 用户插件」。
2. 选择「导入」，导入 `agent_deskmate.neko-plugin`。
3. 在插件列表中找到「同桌猫」。

## 启动

- 在插件管理器中启动同桌猫。插件默认不自动启动。
- 确认 Python 3 已在 `PATH` 上，且命令名 `python` 可用（当前 hook 自检固定调用 `python`）。
- 启动后打开同桌猫面板，确认状态显示运行中。

## 装配

1. 在同桌猫面板点击「装配审批 Hook」。
2. 装配会自检中继脚本；自检失败时不会写入配置。
3. 装配只修改 Claude Code 的用户级 `~/.claude/settings.json`，写入前会备份，只替换同桌猫自己的那条 hook。

## 重启

- 装配完成后重启 Claude Code，让新的 PermissionRequest hook 生效。
- Codex 使用其独立 hook 配置；按面板提示完成授信后重启 Codex。

## 自检

1. 在同桌猫面板查看插件状态与 hook 状态。
2. 在 Claude Code 触发一次普通权限请求。
3. 预期：N.E.K.O 弹出同桌猫审批卡；拒绝或允许后，Agent 能继续。
4. 插件未启动或中继异常时，会回退到 Agent 原生权限流程，不会静默放行。

## 卸载

1. 先在同桌猫面板点击「卸载审批 Hook」。
2. 再在插件管理器中卸载同桌猫。
3. 确认 Claude Code 已恢复原生权限流程。

> 不要只删插件而保留 hook。新版 hook 命令自带失败兜底，脚本缺失也会退出 0 并交还原生流程，但主动卸载更干净。

## 无模型 key 时

- 只提供「只提醒」：规则识别、审批卡与审计仍可用。
- 「给建议」和「自动放行」需要配置模型 key；无 key 时会明确提示，不会假装成功。

## 常见问题

- **装好了但不弹卡**：先确认插件已启动，再点「装配审批 Hook」，然后重启 Claude Code。
- **提示找不到 python**：让 `python` 或 `python3` 在 `PATH` 上可用，再重新装配。
- **想恢复原生权限**：先卸载审批 Hook，再重启 Claude Code。
- **复杂命令经常询问**：这是保守设计；解析不确定或高风险命令不会自动放行。

## 模型审查性能参考

2026-12-04 在本机使用 `deepseek-flash` 对 20 条安全命令逐条审查：

- p50：**0.7536 秒**
- p95：**1.0178 秒**
- 总耗时：**15.3154 秒**
- 总 token：**7053**（输入 5934 / 输出 1119，平均每条约 353 tokens）
- 按 DeepSeek 官方人民币价、输入未命中缓存估算：高峰约 **0.0208 元 / 20 条**，空闲约 **0.0104 元 / 20 条**；实际费用受缓存命中与峰谷时段影响。价格见 [DeepSeek 官方定价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing)。

## 已知问题

- 审批卡片按顺序生成；并发请求较多时，后续卡片可能等待前序请求处理完成。

## 当前阶段与未实现

- 当前阶段：**M0-lite-6**，规则提醒、审批卡、审计与零 key 降级已可用。
- `turn_end` 目前只解析，不播报。
- 停滞播报未实现。
- L2 判断后端未接；当前自动放行主要依赖默认关闭、需单独签字的 B9 模型审查档。

## 开发与发布

源码仓库：`N.E.K.O/plugin/plugins/agent_deskmate`。

```bash
uvx ruff==0.12.4 check --ignore-noqa --config ruff.toml .
uv run neko-plugin check agent_deskmate
uv run neko-plugin check -r agent_deskmate
uv run neko-plugin publish agent_deskmate
```

发布版本以 `plugin.toml` 为准；标准 GitHub Release 工作流会构建并上传插件包。

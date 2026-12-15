# 同桌猫（agent_deskmate）

替你看着本机的编码 Agent：需要审批、完成、出错或卡住时，在 N.E.K.O 里提醒你，并直接完成同意/拒绝，不必切进 Agent 界面。

当前直接支持 Claude Code 与 Codex 的审批 hook；其他 Agent 是否可见，取决于本机网关或配置。

「这是什么」的任务上下文支持 Claude Code 与 Codex，默认关闭；开启后只读 hook 指定转录的尾部，不保存、不缓存、不写盘。`AskUserQuestion` 属于 Agent 自己的交互工具，同桌猫不会为它创建审批卡，也不会代替你回答。

## 安装

1. 打开 N.E.K.O 的「插件中心 / 用户插件」。
2. 选择「导入」，导入 `agent_deskmate.neko-plugin`。
3. 在插件列表中找到「同桌猫」。

## 启动

- 在插件管理器中启动同桌猫。插件默认不自动启动。
- 确认 Python 3 已在 `PATH` 上，且命令名 `python` 可用（当前 hook 自检固定调用 `python`）。
- 启动后打开同桌猫面板，确认状态显示运行中。

## 连接

1. Claude Code 在同桌猫面板点击「连接 Claude Code」；Codex 点击「装配并授信」。
2. 连接时会自检中继脚本；自检失败时不会写入配置。
3. Claude Code 只修改用户级 `~/.claude/settings.json`（审批、SessionEnd 关闭提醒、Stop 后台任务状态与输入防护告警）；Codex 写 `~/.codex/hooks.json` 与对应授信记录。两者写入前都会备份，并只替换同桌猫自己的 hook。

> **输入防护 Hook 只转发，判断权在插件。** Hook 不做命令或提示词语义预筛，只校验 / 提取事件并在线转发，任何结果都静默返回空对象。插件本体先做安全语义预筛：命中后显示持续红色告警，直到用户手动点「已知晓」；未命中的工具事件仍进入 Hub 状态归集，不因安全预筛而丢失。插件未运行、服务不可达、超时或格式异常都不会拒绝、爆红或返回 `allow_once`。安装 / 卸载 hook 只接受面板中带明确确认的用户操作，模型或后台入口不能自行装配。

> **Hook 统一管理。** 面板只保留一个「装载 / 卸载 Hook」入口；进入后按事件列出 Claude Code 与 Codex 的安装状态。勾选未安装、取消已安装，点击保存时统一应用，只修改同桌猫自己的条目并先备份。

> **退出后不干预。** Claude Code / Codex 的审批、SessionEnd、Stop 与输入防护 Hook 在插件不可达时静默返回空对象；SessionEnd 后的同一会话收到新用户任务会恢复运行卡片。面板卸载只移除同桌猫自己的配置，并清理已知 relay 运行文件；审计、告警与备份数据保留。DSH observer 在 N.E.K.O 缺席时静默丢弃事件，不写限频警告、不补播旧状态，并可在面板中通过官方 CLI 卸载。

> **升级后必须重新装配 hook。** Claude Code 与 Codex 的 hook 命令都参与各自配置识别；Codex 还会把命令内容计入授信哈希，因此重新装配后要再次授信，并重启对应 Agent。只升级插件而保留旧 hook，不能保证新兜底与安全边界生效。Claude Code 面板现在会把旧 runner 形状标为“hook 命令形态过期”，不再误报健康。

## 重启

- 装配完成后重启 Claude Code，让新的 PermissionRequest / SessionEnd / Stop hook 生效。
- Codex 使用其独立 hook 配置；按面板提示完成授信后重启 Codex。

## 插件能看到哪些审批

同桌猫只拦截 **Claude Code 本来就会弹出权限框** 的请求。若 Claude Code 已被 allowlist、`acceptEdits`、`bypassPermissions` 等设置自动放行，或该只读命令本身就被 Claude Code 自动允许，请求不会经过同桌猫，插件也不会假装自己审过。

Codex 侧同理：只有进入 Codex `PermissionRequest` hook 的请求才会来到插件。分类基于命令文本与本地事实，是启发式规则，不是完整 shell 解释器，已知存在漏判；高风险与解析不确定会保守交人工，但不能把“没弹卡”理解成“插件证明绝对安全”。

## 自检

1. 在同桌猫面板查看插件状态与审批连接状态。
2. 在 Claude Code 触发一次普通权限请求。
3. 预期：N.E.K.O 弹出同桌猫审批卡；拒绝或允许后，Agent 能继续。
4. 插件未启动或中继异常时，会回退到 Agent 原生权限流程；输入防护不会继续拒绝或爆红。
5. Codex 的拒绝回填会在中继边界裁掉 Claude 专属字段，避免合法拒绝被 Codex 判为 hook 失败后重复弹原生审批。

## 卸载

1. Codex 在同桌猫面板点击「卸载 Codex 审批 hook」。Claude Code 在同桌猫面板「设置 → Claude Code Hook 连接」点击「卸载 hook」（需插件正在运行）；也可在插件管理器入口点触发「断开 Claude Code」。两者都只移除同桌猫自己的 hook，写入前先备份，其他 hook 与配置不动。
2. 再在插件管理器中卸载同桌猫。
3. 确认 Claude Code 与 Codex 都已恢复原生权限流程，并重启对应 Agent。

> 不要只删插件而保留 hook。新版 hook 命令自带失败兜底，脚本缺失也会退出 0 并交还原生流程，但主动卸载更干净。

## 无模型 key 时

- 只提供「只提醒」：规则识别、审批卡与审计仍可用。
- 「给建议」和「自动放行」需要配置模型 key；无 key 时会明确提示，不会假装成功。
- 完成播报只报确定状态：`{项目短名} · {Agent} 停下来了，等你继续`，有可靠耗时时再显示本轮耗时；不显示工具名、次数、轮次或会话 ID，也不依赖模型 key。

## 最终回复解读（可选，Claude Code）

通知设置提供「关闭 / 隐私优先 / 信息优先」三档，默认关闭。关闭不读最终回复；隐私优先不读正文，只用结构化状态；信息优先在配置模型 key 并单独确认云端授权后，读取脱敏的用户可见最终回复，生成一段附加解读。

解读不替换 Agent 原文、不阻止任务，也不能证明任务仍在运行；标题会注明「模型摘要，可能出错」。隐藏思维链、工具输出与审批数据不会发送。缺 key、未授权或模型失败时不读取、不外发，并在设置页提示。Codex / OpenCode 暂不接入。

## 哪些删除可能被模型自动放行

删除命令**不会**进入普通只读白名单。没有用户预设的「始终允许」规则时，只有单独开启并授权模型审查档、模型配置已完成、本地判定为可恢复的 `notice`，且模型严格返回 `risk=low`、`decision=allow` 时，才可能自动放行；任一条不满足都会退回人工审批。

极高危、不可恢复、敏感安全动作、解析不确定或超长命令不会送审。路径会先还原 shell 引号与转义再规范化；含 `..`、通配符或花括号展开的目标不享受可恢复降档。多个删除目标逐个判定并取最坏档。

可恢复范围、完整判定规则与已知限制见 [删除与模型审查边界](docs/deletion-safety.md)。如果希望所有删除都必须人工确认，请关闭模型审查档，或不确认 `auto_review` 授权。

## 常见问题

- **连接好了但不弹卡**：先确认插件已启动，再点「连接 Claude Code」，然后重启 Claude Code。
- **提示找不到 python**：让命令名固定为 `python` 的可执行文件在 `PATH` 上可用，再重新连接；只安装 `python3` 命令不够。
- **想恢复原生权限**：分别断开 Claude Code / Codex 的审批连接，再重启对应 Agent。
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
- 复杂 shell 数据流仍不是完整解释器；`read` / `printf -v` 变量赋值与花括号展开（例如 `src/{..,..}/..`）可能影响删除目标档位，这类命令会保守交人工确认。

## 当前阶段与未实现

- 当前阶段：规则提醒、审批卡、审计与零 key 降级已可用。
- 停滞播报未实现。
- 只读白名单的自动放行后端尚未接入；当前自动放行主要依赖默认关闭、需单独授权的模型审查档。

## 开发与发布

源码仓库：[silverwolftyro/neko-deskmate](https://github.com/silverwolftyro/neko-deskmate)。

```bash
uvx ruff==0.12.4 check --ignore-noqa --config ruff.toml .
uv run neko-plugin check agent_deskmate
uv run neko-plugin check -r agent_deskmate
uv run neko-plugin publish agent_deskmate
```

发布版本以 `plugin.toml` 为准；标准 GitHub Release 工作流会构建并上传插件包。

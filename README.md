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

## 装配

1. Claude Code 在同桌猫面板点击「装配审批 Hook」；Codex 点击「装配并授信」。
2. 装配会自检中继脚本；自检失败时不会写入配置。
3. Claude Code 只修改用户级 `~/.claude/settings.json`；Codex 写 `~/.codex/hooks.json` 与对应授信记录。两者写入前都会备份，并只替换同桌猫自己的 hook。

> **升级后必须重新装配 hook。** Claude Code 与 Codex 的 hook 命令都参与各自配置识别；Codex 还会把命令内容计入授信哈希，因此重新装配后要再次授信，并重启对应 Agent。只升级插件而保留旧 hook，不能保证新兜底与安全边界生效。Claude Code 面板现在会把旧 runner 形状标为“hook 命令形态过期”，不再误报健康。

## 重启

- 装配完成后重启 Claude Code，让新的 PermissionRequest hook 生效。
- Codex 使用其独立 hook 配置；按面板提示完成授信后重启 Codex。

## 插件能看到哪些审批

同桌猫只拦截 **Claude Code 本来就会弹出权限框** 的请求。若 Claude Code 已被 allowlist、`acceptEdits`、`bypassPermissions` 等设置自动放行，或该只读命令本身就被 Claude Code 自动允许，请求不会经过同桌猫，插件也不会假装自己审过。

Codex 侧同理：只有进入 Codex `PermissionRequest` hook 的请求才会来到插件。分类基于命令文本与本地事实，是启发式规则，不是完整 shell 解释器，已知存在漏判；高风险与解析不确定会保守交人工，但不能把“没弹卡”理解成“插件证明绝对安全”。

## 自检

1. 在同桌猫面板查看插件状态与 hook 状态。
2. 在 Claude Code 触发一次普通权限请求。
3. 预期：N.E.K.O 弹出同桌猫审批卡；拒绝或允许后，Agent 能继续。
4. 插件未启动或中继异常时，会回退到 Agent 原生权限流程，不会静默放行。
5. Codex 的拒绝回填会在中继边界裁掉 Claude 专属字段，避免合法拒绝被 Codex 判为 hook 失败后重复弹原生审批。

## 卸载

1. Codex 在同桌猫面板点击「卸载 Codex 审批 hook」；Claude Code 通过同桌猫的 `hook_uninstall` 入口卸载。Codex 卸载会同时清理对应授信记录，其他 hook 与配置不动。
2. 再在插件管理器中卸载同桌猫。
3. 确认 Claude Code 与 Codex 都已恢复原生权限流程，并重启对应 Agent。

> 不要只删插件而保留 hook。新版 hook 命令自带失败兜底，脚本缺失也会退出 0 并交还原生流程，但主动卸载更干净。

## 无模型 key 时

- 只提供「只提醒」：规则识别、审批卡与审计仍可用。
- 「给建议」和「自动放行」需要配置模型 key；无 key 时会明确提示，不会假装成功。

## 哪些删除可能被模型自动放行

删除命令**不会**进入普通 L2 只读白名单。没有用户预设的「始终允许」规则时，删除的自动放行只可能来自单独开启并授权的 **B9 模型审查档**，且必须同时满足：

1. 面板中的模型审查档已开启，用户已单独确认 `auto_review` 授权；
2. 模型 key、接口地址与模型名均已配置；
3. 本地判定为 `notice` / 可恢复档；极高危、不可恢复、敏感安全动作、解析不确定或超长命令不会送审，非可恢复删除也不会送审；
4. 模型返回严格 JSON 的 `risk=low`、`decision=allow`。

任一条不满足，都会退回人工审批卡；模型超时、报错或返回非法结果也不会自动放行。

「可恢复档」目前包括：

- 操作系统定义的临时目录：Windows `%TEMP%` / `%TMP%`、每用户 `AppData\Local\Temp`，以及 POSIX `/tmp`、`/var/tmp`、`/private/tmp`。代码按路径形态识别，**不验证 Windows 用户名是否为当前用户**；
- **会话工作目录内**，路径分量恰好为 `build`、`dist`、`target`、`node_modules`、`.venv`、`venv`、`__pycache__`、`.pytest_cache`、`.mypy_cache`、`.ruff_cache`、`.tox`、`.cache`、`.npm`、`.nuget`、`.gradle`、`.m2`、`.parcel-cache`、`.next`、`.nuxt` 的目录；
- 符号写法指向当前用户家目录的显式缓存：`~/.npm`、`~/.cache`、`~/.m2`、`~/.gradle`、`~/.nuget`。

因此，工作区内的 `rm -rf build`、`rm -rf node_modules`、删除临时目录内的文件，都可能在上述条件全部满足时被模型自动放行。`C:\Windows\Temp`、家目录根、家目录普通目录、盘根、系统目录、工作区外普通目录，以及含 `..` 逃逸或通配符导致范围不清的目标，不会走这条自动放行路径。**工作区外的绝对路径不会仅因为名字含 `build`、`dist`、`node_modules` 等标记而降档**；例如 `/opt/x/build`、`/home/other/dist`、`C:\Users\other\build`、工作区外 UNC 目录都不是可恢复档。没有会话工作目录时，也无法证明标记目录在授权范围内。

路径会先还原 shell 引号与转义再规范化：含 `..`、通配符或花括号展开的目标不享受可恢复降档；引号拼接或反斜杠转义写出的 `..` 同样不享受降档。同一变量被多次赋值或使用 `+=` 追加赋值时，目标按不确定处理，不取最后一次赋值。多个删除目标逐个判定并取最坏档；`dist/* ../*` 这类范围不清的组合按极高危处理。例如 `build/..`、`build/'..'/src`、`build/.?/x`、`build/{..,x}/src`、`node_modules/../src`、`build src` 都不是可恢复档，`/tmp/../home/...`、`/tmp/{..,x}/etc` 与 `dist/* ../*` 属于极高危。

**已知限制：**

- **`cd` 不改变后续相对目标的判定基准。** 例如 `cd /opt/x && rm -rf build` 中的 `build` 仍按会话原始工作目录判定；若原工作目录在授权工作区内，它可能被当作可恢复目录。完整命令仍会交给复核模型，但模型审查不能替代 shell 的实际执行语义。涉及 `cd` 后删除相对路径时，请不要依赖自动放行，先人工确认目标，或关闭模型审查档。
- **`~user/path` 按工作区内相对路径处理。** 例如 `~root/build`、`~other/build` 不会展开为其他用户的家目录，而是按字面相对路径判定；若原工作目录在授权工作区内，可能被当作可恢复目录。处理其他用户家目录时，请使用明确的绝对路径并人工确认，或关闭模型审查档。
- **软链接。** 插件做的是静态路径判断，不会实时解析软链接最终指向哪里。如果可恢复目录内部存在指向目录外部的软链接，仅看命令文本无法发现。处理不可信目录或软链接时，请不要依赖模型自动放行；先人工确认目标，或关闭模型审查档。

如果希望所有删除都必须人工确认，请关闭模型审查档，或不确认 `auto_review` 授权。

## 常见问题

- **装好了但不弹卡**：先确认插件已启动，再点「装配审批 Hook」，然后重启 Claude Code。
- **提示找不到 python**：让 `python` 或 `python3` 在 `PATH` 上可用，再重新装配。
- **想恢复原生权限**：分别卸载 Claude Code / Codex 的审批 hook，再重启对应 Agent。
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

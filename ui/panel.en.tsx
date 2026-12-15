// Generated from panel.tsx by sync_panel_en.py; do not edit manually.
// Translation stays data-driven through t(); the host requires this .en.tsx sibling.
// Regenerate after every functional panel change.

import {
  Accordion,
  ActionButton,
  Alert,
  Button,
  Card,
  EmptyState,
  Field,
  Grid,
  Input,
  Inline,
  Page,
  PasswordInput,
  Select,
  Stack,
  StatusBadge,
  StatCard,
  Switch,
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
  session_end?: HookState
  stop?: HookState
  input_guard?: HookState
}

type AttentionItem = {
  ts?: number
  tone?: string
  title?: string
  detail?: string
  action?: string | null
  action_scopes?: string | null
}

type LogItem = { ts?: number; tone?: string; text?: string }

/** ``codex_hook_status`` 的返回。字段与入口契约对齐。
 *  ``state`` 只有七个取值，**按名字分支，不按数字**——
 *  后端加新取值时要显式补文案，别让它落进"未知"里假装没事。
 *
 *  ``trust`` 是授信状态（`trusted` / `untrusted` / `unknown`），
 *  由 ``codex_hooksetup.trust_state`` 读 config.toml 探出来。 */
type CodexHookStatus = {
  state?: string
  config_file?: string
  script?: string
  reason?: string
  trust?: "trusted" | "untrusted" | "unknown"
}

/** 七个 state → 色调。与 ``codex_hooksetup.status`` 的返回值一一对应。 */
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
  // 本地数据落在哪（发现层登记表里的 ``data_markers``）。**后端没转发时
  // 这两个字段是空的，面板就什么都不显示**——不拿"经网关可见"冒充本机路径。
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
  final_reply?: {
    mode?: string
    signed?: boolean
  }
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
  // B11：播报审查。``broadcast_review_available`` 同 speak_available 的理由——
  // 后端算好，前端不自己推。已经开着的一直显示可用（用户开着时把 key 删了，
  // 控件不该当场变灰，那会让人以为设置丢了）。
  broadcast_review?: boolean
  broadcast_review_available?: boolean
  broadcast_review_stats?: Record<string, number>
  // 模型连接。只存配置状态与连接信息，绝不返回 key。
  model?: {
    enabled?: boolean
    configured?: boolean
    model?: string
    protocol?: string
    base_url?: string
    missing?: string
  }
  // 通知设置。
  notifications?: {
    boundary_notify?: boolean
    failure_profile?: string
    final_reply_mode?: string
    final_reply_completion?: boolean
    voice?: boolean
    closed_user_exit_seconds?: number
    closed_session_clear_seconds?: number
    closed_unknown_seconds?: number
    background_silence_seconds?: number
    hub_intent_mode?: string
    hub_tool_name_mode?: string
    hub_detail_natural?: boolean
    hub_detail_stage?: boolean
    hub_detail_concise?: boolean
    hub_recent_behavior?: boolean
    hub_task_card_mode?: string
    input_guard_enabled?: boolean
    input_guard_timeout_seconds?: number
    input_guard_active_lease_seconds?: number
    input_guard_emergency_backend?: string
  }
  session_count?: number
  last_broadcast_at?: number
  sessions?: SessionRow[]
  attention?: AttentionItem[]
  recent?: LogItem[]
  agents?: AgentRow[]
  agent_summary?: Record<string, number>
  external_events?: {
    queued?: number
    capacity?: number
    received?: number
    dropped?: number
    last_received_at?: number
  }
  dsh_observer?: {
    state?: string
    detected?: boolean
    profile?: string
    profile_inferred?: boolean
    version?: string
    installed?: boolean
    configured?: boolean
    restart_required?: boolean
    reason?: string
    message?: string
  }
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
  const attention = state.attention || []
  const sessions = state.sessions || []
  const recent = state.recent || []
  const roots = state.roots || []
  const agents = state.agents || []
  const summary = state.agent_summary || {}
  const externalEvents = state.external_events || {}
  const dshObserver = state.dsh_observer || {}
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
  const [authorizing, setAuthorizing] = useState(false)
  const [installingDsh, setInstallingDsh] = useState(false)
  const [uninstallingDsh, setUninstallingDsh] = useState(false)
  const [tab, setTab] = useState("status")
  // 模型连接表单。
  const [savingModel, setSavingModel] = useLocalState("saving_model", false)
  const [testingModel, setTestingModel] = useLocalState("testing_model", false)
  const [apiKeyDraft, setApiKeyDraft] = useState("")
  const [modelProtocol, setModelProtocol] = useState("")
  const [modelBaseUrl, setModelBaseUrl] = useState("")
  const [modelName, setModelName] = useState("")
  const [editingModel, setEditingModel] = useState(false)
  // 通知设置。
  const [savingNotifications, setSavingNotifications] = useLocalState("saving_notifications", false)
  const [savingVoice, setSavingVoice] = useLocalState("saving_voice", false)
  const [savingHubCards, setSavingHubCards] = useLocalState("saving_hub_cards", false)
  const [closedUserExitDraft, setClosedUserExitDraft] = useLocalState(
    "closed_user_exit_draft",
    String(state.notifications?.closed_user_exit_seconds ?? 15),
  )
  const [closedSessionClearDraft, setClosedSessionClearDraft] = useLocalState(
    "closed_session_clear_draft",
    String(state.notifications?.closed_session_clear_seconds ?? 60),
  )
  const [closedUnknownDraft, setClosedUnknownDraft] = useLocalState(
    "closed_unknown_draft",
    String(state.notifications?.closed_unknown_seconds ?? 300),
  )
  const [backgroundSilenceDraft, setBackgroundSilenceDraft] = useLocalState(
    "background_silence_draft",
    String(state.notifications?.background_silence_seconds ?? 1800),
  )
  const [hubTaskCardModeDraft, setHubTaskCardModeDraft] = useLocalState(
    "hub_task_card_mode_draft",
    state.notifications?.hub_task_card_mode || "minimal",
  )
  const [inputGuardEnabledDraft, setInputGuardEnabledDraft] = useLocalState(
    "input_guard_enabled_draft",
    state.notifications?.input_guard_enabled ?? true,
  )
  const [inputGuardTimeoutDraft, setInputGuardTimeoutDraft] = useLocalState(
    "input_guard_timeout_draft",
    String(state.notifications?.input_guard_timeout_seconds ?? 120),
  )
  const [inputGuardLeaseDraft, setInputGuardLeaseDraft] = useLocalState(
    "input_guard_lease_draft",
    String(state.notifications?.input_guard_active_lease_seconds ?? 600),
  )

  const hasAction = (id: string): boolean =>
    (props.actions || []).some(
      (a: any) => a.id === id || a.entry_id === id,
    )

  // ── Codex 审批 hook ────────────────────────────────────────────────────
  // 为什么面板自己问一次而不等 panel_state：体检是**只读**的，塞进 state
  // 会让每次刷新都顺带盘两个文件；而用户要的是"点完装配立刻看得出变化"。
  // 状态不猜：问不到（插件没跑 / 入口没暴露）就当"还不知道"，
  // 按钮按 CC 那条的规矩置灰，不摆一个假的"已装配"在脸上。
  const [codexStatus, setCodexStatus] = useState<CodexHookStatus | null>(null)
  // 授信那一步跨面板重开也要留着说：装完 hook 只是写完文件，
  // 授信那一步的提示开关。**初值不重要，装载时由探测结果写**——
  // 见 loadCodexStatus 里那句。
  const [codexTrustPending, setCodexTrustPending] = useLocalState(
    "codex_trust_pending",
    false,
  )
  const [hookInventory, setHookInventory] = useState<any>(null)
  const [installedClaudeHooks, setInstalledClaudeHooks] = useState<string[]>([])
  const [installedCodexHook, setInstalledCodexHook] = useState(false)
  const [selectedClaudeHooks, setSelectedClaudeHooks] = useState<string[]>([])
  const [selectedCodexHook, setSelectedCodexHook] = useState(false)
  const [savingHooks, setSavingHooks] = useState(false)

  const loadCodexStatus = async () => {
    if (!hasAction("codex_hook_status")) return
    try {
      const res = await props.api.call("codex_hook_status", {}, {})
      if (res && typeof res === "object") {
        setCodexStatus(res as CodexHookStatus)
        // **装载时就把提示开关置成真实状态**：以前这个开关只在点过
        // 「装配」之后才为真，于是「装配完关掉面板再打开」的人
        // 再也看不到授信状态。现在每次装载都从探测结果刷新。
        setCodexTrustPending(
          (res as CodexHookStatus).trust === "untrusted",
        )
      }
    } catch (err) {
      setCodexStatus(null)
    }
  }

  const loadHookInventory = async () => {
    if (!hasAction("hook_manage_status")) return
    try {
      const res: any = await props.api.call("hook_manage_status", {}, {})
      setHookInventory(res)
      const installedClaude = Array.isArray(res?.claude?.installed) ? res.claude.installed : []
      const installedCodex = res?.codex?.installed === true
      setInstalledClaudeHooks(installedClaude)
      setInstalledCodexHook(installedCodex)
      setSelectedClaudeHooks(installedClaude)
      setSelectedCodexHook(installedCodex)
    } catch {
      setHookInventory(null)
    }
  }

  const onSaveHooks = async () => {
    const ok = await confirm({
      title: t("panel.hook.manage_save_title", { defaultValue: "应用 Hook 设置" }),
      message: t("panel.hook.manage_save_message", {
        defaultValue:
          "启用的连接会安装，停用的连接会卸载；只修改同桌猫自己的条目，写入前先备份。重启对应 Agent 后生效。",
      }),
      confirmLabel: t("panel.hook.manage_save", { defaultValue: "保存并应用" }),
    })
    if (!ok) return
    setSavingHooks(true)
    try {
      await props.api.call(
        "hook_manage_save",
        {
          claude_events: selectedClaudeHooks,
          codex: selectedCodexHook,
          confirm: true,
          user_initiated: true,
        },
        { userInitiated: true, timeoutMs: 200_000 },
      )
      await props.api.refresh()
      await loadHookInventory()
      await loadCodexStatus()
      toast.success(t("panel.hook.manage_saved", { defaultValue: "Hook 设置已保存，重启对应 Agent 后生效。" }))
    } catch (err: any) {
      toast.error(installErrorText(err, running))
    } finally {
      setSavingHooks(false)
    }
  }

  // ``running`` 进 deps：面板常在插件启动前就挂上了，那一次问不到；
  // 插件起来了要再问一遍，否则这张卡要等手动刷新才出现。
  useEffect(() => {
    loadCodexStatus()
  }, [running])

  useEffect(() => {
    if (tab === "hooks") void loadHookInventory()
  }, [tab, running])

  useEffect(() => {
    setClosedUserExitDraft(String(state.notifications?.closed_user_exit_seconds ?? 15))
    setClosedSessionClearDraft(String(state.notifications?.closed_session_clear_seconds ?? 60))
    setClosedUnknownDraft(String(state.notifications?.closed_unknown_seconds ?? 300))
    setBackgroundSilenceDraft(String(state.notifications?.background_silence_seconds ?? 1800))
    setInputGuardEnabledDraft(state.notifications?.input_guard_enabled ?? true)
    setInputGuardTimeoutDraft(String(state.notifications?.input_guard_timeout_seconds ?? 120))
    setInputGuardLeaseDraft(String(state.notifications?.input_guard_active_lease_seconds ?? 600))
  }, [
    state.notifications?.closed_user_exit_seconds,
    state.notifications?.closed_session_clear_seconds,
    state.notifications?.closed_unknown_seconds,
    state.notifications?.background_silence_seconds,
    state.notifications?.input_guard_enabled,
    state.notifications?.input_guard_timeout_seconds,
    state.notifications?.input_guard_active_lease_seconds,
  ])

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

  const onRequestAuthorization = async (scopes: string) => {
    setAuthorizing(true)
    try {
      const res: any = await props.api.call(
        "approval_authorize",
        { scopes, confirm: false },
        { userInitiated: true },
      )
      await props.api.refresh()
      toast.success(
        res?.message || "授权确认卡已弹出；请在卡片上确认，未确认前不会生效。",
      )
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setAuthorizing(false)
    }
  }

  const onInstallDsh = async () => {
    const ok = await confirm({
      title: t("panel.dsh.confirm_title", { defaultValue: "安装并重启 DSH" }),
      message: t("panel.dsh.confirm_message", {
        defaultValue:
          "会调用 DSH 官方 CLI 安装 observer、配对 token、备份当前 profile 配置，并重启 DSH。"
          + "当前 DSH 应用会中断；不会读取或展示会话正文。",
      }),
      confirmLabel: t("panel.dsh.install", { defaultValue: "安装并重启" }),
    })
    if (!ok) return
    setInstallingDsh(true)
    try {
      const res: any = await props.api.call(
        "dsh_observer_install",
        { confirm: true, user_initiated: true },
        { userInitiated: true, timeoutMs: 200_000 },
      )
      await props.api.refresh()
      const msg =
        res && typeof res === "object" && "message" in res
          ? String(res.message)
          : "DSH observer 已配置；请用真实任务验证。"
      toast.success(msg)
    } catch (err: any) {
      toast.error(installErrorText(err, running))
    } finally {
      setInstallingDsh(false)
    }
  }

  const onUninstallDsh = async () => {
    const ok = await confirm({
      title: t("panel.dsh.uninstall_title", { defaultValue: "卸载 DSH observer" }),
      message: t("panel.dsh.uninstall_message", {
        defaultValue:
          "会调用 DSH 官方 CLI 移除 observer、清理配对配置与本地 bundle，并重启 DSH。"
          + "当前 DSH 应用会中断；备份会保留，其他插件配置不动。",
      }),
      confirmLabel: t("panel.dsh.uninstall", { defaultValue: "卸载并重启" }),
    })
    if (!ok) return
    setUninstallingDsh(true)
    try {
      const res: any = await props.api.call(
        "dsh_observer_uninstall",
        { confirm: true, user_initiated: true },
        { userInitiated: true, timeoutMs: 200_000 },
      )
      await props.api.refresh()
      const msg =
        res && typeof res === "object" && "message" in res
          ? String(res.message)
          : "DSH observer 已卸载。"
      toast.success(msg)
    } catch (err: any) {
      toast.error(installErrorText(err, running))
    } finally {
      setUninstallingDsh(false)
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
      toast.success(t("panel.settings.saved", { defaultValue: "已保存" }))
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
      toast.success(t("panel.settings.saved", { defaultValue: "已保存" }))
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSavingExplainContext(false)
    }
  }

  const onSetSpeak = async (want: boolean) => {    setSavingSpeak(true)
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
          : t("panel.settings.speak_test_done", { defaultValue: "已提交。" })
      toast.success(msg)
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSpeaking(false)
    }
  }

  // AgentHUD 视图探针。**按钮存在的理由**：宿主没有通用的「跑入口」列表，
  // 而探针要反复触发才有意义（#2 要的就是"已有视图时再 create 一次"）。
  // 放在自己面板里，那条实测才做得成。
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
          : t("panel.settings.view_probe_done", { defaultValue: "弹了。" })
      toast.success(msg)
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setProbing(false)
    }
  }

  const onSetNotifications = async (params: Record<string, any>) => {
    setSavingNotifications(true)
    try {
      await props.api.call(
        "settings_set_notifications",
        params,
        { userInitiated: true },
      )
      await props.api.refresh()
      toast.success(t("panel.settings.saved", { defaultValue: "已保存" }))
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSavingNotifications(false)
    }
  }

  const onSaveHubCards = async () => {
    const drafts = [closedUserExitDraft, closedSessionClearDraft, closedUnknownDraft, backgroundSilenceDraft]
    const values = drafts.map((value) => Number(value))
    const inputTimeout = Number(inputGuardTimeoutDraft)
    const inputLease = Number(inputGuardLeaseDraft)
    if (drafts.some((value) => value.trim() === "")
        || values.some((value) => !Number.isInteger(value) || value < 0 || value > 86400)
        || !Number.isInteger(inputTimeout) || inputTimeout < 1 || inputTimeout > 240
        || !Number.isInteger(inputLease) || inputLease < 1 || inputLease > 3600) {
      toast.error(t("panel.settings.hub_cards_invalid", {
        defaultValue: "任务卡保留 0 到 86400 秒；键鼠授权 1 到 240 秒；操作时限 1 到 3600 秒。",
      }))
      return
    }
    setSavingHubCards(true)
    try {
      await props.api.call(
        "settings_set_hub_cards",
        {
          closed_user_exit_seconds: values[0],
          closed_session_clear_seconds: values[1],
          closed_unknown_seconds: values[2],
          background_silence_seconds: values[3],
          input_guard_enabled: inputGuardEnabledDraft,
          input_guard_timeout_seconds: inputTimeout,
          input_guard_active_lease_seconds: inputLease,
          input_guard_emergency_backend: "off",
          hub_task_card_mode: hubTaskCardModeDraft,
        },
        { userInitiated: true },
      )
      await props.api.refresh()
      toast.success(t("panel.settings.saved", { defaultValue: "已保存" }))
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSavingHubCards(false)
    }
  }

  const onSetVoice = async (want: boolean) => {
    setSavingVoice(true)
    try {
      await props.api.call(
        "settings_set_voice",
        { voice: want },
        { userInitiated: true },
      )
      await props.api.refresh()
      toast.success(t("panel.settings.saved", { defaultValue: "已保存" }))
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSavingVoice(false)
    }
  }

  const onSaveModelConnection = async () => {
    setSavingModel(true)
    try {
      const params: Record<string, any> = {
        protocol: modelProtocol,
        base_url: modelBaseUrl,
        model: modelName,
      }
      if (apiKeyDraft) {
        params.api_key = apiKeyDraft
      }
      const res: any = await props.api.call(
        "settings_set_model_connection",
        params,
        { userInitiated: true },
      )
      setApiKeyDraft("")
      await props.api.refresh()
      setEditingModel(false)
      toast.success(res?.message || t("panel.settings.saved", { defaultValue: "已保存" }))
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSavingModel(false)
    }
  }

  const onClearModelApiKey = async () => {
    const ok = await confirm({
      title: "清除模型密钥？",
      message: "清除后，AI 解释、猫娘复述与自动审查会停止；审批和文字播报不受影响。",
      confirmLabel: "清除",
    })
    if (!ok) return
    setSavingModel(true)
    try {
      await props.api.call(
        "settings_set_model_connection",
        { clear_api_key: true },
        { userInitiated: true },
      )
      await props.api.refresh()
      toast.success(t("panel.settings.saved", { defaultValue: "已保存" }))
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setSavingModel(false)
    }
  }

  const onTestModel = async () => {
    setTestingModel(true)
    try {
      const res: any = await props.api.call(
        "model_test",
        {},
        { userInitiated: true },
      )
      const msg =
        res && typeof res === "object" && "message" in res
          ? String((res as any).message)
          : t("panel.settings.model_test_done", { defaultValue: "连接正常。" })
      toast.success(msg)
    } catch (err: any) {
      toast.error(String(err && err.message ? err.message : err))
    } finally {
      setTestingModel(false)
    }
  }

  const onReconfigureModel = () => {
    setModelProtocol(state.model?.protocol || "openai")
    setModelBaseUrl(state.model?.base_url || "")
    setModelName(state.model?.model || "")
    setApiKeyDraft("")
    setEditingModel(true)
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

  // Codex 的体检是异步问来的，没问到就不渲染这张卡——
  // 摆一个"需要装配"在那儿，等于拿猜测当事实（红线 3 的同一条理由）。
  const codexState = codexStatus ? codexStatus.state || "" : ""
  const codexTone: Tone = codexStatus
    ? CODEX_TONE[codexState] || "default"
    : "default"
  const cards = (
    <Grid cols={2}>
      <StatCard
        label={t("panel.card.roots", { defaultValue: "高危归因" })}
        value={
          <StatusBadge
            tone={roots.length > 0 ? "success" : "warning"}
            label={roots.length > 0 ? "已声明 " + roots.length + " 个目录" : "未声明"}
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
      {roots.length === 0 ? (
        <Button onClick={() => { setTab("settings") }}>
          {t("panel.action.declare", { defaultValue: "去声明" })}
        </Button>
      ) : null}
      <RefreshButton label={t("panel.action.refresh", { defaultValue: "刷新" })} />
    </Inline>
  )

  // 七个 state 的一句话。**每条都要能执行**：说清"点哪里、点了会发生什么"，
  // 而不是"状态异常"这种只能让人干瞪着的话。
  const codexHint = (): string => {
    switch (codexState) {
      case "ready":
        return t("panel.codex.hint.ready", {
          defaultValue:
            "装好了：Codex 的审批请求会先送到你面前，由你点允许或拒绝。",
        })
      case "not_configured":
        return t("panel.codex.hint.not_configured", {
          defaultValue:
            "Codex 的审批现在只用它自己的弹窗，N.E.K.O 还看不到。"
            + "勾选上方「审批连接」并保存，即可完成安装和本机授信。",
        })
      case "unreadable":
        return t("panel.codex.hint.unreadable", {
          defaultValue:
            "Codex 的配置文件格式有误，插件已备份并停止覆盖，避免破坏其他设置。"
            + "请先修复或移走损坏的配置，再回到这里保存；同桌猫不会删除其他 Hook。",
        })
      case "missing_script":
        return t("panel.codex.hint.missing_script", {
          defaultValue:
            "配置中记录的中继脚本已丢失，可能是清理工具移除了它。"
            + "勾选上方「审批连接」并保存，即可重新安装。",
        })
      case "missing_source":
        return t("panel.codex.hint.missing_source", {
          defaultValue:
            "插件目录里缺少审批中继文件，说明这次安装不完整。"
            + "请先重装或更新插件，再回到这里保存。",
        })
      case "outdated":
        return t("panel.codex.hint.outdated", {
          defaultValue:
            "配置指向的审批中继还是旧版，可能无法正确处理新的审批请求。"
            + "勾选上方「审批连接」并保存，即可更新。",
        })
      case "selfcheck_failed":
        return t("panel.codex.hint.selfcheck_failed", {
          defaultValue:
            "审批中继文件存在，但自检没有通过。可以先到「日志」页查看原因；"
            + "也可以在下方重新勾选并保存，尝试修复。",
        })
      default:
        return t("panel.codex.hint.unknown", {
          defaultValue:
            "还没查到 Codex 审批的状态。插件启动之后再看一眼；"
            + "一直查不到就翻「日志」页。",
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
                "没装好之前，上面「本机 Agent」里 Codex 那一行的「完整观测」"
                + "只到会话记录为止——审批要等 hook 装好才会送到你面前。",
            })}
          </Text>
        ) : null}
        {codexStatus.config_file ? (
          <Text>
            {t("panel.codex.config_file", {
              defaultValue: "配置文件：{path}",
              path: String(codexStatus.config_file),
            })}
          </Text>
        ) : null}
        {/* 未授信必须留在屏幕上，不能只在装配成功的那枚 toast 里亮一秒。
            **判据是精确探测出来的 `trust`**：key 存在但 hash 不同也算未授信。
            `unknown`（读不到 config.toml）不提示：没有证据就说人家没授信，
            那是拿猜当事实。 */}
        {codexTrustPending && codexStatus.trust === "untrusted" ? (
          <Alert
            tone="info"
            message={t("panel.codex.needs_trust", {
              defaultValue:
                "连接文件已安装，但 Codex 还没有信任它。保持上方「审批连接」为勾选并保存，"
                + "同桌猫会自动完成本机授信，不需要你手动编辑配置。",
            })}
          />
        ) : null}
        <Text>
          {t("panel.codex.no_retro", {
            defaultValue:
              "装配之前就已经开着的会话不会补送审批——hook 只拦之后发生的"
              + "请求。这是故意的，不是坏了。",
          })}
        </Text>
      </Stack>
    </Card>
  ) : null

  const statusTab = (
    <Stack gap="md">
      {statusStrip}
      {cards}
      {actionRow}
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
            {/* 汇总说的是徽标，徽标说的是"读得到什么"。
                Codex 的「完整观测」要靠 hook 才连得上审批，没装的时候
                它跟别家的 full 不是一回事——这句话就是防那句汇总说瞎话。 */}
            {summary.full > 0 && hasAction("codex_hook_status") ? (
              <Text>
                {t("panel.agents.summary_caveat", {
                  defaultValue:
                    "「完整观测」只说明这个 agent 的记录读得到、结构也够出审批卡；"
                    + "其中 Codex 的审批还要在「Hook 管理」里启用并保存，才会送到你面前。",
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
                {/* 数据落在哪。发现层已经自己找过了（用户不必知道
                    ~/.codex/sessions 这种路径），后端没转发时这两行
                    整个不渲染——不拿"经网关可见"冒充本机路径。 */}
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
      <Card title={t("panel.external_events.title", { defaultValue: "外部 Agent 事件入口" })}>
        <Stack gap="sm">
          <Text>
            {t("panel.external_events.hint", {
              defaultValue:
                "DSH 等观察插件通过本机回环入口投递安全事实；这里只显示计数，不显示事件正文。",
            })}
          </Text>
          <Text>
            {t("panel.external_events.counts", {
              defaultValue: "本次启动已接收 {received} 条，丢弃 {dropped} 条，队列 {queued} / {capacity}",
              received: String(externalEvents.received || 0),
              dropped: String(externalEvents.dropped || 0),
              queued: String(externalEvents.queued || 0),
              capacity: String(externalEvents.capacity || 0),
            })}
          </Text>
          <Text>
            {t("panel.external_events.last_seen", {
              defaultValue: "最近接收：{time}",
              time: externalEvents.last_received_at
                ? whenText(externalEvents.last_received_at)
                : t("panel.external_events.never", { defaultValue: "尚未收到" }),
            })}
          </Text>
          {(externalEvents.dropped || 0) > 0 ? (
            <Text>
              {t("panel.external_events.drop_hint", {
                defaultValue:
                  "丢弃表示该条观察事实未进入状态机；插件不会补播旧状态。持续增长时请检查 sidecar 与插件日志。",
              })}
            </Text>
          ) : null}
        </Stack>
      </Card>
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

  // ── Hook 管理页 ─────────────────────────────────────────────────────
  const hookItems: Array<{
    id: string
    label: string
    description: string
    group: "core" | "advanced"
  }> = [
    {
      id: "PermissionRequest",
      label: t("panel.hook.event.permission", { defaultValue: "审批请求" }),
      description: t("panel.hook.event.permission_help", { defaultValue: "Claude Code 询问权限时，把请求交给你确认。" }),
      group: "core",
    },
    {
      id: "SessionEnd",
      label: t("panel.hook.event.session_end", { defaultValue: "会话结束" }),
      description: t("panel.hook.event.session_end_help", { defaultValue: "会话结束时同步卡片状态。" }),
      group: "core",
    },
    {
      id: "Stop",
      label: t("panel.hook.event.stop", { defaultValue: "本轮任务结束" }),
      description: t("panel.hook.event.stop_help", { defaultValue: "一轮工作结束时更新卡片。" }),
      group: "core",
    },
    {
      id: "UserPromptSubmit",
      label: t("panel.hook.event.prompt", { defaultValue: "新任务开始" }),
      description: t("panel.hook.event.prompt_help", { defaultValue: "你发来新任务时，恢复这张会话卡。" }),
      group: "core",
    },
    {
      id: "PreToolUse",
      label: t("panel.hook.event.pre_tool", { defaultValue: "工具执行前提醒" }),
      description: t("panel.hook.event.pre_tool_help", { defaultValue: "检测到真实键鼠接管时提醒你；不会阻断操作。" }),
      group: "advanced",
    },
    {
      id: "PreSkillShellCommand",
      label: t("panel.hook.event.pre_skill", { defaultValue: "技能命令执行前提醒" }),
      description: t("panel.hook.event.pre_skill_help", { defaultValue: "对技能启动的命令做同样检查；不会阻断。" }),
      group: "advanced",
    },
    {
      id: "PostToolUse",
      label: t("panel.hook.event.post_tool", { defaultValue: "工具完成状态" }),
      description: t("panel.hook.event.post_tool_help", { defaultValue: "工具完成后更新正在进行的动作。" }),
      group: "advanced",
    },
    {
      id: "PostToolUseFailure",
      label: t("panel.hook.event.post_failure", { defaultValue: "工具失败状态" }),
      description: t("panel.hook.event.post_failure_help", { defaultValue: "工具失败时及时更新卡片。" }),
      group: "advanced",
    },
  ]
  const hookItemStatus = (item: typeof hookItems[number]) => {
    if (!hookInventory) return { label: t("panel.hook.checking", { defaultValue: "检查中…" }), tone: "default" as Tone }
    const installed = installedClaudeHooks.includes(item.id)
    const selected = selectedClaudeHooks.includes(item.id)
    const currentLabel = installed
      ? t("panel.hook.installed", { defaultValue: "已连接" })
      : t("panel.hook.not_installed", { defaultValue: "未连接" })
    if (selected !== installed) {
      const pendingLabel = selected
        ? t("panel.hook.pending_enable", { defaultValue: "待启用" })
        : t("panel.hook.pending_disable", { defaultValue: "待停用" })
      return { label: currentLabel + " · " + pendingLabel, tone: "info" as Tone }
    }
    return { label: currentLabel, tone: installed ? "success" as Tone : "default" as Tone }
  }
  const renderHookItem = (item: typeof hookItems[number]) => {
    const status = hookItemStatus(item)
    return (
      <Stack key={item.id} gap="sm">
        <Inline gap="sm">
          <Switch
            checked={selectedClaudeHooks.includes(item.id)}
            onChange={(checked: boolean) => setSelectedClaudeHooks((current) =>
              checked ? [...current, item.id] : current.filter((id) => id !== item.id))}
            label={item.label}
            disabled={!running || !hookInventory}
          />
          <StatusBadge tone={status.tone} label={status.label} />
        </Inline>
        <Text>{item.description}</Text>
      </Stack>
    )
  }
  const codexSelectedStatus = !hookInventory
    ? { label: t("panel.hook.checking", { defaultValue: "检查中…" }), tone: "default" as Tone }
    : selectedCodexHook !== installedCodexHook
      ? {
          label: (installedCodexHook
            ? t("panel.hook.installed", { defaultValue: "已连接" })
            : t("panel.hook.not_installed", { defaultValue: "未连接" }))
            + " · "
            + (selectedCodexHook
              ? t("panel.hook.pending_enable", { defaultValue: "待启用" })
              : t("panel.hook.pending_disable", { defaultValue: "待停用" })),
          tone: "info" as Tone,
        }
      : installedCodexHook
        ? { label: t("panel.hook.installed", { defaultValue: "已连接" }), tone: "success" as Tone }
        : { label: t("panel.hook.not_installed", { defaultValue: "未连接" }), tone: "default" as Tone }
  const dshConnectionStatus = dshObserver.configured
    ? { label: t("panel.dsh.connected", { defaultValue: "已连接" }), tone: "success" as Tone }
    : dshObserver.state === "blocked"
      ? { label: t("panel.dsh.needs_attention", { defaultValue: "需处理" }), tone: "warning" as Tone }
      : dshObserver.detected
        ? { label: t("panel.dsh.not_connected", { defaultValue: "未连接" }), tone: "default" as Tone }
        : { label: t("panel.dsh.unavailable", { defaultValue: "未检测到" }), tone: "default" as Tone }
  const hooksTab = (
    <Card title={t("panel.hook.manage_title", { defaultValue: "Hook 连接管理" })}>
      <Stack gap="sm">
        <Text>
          {t("panel.hook.manage_hint", {
            defaultValue: "按需启用连接。修改后点「保存并应用」，再重启对应 Agent。",
          })}
        </Text>
        <Accordion id="deskmate-hooks-claude-core" title={t("panel.hook.group.claude_core", { defaultValue: "Claude Code · 基本连接" })} open>
          <Stack gap="sm">
            {hookItems.filter((item) => item.group === "core").map(renderHookItem)}
            {hasAction("onboarding_test_card") ? (
              <Button onClick={onSendTestCard} disabled={!running || sendingTestCard}>
                {sendingTestCard
                  ? t("panel.onboarding.sending", { defaultValue: "发送中…" })
                  : t("panel.onboarding.send_test", { defaultValue: "弹一张测试卡" })}
              </Button>
            ) : null}
            <Text>
              {t("panel.onboarding.test_note", {
                defaultValue: "测试卡只验证聊天卡能否弹出，不代表 Agent 审批链路已经打通。",
              })}
            </Text>
          </Stack>
        </Accordion>
        <Accordion id="deskmate-hooks-claude-advanced" title={t("panel.hook.group.claude_advanced", { defaultValue: "Claude Code · 状态与提醒" })}>
          <Stack gap="sm">
            {hookItems.filter((item) => item.group === "advanced").map(renderHookItem)}
          </Stack>
        </Accordion>
        <Accordion id="deskmate-hooks-codex" title={t("panel.hook.group.codex", { defaultValue: "Codex · 审批连接" })} open>
          <Stack gap="sm">
            <Inline gap="sm">
              <Switch
                checked={selectedCodexHook}
                onChange={setSelectedCodexHook}
                label={t("panel.hook.event.codex", { defaultValue: "审批连接" })}
                disabled={!running || !hookInventory}
              />
              <StatusBadge tone={codexSelectedStatus.tone} label={codexSelectedStatus.label} />
            </Inline>
            <Text>
              {t("panel.hook.event.codex_help", {
                defaultValue: "让 Codex 的审批请求出现在 N.E.K.O，由你决定允许或拒绝。首次启用会自动完成本机授信。",
              })}
            </Text>
            {codexCard}
          </Stack>
        </Accordion>
        <Accordion id="deskmate-hooks-dsh" title={t("panel.hook.group.dsh", { defaultValue: "DeepSeek Harness · 观察连接" })} open={!dshObserver.configured}>
          <Stack gap="sm">
            <Inline gap="sm">
              <Text>{t("panel.dsh.connection", { defaultValue: "观察连接" })}</Text>
              <StatusBadge tone={dshConnectionStatus.tone} label={dshConnectionStatus.label} />
            </Inline>
            <Text>
              {t("panel.dsh.hint", {
                defaultValue: "把 DSH 的真实任务接入同桌猫；安装器会调用官方 CLI、配对 token、备份配置并重启 DSH。",
              })}
            </Text>
            {dshObserver.profile ? (
              <Text>
                {t("panel.dsh.profile", { defaultValue: "当前 profile：{profile}", profile: dshObserver.profile })}
              </Text>
            ) : null}
            {dshObserver.version ? (
              <Text>
                {t("panel.dsh.version", { defaultValue: "DSH 版本：{version}", version: dshObserver.version })}
              </Text>
            ) : null}
            <Inline gap="sm">
              {hasAction("dsh_observer_install") && !dshObserver.configured ? (
                <Button
                  tone="primary"
                  onClick={onInstallDsh}
                  disabled={!running || installingDsh || uninstallingDsh || !dshObserver.detected || dshObserver.state === "blocked"}
                >
                  {installingDsh
                    ? t("panel.dsh.installing", { defaultValue: "正在安装并重启 DSH…" })
                    : t("panel.dsh.install", { defaultValue: "安装并重启 DSH" })}
                </Button>
              ) : null}
              {hasAction("dsh_observer_uninstall") && dshObserver.configured ? (
                <Button
                  onClick={onUninstallDsh}
                  disabled={!running || installingDsh || uninstallingDsh}
                >
                  {uninstallingDsh
                    ? t("panel.dsh.uninstalling", { defaultValue: "正在卸载并重启 DSH…" })
                    : t("panel.dsh.uninstall", { defaultValue: "卸载 DSH observer" })}
                </Button>
              ) : null}
            </Inline>
          </Stack>
        </Accordion>
        <Button tone="primary" onClick={onSaveHooks} disabled={!running || savingHooks || !hookInventory}>
          {savingHooks
            ? t("panel.hook.manage_saving", { defaultValue: "正在保存…" })
            : t("panel.hook.manage_save", { defaultValue: "保存并应用" })}
        </Button>
      </Stack>
    </Card>
  )

  // ── 设置页 ─────────────────────────────────────────────────────────────
  const settingsTab = (
    <Stack gap="md">
      <Card title={t("panel.settings.notifications", { defaultValue: "通知与播报" })}>
        <Stack gap="sm">
          <Inline gap="sm">
            {hasAction("settings_set_speak") ? (
              <>
                <Button
                  tone={state.speak ? "default" : "primary"}
                  disabled={!running || savingSpeak || state.speak === true}
                  onClick={() => onSetSpeak(false)}
                >
                  {t("panel.settings.speak.off", { defaultValue: "只出文字" })}
                </Button>
                <Button
                  tone={state.speak ? "primary" : "default"}
                  disabled={!running || savingSpeak || !state.speak_available}
                  onClick={() => onSetSpeak(true)}
                >
                  {t("panel.settings.speak.on", { defaultValue: "让猫娘说一说" })}
                </Button>
              </>
            ) : null}
          </Inline>
          <Text>
            {t("panel.settings.speak_help", {
              defaultValue: "「让猫娘说一说」会让主模型复述一遍；原文始终上屏。没配 key 时只能只出文字。",
            })}
          </Text>
          {state.speak && !state.speak_available ? (
            <Alert
              tone="warning"
              message={t("panel.settings.speak_enabled_without_key", {
                defaultValue: "猫娘复述还开着，但模型密钥不可用，所以目前只会出文字。",
              })}
            />
          ) : null}
          {hasAction("settings_set_notifications") ? (
            <Stack gap="sm">
              <Switch
                checked={state.notifications?.boundary_notify ?? true}
                label={t("panel.settings.boundary_notify", { defaultValue: "完成播报" })}
                disabled={!running || savingNotifications}
                onChange={(value: boolean) => onSetNotifications({ boundary_notify: value })}
              />
              <Field
                label={t("panel.settings.failure_profile", { defaultValue: "失败提醒档位" })}
                help={t("panel.settings.failure_profile_help", {
                  defaultValue: "轻度默认不打断正常试错；中度提醒兜圈子；重度更早标红。",
                })}
              >
                <Select
                  value={state.notifications?.failure_profile || "light"}
                  disabled={!running || savingNotifications}
                  options={[
                    { label: t("panel.settings.failure_profile.light", { defaultValue: "轻度（推荐）" }), value: "light" },
                    { label: t("panel.settings.failure_profile.medium", { defaultValue: "中度" }), value: "medium" },
                    { label: t("panel.settings.failure_profile.heavy", { defaultValue: "重度" }), value: "heavy" },
                  ]}
                  onChange={(value: string) => onSetNotifications({ failure_profile: value })}
                />
              </Field>
              <Field
                label={t("panel.settings.final_reply_mode", { defaultValue: "最终回复解读" })}
                help={t("panel.settings.final_reply_mode_help", {
                  defaultValue: "关闭不读正文；隐私优先只用结构化状态；信息优先需 key 与单独云端授权，解读不替换原文、不改变运行状态。",
                })}
              >
                <Select
                  value={state.notifications?.final_reply_mode || "off"}
                  disabled={!running || savingNotifications}
                  options={[
                    { label: t("panel.settings.final_reply_mode.off", { defaultValue: "关闭（推荐）" }), value: "off" },
                    { label: t("panel.settings.final_reply_mode.privacy", { defaultValue: "隐私优先" }), value: "privacy" },
                    { label: t("panel.settings.final_reply_mode.info", { defaultValue: "信息优先" }), value: "info" },
                  ]}
                  onChange={(value: string) => onSetNotifications({ final_reply_mode: value })}
                />
              </Field>
              {state.notifications?.final_reply_mode === "info" && !state.final_reply?.signed && hasAction("approval_authorize") ? (
                <Button
                  tone="primary"
                  disabled={!running || authorizing}
                  onClick={() => onRequestAuthorization("final_reply_cloud")}
                >
                  {authorizing
                    ? t("panel.settings.saving", { defaultValue: "保存中…" })
                    : t("panel.settings.final_reply_authorize", { defaultValue: "授权最终回复云端处理" })}
                </Button>
              ) : null}
              <Switch
                checked={state.notifications?.final_reply_completion ?? false}
                label={t("panel.settings.final_reply_completion", { defaultValue: "完成播报使用最终回复摘要" })}
                disabled={!running || savingNotifications}
                onChange={(value: boolean) => onSetNotifications({ final_reply_completion: value })}
              />
              <Text>
                {t("panel.settings.final_reply_completion_help", {
                  defaultValue: "默认关闭。开启后，完成播报的文字与语音都用模型摘要；需要信息优先、key 与云端授权。摘要可能出错，失败时回退到结构化完成播报。",
                })}
              </Text>
              <Switch
                checked={state.notifications?.voice ?? true}
                label={t("panel.settings.voice", { defaultValue: "语音提醒" })}
                disabled={!running || savingNotifications || !state.api_key_set}
                onChange={(value: boolean) => onSetNotifications({ voice: value })}
              />
            </Stack>
          ) : null}
        </Stack>
      </Card>

      {hasAction("settings_set_hub_cards") ? (
        <Card title={t("panel.settings.hub_cards", { defaultValue: "任务卡" })}>
          <Stack gap="sm">
            <Text>
              {t("panel.settings.hub_cards_help", {
                defaultValue: "调整已关闭卡片在任务卡 Hub 中保留多久，以及后台状态静默多久后标记未确认。0 表示立即隐藏或不标记超时；待决审批仍会保留卡片。",
              })}
            </Text>
            <Field
              label={t("panel.settings.closed_user_exit_seconds", { defaultValue: "用户退出 / 登出后保留（秒）" })}
            >
              <Input
                value={closedUserExitDraft}
                disabled={!running || savingHubCards}
                onChange={(value: string) => setClosedUserExitDraft(value)}
              />
            </Field>
            <Field
              label={t("panel.settings.closed_session_clear_seconds", { defaultValue: "清空会话后保留（秒）" })}
            >
              <Input
                value={closedSessionClearDraft}
                disabled={!running || savingHubCards}
                onChange={(value: string) => setClosedSessionClearDraft(value)}
              />
            </Field>
            <Field
              label={t("panel.settings.closed_unknown_seconds", { defaultValue: "结束原因不明时保留（秒）" })}
            >
              <Input
                value={closedUnknownDraft}
                disabled={!running || savingHubCards}
                onChange={(value: string) => setClosedUnknownDraft(value)}
              />
            </Field>
            <Field
              label={t("panel.settings.background_silence_seconds", { defaultValue: "后台状态静默上限（秒）" })}
            >
              <Input
                value={backgroundSilenceDraft}
                disabled={!running || savingHubCards}
                onChange={(value: string) => setBackgroundSilenceDraft(value)}
              />
            </Field>
            <Text>
              {t("panel.settings.background_silence_help", {
                defaultValue: "超时后只标记“后台状态未确认”并提供手动确认，不会自动结束会话；0 表示不标记超时。",
              })}
            </Text>
            <Field
              label={t("panel.settings.hub_task_card_mode", { defaultValue: "Hub 卡片模式" })}
              help={t("panel.settings.hub_task_card_mode_help", {
                defaultValue: "极简保留当前三行卡；任务树在同一卡片上增加可展开的子代理信息。",
              })}
            >
              <Select
                value={hubTaskCardModeDraft}
                disabled={!running || savingHubCards}
                options={[
                  { label: t("panel.settings.hub_task_card_mode.minimal", { defaultValue: "极简（推荐）" }), value: "minimal" },
                  { label: t("panel.settings.hub_task_card_mode.tree", { defaultValue: "任务树" }), value: "tree" },
                ]}
                onChange={(value: string) => setHubTaskCardModeDraft(value)}
              />
            </Field>
            <Switch
              checked={inputGuardEnabledDraft}
              label={t("panel.settings.input_guard_enabled", { defaultValue: "启用键鼠接管防护" })}
              disabled={!running || savingHubCards}
              onChange={(value: boolean) => setInputGuardEnabledDraft(value)}
            />
            <Field
              label={t("panel.settings.input_guard_timeout_seconds", { defaultValue: "键鼠授权等待超时（秒）" })}
            >
              <Input
                value={inputGuardTimeoutDraft}
                disabled={!running || savingHubCards}
                onChange={(value: string) => setInputGuardTimeoutDraft(value)}
              />
            </Field>
            <Field
              label={t("panel.settings.input_guard_active_lease_seconds", { defaultValue: "已授权键鼠操作时限（秒）" })}
            >
              <Input
                value={inputGuardLeaseDraft}
                disabled={!running || savingHubCards}
                onChange={(value: string) => setInputGuardLeaseDraft(value)}
              />
            </Field>
            <Text>
              {t("panel.settings.input_guard_help", {
                defaultValue: "命中后在执行前要求当场单次授权；超时或失联不阻断，交还 Claude Code 原生权限流程。可信 F11 急停尚未获政策批准，当前只能撤销后续授权，不能硬停外部进程。",
              })}
            </Text>
            <Button
              tone="primary"
              disabled={!running || savingHubCards}
              onClick={onSaveHubCards}
            >
              {t("panel.settings.save_hub_cards", { defaultValue: "保存任务卡设置" })}
            </Button>
          </Stack>
        </Card>
      ) : null}

      <Card title={t("panel.settings.ai", { defaultValue: "AI 解释（可选）" })}>
        <Stack gap="sm">
          <Text>
            {t("panel.settings.ai_help", {
              defaultValue: "不配 key 也能用：审批、状态与文字播报不受影响。只有 AI 解释、猫娘复述和自动审查需要模型。",
            })}
          </Text>
          <StatusBadge
            tone={state.api_key_set ? "success" : "warning"}
            label={state.api_key_set
              ? t("panel.settings.model_configured", { defaultValue: "已配置，AI 功能可用" })
              : t("panel.settings.model_unconfigured", { defaultValue: "未配置，AI 功能不可用" })}
          />
          {state.model?.missing && !state.api_key_set ? (
            <Text>{String(state.model.missing)}</Text>
          ) : null}

          {!state.api_key_set || editingModel ? (
            hasAction("settings_set_model_connection") ? (
              <Stack gap="sm">
                <Field label={t("panel.settings.model_protocol", { defaultValue: "接口类型" })}>
                  <Select
                    value={modelProtocol || "openai"}
                    disabled={!running || savingModel}
                    options={[
                      { label: "OpenAI 兼容", value: "openai" },
                      { label: "Anthropic", value: "anthropic" },
                    ]}
                    onChange={(value: string) => setModelProtocol(value)}
                  />
                </Field>
                <Field
                  label={t("panel.settings.model_base_url", { defaultValue: "接口地址" })}
                  help={t("panel.settings.model_base_url_help", {
                    defaultValue: "只填服务根地址，末尾不要带 /v1 或 /chat/completions。",
                  })}
                >
                  <Input
                    value={modelBaseUrl}
                    placeholder="https://provider.example/v1"
                    disabled={!running || savingModel}
                    onChange={(value: string) => setModelBaseUrl(value)}
                  />
                </Field>
                <Field label={t("panel.settings.model_name", { defaultValue: "模型名称" })}>
                  <Input
                    value={modelName}
                    placeholder="deepseek-chat"
                    disabled={!running || savingModel}
                    onChange={(value: string) => setModelName(value)}
                  />
                </Field>
                <Field
                  label={t("panel.settings.model_key", { defaultValue: "接口密钥" })}
                  help={t("panel.settings.model_key_help", {
                    defaultValue: "只填一次，建议、解释与审查共用。保存后不回显。",
                  })}
                >
                  <PasswordInput
                    value={apiKeyDraft}
                    placeholder={state.api_key_set ? "留空保持不变" : "填写接口密钥"}
                    disabled={!running || savingModel}
                    onChange={(value: string) => setApiKeyDraft(value)}
                  />
                </Field>
                <Inline gap="sm">
                  <Button tone="primary" disabled={!running || savingModel} onClick={onSaveModelConnection}>
                    {savingModel ? t("panel.settings.saving", { defaultValue: "保存中…" }) : t("panel.settings.save", { defaultValue: "保存" })}
                  </Button>
                  {editingModel ? (
                    <Button disabled={savingModel} onClick={() => { setEditingModel(false); setApiKeyDraft("") }}>
                      {t("panel.settings.cancel", { defaultValue: "取消" })}
                    </Button>
                  ) : null}
                </Inline>
              </Stack>
            ) : null
          ) : (
            <Inline gap="sm">
              <Button disabled={!running} onClick={onReconfigureModel}>
                {t("panel.settings.model_edit", { defaultValue: "修改连接" })}
              </Button>
              {hasAction("model_test") ? (
                <Button disabled={!running || testingModel} onClick={onTestModel}>
                  {testingModel ? t("panel.settings.model_testing", { defaultValue: "测试中…" }) : t("panel.settings.model_test", { defaultValue: "测试连接" })}
                </Button>
              ) : null}
              {hasAction("settings_set_model_connection") ? (
                <Button disabled={!running || savingModel} onClick={onClearModelApiKey}>
                  {t("panel.settings.model_clear", { defaultValue: "清除密钥" })}
                </Button>
              ) : null}
            </Inline>
          )}

          {hasAction("settings_set_explain_context") ? (
            <Switch
              checked={state.explain_include_context === true}
              label={t("panel.settings.explain_context", { defaultValue: "解释时参考任务上下文" })}
              disabled={!running || savingExplainContext}
              onChange={(value: boolean) => onSetExplainContext(value)}
            />
          ) : null}
        </Stack>
      </Card>

      <Accordion title={t("panel.settings.advanced", { defaultValue: "高级设置" })} open={false}>
        <Stack gap="md">
          <Stack gap="sm">
            <Text><strong>{t("panel.settings.roots", { defaultValue: "你自己的目录" })}</strong></Text>
            <Field
              label={t("panel.settings.roots", { defaultValue: "你自己的目录" })}
              help={t("panel.settings.roots_help", {
                defaultValue: "落在这些目录里的会话，播报会说「你自己开的」。一行一个。",
              })}
            >
              <Textarea
                value={rootsDraft}
                placeholder={t("panel.settings.roots_placeholder", { defaultValue: "D:\\demo" })}
                onChange={(v: string) => setRootsDraft(v)}
              />
            </Field>
            {hasAction("settings_set_roots") ? (
              <Button tone="primary" disabled={!running || savingRoots} onClick={onSaveRoots}>
                {t("panel.settings.save", { defaultValue: "保存" })}
              </Button>
            ) : null}
          </Stack>

          {hasAction("settings_set_broadcast_review") ? (
            <Stack gap="sm">
              <Switch
                checked={state.broadcast_review === true}
                label={t("panel.settings.broadcast_review", { defaultValue: "先审一遍再播" })}
                disabled={!running || savingReview || !state.broadcast_review_available}
                onChange={(value: boolean) => onSetBroadcastReview(value)}
              />
              <Text>
                {t("panel.settings.broadcast_review_help", {
                  defaultValue: "【警告】和【提示】先送模型问一句值不值得说；【严重】永远不送审，任何失败照旧播。",
                })}
              </Text>
              {!state.broadcast_review_available ? (
                <Alert
                  tone="warning"
                  message={t("panel.settings.broadcast_review_need_key", {
                    defaultValue: "未配置模型密钥，自动审查不可用。",
                  })}
                />
              ) : null}
            </Stack>
          ) : null}

          <Stack gap="sm">
            <Text>
              {t("panel.settings.advanced_current", {
                defaultValue: "当前解释详细程度：{verbosity}；高风险警示：{warning}。",
                verbosity: String(state.explain_verbosity || "standard"),
                warning: String(state.warning_emphasis || "first_n"),
              })}
            </Text>
            <Text>
              {t("panel.settings.advanced_hint", {
                defaultValue: "更细的阈值与说明选项仍在插件管理器配置页；日常使用不需要动。",
              })}
            </Text>
          </Stack>
        </Stack>
      </Accordion>

      <Accordion title={t("panel.settings.debug", { defaultValue: "调试工具" })} open={false}>
        <Stack gap="md">
          {hasAction("speak_test") ? (
            <Stack gap="sm">
              <Text><strong>{t("panel.settings.speak_test", { defaultValue: "让她念一句（调试）" })}</strong></Text>
              <Field label={t("panel.settings.speak_test_label", { defaultValue: "要她念的话" })}>
                <Textarea
                  value={speakDraft}
                  placeholder={t("panel.settings.speak_test_placeholder", { defaultValue: "例如：已自动放行，这条命令只是打印一句话，风险很低。" })}
                  onChange={(v: string) => setSpeakDraft(v)}
                />
              </Field>
              <Button tone="primary" disabled={!running || !state.api_key_set || speaking} onClick={onSpeakTest}>
                {speaking ? t("panel.settings.speak_test_running", { defaultValue: "在等她说完…" }) : t("panel.settings.speak_test_go", { defaultValue: "让她念" })}
              </Button>
            </Stack>
          ) : null}
          {hasAction("view_probe") ? (
            <Stack gap="sm">
              <Text><strong>{t("panel.settings.view_probe", { defaultValue: "AgentHUD 视图探针（调试）" })}</strong></Text>
              <Text>{t("panel.settings.view_probe_help", { defaultValue: "弹一张假审批卡验证视图与按钮，不影响真实请求。" })}</Text>
              <Button onClick={onViewProbe} disabled={probing}>
                {probing ? t("panel.settings.view_probe_running", { defaultValue: "弹…" }) : t("panel.settings.view_probe_go", { defaultValue: "弹一个探针视图" })}
              </Button>
            </Stack>
          ) : null}
        </Stack>
      </Accordion>
    </Stack>
  )

  const onAttentionAction = async (item: AttentionItem) => {
    if (item.action === "approval_authorize") {
      await onRequestAuthorization(item.action_scopes || "auto_review")
    }
  }

  const attentionActionButton = (item: AttentionItem) => {
    if (!item.action || !hasAction(item.action)) return null
    if (item.action === "approval_authorize") {
      return (
        <Button
          tone="primary"
          disabled={!running || authorizing}
          onClick={() => onAttentionAction(item)}
        >
          {authorizing
            ? t("panel.settings.saving", { defaultValue: "保存中…" })
            : t("panel.action.authorize", { defaultValue: "去签字" })}
        </Button>
      )
    }
    return null
  }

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
                {attentionActionButton(a)}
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
      {/* B11 的账也放一份在日志页。计数器原本只在「设置」页，于是"压掉了什么"
          在这一页完全看不见——2026-11-26 真机：用户打开日志页看到
          「还没有记录。」，而插件刚刚静默吞了两条删除播报。
          开关关着、又什么都没压过时不渲染，别拿一排 0 占地方。 */}
      {state.broadcast_review === true ||
      ((state.broadcast_review_stats || {}).suppressed || 0) > 0 ? (
        <Card
          title={t("panel.log.review_stats", {
            defaultValue: "先审一遍再播（本次启动以来）",
          })}
        >
          <Stack gap="sm">
            <Text>
              {t("panel.log.review_stats.line", {
                defaultValue:
                  "送审 {submitted} 条，压掉 {suppressed} 条，"
                  + "没审成 {failed} 条，一共问了模型 {attempts} 遍。",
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
                  "上面写着「没播」的条目，就是被它压下来的播报——"
                  + "不是出了事，是模型判了低风险、觉得不值一提。"
                  + "最多在这里留 20 条，更早的被挤掉（插件日志里仍有全量）。"
                  + "开关在「设置」页。",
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
            id: "hooks",
            label: t("panel.tab.hooks", { defaultValue: "Hook 管理" }),
            content: hooksTab,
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

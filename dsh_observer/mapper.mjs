/** Map official DSH session events to the deskMate safe observation schema. */
export function mapEvent(session, event, config = {}, title = '') {
  if (!session || typeof session.id !== 'string' || !event || typeof event.type !== 'string') {
    return null
  }
  const seq = Number(event.seq)
  const time = Number(event.time)
  if (!Number.isSafeInteger(seq) || seq < 0 || !Number.isFinite(time) || time <= 0) {
    return null
  }
  const data = event.data && typeof event.data === 'object' ? event.data : {}
  const cleanTitle = (value) => typeof value === 'string' && value.trim() && value.length <= 120 && !/[\u0000-\u001f\u007f]/.test(value) ? value.trim() : ''
  const sessionTitle = cleanTitle(title)
  const base = {
    schema_version: 1,
    agent: typeof config.agent === 'string' && /^[a-z][a-z0-9._-]{0,31}$/.test(config.agent)
      ? config.agent : 'dsh',
    session: session.id,
    event_id: `${session.id}:${seq}`,
    timestamp: new Date(time).toISOString(),
    workspace: typeof session.header?.cwd === 'string' ? session.header.cwd : undefined,
    session_title: sessionTitle || undefined,
    sidechain: session.header?.origin === 'subagent',
    subagent_id: session.header?.origin === 'subagent' ? session.id : undefined,
  }
  if (event.type === 'session/title') {
    const nextTitle = cleanTitle(data.title)
    if (!nextTitle) return null
    return { ...base, event: 'session_title', session_title: nextTitle }
  }
  if (event.type === 'tool/call') {
    if (typeof data.callId !== 'string' || typeof data.name !== 'string') return null
    return { ...base, event: 'tool_use', tool: data.name, tool_use_id: data.callId }
  }
  if (event.type === 'tool/result') {
    const callId = data.message?.callId
    if (typeof callId !== 'string') return null
    return {
      ...base, event: 'tool_result', tool_use_id: callId,
      is_error: data.message?.isError === true,
    }
  }
  if (event.type === 'turn/start') {
    return { ...base, event: 'turn_start' }
  }
  if (event.type === 'turn/end') {
    const kind = data.reason?.kind
    if (kind === 'completed' || kind === 'aborted' || kind === 'interrupted') {
      return { ...base, event: 'turn_end' }
    }
    if (kind === 'error' || kind === 'max-tokens') {
      return { ...base, event: 'error', is_error: true }
    }
  }
  return null
}

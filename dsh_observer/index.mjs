/** DSH Cordis plugin: forward safe observation events to deskMate. */
import { mapEvent } from './mapper.mjs'

export const name = 'deskmate-observer'
export const inject = ['sessions', 'sessionTitle']

export function endpointOf(value) {
  try {
    const url = new URL(value || 'http://127.0.0.1:48921/hook/agent-event')
    if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1') return null
    if (url.pathname !== '/hook/agent-event') return null
    if (url.username || url.password || url.search || url.hash) return null
    return url
  } catch {
    return null
  }
}

/**
 * Observation events are transient facts, not a durable log. Never queue them
 * behind a dead endpoint: a delayed tool/result or turn/end can mutate tracker
 * state as if it just happened. Keep at most one request in flight and drop
 * newer facts under backpressure. Delivery failures are deliberately silent:
 * an absent deskMate must leave DSH completely alone.
 */
export function createSender(ctx, endpoint, token, options = {}) {
  const fetchImpl = options.fetchImpl || globalThis.fetch
  const timeoutMs = options.timeoutMs ?? 3000
  let inFlight = false

  return async (payload) => {
    if (inFlight) {
      return
    }
    if (typeof fetchImpl !== 'function') {
      return
    }
    inFlight = true
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), timeoutMs)
    try {
      const response = await fetchImpl(endpoint, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'x-deskmate-token': token,
        },
        body: JSON.stringify(payload),
        signal: controller.signal,
      })
      return
    } catch {
      return
    } finally {
      clearTimeout(timer)
      inFlight = false
    }
  }
}

export function apply(ctx, config = {}) {
  const endpoint = endpointOf(config.endpoint)
  const token = typeof config.token === 'string' ? config.token : ''
  if (!endpoint || !token) {
    ctx.logger.warn('deskmate-observer 未启用：需要 loopback endpoint 与配对 token')
    return
  }
  const send = createSender(ctx, endpoint, token)
  ctx.on('session/event', (session, event) => {
    const title = ctx.sessionTitle?.get(session)?.title
    const payload = mapEvent(session, event, config, title)
    if (payload) void send(payload)
  }, { global: true })
}

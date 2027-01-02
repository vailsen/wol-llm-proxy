export const app = $state({
  ready: false, user: null, page: 'Overview', overview: null, offline: false,
  settings: null, defaults: null, revision: '', writable: true, presets: {}, toast: '',
})

export class ApiError extends Error {
  constructor(status, data) {
    super(data?.error || `The proxy answered with an error (${status})`)
    this.status = status
    this.data = data || {}
  }
}

export async function api(path, method = 'GET', body) {
  const r = await fetch('/api/' + path, {
    method,
    headers: method === 'GET' ? {} : { 'content-type': 'application/json' },
    body: method === 'GET' ? undefined : JSON.stringify(body ?? {}),
  })
  const data = await r.json().catch(() => null)
  if (r.status === 401 && path !== 'login') app.user = null
  if (!r.ok) throw new ApiError(r.status, data)
  return data
}

let timer
export function toast(text) {
  app.toast = text
  clearTimeout(timer)
  timer = setTimeout(() => (app.toast = ''), 3500)
}

export async function refresh() {
  try {
    app.overview = await api('overview')
    app.offline = false
    // Changed elsewhere, such as by a helper that just connected.
    const mine = app.revision
    if (app.settings && mine !== app.overview.revision) {
      const data = await api('settings')
      if (app.revision === mine) take(data)   // else saved here meanwhile
    }
  } catch (e) {
    if (!(e instanceof ApiError)) app.offline = true
  }
}

function take(data) {
  app.settings = data.settings
  app.revision = data.revision
  app.writable = data.writable
  app.defaults = data.defaults
}

export async function loadAll() {
  const [settings, presets] = await Promise.all([api('settings'), api('presets'), refresh()])
  app.presets = presets.presets
  take(settings)
}

/** Change a copy of the settings and store it. Throws with the reason if refused. */
export async function save(change) {
  const next = $state.snapshot(app.settings)
  change(next)
  try {
    take(await api('settings', 'PUT', { settings: next, revision: app.revision }))
  } catch (e) {
    if (e.status === 409) take(await api('settings'))
    throw e
  }
  await refresh()
}

/** A form's values into an object: empty fields fall back to the default. */
export function assign(target, values) {
  for (const [k, v] of Object.entries(values)) {
    if (v === '' || v === null || v === undefined || (Array.isArray(v) && !v.length)) delete target[k]
    else target[k] = v
  }
}

export const presetOf = (name) => Object.keys(app.presets).find((p) => name === p || name.startsWith(p + '-'))
export const titleOf = (name) => {
  const p = presetOf(name)
  return p ? app.presets[p].title + (name === p ? '' : ` (${name.slice(p.length + 1)})`) : name
}
export const hostLabel = (name) => app.settings?.hosts[name]?.label || name
export const lines = (text) => text.split(/[\n,]/).map((s) => s.trim()).filter(Boolean)
export const when = (iso) => new Date(iso).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' })

export async function copy(text) {
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    // Browsers allow the clipboard only over https; the proxy is usually http.
    const t = document.createElement('textarea')
    t.value = text
    ;(document.querySelector('dialog[open]') || document.body).append(t)
    t.select()
    document.execCommand('copy')
    t.remove()
  }
  toast('Copied')
}

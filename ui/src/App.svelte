<script>
  import { api, app, loadAll, refresh, toast } from './state.svelte.js'
  import Login from './pages/Login.svelte'
  import Overview from './pages/Overview.svelte'
  import Connect from './pages/Connect.svelte'
  import Hosts from './pages/Hosts.svelte'
  import Services from './pages/Services.svelte'
  import Models from './pages/Models.svelte'
  import Log from './pages/Log.svelte'
  import Settings from './pages/Settings.svelte'

  const pages = { Overview, Connect, Hosts, Services, Models, Log, Settings }
  const route = () => { const p = location.hash.slice(1); app.page = pages[p] ? p : 'Overview' }
  route()
  const Page = $derived(pages[app.page])
  let failed = $state('')

  api('session').then((s) => { app.user = s.username; app.ready = true }).catch((e) => { failed = e.message })
  $effect(() => {
    if (!app.user) return
    loadAll().catch((e) => { failed = e.message })
    const t = setInterval(() => { if (!document.hidden) refresh() }, 3000)
    return () => clearInterval(t)
  })

  function theme() {
    const r = document.documentElement
    const dark = r.dataset.theme ? r.dataset.theme === 'dark' : matchMedia('(prefers-color-scheme:dark)').matches
    r.dataset.theme = dark ? 'light' : 'dark'
    localStorage.setItem('theme', r.dataset.theme)
  }
  async function logout() { await api('logout', 'POST').catch(() => {}); app.user = null; app.settings = null }
  async function restart() {
    const r = await api('restart', 'POST').catch((e) => toast(e.message))
    if (r) toast(r.waiting_for ? 'Restarts when the running answers are done' : 'Restarting')
  }
</script>

<svelte:window onhashchange={() => { route(); scrollTo(0, 0) }} />

{#if failed && !app.settings}
  <p class="empty err">{failed}</p>
{:else if app.ready && !app.user}
  <Login />
{:else if app.settings && app.overview}
  <div class="app">
    <nav aria-label="Pages">
      <b><img src="/icon.svg" alt="" width="24" height="24" /><span>wol-llm-proxy</span></b>
      {#each Object.keys(pages) as p}<a href="#{p}" aria-current={p === app.page ? 'page' : undefined}>{p}</a>{/each}
      <button class="t end" onclick={theme}>Light or dark</button>
      <button class="t" style="text-align:left;padding-left:12px" onclick={logout}>Log out</button>
    </nav>
    <main>
      <div class="stack" style="margin-bottom:20px" hidden={!app.offline && !app.overview.restart_needed && app.writable}>
        {#if app.offline}<p class="warn">The proxy does not answer. Trying again…</p>{/if}
        {#if app.overview.restart_needed}<div class="warn row sp"><span>A changed port counts after a restart.</span><button onclick={restart}>Restart when idle</button></div>{/if}
        {#if !app.writable}<p class="warn">The config file is read-only, so changes cannot be saved here.</p>{/if}
      </div>
      <Page />
    </main>
  </div>
{:else}
  <p class="empty m">Loading…</p>
{/if}
<div id="toast" role="status" class:on={app.toast}>{app.toast}</div>

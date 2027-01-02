<script>
  import { untrack } from 'svelte'
  import Dialog from '../Dialog.svelte'
  import Switch from '../Switch.svelte'
  import { app, assign, copy, lines, save, titleOf, toast } from '../state.svelte.js'
  const names = {
    idle_shutdown_minutes: 'Sleep after (minutes)', background_idle_minutes: 'Sleep after background jobs (minutes)', wake_timeout_s: 'Wake timeout (seconds)',
  }
  const more = {
    resend_wol_every_s: 'Repeat the wake packet every (seconds)', poll_interval_s: 'Ask again every (seconds)', service_boot_grace_s: 'Wait for services after boot (seconds)',
    service_start_timeout_s: 'Service start timeout (seconds)', verify_after_s: 'Check a shutdown after (seconds)', retry_after_s: 'Retry a failed shutdown after (seconds)',
    watchdog_interval_s: 'Look for idle hosts every (seconds)', probe_cache_s: 'Remember “is it on” for (seconds)',
  }
  const s0 = untrack(() => app.settings)
  let power = $state({ ...Object.fromEntries(Object.keys({ ...names, ...more }).map((k) => [k, ''])), ...s0.power })
  let pin = $state({ mode: s0.pinning?.mode || 'off', model: s0.pinning?.model ?? '', allowed: (s0.pinning?.allowed ?? []).join('\n') })
  let port = $state(s0.listen?.port ?? ''), fallback = $state(s0.default_upstream ?? ''), days = $state(s0.history_days ?? ''), asking = $state(false)
  let error = $state(''), token = $state('')
  async function store(ev) {
    ev.preventDefault()
    error = ''
    try {
      await save((s) => {
        s.power = { ...s.power }
        assign(s.power, $state.snapshot(power))
        s.pinning = {}
        assign(s.pinning, { mode: pin.mode, model: pin.model.trim(), allowed: lines(pin.allowed) })
        s.listen = { ...s.listen }
        assign(s.listen, { port })
        assign(s, { default_upstream: fallback, history_days: days })
      })
      toast('Saved. Running answers are not interrupted.')
    } catch (e) { error = e.message }
  }
  async function newToken() {
    asking = false
    const t = btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(32)))).replace(/[+/=]/g, '')
    try { await save((s) => { s.token = t }); token = t } catch (e) { toast(e.message) }
  }
</script>

<div class="head"><h1>Settings</h1></div>
<form class="stack" onsubmit={store}>
  <div class="panel stack"><h2>Sleep and wake</h2><p class="m">For all hosts. A host can have its own values.</p>
    <div class="form">{#each Object.entries(names) as [k, t]}<label class="f">{t}<input type="number" min="0" step="any" bind:value={power[k]} placeholder={app.defaults.power[k]} /></label>{/each}</div>
    <details><summary class="m">Advanced</summary><div class="form" style="margin-top:14px">{#each Object.entries(more) as [k, t]}<label class="f">{t}<input type="number" min="0" step="any" bind:value={power[k]} placeholder={app.defaults.power[k]} /></label>{/each}</div></details></div>
  <div class="panel stack"><h2>Requests</h2>
    <div class="form">
      <label class="f">Other models than the allowed ones<select bind:value={pin.mode}><option value="off">Let through</option><option value="rewrite">Replace</option><option value="reject">Refuse</option></select></label>
      {#if pin.mode !== 'off'}<label class="f">{pin.mode === 'rewrite' ? 'Replace with' : 'Allowed model'}<input type="text" bind:value={pin.model} /></label>
        <label class="f">More allowed models, one per line<textarea rows="2" bind:value={pin.allowed}></textarea></label>{/if}
      <label class="f">Service for paths nobody claims<select bind:value={fallback}><option value="">The first Ollama</option>{#each Object.keys(app.settings.upstreams) as n}<option value={n}>{titleOf(n)}</option>{/each}</select></label>
      <label class="f">Port for programs<input type="number" min="1" max="65535" bind:value={port} placeholder="11434" /></label>
      <label class="f">Keep the log (days)<input type="number" min="1" max="3650" bind:value={days} placeholder="30" /></label>
    </div></div>
  {#if error}<p class="err">{error}</p>{/if}
  <div><button class="p" disabled={!app.writable}>Save</button></div>
</form>
<section class="sec"><h2>Access</h2><div class="list">
  <div class="row sp"><div class="grow"><h3>Programs may change models</h3><small>Lets programs download and delete models through the proxy.</small></div><Switch on={!!app.settings.allow_model_management} label="Programs may change models" change={(on) => save((s) => { s.allow_model_management = on })} /></div>
  <div class="row sp"><div class="grow"><h3>Control token</h3><small>The password for programs that wake or shut down a host through /proxy/wake and /proxy/shutdown, such as a dashboard button. <a href="#Connect">Connect</a> shows the calls under Proxy.</small>{#if token}<pre>{token}</pre>{/if}</div>{#if token}<button onclick={() => copy(token)}>Copy</button>{:else}<button onclick={() => (asking = true)}>New token</button>{/if}</div>
</div></section>
{#if asking}
  <Dialog title="Make a new control token?" close={() => (asking = false)}>
    <p>The old one stops working at once. Every program that wakes or shuts down a host through the proxy needs the new one.</p>
    <div class="row"><button class="p" onclick={newToken}>Make a new one</button><button onclick={() => (asking = false)}>Cancel</button></div>
  </Dialog>
{/if}

<script>
  import Dialog from './Dialog.svelte'
  import { api, refresh, titleOf, toast, when } from './state.svelte.js'
  let { h } = $props()
  const state = $derived(h.host === 'up' ? 'up' : h.host === 'waking' ? 'waking' : 'asleep')
  const word = $derived({ up: 'Up', asleep: 'Asleep', waking: 'Waking up', shutting_down: 'Shutting down' }[h.host] ?? h.host)
  const gpu = $derived(h.usage?.gpu)
  const big = $derived(h.host === 'waking' ? 'Starting the PC…' : h.host === 'shutting_down' ? 'Going to sleep…' : h.keep_off && state !== 'up' ? 'Kept off'
    : h.loaded.map((l) => l.model).join(', ') || 'No model in memory')
  const small = $derived(h.inflight ? `${h.inflight} ${h.inflight === 1 ? 'request' : 'requests'} running`
    : h.last_activity ? `Last used ${when(h.last_activity)}` : 'Not used yet')
  const foot = $derived(h.shutdown_at ? `Shuts down ${when(h.shutdown_at)}`
    : state === 'up' ? (Object.keys(h.holds).length ? `Kept on by ${Object.keys(h.holds).join(', ')}` : h.woken_by_proxy ? `Sleeps after ${h.idle_minutes} min without requests` : 'Switched on by a person, stays on')
    : h.keep_off ? 'Requests do not wake it' : h.can_wake ? 'Wakes on the next request' : 'Cannot be woken: no MAC address')
  let ask = $state(null), hours = $state(2), busy = $state(false)
  async function act(action, body = {}) {
    busy = true
    ask = null
    try { await api(`hosts/${h.name}/${action}`, 'POST', body); await refresh() } catch (e) {
      if (action === 'shutdown' && e.data.reason === 'running') ask = { text: 'A request is running right now. Shutting down cuts off its answer.', body: { cut_off: true } }
      else if (action === 'shutdown' && e.data.reason === 'in_use') ask = { text: 'Someone is using this PC right now.', body: { cut_off: true, force: true } }
      else toast(e.message)
    }
    busy = false
  }
</script>

<article class="host {state}">
  {#if state === 'up'}
    <svg viewBox="0 0 400 300" preserveAspectRatio="xMaxYMin slice" aria-hidden="true"><circle cx="350" cy="62" r="62" fill="#fff3d655" /><circle cx="350" cy="62" r="36" fill="#fff6df" /><path d="M0 262q90-42 190-12t210-22v72H0z" fill="#f6ab4f66" /></svg>
  {:else if state === 'waking'}
    <svg viewBox="0 0 400 300" preserveAspectRatio="xMaxYMin slice" aria-hidden="true"><circle cx="330" cy="232" r="44" fill="#ffe2b0" /><path d="M0 262q90-42 190-12t210-22v72H0z" fill="#6b3f68" /></svg>
  {:else}
    <svg viewBox="0 0 400 300" preserveAspectRatio="xMaxYMin slice" aria-hidden="true"><g fill="#fff"><circle cx="262" cy="92" r="1.3" /><circle cx="305" cy="30" r="1.8" /><circle cx="385" cy="120" r="1.4" /></g><path d="M352 38a27 27 0 1 0 22 40 31 31 0 0 1-22-40" fill="#ffeec9" /><path d="M0 262q90-42 190-12t210-22v72H0z" fill="#17163480" /></svg>
  {/if}
  <div><h2>{h.label}</h2><p class="m">{word} · {h.address}</p></div>
  <div><p class="big" style="overflow-wrap:anywhere;max-width:75%">{big}</p><p class="m">{small}</p></div>
  {#if state === 'up' && gpu}
    <div class="meters">
      {#each [['GPU', `${Math.round(gpu.util)}%`, gpu.util], ['VRAM', `${gpu.vram_used_gb.toFixed(1)} GB`, (gpu.vram_used_gb / gpu.vram_total_gb) * 100], ['Heat', `${Math.round(gpu.temp)} °C`, gpu.temp]] as [t, v, w]}
        <div><span class="m">{t}</span><b>{v}</b><div class="bar"><i style="width:{Math.min(w, 100)}%"></i></div></div>
      {/each}
    </div>
  {/if}
  {#if h.last_error}<p class="m">Problem: {h.last_error}</p>{/if}
  <div class="foot stack" style="gap:12px">
    <p class="m">{foot}</p>
    <div class="row">
      {#if state === 'up'}
        {#if h.can_shut_down}
          <button class="p" disabled={busy} onclick={() => (ask = { text: 'The next request wakes it again, unless you choose “Keep off” afterwards.', body: {} })}>Shut down</button>
          {#if h.shutdown_at}<button onclick={() => act('timer', { hours: null })}>Cancel timer</button>
          {:else}<button onclick={() => (ask = { timer: true })}>Timer</button>{/if}
        {/if}
      {:else}
        <button class="p" disabled={busy || h.host !== 'asleep' || !h.can_wake} onclick={() => act('wake')}>Wake</button>
        <button disabled={busy} onclick={() => act('keep-off', { on: !h.keep_off })}>{h.keep_off ? 'Allow waking' : 'Keep off'}</button>
      {/if}
    </div>
  </div>
</article>

{#if ask?.timer}
  <Dialog title="Shut down {h.label} later" close={() => (ask = null)}>
    <label class="f">In how many hours<input type="number" bind:value={hours} min="0.25" max="48" step="0.25" /></label>
    <div class="row"><button class="p" onclick={() => act('timer', { hours })}>Set timer</button><button onclick={() => (ask = null)}>Cancel</button></div>
  </Dialog>
{:else if ask}
  <Dialog title="Shut down {h.label}?" close={() => (ask = null)}>
    <p>{ask.text}</p>
    <div class="row"><button class="p" onclick={() => act('shutdown', ask.body)}>Shut down</button><button onclick={() => (ask = null)}>Cancel</button></div>
  </Dialog>
{/if}

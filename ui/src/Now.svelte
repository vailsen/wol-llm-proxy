<script>
  // What each service of a host is doing right now.
  import { api, app, refresh, titleOf, toast } from './state.svelte.js'
  let { h } = $props()
  let busy = $state(false)
  const words = { working: ['ok', 'Answering'], loaded: ['ok', 'Model ready'], asleep: ['zz', 'Model asleep'], ready: ['', 'No model loaded'], stopped: ['', 'Stopped, starts on demand'] }
  const gpu = $derived(h.usage?.gpu), on = $derived(h.host === 'up')
  const seconds = (s) => (s < 90 ? `${s} s` : `${Math.round(s / 60)} min`)
  const size = (v) => `${v.toFixed(1)} GB`
  // Only these say which model they hold.
  const chats = (n) => app.settings.upstreams[n]?.routes?.some((r) => /chat|generate/.test(r))
  const names = (list) => list.map(titleOf).join(', ')
  async function free() {
    busy = true
    try {
      const r = await api(`hosts/${h.name}/free`, 'POST')
      toast([r.freed.length ? `Emptied: ${names(r.freed)}` : '', r.busy.length ? `Left alone, still answering: ${names(r.busy)}` : '', r.failed.length ? `Did not work: ${names(r.failed)}` : ''].filter(Boolean).join('. ') || 'Nothing was loaded')
      await refresh()
    } catch (e) { toast(e.message) }
    busy = false
  }
</script>

<section class="sec">
  <div class="row sp"><h2>{app.overview.hosts.length > 1 ? `${h.label} right now` : 'Right now'}</h2>
    {#if on}<div class="row">{#if gpu}<span class="m">{size(gpu.vram_used_gb)} of {size(gpu.vram_total_gb)} in use</span>{/if}<button onclick={free} disabled={busy}>{busy ? 'Emptying…' : 'Free GPU'}</button></div>{/if}</div>
  <div class="list">
    {#if !on}<div class="m">The host is {h.host === 'waking' ? 'waking up' : 'off'}, so nothing is loaded.</div>
    {:else}{#each h.now as s (s.service)}{@const [cls, text] = s.state === 'ready' && !chats(s.service) ? ['', 'Running'] : words[s.state]}
      <div class="row sp"><div class="grow"><h3>{titleOf(s.service)}</h3>
        {#if s.models.length}<small class="wrap">{s.models.join(', ')}</small>{/if}
        {#each s.requests as r}<small class="wrap">{s.models.includes(r.model) ? 'Request' : r.model || 'Request'} from {r.key || r.ip}, for {seconds(r.seconds)}</small>{/each}</div>
        {#if s.vram_gb}<span class="m">{size(s.vram_gb)}</span>{/if}<span class="tag {cls}">{text}</span></div>
    {:else}<div class="m">No service yet.</div>{/each}{/if}
  </div>
</section>

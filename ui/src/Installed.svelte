<script>
  import { api, app } from './state.svelte.js'
  let { name, install } = $props()
  let d = $state(null)
  const load = () => api(`hosts/${name}/installed`, 'POST').then((x) => (d = x)).catch((e) => (d = { known: false, why: e.message }))
  load()
</script>

<div class="stack" style="gap:8px">
  <div class="row sp"><h3>On this host</h3><button type="button" class="t" onclick={() => { d = null; load() }}>Refresh</button></div>
  {#if !d}<p class="m">Asking the host…</p>
  {:else if !d.known}<p class="m">{d.why}</p>
  {:else}
    <div class="inst">{#each d.services as s}<div><b>{app.presets[s.preset].title}</b>
      <span class="tag {s.running ? 'ok' : ''}">{s.running ? 'Running' : s.installed ? 'Installed, stopped' : 'Not installed'}</span>
      {#if !s.installed && s.installer}<button type="button" class="t" onclick={() => install(s.preset)}>Install</button>{:else if s.installed && !s.connected}<small>not used by the proxy</small>{/if}</div>{/each}</div>
    {#if d.ollama_models && d.services[0].installed}<p class="m">Ollama keeps its models in <code>{d.ollama_models}</code>{d.free_gb !== null ? `, ${d.free_gb.toLocaleString()} GB free` : ''}.</p>{/if}
  {/if}
</div>

<script>
  import Dialog from '../Dialog.svelte'
  import EngineModels from '../EngineModels.svelte'
  import Install from '../Install.svelte'
  import Spin from '../Spin.svelte'
  import { api, app, hostLabel, titleOf, toast } from '../state.svelte.js'
  let d = $state({ models: [], downloads: [] }), ready = $state(false), dialog = $state(null), error = $state(''), busy = $state(false), asking = $state(false)
  let service = $state(''), model = $state(''), name = $state(''), context = $state(32768)
  const ollamas = $derived(Object.entries(app.settings.upstreams).filter(([n, u]) => u.enabled !== false && (u.kind === 'ollama' || (!u.kind && n.startsWith('ollama')))).map(([n]) => n))
  let engines = $state([]), installOn = $state(''), strataModels = $state({})
  const loadEngines = () => api('engines').then((x) => (engines = x.hosts)).catch((e) => toast(e.message))
  api('installers').then((d) => (strataModels = d.installers.find((i) => i.name === 'strata')?.options.MODEL.choices ?? {})).catch(() => {})
  const managed = (s) => engines.some((h) => (h.services.basalt === s && h.engines?.basalt && !h.engines.basalt.problem) || (h.services.strata === s && h.engines?.strata))
  const load = () => {
    loadEngines()
    asking = true
    return api('models').then((x) => { d = x; ready = true }).catch((e) => toast(e.message)).finally(() => (asking = false))
  }
  const running = $derived(d.downloads.some((j) => j.state === 'running') || engines.some((h) => h.engines?.basalt?.download?.state === 'running' || ['waiting', 'setting up'].includes(h.then?.state)))
  $effect(() => { load(); const t = setInterval(() => { if (!document.hidden) load() }, running ? 2000 : 15000); return () => clearInterval(t) })
  const gb = (b) => (b / 1e9).toFixed(1) + ' GB'
  function open(kind, m) { error = ''; service = m?.service ?? ollamas[0]; model = m?.model ?? ''; context = m?.context ?? 32768; name = ''; dialog = { kind, m } }
  async function run(action, body, done) {
    busy = true
    try { await api('models/' + action, 'POST', body); dialog = null; toast(done); await load() } catch (e) { error = e.message }
    busy = false
  }
  const suggested = $derived(dialog?.kind === 'variant' ? `${model.split(':')[0].split('/').pop()}:${model.includes(':') ? model.split(':')[1] + '-' : ''}${Math.round(context / 1024)}k` : '')
  const groups = $derived(Object.keys(app.settings.upstreams).map((s) => [s, d.models.filter((m) => m.service === s)]).filter(([s, ms]) => ms.length && !managed(s)))
</script>

<div class="head"><h1>Models</h1>{#if ready && asking && !running}<Spin text="Updating…" />{/if}{#if ollamas.length}<button class="p" onclick={() => open('pull')}>Download for Ollama</button>{/if}</div>
{#if d.downloads.length}<section class="sec" style="margin:0 0 30px"><h2>Downloads</h2><div class="list">{#each d.downloads as j (j.id)}
  <div class="row sp"><div class="grow"><h3>{j.model}</h3><small>{j.state === 'running' ? (j.total ? `${gb(j.done)} of ${gb(j.total)}` : j.status || 'Starting') : j.state === 'done' ? 'Done' : j.state === 'cancelled' ? 'Cancelled. Downloading it again continues where it stopped.' : `Failed: ${j.error}`}</small>
    {#if j.state === 'running' && j.total}<div class="bar"><i style="width:{(j.done / j.total) * 100}%"></i></div>{/if}</div>
    {#if j.state === 'running'}<button onclick={() => api('models/cancel', 'POST', { id: j.id }).then(load)}>Cancel</button>{/if}</div>{/each}</div></section>{/if}
{#each groups as [s, models] (s)}
  <section class="sec" style="margin:0 0 30px"><h2>{titleOf(s)}{Object.keys(app.settings.hosts).length > 1 ? ` on ${hostLabel(app.settings.upstreams[s].host)}` : ''}</h2>
    <div class="list">{#each models as m (m.model)}<div class="row sp"><div class="grow"><h3 style="overflow-wrap:anywhere">{m.model}</h3><small>{[m.size && gb(m.size), m.parameters, m.quantization, m.context && `${m.context.toLocaleString()} tokens of context`].filter(Boolean).join(' · ')}</small></div>
      {#if m.loaded}<span class="tag ok">In memory</span>{/if}
      {#if m.can_change}<button class="t" onclick={() => open('variant', m)}>Context size</button><button class="t" onclick={() => open('delete', m)}>Delete</button>{/if}</div>{/each}</div>
  </section>
{:else}{#if engines.some((h) => h.engines)}{:else if !ready}<Spin text="Asking the services for their models…" />{:else}<div class="panel empty"><h2>No models known yet</h2><p class="m">They appear as soon as a host with a service is on.</p></div>{/if}{/each}
{#each engines as h (h.host)}<EngineModels {h} reload={load} {strataModels} loaded={d.models.filter((m) => m.loaded).map((m) => m.model)} install={() => (installOn = h.host)} />{/each}
{#if installOn}<Install close={() => (installOn = '')} host={installOn} what="helper" />{/if}

{#if dialog?.kind === 'pull'}
  <Dialog title="Download a model for Ollama" close={() => (dialog = null)}><form class="stack" onsubmit={(e) => { e.preventDefault(); run('pull', { service, model: model.trim() }, 'Download started. The host stays on for it.') }}>
    <label class="f">Model<input type="text" bind:value={model} placeholder="gemma4:12b" required /><small class="m">A name from ollama.com/library, or hf.co/… for Hugging Face</small></label>
    {#if ollamas.length > 1}<label class="f">To<select bind:value={service}>{#each ollamas as o}<option value={o}>{titleOf(o)}</option>{/each}</select></label>{/if}
    {#if error}<p class="err">{error}</p>{/if}<div class="row"><button class="p" disabled={busy}>Download</button><button type="button" onclick={() => (dialog = null)}>Cancel</button></div></form></Dialog>
{:else if dialog?.kind === 'delete'}
  <Dialog title="Delete {model}?" close={() => (dialog = null)}><p>The files are removed from the host. To use the model again, it has to be downloaded again.</p>
    {#if error}<p class="err">{error}</p>{/if}<div class="row"><button class="p" disabled={busy} onclick={() => run('delete', { service, model }, 'Deleted')}>Delete</button><button onclick={() => (dialog = null)}>Cancel</button></div></Dialog>
{:else if dialog?.kind === 'variant'}
  <Dialog title="Context size of {model}" close={() => (dialog = null)}><form class="stack" onsubmit={(e) => { e.preventDefault(); run('variant', { service, model, context, name: name.trim() || suggested }, 'Saved as a new model') }}>
    <p>This adds a second name for the same model with its own context size. It takes no extra disk space; programs then choose the new name.</p>
    <div class="form"><label class="f">Context in tokens<input type="number" min="512" bind:value={context} required /><small class="m">More context needs more graphics memory</small></label>
      <label class="f">New name<input type="text" bind:value={name} placeholder={suggested} /></label></div>
    {#if error}<p class="err">{error}</p>{/if}<div class="row"><button class="p" disabled={busy}>Save</button><button type="button" onclick={() => (dialog = null)}>Cancel</button></div></form></Dialog>
{/if}

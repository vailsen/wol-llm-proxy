<script>
  // Models of Basalt and Strata, through the helper on the host.
  import Dialog from './Dialog.svelte'
  import Spin from './Spin.svelte'
  import { api, app, hostLabel, titleOf, toast } from './state.svelte.js'
  let { h, reload, install, strataModels = {}, loaded = [] } = $props()
  const b = $derived(h.engines?.basalt), s = $derived(h.engines?.strata)
  const gb = (n) => (n / 1e9).toFixed(1) + ' GB'
  const base = (p) => p.split('/').pop()
  const slug = (p) => 'basalt-' + base(p).replace(/\.basalt$/, '').toLowerCase()
  const at = $derived(Object.keys(app.settings.hosts).length > 1 ? ` on ${hostLabel(h.host)}` : '')
  let dialog = $state(null), error = $state(''), busy = $state(false)
  let text = $state(''), repos = $state(null), repo = $state(''), files = $state(null)
  let f = $state({ file: '', path: '', folder: '', alias: '', context: 65536, kv: '', also: false })
  const job = $derived(b?.download), loading = $derived(job?.state === 'running')
  const call = (engine, action, body) => api(`engines/${h.host}/${engine}/${action}`, 'POST', body)

  function open(kind, more = {}) {
    error = ''
    f = { file: '', path: '', folder: b?.folders[0]?.path ?? '', alias: '', context: 65536, kv: '', also: false, ...more }
    dialog = kind
    if (kind === 'get' && !repos) search()
  }
  async function run(work, done) {
    busy = true
    error = ''
    try { await work(); dialog = null; toast(done); await reload() } catch (e) { error = e.message }
    busy = false
  }
  async function search() {
    busy = true
    error = ''
    try { repos = (await call('basalt', 'search', { text })).repos } catch (e) { error = e.message }
    busy = false
  }
  async function look(name) {
    repo = name
    files = null
    f.path = ''
    error = ''
    try { const d = await call('basalt', 'look', { repo: name }); if (repo === name) files = d.files } catch (e) { error = e.message; repo = '' }
  }
  const settings = () => ({ alias: f.alias.trim(), context: f.context, kv: f.kv })
  const room = $derived(b?.folders.find((x) => x.path === f.folder))
  const chosen = $derived(files?.find((x) => x.path === f.path))
  // Strata
  let choice = $state(''), own = $state(''), context = $state(65536)
  function openStrata() {
    error = ''
    const now = `${s.family}/${s.model}`
    choice = now in strataModels ? now : 'own'
    own = now
    context = s.context || 65536
    dialog = 'strata'
  }
</script>

{#snippet form()}
  <div class="form">
    {#if dialog !== 'change'}<label class="f">Name<input type="text" bind:value={f.alias} required /><small class="m">Programs choose the model by this name</small></label>{/if}
    <label class="f">Context in tokens<input type="number" min="2048" bind:value={f.context} required /><small class="m">More context needs more graphics memory</small></label>
    <label class="f">Format of the context in memory<select bind:value={f.kv}><option value="">The model's default</option>{#each b.kv as k}<option value={k}>{k}</option>{/each}</select><small class="m">int8 takes half the memory of fp16. Not every model takes every format</small></label>
  </div>
{/snippet}
{#snippet buttons(label, off = false)}
  {#if error}<p class="err">{error}</p>{/if}
  {#if busy && dialog !== 'get'}<Spin text="Basalt restarts with the change, after answers in progress…" />{/if}
  <div class="row"><button class="p" disabled={busy || off}>{label}</button><button type="button" onclick={() => (dialog = null)}>Cancel</button></div>
{/snippet}

{#if b}
  <section class="sec" style="margin:0 0 30px">
    <div class="row sp"><h2>{titleOf(h.services.basalt ?? 'basalt')}{at}</h2>{#if !b.problem}<button onclick={() => open('get')}>Download a model</button>{/if}</div>
    {#if b.problem}<p class="warn">{b.problem}</p>{:else}
      <div class="list">
        {#if job && (loading || job.state === 'failed' || h.then?.job === job.id)}<div class="row sp"><div class="grow"><h3 class="wrap">{base(job.file)}</h3>
          <small>{loading ? job.status || `${gb(job.done)} of ${gb(job.total)}` : job.state === 'failed' ? `Download failed: ${job.error}` : job.state === 'cancelled' ? 'Download cancelled'
            : h.then?.state === 'failed' ? `Downloaded, but not set up: ${h.then.error}` : h.then?.state === 'ready' ? `Downloaded and ready as ${h.then.alias}` : 'Downloaded, Basalt restarts with it…'}</small>
          {#if loading}<div class="bar"><i style="width:{(job.done / job.total) * 100}%"></i></div>{/if}</div>
          {#if loading}<button onclick={() => call('basalt', 'cancel', {}).then(reload).catch((e) => toast(e.message))}>Cancel</button>{/if}</div>{/if}
        {#each b.models as m (m.alias)}<div class="row sp"><div class="grow"><h3 class="wrap">{m.alias}</h3>
          <small class="wrap">{[m.size ? gb(m.size) : 'The file is missing', m.context && `${m.context.toLocaleString()} tokens of context`, m.kv, base(m.file)].filter(Boolean).join(' · ')}</small></div>
          {#if loaded.includes(m.alias)}<span class="tag ok">In memory</span>{/if}
          <button class="t" onclick={() => open('change', { alias: m.alias, context: m.context ?? 65536, kv: m.kv })}>Settings</button>
          <button class="t" onclick={() => open('remove', { alias: m.alias, file: m.ours && m.size ? m.file : '' })}>Remove</button></div>{/each}
        {#each b.unused as u (u.file)}<div class="row sp"><div class="grow"><h3 class="wrap">{base(u.file)}</h3><small>{gb(u.size)} · On the disk, not used by Basalt</small></div>
          <button class="t" onclick={() => open('add', { file: u.file, alias: slug(u.file) })}>Use</button><button class="t" onclick={() => open('delete', { file: u.file })}>Delete</button></div>{/each}
        {#each b.partial as p (p.file)}<div class="row sp"><div class="grow"><h3 class="wrap">{base(p.path)}</h3><small>{gb(p.size)} of {gb(p.total)} · Interrupted download</small></div>
          <button class="t" disabled={loading} onclick={() => open('resume', { path: p.path, file: p.file, folder: p.file.slice(0, p.file.lastIndexOf('/')), alias: slug(p.path), repo: p.repo })}>Continue</button><button class="t" onclick={() => open('delete', { file: p.file })}>Delete</button></div>{/each}
      </div>
      <p class="m">{b.folders.map((x) => `${x.path}: ${gb(x.free)} free${x.writable ? '' : ', not writable'}`).join(' · ')}</p>
    {/if}
  </section>
{/if}
{#if s}
  <section class="sec" style="margin:0 0 30px">
    <div class="row sp"><h2>Strata{at} <span class="tag">Experimental</span></h2>{#if !s.problem}<button onclick={openStrata}>Choose the model</button>{/if}</div>
    {#if s.problem}<p class="warn">{s.problem}</p>{:else}<div class="list"><div><h3 class="wrap">{strataModels[`${s.family}/${s.model}`] ?? `${s.family}, ${s.model}`}</h3><small>{s.context.toLocaleString()} tokens of context · Strata runs one model at a time</small></div></div>{/if}
  </section>
{/if}
{#if !h.manages && h.on && (h.services.basalt || h.services.strata)}
  <p class="m" style="margin:0 0 30px">To download and set up models of {[h.services.basalt && 'Basalt', h.services.strata && 'Strata'].filter(Boolean).join(' and ')}{at}, install the helper and choose “Manage the models: Yes”. <button class="t" onclick={install}>Set up helper</button>{#if h.why}<br />{h.why}{/if}</p>
{/if}

{#if dialog === 'get'}
  <Dialog title="Download a model for Basalt" close={() => (dialog = null)} wide>
    <form class="row" onsubmit={(e) => { e.preventDefault(); repo = ''; files = null; if (/^[\w.-]+\/[\w.-]+$/.test(text.trim())) look(text.trim()); else search() }}>
      <div class="grow"><input type="text" bind:value={text} placeholder="Search Hugging Face, or owner/repository" aria-label="Search" /></div><button disabled={busy}>Search</button></form>
    {#if repo}
      <div class="row sp"><h3 class="wrap">{repo}</h3><button type="button" class="t" onclick={() => { repo = ''; files = null }}>Other repository</button></div>
      {#if !files}<Spin text="Looking at its files…" />{:else if !files.length}<p>There are no Basalt models in it.</p>{:else}
        <form class="stack" onsubmit={(e) => { e.preventDefault(); run(() => call('basalt', 'download', { repo, path: f.path, folder: f.folder, then: settings() }), 'Download started. The host stays on for it.') }}>
          <label class="f">File<select value={f.path} required onchange={(e) => { f.path = e.currentTarget.value; f.alias = slug(f.path) }}><option value="" disabled>Choose…</option>{#each files as x}<option value={x.path}>{x.path} ({gb(x.size)})</option>{/each}</select></label>
          {#if b.folders.length > 1}<label class="f">Folder<select bind:value={f.folder}>{#each b.folders as x}<option value={x.path}>{x.path} ({gb(x.free)} free)</option>{/each}</select></label>{/if}
          {#if chosen && room && chosen.size > room.free}<p class="err">There are only {gb(room.free)} free in {room.path}.</p>{/if}
          {@render form()}
          <p class="m">Afterwards Basalt restarts once, so that it knows the model. Models come from strangers on the internet: take those of people you trust.</p>
          {@render buttons('Download', !f.path || loading)}</form>{/if}
    {:else if repos}<div class="list" style="max-height:340px;overflow-y:auto">{#each repos as r}<div class="row sp"><span class="wrap grow">{r.repo}</span><small>{(r.downloads ?? 0).toLocaleString()} downloads</small><button type="button" class="t" onclick={() => look(r.repo)}>Choose</button></div>{:else}<p>Nothing found.</p>{/each}</div>
      {#if error}<p class="err">{error}</p>{/if}<div class="row"><button onclick={() => (dialog = null)}>Close</button></div>
    {:else if error}<p class="err">{error}</p>{:else}<Spin text="Asking Hugging Face…" />{/if}
  </Dialog>
{:else if dialog === 'add' || dialog === 'change' || dialog === 'resume'}
  <Dialog title={dialog === 'change' ? `Settings of ${f.alias}` : dialog === 'add' ? `Use ${base(f.file)}` : `Continue ${base(f.path)}`} close={() => (dialog = null)}>
    <form class="stack" onsubmit={(e) => { e.preventDefault()
      if (dialog === 'resume') run(() => call('basalt', 'download', { repo: f.repo, path: f.path, folder: f.folder, then: settings() }), 'The download continues')
      else run(() => call('basalt', dialog, { ...settings(), file: f.file }), 'Saved, Basalt runs with it') }}>
      {@render form()}{@render buttons(dialog === 'resume' ? 'Continue' : 'Save')}</form></Dialog>
{:else if dialog === 'remove'}
  <Dialog title="Remove {f.alias}?" close={() => (dialog = null)}>
    <form class="stack" onsubmit={(e) => { e.preventDefault(); const { alias, file, also } = f; run(async () => { await call('basalt', 'remove', { alias }); if (also && file) await call('basalt', 'delete', { file }) }, 'Removed') }}>
      <p>Basalt forgets this model and its settings.</p>
      {#if f.file}<label class="row"><input type="checkbox" bind:checked={f.also} /> Also delete its file {base(f.file)}</label>{/if}
      {@render buttons('Remove')}</form></Dialog>
{:else if dialog === 'delete'}
  <Dialog title="Delete {base(f.file)}?" close={() => (dialog = null)}>
    <form class="stack" onsubmit={(e) => { e.preventDefault(); run(() => call('basalt', 'delete', { file: f.file }), 'Deleted') }}>
      <p>The file is removed from the host. To use the model again, it has to be downloaded again.</p>{#if error}<p class="err">{error}</p>{/if}
      <div class="row"><button class="p" disabled={busy}>Delete</button><button type="button" onclick={() => (dialog = null)}>Cancel</button></div></form></Dialog>
{:else if dialog === 'strata'}
  <Dialog title="Model of Strata" close={() => (dialog = null)}>
    <form class="stack" onsubmit={(e) => { e.preventDefault(); const [family, ...rest] = (choice === 'own' ? own.trim() : choice).split('/'); run(() => call('strata', 'choose', { family, model: rest.join('/'), context }), 'Saved. Strata restarts and downloads what is missing.') }}>
      <label class="f">Model, with the size of its download<select bind:value={choice}>{#each Object.entries(strataModels) as [k, t]}<option value={k}>{t}</option>{/each}<option value="own">Another one</option></select></label>
      {#if choice === 'own'}<label class="f">Family and build<input type="text" bind:value={own} placeholder="qwen/IQ3_XXS" pattern="[A-Za-z0-9._\-]+/[A-Za-z0-9._\-]+" required /><small class="m">As in Strata's list of models: --family and --model</small></label>{/if}
      <label class="f">Context in tokens<input type="number" min="2048" bind:value={context} required /></label>
      <p class="m">Answers in progress are cut off. The download can take long; until then Strata does not answer. On the host: <code>journalctl -u strata -f</code>. Files of earlier models stay in Strata's folder.</p>
      {#if error}<p class="err">{error}</p>{/if}
      <div class="row"><button class="p" disabled={busy}>Save</button><button type="button" onclick={() => (dialog = null)}>Cancel</button></div></form></Dialog>
{/if}

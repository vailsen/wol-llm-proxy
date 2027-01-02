<script>
  import { untrack } from 'svelte'
  import Dialog from './Dialog.svelte'
  import { app, assign, hostLabel, lines, save, titleOf, toast } from './state.svelte.js'
  let { name, close } = $props()
  const fresh = untrack(() => !name)
  const lists = ['routes', 'model_match', 'quiet_paths']
  const fields = ['base_url', 'api_key', 'health_path', 'systemd_unit', 'idle_stop_minutes', 'idle_sleep_s', 'stop_for_ctx_above', 'listen_port', 'release', 'acquire', 'kind']
  const read = (u) => ({
    host: u.host, list_models: u.list_models !== false, exclusive_with: [...(u.exclusive_with ?? [])], warm_on_request: [...(u.warm_on_request ?? [])],
    ...Object.fromEntries(fields.map((f) => [f, u[f] ?? ''])), ...Object.fromEntries(lists.map((f) => [f, (u[f] ?? []).join('\n')])),
  })
  let preset = $state('ollama'), id = $state(untrack(() => name)), error = $state(''), removing = $state(false)
  const address = (h) => app.settings.hosts[h].address
  function fromPreset(p, host = Object.keys(app.settings.hosts)[0]) {
    const s = app.presets[p]
    id = p
    for (let i = 2; id in app.settings.upstreams; i++) id = `${p}-${i}`
    return read({ host, base_url: `http://${address(host)}:${s?.port ?? 8000}`, ...(s ? s.settings : { routes: ['/v1/chat/completions'] }) })
  }
  /** Taking turns counts for both sides, but the file may name only one. */
  function stored() {
    const r = read(app.settings.upstreams[name])
    for (const [n, u] of Object.entries(app.settings.upstreams)) if (u.exclusive_with?.includes(name) && !r.exclusive_with.includes(n)) r.exclusive_with.push(n)
    return r
  }
  let v = $state(untrack(() => (fresh ? fromPreset('ollama') : stored())))
  const others = $derived(Object.entries(app.settings.upstreams).filter(([n]) => n !== name))
  async function store(ev) {
    ev.preventDefault()
    const { list_models, exclusive_with, ...values } = $state.snapshot(v)
    for (const f of lists) values[f] = lines(values[f])
    if (fresh && id in app.settings.upstreams) { error = 'This name is taken.'; return }
    try {
      await save((s) => {
        const u = (s.upstreams[id] ??= {})
        assign(u, { ...values, exclusive_with })
        if (list_models) delete u.list_models; else u.list_models = false
        // It counts for both sides, so the other one must not keep an old entry.
        for (const [n, o] of Object.entries(s.upstreams)) if (n !== id && o.exclusive_with && !exclusive_with.includes(n)) assign(o, { exclusive_with: o.exclusive_with.filter((x) => x !== id) })
      })
      toast('Saved')
      close()
    } catch (e) { error = e.message }
  }
  async function remove() {
    try {
      await save((s) => {
        delete s.upstreams[name]
        for (const u of Object.values(s.upstreams)) for (const k of ['exclusive_with', 'warm_on_request']) if (u[k]) assign(u, { [k]: u[k].filter((n) => n !== name) })
        if (s.default_upstream === name) delete s.default_upstream
      })
      close()
    } catch (e) { error = e.message }
  }
</script>

<Dialog title={fresh ? 'Add a service' : titleOf(name)} {close} wide>
  <form class="stack" onsubmit={store}>
    <div class="form">
      {#if fresh}
        <label class="f">Service<select bind:value={preset} onchange={() => (v = fromPreset(preset, v.host))}>{#each Object.entries(app.presets) as [p, s]}<option value={p}>{s.title}</option>{/each}<option value="service">Something else</option></select></label>
        <label class="f">Name in the proxy<input type="text" bind:value={id} required pattern="[A-Za-z0-9][A-Za-z0-9._\-]*" maxlength="40" /></label>
      {/if}
      <label class="f">Host<select bind:value={v.host} onchange={() => { if (fresh) v = fromPreset(preset, v.host) }}>{#each Object.keys(app.settings.hosts) as h}<option value={h}>{hostLabel(h)}</option>{/each}</select></label>
      <label class="f">Address<input type="text" bind:value={v.base_url} required /></label>
      <label class="f">Its own API key<input type="password" bind:value={v.api_key} autocomplete="off" /><small class="m">The proxy sends it; programs never see it</small></label>
      <label class="f">Stop after (minutes unused)<input type="number" min="1" bind:value={v.idle_stop_minutes} placeholder="never" /><small class="m">Stops the whole program to free its memory. The next request starts it again</small></label>
    </div>
    {#if others.some(([, u]) => u.host === v.host)}<fieldset><legend>Takes turns on the graphics card with</legend><p class="m">Tick the services that do not fit on the card together. The proxy then empties one before the other loads.</p><div class="checks">{#each others.filter(([, u]) => u.host === v.host) as [n]}<label><input type="checkbox" value={n} bind:group={v.exclusive_with} />{titleOf(n)}</label>{/each}</div></fieldset>{/if}
    {#if others.length}<fieldset><legend>When a request arrives, also get ready</legend><p class="m">Starts these at the same time, so they are warm when you need them.</p><div class="checks">{#each others as [n]}<label><input type="checkbox" value={n} bind:group={v.warm_on_request} />{titleOf(n)}</label>{/each}</div></fieldset>{/if}
    <details><summary class="m">Advanced</summary>
      <div class="form" style="margin-top:14px">
        <label class="f">Paths it answers, one per line<textarea rows="5" bind:value={v.routes}></textarea></label>
        <label class="f">Model names that go here<textarea rows="5" bind:value={v.model_match} placeholder="basalt-*"></textarea><small class="m">Not needed if it lists its models</small></label>
        <label class="f">Health check path<input type="text" bind:value={v.health_path} placeholder="/" /><small class="m">The proxy asks here whether the service runs</small></label>
        <label class="f">systemd unit<input type="text" bind:value={v.systemd_unit} /><small class="m">To start and stop it over SSH</small></label>
        <label class="f">How it frees the card<input type="text" bind:value={v.release} placeholder="automatic" /><small class="m">For taking turns. unload: Ollama drops its models. stop: the program is stopped. Or a call like POST /sleep. Empty: unload for Ollama, else stop</small></label>
        <label class="f">Call before it loads again<input type="text" bind:value={v.acquire} placeholder="POST /wake" /><small class="m">For a service that was put to sleep</small></label>
        <label class="f">Sleeps by itself after (seconds)<input type="number" bind:value={v.idle_sleep_s} /><small class="m">Only tells the proxy what the service does anyway, to show “asleep”</small></label>
        <label class="f">Gives way to models above this context<input type="number" bind:value={v.stop_for_ctx_above} /><small class="m">Stops this service before Ollama loads a model with more context than this, as both would not fit. Empty: never</small></label>
        <label class="f">A port of its own on the proxy<input type="number" bind:value={v.listen_port} /><small class="m">Everything on that port goes to this service, whatever the path. For services that are no language model</small></label>
        <label class="f">Paths on that port that never wake<textarea rows="2" bind:value={v.quiet_paths}></textarea><small class="m">For health checks, so that they do not keep the host on</small></label>
        <label class="f">Speaks<select bind:value={v.kind}><option value="">Decide by name</option><option value="ollama">Ollama</option><option value="openai">OpenAI or another API</option></select><small class="m">Ollama: its own model lists and unloading are used</small></label>
      </div>
      <div class="checks" style="margin-top:12px"><label><input type="checkbox" bind:checked={v.list_models} />Show its models</label></div>
    </details>
    {#if error}<p class="err">{error}</p>{/if}
    <div class="row sp"><div class="row"><button class="p" disabled={!app.writable}>Save</button><button type="button" onclick={close}>Cancel</button></div>
      {#if !fresh}{#if removing}<button type="button" onclick={remove}>Really remove it</button>{:else}<button type="button" class="t" onclick={() => (removing = true)}>Remove service</button>{/if}{/if}</div>
  </form>
</Dialog>

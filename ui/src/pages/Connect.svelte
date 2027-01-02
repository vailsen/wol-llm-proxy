<script>
  import Dialog from '../Dialog.svelte'
  import Switch from '../Switch.svelte'
  import { api, app, copy, hostLabel, lines, save, titleOf, toast } from '../state.svelte.js'
  let info = $state(null), keys = $state([]), group = $state('All'), dialog = $state(null)
  let name = $state(''), services = $state([]), error = $state(''), trusted = $state('')
  const required = $derived(!!app.settings.access?.require_api_key)
  const known = $derived(Object.entries(app.settings.upstreams).filter(([, u]) => u.enabled !== false).map(([n]) => n))
  const hint = { 'OpenAI-compatible programs': 'Most programs', 'Ollama programs': 'Programs that ask for an Ollama address', 'Anthropic-compatible programs': 'Claude Code and others' }
  const load = async () => { [info, { keys }] = await Promise.all([api('connect'), api('keys')]) }
  load().catch((e) => toast(e.message))
  const groups = $derived(['All', ...new Set(info?.endpoints.map((e) => e.group))])
  const used = (t) => (t ? 'used ' + new Date(t * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : 'never used')
  const model = $derived(app.overview.hosts.flatMap((h) => h.loaded)[0]?.model || 'MODEL')
  const example = (e) => `curl ${e.base}${e.path}` + (e.method !== 'GET' ? ` \\\n  -X ${e.method}` : '') +
    (e.path === '/proxy/status' || e.path === '/health' ? '' : ` \\\n  -H "Authorization: Bearer ${e.group === 'Proxy' ? 'CONTROL_TOKEN' : 'YOUR_KEY'}"`) +
    (e.path === '/v1/audio/transcriptions' ? ` \\\n  -F file=@audio.wav -F model=MODEL` : '') +
    (Array.isArray(e.example) ? e.example.map((x) => ` \\\n  ${x}`).join('') : e.example ? ` \\\n  -H "Content-Type: application/json" \\\n  -d '${JSON.stringify(e.example).replace('MODEL', model)}'` : '')
  function start() { name = ''; services = []; error = ''; dialog = { kind: 'new' } }
  // A service the key names but that is switched off stays listed, so saving does not drop it.
  const choices = $derived([...known, ...(dialog?.k?.services ?? []).filter((n) => !known.includes(n) && app.settings.upstreams[n])])
  function edit(k) { name = k.name; services = k.services.filter((n) => app.settings.upstreams[n]); error = ''; dialog = { kind: 'edit', k } }
  async function create(ev) {
    ev.preventDefault()
    try {
      if (dialog.kind === 'edit') {
        await api(`keys/${dialog.k.id}`, 'PATCH', { name, services: $state.snapshot(services) })
        dialog = null
        return await load()
      }
      const made = await api('keys', 'POST', { name, services: $state.snapshot(services) })
      dialog = { kind: 'show', key: made.key }
      await load()
    } catch (e) { error = e.message }
  }
  async function remove(k) { try { await api(`keys/${k.id}`, 'DELETE'); await load() } catch (e) { toast(e.message) } dialog = null }
  async function rotate(k) { try { const { key } = await api(`keys/${k.id}/rotate`, 'POST', {}); dialog = { kind: 'show', key }; await load() } catch (e) { toast(e.message); dialog = null } }
  async function saveTrusted() {
    try { await save((s) => { s.access = { ...s.access, trusted: lines(trusted) } }); dialog = null } catch (e) { error = e.message }
  }
</script>

<div class="head"><h1>Connect a program</h1></div>
{#if info}
  <div class="addr">{#each info.addresses as a}
    <div class="panel"><h3>{hint[a.for] ? a.for : titleOf(a.for)}</h3><code>{a.url}</code><div class="row sp"><small>{hint[a.for] ?? 'A port of its own'}</small><button onclick={() => copy(a.url)}>Copy</button></div></div>
  {/each}</div>

  <section class="sec">
    <div class="row sp"><h2>API keys</h2><button class="p" onclick={start}>New key</button></div>
    <div class="list">
      <div class="row sp"><div class="grow"><h3>Only programs with a key</h3><small>{required ? 'Requests without a key are refused.' : 'Off: every program in your network can use the proxy.'}
        {#if app.settings.access?.trusted?.length}Without a key: {app.settings.access.trusted.join(', ')}.{/if}</small></div>
        <button class="t" onclick={() => { trusted = (app.settings.access?.trusted ?? []).join('\n'); error = ''; dialog = { kind: 'trusted' } }}>Exceptions</button>
        <Switch on={required} label="Only programs with a key" change={(on) => save((s) => { s.access = { ...s.access, require_api_key: on } })} /></div>
      {#each keys as k (k.id)}
        <div class="row sp"><div class="grow"><h3>{k.name}</h3><small><code>{k.hint}</code> · {k.services.length ? k.services.map(titleOf).join(', ') : 'All services'} · {used(k.last_used)}</small></div>
          <button class="t" onclick={() => edit(k)}>Edit</button>
          <button class="t" onclick={() => (dialog = { kind: 'rotate', k })}>Rotate key</button>
          <button class="t" onclick={() => (dialog = { kind: 'delete', k })}>Delete</button>
          <Switch on={k.enabled} label={k.name} change={async (on) => { await api(`keys/${k.id}`, 'PATCH', { enabled: on }); await load() }} /></div>
      {/each}
    </div>
  </section>

  <section class="sec"><h2>Endpoints</h2>
    <div class="tabs">{#each groups as g}<button aria-pressed={g === group} onclick={() => (group = g)}>{g}</button>{/each}</div>
    {#if group === 'Documents'}<p class="m">docling has a port of its own. The proxy wakes the host and passes everything on that port to docling-serve unchanged, so any program that speaks docling-serve can use it. These are docling-serve's official endpoints. Only the port decides: on the port for models, the proxy does not know them.</p>{/if}
    {#if group === 'Proxy'}<p class="m">For a button in a dashboard, a script or Home Assistant. Programs need not know which hosts there are. They send the control token, made under <a href="#Settings">Settings</a>, as “Authorization: Bearer …”.</p>
      <p class="m">{info.obey_shutdown.length ? `Shut down reaches: ${info.obey_shutdown.map(hostLabel).join(', ')}.` : 'No host allows a shutdown by programs.'} You choose this for each host under <a href="#Hosts">Hosts</a>.{#if info.hosts.length > 1} To mean one host, add ?host= and its name: {info.hosts.join(', ')}.{/if}</p>{/if}
    <div class="list">{#each info.endpoints.filter((e) => group === 'All' || e.group === group) as e (e.base + e.path)}
      <details>
        <summary><span class="meth">{e.method}</span><code>{#if e.group === 'Documents'}:{e.base.split(':').pop()}{/if}<b>{e.path}</b></code><span class="m grow">{e.text}</span><span class="tag">{!e.available ? 'No service for it' : e.wakes ? 'Wakes a host' : 'Never wakes'}</span></summary>
        {#if e.services.length}<p class="m" style="margin-top:12px">Answered by: {e.services.map(titleOf).join(', ')}</p>{/if}
        <pre>{example(e)}</pre><button style="margin-top:10px" onclick={() => copy(example(e))}>Copy</button>
      </details>
    {/each}</div>
  </section>
{/if}

{#if dialog?.kind === 'new' || dialog?.kind === 'edit'}
  <Dialog title={dialog.kind === 'edit' ? 'Edit API key' : 'New API key'} close={() => { if (dialog?.kind === 'new' || dialog?.kind === 'edit') dialog = null }}>
    <form class="stack" onsubmit={create}>
      <label class="f">Which program is it for?<input type="text" bind:value={name} placeholder="Home Assistant" maxlength="60" required /></label>
      <fieldset><legend>May use</legend><p class="m">Nothing ticked means every service.</p>
        <div class="checks">{#each choices as n}<label><input type="checkbox" value={n} bind:group={services} />{titleOf(n)}</label>{/each}</div></fieldset>
      {#if error}<p class="err">{error}</p>{/if}
      <div class="row"><button class="p">{dialog.kind === 'edit' ? 'Save' : 'Create key'}</button><button type="button" onclick={() => (dialog = null)}>Cancel</button></div>
    </form>
  </Dialog>
{:else if dialog?.kind === 'show'}
  <Dialog title="Copy the key now" close={() => (dialog = null)}>
    <p>It is shown only this once.</p><pre style="margin:0">{dialog.key}</pre>
    <div class="row"><button class="p" onclick={() => copy(dialog.key)}>Copy</button><button onclick={() => (dialog = null)}>Done</button></div>
  </Dialog>
{:else if dialog?.kind === 'rotate'}
  <Dialog title="New key for {dialog.k.name}?" close={() => { if (dialog?.kind === 'rotate') dialog = null }}>
    <p>The old key stops working at once. Enter the new one in the program. Name and services stay as they are.</p>
    <div class="row"><button class="p" onclick={() => rotate(dialog.k)}>Make new key</button><button onclick={() => (dialog = null)}>Cancel</button></div>
  </Dialog>
{:else if dialog?.kind === 'delete'}
  <Dialog title="Delete the key of {dialog.k.name}?" close={() => (dialog = null)}>
    <p>A program that uses it loses this key for good.</p>
    <div class="row"><button class="p" onclick={() => remove(dialog.k)}>Delete</button><button onclick={() => (dialog = null)}>Cancel</button></div>
  </Dialog>
{:else if dialog?.kind === 'trusted'}
  <Dialog title="Programs without a key" close={() => (dialog = null)}>
    <label class="f">Addresses or networks, one per line<textarea rows="4" bind:value={trusted} placeholder="192.168.1.30"></textarea>
      <small class="m">For programs that cannot send a key. Everyone at these addresses gets in.</small></label>
    {#if error}<p class="err">{error}</p>{/if}
    <div class="row"><button class="p" onclick={saveTrusted}>Save</button><button onclick={() => (dialog = null)}>Cancel</button></div>
  </Dialog>
{/if}

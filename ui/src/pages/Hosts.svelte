<script>
  import Dialog from '../Dialog.svelte'
  import HostForm from '../HostForm.svelte'
  import Install from '../Install.svelte'
  import { api, app, assign, save, toast } from '../state.svelte.js'
  let adding = $state(null), error = $state(''), busy = $state(false), install = $state(null)

  function start() { adding = { label: '', address: '', mac: '', ssh_user: '' }; error = '' }
  const slug = (text, taken) => {
    const base = text.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 30) || 'host'
    let n = base
    for (let i = 2; n in taken; i++) n = `${base}-${i}`
    return n
  }
  async function add(ev) {
    ev.preventDefault()
    busy = true
    error = ''
    try {
      const v = $state.snapshot(adding)
      const { services } = await api('discover', 'POST', { address: v.address })
      const name = slug(v.label, app.settings.hosts)
      await save((s) => {
        const h = { ...app.defaults.host }
        assign(h, v)
        const ports = services.map((f) => +f.base_url.split(':').pop())
        if (ports.length) h.probe_ports = [...new Set([...ports, 22])]
        if (Object.keys(s.hosts).length) h.priority = Object.keys(s.hosts).length
        s.hosts[name] = h
        const mine = {}
        for (const f of services) {
          const p = app.presets[f.preset], id = f.preset in s.upstreams ? slug(`${f.preset}-${name}`, s.upstreams) : f.preset
          const settings = structuredClone($state.snapshot(p.settings))
          if (settings.listen_port && Object.values(s.upstreams).some((u) => u.listen_port === settings.listen_port)) delete settings.listen_port, delete settings.quiet_paths
          s.upstreams[id] = { host: name, base_url: f.base_url, ...settings }
          mine[f.preset] = id
        }
        for (const [preset, id] of Object.entries(mine)) {
          const turns = (app.presets[preset].shares_gpu_with ?? []).map((x) => mine[x]).filter(Boolean)
          if (turns.length) s.upstreams[id].exclusive_with = turns
        }
      })
      adding = null
      toast(services.length ? `Found ${services.map((f) => app.presets[f.preset].title).join(', ')}` : 'Saved. No service answered; switch the host on or add one under Services.')
    } catch (e) { error = e.message }
    busy = false
  }
</script>

<div class="head"><h1>Hosts</h1><div class="row"><button class="p" onclick={start}>Add host</button></div></div>
<div class="stack">
  {#each Object.entries(app.settings.hosts) as [name, h] (name)}<HostForm {name} {h} install={(what, remove = false) => (install = { host: name, what, remove })} />
  {:else}<div class="panel empty"><h2>No GPU host yet</h2><p class="m">Switch the PC on first, so the proxy can find its services.</p><button class="p" onclick={start}>Add host</button></div>{/each}
</div>

{#if install}<Install host={install.host} what={install.what} remove={install.remove} close={() => (install = null)} />{/if}
{#if adding}
  <Dialog title="Add a host" close={() => (adding = null)}>
    <form class="stack" onsubmit={add}>
      <div class="form">
        <label class="f">Name<input type="text" bind:value={adding.label} placeholder="Office PC" required /></label>
        <label class="f">IP address<input type="text" bind:value={adding.address} placeholder="192.168.1.20" required /></label>
        <label class="f">MAC address<input type="text" bind:value={adding.mac} placeholder="aa:bb:cc:dd:ee:ff" /><small class="m">Only needed to wake it</small></label>
        <label class="f">SSH user<input type="text" bind:value={adding.ssh_user} /><small class="m">Only needed to shut it down</small></label>
      </div>
      {#if error}<p class="err">{error}</p>{/if}
      <div class="row"><button class="p" disabled={busy}>{busy ? 'Looking for services…' : 'Find services and save'}</button><button type="button" onclick={() => (adding = null)}>Cancel</button></div>
    </form>
  </Dialog>
{/if}

<script>
  import { untrack } from 'svelte'
  import Dialog from './Dialog.svelte'
  import Installed from './Installed.svelte'
  import { api, app, assign, lines, save, toast } from './state.svelte.js'
  let { name, h, install } = $props()
  const read = () => ({
    label: h.label ?? '', address: h.address, mac: h.mac ?? '', ssh_user: h.ssh_user ?? '', priority: h.priority ?? 0,
    broadcast: h.broadcast ?? '', wol_port: h.wol_port ?? '', ssh_port: h.ssh_port ?? '', probe_ports: (h.probe_ports ?? []).join(', '),
    obeys: h.remote_shutdown !== false,
    idle: h.power?.idle_shutdown_minutes ?? '', background: h.power?.background_idle_minutes ?? '', timeout: h.power?.wake_timeout_s ?? '',
  })
  let v = $state(untrack(read)), error = $state(''), checks = $state(null), checking = $state(false), removing = $state(false)
  // Their own state: the helper connects itself while this page is open.
  let agent_url = $derived(h.agent_url ?? ''), agent_token = $derived(h.agent_token ?? '')
  const live = $derived(app.overview.hosts.find((x) => x.name === name))
  const all = $derived({ ...app.defaults.power, ...app.settings.power })
  async function store(ev) {
    ev.preventDefault()
    error = ''
    const { idle, background, timeout, probe_ports, obeys, ...rest } = $state.snapshot(v)
    const ports = lines(probe_ports).map(Number)
    if (ports.some((p) => !(p > 0 && p < 65536))) { error = 'The ports must be numbers.'; return }
    try {
      await save((s) => {
        const t = s.hosts[name]
        assign(t, { ...rest, probe_ports: ports, agent_url, agent_token })
        if (obeys) delete t.remote_shutdown; else t.remote_shutdown = false
        t.power = { ...t.power }
        assign(t.power, { idle_shutdown_minutes: idle, background_idle_minutes: background, wake_timeout_s: timeout })
        if (!Object.keys(t.power).length) delete t.power
      })
      v = read()
      toast('Saved')
    } catch (e) { error = e.message }
  }
  async function check() {
    checking = true
    try { checks = (await api(`hosts/${name}/check`, 'POST')).checks } catch (e) { toast(e.message) }
    checking = false
  }
  async function remove() {
    removing = false
    try {
      await save((s) => {
        delete s.hosts[name]
        for (const [n, u] of Object.entries(s.upstreams)) if (u.host === name) delete s.upstreams[n]
        for (const u of Object.values(s.upstreams)) if (u.warm_on_request) u.warm_on_request = u.warm_on_request.filter((n) => n in s.upstreams)
        if (!(s.default_upstream in s.upstreams)) delete s.default_upstream
      })
    } catch (e) { toast(e.message) }
  }
</script>

<form class="panel stack" onsubmit={store}>
  <div class="row sp"><h2>{h.label || name}</h2><div class="row"><button type="button" onclick={() => install('host')}>Set up access</button><button type="button" onclick={() => install('helper')}>Set up helper</button><button type="button" onclick={check} disabled={checking}>{checking ? 'Testing…' : 'Test connection'}</button></div></div>
  {#if checks}<div class="stack" style="gap:6px">{#each checks as c}<p><span class={c.ok ? 'ok' : 'no'}>{c.what}{c.ok ? '' : ': no.'}</span> <span class="m">{c.help}</span></p>{/each}</div>{/if}
  <div class="form">
    <label class="f">Name<input type="text" bind:value={v.label} placeholder={name} /></label>
    <label class="f">IP address<input type="text" bind:value={v.address} required /></label>
    <label class="f">MAC address<input type="text" bind:value={v.mac} /></label>
    <label class="f">SSH user<input type="text" bind:value={v.ssh_user} /></label>
    <label class="f">Sleep after (minutes)<input type="number" min="1" bind:value={v.idle} placeholder={all.idle_shutdown_minutes} /><small class="m">Without requests. Only if the proxy woke it</small></label>
    {#if Object.keys(app.settings.hosts).length > 1}<label class="f">Preference<input type="number" bind:value={v.priority} /><small class="m">If several hosts have the same model, the one with the lowest number answers</small></label>{/if}
  </div>
  <div class="checks one"><label><input type="checkbox" bind:checked={v.obeys} />Programs may shut it down</label></div>
  <p class="m">With the control token, through POST /proxy/shutdown. Without naming a host, that command reaches every host with this tick.</p>
  <p class="m">{!h.agent_url ? 'No helper yet: the proxy cannot see the load of this PC or whether somebody works on it.' : live?.usage ? 'The helper is connected.' : live?.host === 'up' ? 'The helper does not answer.' : 'The helper is set up.'}</p>
  <details><summary class="m">Advanced</summary>
    <div class="form" style="margin-top:14px">
      <label class="f">Sleep after background jobs (minutes)<input type="number" min="1" bind:value={v.background} placeholder={all.background_idle_minutes} /><small class="m">Used instead if only background jobs woke it: requests with the header X-Idle-Profile: background</small></label>
      <label class="f">Wake timeout (seconds)<input type="number" min="10" bind:value={v.timeout} placeholder={all.wake_timeout_s} /><small class="m">Then the waiting program gets an error</small></label>
      <label class="f">Broadcast address<input type="text" bind:value={v.broadcast} placeholder="from the IP address" /><small class="m">Where the wake-up signal is sent: to all devices of the network, as a sleeping PC has no address. Leave empty unless waking fails</small></label>
      <label class="f">Wake-on-LAN port<input type="number" bind:value={v.wol_port} placeholder="9" /><small class="m">9 is right nearly always</small></label>
      <label class="f">SSH port<input type="number" bind:value={v.ssh_port} placeholder="22" /></label>
      <label class="f">Ports that show it is on<input type="text" bind:value={v.probe_ports} placeholder="11434, 22" /></label>
      <label class="f">Helper address<input type="text" bind:value={agent_url} placeholder="http://192.168.1.20:8771" /><small class="m">Filled in by “Set up helper”. Only change it for a program of your own</small></label>
      <label class="f">Helper token<input type="password" bind:value={agent_token} autocomplete="off" /><small class="m">Made by the proxy, filled in by “Set up helper”</small></label>
    </div></details>
  <Installed {name} {install} />
  {#if error}<p class="err">{error}</p>{/if}
  <div class="row sp"><button class="p" disabled={!app.writable}>Save</button><button type="button" class="t" onclick={() => (removing = true)}>Remove host</button></div>
</form>
{#if removing}
  <Dialog title="Remove {h.label || name}?" close={() => (removing = false)}>
    <p>Its services are removed from the proxy too. Nothing changes on the host itself.</p>
    <div class="row"><button class="p" onclick={remove}>Remove</button><button onclick={() => (removing = false)}>Cancel</button></div>
  </Dialog>
{/if}

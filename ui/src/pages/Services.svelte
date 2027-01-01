<script>
  import Install from '../Install.svelte'
  import ServiceForm from '../ServiceForm.svelte'
  import Switch from '../Switch.svelte'
  import { app, hostLabel, presetOf, save, titleOf } from '../state.svelte.js'
  let install = $state(false), edit = $state(null)
  const of = (host) => Object.entries(app.settings.upstreams).filter(([, u]) => u.host === host)
  function status(name, u) {
    const h = app.overview.hosts.find((x) => x.name === u.host), s = h?.services[name]
    if (u.enabled === false) return ['', 'Off']
    if (s === 'up') return ['ok', 'Running']
    if (h?.host !== 'up') return ['', 'Host asleep']
    return u.systemd_unit ? ['', 'Starts on demand'] : ['no', 'Does not answer']
  }
  const pairs = $derived(Object.entries(app.settings.upstreams).flatMap(([a, u]) => (u.exclusive_with ?? []).filter((b) => b in app.settings.upstreams && (a < b || !app.settings.upstreams[b].exclusive_with?.includes(a))).map((b) => [a, b])))
  const warm = $derived(Object.entries(app.settings.upstreams).filter(([, u]) => u.warm_on_request?.length))
</script>

<div class="head"><h1>Services</h1><div class="row">{#if Object.keys(app.settings.hosts).length}<button onclick={() => (install = true)}>Install on a host</button><button class="p" onclick={() => (edit = { name: '' })}>Add service</button>{/if}</div></div>
{#each Object.keys(app.settings.hosts) as host (host)}
  <section class="sec" style="margin:0 0 30px"><h2>{hostLabel(host)}</h2>
    <div class="list">{#each of(host) as [name, u] (name)}{@const [cls, text] = status(name, u)}
      <div class="row sp"><div class="grow"><h3>{titleOf(name)}</h3><small>{app.presets[presetOf(name)]?.text ?? u.base_url} · port {u.base_url.split(':').pop().replace(/\/.*/, '')}</small></div>
        <span class="tag {cls}">{text}</span><button class="t" onclick={() => (edit = { name })}>Settings</button>
        <Switch on={u.enabled !== false} label="{titleOf(name)} on {hostLabel(host)}" change={(on) => save((s) => { s.upstreams[name].enabled = on })} /></div>
    {:else}<p class="m">No service yet.</p>{/each}</div></section>
{:else}<div class="panel empty"><h2>No host yet</h2><a href="#Hosts"><button class="p">Add a host</button></a></div>{/each}
{#if pairs.length || warm.length}
  <section class="sec"><h2>Working together</h2><div class="list">
    {#each pairs as [a, b]}<div><h3>{titleOf(a)} and {titleOf(b)} take turns</h3><small>One frees the graphics card before the other loads. Running answers finish first.</small></div>{/each}
    {#each warm as [n, u]}<div><h3>{titleOf(n)} warms up {u.warm_on_request.map(titleOf).join(' and ')}</h3><small>They get ready as soon as a request for {titleOf(n)} arrives.</small></div>{/each}
  </div></section>
{/if}
{#if install}<Install what="speaches" close={() => (install = false)} />{/if}
{#if edit}<ServiceForm name={edit.name} close={() => (edit = null)} />{/if}

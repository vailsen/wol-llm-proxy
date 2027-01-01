<script>
  import HostCard from '../HostCard.svelte'
  import { api, app, hostLabel, when } from '../state.svelte.js'
  let events = $state([])
  // Again whenever a host changes its state.
  const states = $derived(app.overview.hosts.map((h) => h.host).join())
  $effect(() => { states; api('events').then((d) => (events = d.events)).catch(() => {}) })
  const hour = new Date().getHours()
  const hello = hour < 5 || hour > 21 ? 'Good night' : hour < 11 ? 'Good morning' : hour < 18 ? 'Good afternoon' : 'Good evening'
</script>

<div class="head"><h1>{hello}</h1><div class="row"><a href="#Connect"><button>Connect a program</button></a></div></div>
{#if app.overview.hosts.length}
  <div class="hosts">{#each app.overview.hosts as h (h.name)}<HostCard {h} />{/each}</div>
{:else}
  <div class="panel empty"><h2>No GPU host yet</h2><p class="m">Add the PC that runs your models. The proxy finds its services by itself.</p><a href="#Hosts"><button class="p">Add a host</button></a></div>
{/if}
{#if events.length}
  <section class="sec"><h2>Switched on and off</h2>
    <div class="list">{#each events.slice(0, 12) as e}
      <div class="row"><span class="m" style="width:84px">{when(e.at)}</span><b style="width:90px">{e.action === 'wake' ? 'Woken' : 'Shut down'}</b><span class="grow">{hostLabel(e.host)}: {e.why}{e.by ? `, by ${e.by}` : ''}</span></div>
    {/each}</div>
  </section>
{/if}

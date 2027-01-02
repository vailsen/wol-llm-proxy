<script>
  import HostCard from '../HostCard.svelte'
  import Dashboard from '../Dashboard.svelte'
  import Now from '../Now.svelte'
  import { app } from '../state.svelte.js'
  const hour = new Date().getHours()
  const hello = hour < 5 || hour > 21 ? 'Good night' : hour < 11 ? 'Good morning' : hour < 18 ? 'Good afternoon' : 'Good evening'
</script>

<div class="head"><h1>{hello}</h1><div class="row"><a href="#Connect"><button>Connect a program</button></a></div></div>
{#if app.overview.hosts.length}
  <div class="hosts">{#each app.overview.hosts as h (h.name)}<HostCard {h} />{/each}</div>
{:else}
  <div class="panel empty"><h2>No GPU host yet</h2><p class="m">Add the PC that runs your models. The proxy finds its services by itself.</p><a href="#Hosts"><button class="p">Add a host</button></a></div>
{/if}
{#each app.overview.hosts as h (h.name)}<Now {h} />{/each}
{#if app.overview.hosts.length}<Dashboard />{/if}

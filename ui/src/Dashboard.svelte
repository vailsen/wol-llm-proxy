<script>
  import KeyFilter from './KeyFilter.svelte'
  import Lanes from './Lanes.svelte'
  import Lines from './Lines.svelte'
  import { api, app, hostLabel, titleOf } from './state.svelte.js'
  const ranges = { '1 hour': 1, '24 hours': 24, '7 days': 168 }
  let range = $state(localStorage.getItem('range') in ranges ? localStorage.getItem('range') : '24 hours'), d = $state.raw(null), key = $state(null)
  let turn = 0
  const load = () => {
    const mine = ++turn
    return api(`history?hours=${ranges[range]}${key === null ? '' : `&key=${encodeURIComponent(key)}`}`).then((x) => { if (mine === turn) d = x }).catch(() => {})
  }
  $effect(() => {
    localStorage.setItem('range', range)
    load()
    const t = setInterval(() => { if (!document.hidden) load() }, 15000)
    return () => clearInterval(t)
  })
  const line = (name, color, rows, key) => ({ name, color, points: rows.filter((r) => r[key] !== null).map((r) => ({ at: r.at, v: r[key] })) })
  const services = $derived(Object.entries(app.settings.upstreams).filter(([, u]) => u.enabled !== false).map(([n]) => n))
  const colors = ['var(--s1)', 'var(--s2)', 'var(--s3)']
  // A service keeps its color, whoever else was in use.
  const talkers = $derived(services.filter((n) => app.settings.upstreams[n].routes?.some((r) => /chat|generate/.test(r))))
  const speed = $derived(d ? talkers.slice(0, 3).map((n, i) => ({ name: titleOf(n), color: colors[i], points: (d.speed[n] ?? []).map((p) => ({ at: p.at, v: p.tps })) })) : [])
</script>

{#snippet legend(items)}<div class="lg">{#each items as s}<span><i style="background:{s.color}"></i>{s.name}</span>{/each}</div>{/snippet}

{#if d}
  {@const t = { from: d.from, to: d.to, step: d.step }}
  <section class="sec">
    <div class="row sp"><h2>Load and activity</h2><div class="row"><KeyFilter bind:value={key} names={d.keys} /><div class="tabs">{#each Object.keys(ranges) as r}<button aria-pressed={r === range} onclick={() => (range = r)}>{r}</button>{/each}</div></div></div>
    {#if key !== null}<p class="m">Services at work and answer speed show only {key ? `the key “${key}”` : 'requests without a key'}. Load, memory and heat are always those of the whole PC.</p>{/if}
    <div class="panel stack"><h3>Services at work</h3><Lanes lanes={d.lanes} rows={services} from={d.from} to={d.to} /></div>
    <div class="two">
      {#each app.overview.hosts as h (h.name)}
        {@const rows = d.hosts[h.name] ?? []}
        {@const many = app.overview.hosts.length > 1 ? `${hostLabel(h.name)}: ` : ''}
        {@const load = [line('Graphics card', colors[0], rows, 'gpu'), line('Processor', colors[1], rows, 'cpu')]}
        {@const mem = [line('Graphics memory', colors[0], rows, 'vram')]}
        <div class="panel stack"><div class="row sp"><h3>{many}Load</h3>{@render legend(load)}</div><Lines series={load} {...t} max={100} unit="%" label="Load of graphics card and processor" /></div>
        <div class="panel stack"><h3>{many}Graphics memory in GB</h3><Lines series={mem} {...t} max={Math.max(0, ...rows.map((r) => r.vram_total ?? 0)) || null} label="Graphics memory in use" /></div>
      {/each}
      <div class="panel stack"><div class="row sp"><h3>Answer speed in tokens per second</h3>{@render legend(speed)}</div><Lines series={speed} {...t} label="Tokens per second by service" /></div>
      {#if app.overview.hosts.length === 1}{@const rows = d.hosts[app.overview.hosts[0].name] ?? []}
        <div class="panel stack"><h3>Heat of the graphics card</h3><Lines series={[line('Heat', colors[1], rows, 'temp')]} {...t} max={100} unit="°" label="Temperature of the graphics card" /></div>{/if}
    </div>
  </section>
{/if}

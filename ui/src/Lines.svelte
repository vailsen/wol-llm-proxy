<script>
  // Lines over time. `series`: [{name, color, points: [{at, v}]}]
  let { series, from, to, step, max = null, unit = '', label } = $props()
  let width = $state(400), at = $state(null)
  const H = 190, L = 40, B = 24, T = 10
  const top = $derived(max ?? nice(Math.max(1, ...series.flatMap((s) => s.points.map((p) => p.v)))))
  function nice(v) {
    const e = 10 ** Math.floor(Math.log10(v))
    return [1, 2, 4, 5, 10].map((m) => m * e).find((m) => m >= v)
  }
  const x = (t) => L + ((t - from) / (to - from)) * (width - L - 10)
  const y = (v) => H - B - (Math.min(v, top) / top) * (H - B - T)
  const show = (v) => (v >= 10 || Number.isInteger(v) ? Math.round(v) : v.toFixed(1)) + unit
  function runs(points) {
    // A gap (host off, nobody asking) stays a gap.
    const out = []
    for (const p of points) {
      const run = out.at(-1)
      if (run && p.at - run.at(-1).at < step * 2.5) run.push(p)
      else out.push([p])
    }
    return out
  }
  const ticks = $derived(Array.from({ length: width > 420 ? 5 : 3 }, (_, i, n = width > 420 ? 4 : 2) => from + ((to - from) * i) / n))
  const time = (t) => new Date(t * 1000).toLocaleString([], to - from > 90000 ? { day: 'numeric', month: 'short' } : { hour: '2-digit', minute: '2-digit' })
  const near = $derived(at === null ? [] : series.map((s) => ({ s, p: s.points.reduce((a, b) => (!a || Math.abs(b.at - at) < Math.abs(a.at - at) ? b : a), null) })).filter(({ p }) => p && Math.abs(p.at - at) < step * 3))
  function move(e) {
    const r = e.currentTarget.getBoundingClientRect()
    at = Math.min(to, Math.max(from, from + ((e.clientX - r.left - L) / (width - L - 10)) * (to - from)))
  }
</script>

<div class="chart" bind:clientWidth={width}>
  <svg viewBox="0 0 {width} {H}" height={H} width="100%" role="img" aria-label={label} onpointermove={move} onpointerleave={() => (at = null)}>
    {#each [0, 0.5, 1] as f}<line x1={L} x2={width - 10} y1={y(top * f)} y2={y(top * f)} stroke="var(--line)" /><text x={L - 7} y={y(top * f) + 4} text-anchor="end">{show(top * f)}</text>{/each}
    {#each ticks as t, i}<text x={x(t)} y={H - 4} text-anchor={i === 0 ? 'start' : i === ticks.length - 1 ? 'end' : 'middle'}>{time(t)}</text>{/each}
    {#each series as s (s.name)}{#each runs(s.points) as run}
      {#if run.length > 1}<path d="M{run.map((p) => `${x(p.at).toFixed(1)} ${y(p.v).toFixed(1)}`).join('L')}" fill="none" stroke={s.color} stroke-width="2" stroke-linejoin="round" />
      {:else}<circle cx={x(run[0].at)} cy={y(run[0].v)} r="4" fill={s.color} />{/if}
    {/each}{/each}
    {#if near.length}<line x1={x(at)} x2={x(at)} y1={T} y2={H - B} stroke="var(--mute)" />{#each near as { s, p }}<circle cx={x(p.at)} cy={y(p.v)} r="5" fill={s.color} stroke="var(--panel)" stroke-width="2" />{/each}{/if}
  </svg>
  {#if near.length}<div class="tipbox" style={x(at) > width / 2 ? `right:${width - x(at) + 12}px` : `left:${x(at) + 12}px`}><small>{new Date(near[0].p.at * 1000).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' })}</small>{#each near as { s, p }}<span><i style="background:{s.color}"></i>{s.name} <b>{show(p.v)}</b></span>{/each}</div>{/if}
  {#if !series.some((s) => s.points.length)}<p class="none m">Nothing in this time</p>{/if}
</div>

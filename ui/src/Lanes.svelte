<script>
  // One row per service, filled while it worked. `lanes`: {name: [[from, to, requests]]}
  import { titleOf } from './state.svelte.js'
  let { lanes, rows, from, to } = $props()
  const pos = (t) => ((t - from) / (to - from)) * 100
  const time = (t) => new Date(t * 1000).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' })
  const ticks = $derived([0, 1, 2, 3, 4].map((i) => from + ((to - from) * i) / 4))
  let tip = $state(null)
</script>

<div class="lanes">
  {#each rows as name (name)}
    <span>{titleOf(name)}</span>
    <div class="lane">{#each lanes[name] ?? [] as [a, b, n]}
      <i role="img" aria-label="{titleOf(name)}: {n} requests from {time(a)} to {time(b)}" style="left:{pos(a)}%;width:max(3px,{pos(b) - pos(a)}%)"
        onpointerenter={() => (tip = { x: pos(a), text: `${titleOf(name)}: ${n} ${n === 1 ? 'request' : 'requests'}, ${time(a)} to ${time(b)}` })} onpointerleave={() => (tip = null)}></i>
    {/each}</div>
  {/each}
  <span></span><div class="hrs">{#each ticks as t, i}<span class:thin={i % 2}>{new Date(t * 1000).toLocaleString([], to - from > 90000 ? { day: 'numeric', month: 'short' } : { hour: '2-digit', minute: '2-digit' })}</span>{/each}</div>
</div>
<p class="m" style="min-height:1.5em">{tip?.text ?? ''}</p>

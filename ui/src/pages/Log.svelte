<script>
  import KeyFilter from '../KeyFilter.svelte'
  import { api, hostLabel, titleOf, toast, when } from '../state.svelte.js'
  let view = $state('Requests'), rows = $state([]), clients = $state([]), events = $state([]), find = $state(''), more = $state(false), key = $state(null), names = $state([])
  const secs = (s) => (s === null ? '' : s < 10 ? `${s.toFixed(1)} s` : s < 90 ? `${Math.round(s)} s` : `${Math.round(s / 60)} min`)
  const at = (t) => new Date(t * 1000).toLocaleString([], { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit' })
  async function load(older = false) {
    try {
      if (view === 'Programs') {
        const got = await api('clients?' + new URLSearchParams({ hours: 168, ...(key === null ? {} : { key }) }))
        clients = got.clients
        names = got.keys
      }
      else if (view === 'Hosts') events = (await api('events')).events
      else {
        const q = new URLSearchParams({ find, ...(key === null ? {} : { key }) })
        if (older) q.set('before', rows.at(-1).id)
        const { requests: got, keys } = await api('log?' + q)
        names = keys
        rows = older ? [...rows, ...got] : got
        more = got.length === 100
      }
    } catch (e) { toast(e.message) }
  }
  let wait
  $effect(() => { view; find; key; clearTimeout(wait); wait = setTimeout(load, 200) })
</script>

<div class="head"><h1>Log</h1><div class="tabs">{#each ['Requests', 'Programs', 'Hosts'] as v}<button aria-pressed={v === view} onclick={() => (view = v)}>{v}</button>{/each}</div></div>
{#if view === 'Requests'}
  <div class="stack">
    <div class="row"><KeyFilter bind:value={key} {names} /><input type="text" style="max-width:360px" bind:value={find} placeholder="IP address, key, service, model or status" aria-label="Search the log" /><button onclick={() => load()}>Refresh</button></div>
    <div class="list scroll"><table><thead><tr><th>Time</th><th>From</th><th>Key</th><th>Service</th><th>Model</th><th class="n">Took</th><th class="n">First word</th><th class="n">Tokens</th><th class="n">Tokens/s</th><th>Result</th></tr></thead>
      <tbody>{#each rows as r (r.id)}<tr title="{r.method} {r.path}"><td>{at(r.at)}</td><td>{r.ip}</td><td>{r.key}</td><td>{r.service ? titleOf(r.service) : r.path}</td><td>{r.model}</td><td class="n">{secs(r.dur)}</td><td class="n">{r.service ? secs(r.first) : ''}</td><td class="n">{r.tokens_out ?? ''}</td><td class="n">{r.tps ? Math.round(r.tps) : ''}</td>
        <td><span class="tag {r.status && r.status < 400 ? 'ok' : 'no'}">{!r.status ? 'Cut off' : r.status < 400 ? 'OK' : r.status === 401 ? 'No key' : r.status === 403 ? 'Not allowed' : `Error ${r.status}`}</span></td></tr>
      {:else}<tr><td colspan="10" class="m">No requests{find || key !== null ? ' match' : ' yet'}.</td></tr>{/each}</tbody></table></div>
    {#if more}<div><button onclick={() => load(true)}>Show older</button></div>{/if}
    <p class="m">Questions and answers are never stored. Model lists and status checks are left out.</p>
  </div>
{:else if view === 'Programs'}
  <div class="row" style="margin-bottom:16px"><KeyFilter bind:value={key} {names} /></div>
  <div class="list scroll"><table><thead><tr><th>From</th><th>Key</th><th>Last used</th><th class="n">Requests, 7 days</th><th class="n">Refused</th><th class="n">Tokens</th><th>Services</th></tr></thead>
    <tbody>{#each clients as c}<tr><td>{c.ip}</td><td>{c.key}</td><td>{at(c.last)}</td><td class="n">{c.requests}</td><td class="n">{c.refused || ''}</td><td class="n">{c.tokens_out?.toLocaleString() ?? ''}</td><td>{(c.services ?? '').split(',').filter(Boolean).map(titleOf).join(', ')}</td></tr>
    {:else}<tr><td colspan="7" class="m">Nobody yet.</td></tr>{/each}</tbody></table></div>
{:else}
  <div class="list">{#each events as e}<div class="row"><span class="m" style="width:84px">{when(e.at)}</span><b style="width:90px">{e.action === 'wake' ? 'Woken' : 'Shut down'}</b><span class="grow">{hostLabel(e.host)}: {e.why}{e.by ? `, by ${e.by}` : ''}</span></div>{:else}<p class="m">Nothing yet.</p>{/each}</div>
{/if}

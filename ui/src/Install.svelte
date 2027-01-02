<script>
  import { untrack } from 'svelte'
  import Dialog from './Dialog.svelte'
  import Spin from './Spin.svelte'
  import { api, app, copy, hostLabel } from './state.svelte.js'
  let { close, host: firstHost = '', what = '', remove = false } = $props()
  let list = $state([]), name = $state(untrack(() => what || 'host')), host = $state(untrack(() => firstHost || Object.keys(app.settings.hosts)[0]))
  let options = $state({}), command = $state(''), error = $state('')
  const spec = $derived(list.find((i) => i.name === name))
  api('installers').then((d) => (list = d.installers)).catch((e) => (error = e.message))
  // The helper tells the proxy when it is there; the overview then brings the new settings.
  const revision = untrack(() => app.revision)
  const connected = $derived(name === 'helper' && !remove && app.revision !== revision && /:8771$/.test(app.settings.hosts[host]?.agent_url ?? '') && !!app.overview.hosts.find((h) => h.name === host)?.usage)
  let turn = 0
  $effect(() => {
    const mine = ++turn
    api(`installers/${name}`, 'POST', { host, options: $state.snapshot(options), remove })
      .then((d) => { if (mine === turn) { command = d.command; error = '' } })
      .catch((e) => { if (mine === turn) { command = ''; error = e.message } })
  })
</script>

<Dialog title={remove ? `Remove ${spec?.title ?? name}` : 'Install on a host'} {close} wide>
  {#if !remove}<div class="form">
    <label class="f">What
      <select bind:value={name} onchange={() => (options = {})}>{#each list as i}<option value={i.name}>{i.title}</option>{/each}</select></label>
    <label class="f">Host
      <select bind:value={host}>{#each Object.keys(app.settings.hosts) as h}<option value={h}>{hostLabel(h)}</option>{/each}</select></label>
  </div>{/if}
  {#if remove}<p>This deletes {name === 'docling' ? 'docling-serve with the models it downloaded, its user and its firewall rule' : name === 'speaches' ? 'Speaches with the models it downloaded, its user and its firewall rule' : name === 'qwen3-tts' ? 'Qwen3-TTS with its models, settings, user and firewall rule, but not your own voices,' : name === 'strata' ? 'the service of Strata, its key and its firewall rule, but not its program and models,' : 'the helper, its settings and its firewall rule'} from {hostLabel(host)}. Its settings in the proxy stay, so it works again after a new installation.</p>
  {:else if spec}
    <p>{spec.text} <span class="m">Needs: {spec.needs}.</span></p>
    {#each Object.entries(spec.options) as [key, o]}
      <label class="f">{o.title}
        {#if o.choices}<select value={options[key] ?? o.default} onchange={(e) => (options[key] = e.currentTarget.value)}>{#each Array.isArray(o.choices) ? o.choices.map((c) => [c, c]) : Object.entries(o.choices) as [c, label]}<option value={c}>{label}</option>{/each}</select>
        {:else}<input type="text" value={options[key] ?? o.default} oninput={(e) => (options[key] = e.currentTarget.value)} />{/if}{#if o.help}<small class="m">{o.help}</small>{/if}</label>
    {/each}
  {/if}
  {#if error}<p class="err">{error}</p>{/if}
  {#if command}
    <div><p>Run this in a terminal on {hostLabel(host)}:</p><pre>{command}</pre></div>
    <p class="m">It runs as administrator. To read it first, open the address in a browser.{#if name === 'helper' && !remove}{' '}It carries the helper's token, so it works for one hour and only once.{/if}</p>
    {#if name === 'helper' && !remove}{#if connected}<p class="ok">The helper is connected.</p>{:else}<Spin text="Waiting for the helper to report…" />{/if}{/if}
  {/if}
  <div class="row"><button class="p" disabled={!command} onclick={() => copy(command)}>Copy command</button><button onclick={close}>Close</button></div>
</Dialog>

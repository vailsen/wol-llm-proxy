<script>
  import { untrack } from 'svelte'
  import Dialog from './Dialog.svelte'
  import { api, app, copy, hostLabel } from './state.svelte.js'
  let { close, host: firstHost = '', what = '' } = $props()
  let list = $state([]), name = $state(untrack(() => what || 'host')), host = $state(untrack(() => firstHost || Object.keys(app.settings.hosts)[0]))
  let options = $state({}), command = $state(''), error = $state('')
  const spec = $derived(list.find((i) => i.name === name))
  api('installers').then((d) => (list = d.installers)).catch((e) => (error = e.message))
  let turn = 0
  $effect(() => {
    const mine = ++turn
    api(`installers/${name}`, 'POST', { host, options: $state.snapshot(options) })
      .then((d) => { if (mine === turn) { command = d.command; error = '' } })
      .catch((e) => { if (mine === turn) { command = ''; error = e.message } })
  })
</script>

<Dialog title="Install on a host" {close} wide>
  <div class="form">
    <label class="f">What
      <select bind:value={name} onchange={() => (options = {})}>{#each list as i}<option value={i.name}>{i.title}</option>{/each}</select></label>
    <label class="f">Host
      <select bind:value={host}>{#each Object.keys(app.settings.hosts) as h}<option value={h}>{hostLabel(h)}</option>{/each}</select></label>
  </div>
  {#if spec}
    <p>{spec.text} <span class="m">Needs: {spec.needs}.</span></p>
    {#each Object.entries(spec.options) as [key, o]}
      <label class="f">{o.title}
        {#if o.choices}<select value={options[key] ?? o.default} onchange={(e) => (options[key] = e.currentTarget.value)}>{#each o.choices as c}<option>{c}</option>{/each}</select>
        {:else}<input type="text" value={options[key] ?? o.default} oninput={(e) => (options[key] = e.currentTarget.value)} />{/if}</label>
    {/each}
  {/if}
  {#if error}<p class="err">{error}</p>{/if}
  {#if command}
    <div><p>Run this in a terminal on {hostLabel(host)}:</p><pre>{command}</pre></div>
    <p class="m">It runs as administrator. To read it first, open the address in a browser.</p>
  {/if}
  <div class="row"><button class="p" disabled={!command} onclick={() => copy(command)}>Copy command</button><button onclick={close}>Close</button></div>
</Dialog>

<script>
  import { api, app } from '../state.svelte.js'
  let username = $state(''), password = $state(''), error = $state(''), busy = $state(false)
  async function login(e) {
    e.preventDefault()
    busy = true
    try { app.user = (await api('login', 'POST', { username, password })).username } catch (err) { error = err.message }
    busy = false
  }
</script>

<div class="login">
  <form class="panel stack" onsubmit={login}>
    <div class="row"><img src="/icon.svg" alt="" width="30" height="30" /><h2>wol-llm-proxy</h2></div>
    <label class="f">Name<input type="text" bind:value={username} autocomplete="username" required /></label>
    <label class="f">Password<input type="password" bind:value={password} autocomplete="current-password" required /></label>
    {#if error}<p class="err" role="alert">{error}</p>{/if}
    <button class="p" disabled={busy}>Log in</button>
  </form>
</div>

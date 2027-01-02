<script>
  import { toast } from './state.svelte.js'
  let { on, label, change, disabled = false } = $props()
  let busy = $state(false)
  async function flip(e) {
    const el = e.currentTarget
    busy = true
    try { await change(el.checked) } catch (err) { el.checked = on; toast(err.message) }
    busy = false
  }
</script>

<input type="checkbox" class="sw" checked={on} aria-label={label} onchange={flip} disabled={disabled || busy} />

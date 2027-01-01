<script>
  let { title, close, wide = false, children } = $props()
  let el
  $effect(() => { el.showModal() })
</script>

<dialog bind:this={el} class:wide onclose={close} aria-label={title}>
  <div class="stack">
    <h2>{title}</h2>
    {@render children()}
  </div>
</dialog>

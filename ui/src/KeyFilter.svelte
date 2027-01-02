<script>
  // Which API key's requests to show. `value` is null for all, '' for requests without a key.
  let { value = $bindable(null), names } = $props()
</script>

<select class="pick" aria-label="API key" value={value === null ? 'all' : 'k' + value} onchange={(e) => (value = e.currentTarget.value === 'all' ? null : e.currentTarget.value.slice(1))}>
  <option value="all">All API keys</option>
  {#each names as n (n)}<option value={'k' + n}>{n || 'Without a key'}</option>{/each}
</select>

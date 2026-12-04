<script lang="ts">
  import { get } from '$lib/api';
  import { usePoll } from '$lib/poll.svelte';
  import { router } from '$lib/router.svelte';
  import type { AccountsList } from '$lib/types';
  import AccountDetail from './AccountDetail.svelte';
  import AccountList from './AccountList.svelte';
  import { AccountActions } from './actions.svelte';

  // One poll for both views, so moving between the list and a detail page shows the same data at once.
  const list = usePoll((signal) => get<AccountsList>('accounts', { signal }), { interval: 5000 });
  const manage = new AccountActions(list.refresh);
  const id = $derived(router.id(1));
</script>

{#if id}
  {#key id}<AccountDetail {id} {list} {manage} />{/key}
{:else}
  <AccountList {list} {manage} />
{/if}

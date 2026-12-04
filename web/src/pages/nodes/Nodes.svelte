<script lang="ts">
  import { router } from '$lib/router.svelte';
  import { session } from '$lib/session.svelte';
  import Loading from '$ui/Loading.svelte';
  import NodeList from './NodeList.svelte';
  import SharedNode from './SharedNode.svelte';

  const id = $derived(router.id(1));
  // The detail page is larger than the list and not part of the first paint.
  const detail = () => import('./NodeDetail.svelte');
</script>

{#if id && !session.admin}
  {#key id}<SharedNode {id} />{/key}
{:else if id}
  {#await detail()}
    <Loading />
  {:then module}
    {#key id}<module.default {id} />{/key}
  {/await}
{:else}
  <NodeList />
{/if}

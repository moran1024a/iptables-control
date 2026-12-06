<script lang="ts">
  import { get } from '$lib/api';
  import { gigabytes, utc8DateTime } from '$lib/format';
  import { usePoll } from '$lib/poll.svelte';
  import { session } from '$lib/session.svelte';
  import { MODE_LABEL } from '$lib/status';
  import type { NodeSummary } from '$lib/types';
  import Alert from '$ui/Alert.svelte';
  import Button from '$ui/Button.svelte';
  import Card from '$ui/Card.svelte';
  import Loading from '$ui/Loading.svelte';
  import NodeStatusBadge from '$ui/NodeStatusBadge.svelte';
  import StatusBar from '$ui/StatusBar.svelte';
  import TagList from '$ui/TagList.svelte';
  import Page from '../../layout/Page.svelte';

  let { id }: { id: number } = $props();
  const poll = usePoll(
    async (signal) => (await Promise.all([get<{ node: NodeSummary }>(`nodes/${id}`, { signal }), session.refreshTerm(signal)]))[0],
    { interval: 5000 },
  );
  const node = $derived(poll.data?.node);
</script>

<Page title={node?.name ?? '节点'} back="nodes" backLabel="节点">
  {#snippet meta()}
    {#if node}<NodeStatusBadge status={node.status} /><TagList tags={node.tags} />{/if}
  {/snippet}
  {#if node}
    {#if poll.error}
      <Alert tone="warn">刷新失败：{poll.error}。显示的是上一次的数据。</Alert>
    {/if}
    <Card title={node.addresses_hidden ? '节点状态' : '连接地址'} hint={MODE_LABEL[node.desired_mode] + '节点'}>
      <StatusBar bar={node.bar} />
      {#if node.addresses_hidden}
        <p class="mt-2 text-xs text-fg-muted">地址已隐藏 · 仅中转</p>
      {:else}
      <ul class="mt-3 divide-y">
        {#each node.addresses as address (address.id)}
          <li class="flex flex-wrap items-center gap-2 py-2 text-sm">
            <span>{address.name || (address.primary ? '主地址' : '副地址')}</span>
            <code class="ml-auto break-all">{address.host}</code>
          </li>
        {/each}
      </ul>
      {/if}
    </Card>
    {#if node.traffic_quota}
      {@const quota = node.traffic_quota}
      <Card title="转发流量" class="mt-4">
        <p class="text-sm">{session.cycleEnd !== null ? '本期已用' : '已用'} {gigabytes(quota.used)} · {quota.remaining === null ? '不限额' : `剩余 ${gigabytes(quota.remaining)}`}</p>
        {#if session.cycleEnd !== null}<p class="mt-1 text-xs text-fg-muted">{utc8DateTime(session.cycleEnd)}（UTC+8）重置，之后从零开始计算。</p>{/if}
        {#if quota.exhausted}<p class="mt-1 text-xs text-warn-text">此节点的流量额度已用完。</p>{/if}
      </Card>
    {/if}
  {:else if poll.error}
    <Alert tone="danger">
      {poll.error}
      {#snippet actions()}<Button size="sm" onclick={poll.refresh}>重试</Button>{/snippet}
    </Alert>
  {:else}
    <Loading />
  {/if}
</Page>

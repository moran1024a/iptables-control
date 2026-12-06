<script lang="ts">
  import Power from '@lucide/svelte/icons/power';
  import PowerOff from '@lucide/svelte/icons/power-off';
  import Trash2 from '@lucide/svelte/icons/trash-2';
  import { ago, gigabytes, utc8DateTime } from '$lib/format';
  import { href } from '$lib/router.svelte';
  import type { Account, AccountNode } from '$lib/types';
  import Badge from '$ui/Badge.svelte';
  import Button from '$ui/Button.svelte';
  import Menu from '$ui/Menu.svelte';
  import { canLogin, exhaustedNodes, expiry, STATUS, status, usedTotal } from './account-logic';
  import type { AccountActions } from './actions.svelte';

  type Props = { account: Account; nodes: AccountNode[]; now: number; manage: AccountActions };
  let { account, nodes, now, manage }: Props = $props();
  const badge = $derived(STATUS[status(account)]);
  const until = $derived(expiry(account.expires_at, now, account.expired));
  const exhausted = $derived(exhaustedNodes(account, nodes));
</script>

<li class="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-4 gap-y-1 px-4 py-2.5 md:grid-cols-[minmax(0,1fr)_6rem_9.5rem_6.5rem_10.5rem_9.5rem]">
  <div class="min-w-0">
    <div class="flex min-w-0 items-center gap-2">
      <a href={href(`accounts/${account.id}`)} class="truncate text-sm font-medium hover:text-accent-text hover:underline" title={account.username}>{account.username}</a>
      <Badge tone={badge.tone}>{badge.label}</Badge>
    </div>
    <p class="mt-0.5 flex min-w-0 gap-1.5 text-xs text-fg-muted">
      {#if account.note}<span class="truncate" title={account.note}>{account.note}</span><span aria-hidden="true">·</span>{/if}
      <span class="shrink-0" title={account.last_login ? `最近登录 ${utc8DateTime(account.last_login)}（UTC+8）` : undefined}>
        {account.last_login ? `${ago(account.last_login, now)}登录` : '从未登录'}
      </span>
    </p>
  </div>
  <div class="col-span-full flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-xs text-fg-muted max-md:order-2 md:contents">
    <span class="tabular {until.warn ? 'text-warn-text' : ''}" title={account.expires_at ? `${utc8DateTime(account.expires_at)} 到期（UTC+8）` : undefined}>{until.label}</span>
    <span>{account.node_ids.length} 个节点{#if account.cleanup_nodes}<span class="text-warn-text"> · {account.cleanup_nodes} 个节点待清理</span>{/if}</span>
    <span class="tabular">配置 {account.config_count}{account.max_configs === null ? '' : ` / ${account.max_configs}`}</span>
    <span class="flex flex-wrap items-center gap-1.5">
      <span class="tabular">{account.cycle ? '本期已用' : '已用'} {gigabytes(usedTotal(account))}</span>
      {#if exhausted}<Badge tone="warn">额度用尽 {exhausted}</Badge>{/if}
    </span>
  </div>
  <div class="flex items-center justify-end gap-1">
    {#if !account.deleting}
      {#if canLogin(account)}
        <Button size="sm" disabled={manage.busy} onclick={() => manage.login(account)}>以此账户登录</Button>
      {/if}
      <Menu
        items={[
          account.enabled
            ? { label: '停用', icon: PowerOff, onselect: () => manage.setEnabled(account, false), disabled: manage.busy }
            : { label: '启用', icon: Power, onselect: () => manage.setEnabled(account, true), disabled: manage.busy },
          'separator',
          { label: '删除', icon: Trash2, onselect: () => manage.remove(account), danger: true, disabled: manage.busy },
        ]}
      />
    {/if}
  </div>
</li>

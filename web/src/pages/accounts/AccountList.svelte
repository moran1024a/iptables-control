<script lang="ts">
  import Plus from '@lucide/svelte/icons/plus';
  import SearchX from '@lucide/svelte/icons/search-x';
  import Users from '@lucide/svelte/icons/users';
  import { matches } from '$lib/format';
  import { anyFilter, clearFilters, filtersFor } from '$lib/lists.svelte';
  import type { Poll } from '$lib/poll.svelte';
  import { router } from '$lib/router.svelte';
  import type { AccountsList } from '$lib/types';
  import Alert from '$ui/Alert.svelte';
  import Button from '$ui/Button.svelte';
  import EmptyState from '$ui/EmptyState.svelte';
  import Loading from '$ui/Loading.svelte';
  import SearchInput from '$ui/SearchInput.svelte';
  import Page from '../../layout/Page.svelte';
  import { FILTERS, filterCounts, inFilter, type Filter } from './account-logic';
  import AccountRow from './AccountRow.svelte';
  import type { AccountActions } from './actions.svelte';
  import CreateDialog from './CreateDialog.svelte';

  let { list, manage }: { list: Poll<AccountsList>; manage: AccountActions } = $props();

  const filters = filtersFor('accounts', { q: '', status: '' });
  const data = $derived(list.data);
  const accounts = $derived(data?.accounts ?? []);
  const nodes = $derived(data?.nodes ?? []);
  const now = $derived(Math.floor(list.loadedAt / 1000));
  const counts = $derived(filterCounts(accounts, now, nodes));
  const shown = $derived(accounts.filter((account) => matches(account.username, filters.q) && inFilter(account, filters.status as Filter, now, nodes)));
  let createOpen = $state(false);
</script>

<Page title="用户" subtitle="子账户使用你授权的节点自建链路和订阅，可设置到期时间、配置数量、流量额度和重置周期。">
  {#snippet meta()}
    {#if accounts.length}
      <span class="tabular text-sm text-fg-subtle">{shown.length !== accounts.length ? `${shown.length} / ${accounts.length}` : accounts.length}</span>
    {/if}
  {/snippet}
  {#snippet actions()}
    <Button variant="primary" onclick={() => (createOpen = true)} disabled={!data}><Plus />新建子账户</Button>
  {/snippet}
  {#snippet toolbar()}
    {#if accounts.length}
      <div class="flex min-w-0 flex-wrap gap-1" role="group" aria-label="按状态筛选">
        {#each FILTERS as filter (filter.value)}
          {@const active = filters.status === filter.value}
          <button
            type="button"
            aria-pressed={active}
            onclick={() => (filters.status = filter.value)}
            class="inline-flex h-7 items-center gap-1.5 rounded-md border px-2.5 text-[0.8667rem] font-medium whitespace-nowrap transition-colors {active
              ? 'border-accent/40 bg-accent-soft text-accent-text'
              : 'border-transparent text-fg-muted hover:bg-surface-3 hover:text-fg'}"
          >
            {filter.label}
            <span class="tabular text-xs {active ? '' : 'text-fg-subtle'} {filter.value === 'exhausted' && counts.exhausted && !active ? 'text-warn-text' : ''}">{counts[filter.value]}</span>
          </button>
        {/each}
      </div>
      <SearchInput bind:value={filters.q} placeholder="搜索用户名" class="w-56 max-sm:w-full sm:ml-auto" />
    {/if}
  {/snippet}

  {#if list.error && data}
    <Alert tone="warn">刷新失败：{list.error}。显示的是上一次的数据。</Alert>
  {/if}
  {#if !data}
    {#if list.error}
      <Alert tone="danger">
        {list.error}
        {#snippet actions()}<Button size="sm" onclick={list.refresh}>重试</Button>{/snippet}
      </Alert>
    {:else}
      <Loading />
    {/if}
  {:else if !accounts.length}
    <div class="rounded-lg border border-dashed bg-surface">
      <EmptyState icon={Users} title="还没有子账户" text="子账户登录后只能看到你授权的节点，并管理自己的目标、链路、配置和订阅。">
        <Button variant="primary" onclick={() => (createOpen = true)}><Plus />新建子账户</Button>
      </EmptyState>
    </div>
  {:else if !shown.length}
    <div class="rounded-lg border border-dashed bg-surface">
      <EmptyState icon={SearchX} title="没有匹配的子账户">
        {#if anyFilter(filters)}<Button onclick={() => clearFilters(filters)}>清除筛选</Button>{/if}
      </EmptyState>
    </div>
  {:else}
    <ul class="divide-y rounded-lg border bg-surface shadow-sm" aria-label="子账户">
      {#each shown as account (account.id)}
        <AccountRow {account} {nodes} {now} {manage} />
      {/each}
    </ul>
  {/if}
</Page>

{#if data}
  <CreateDialog bind:open={createOpen} {nodes} oncreated={async (id) => { await list.refresh(); router.go(`accounts/${id}`); }} />
{/if}

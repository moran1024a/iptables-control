<script lang="ts">
  import LogIn from '@lucide/svelte/icons/log-in';
  import Power from '@lucide/svelte/icons/power';
  import PowerOff from '@lucide/svelte/icons/power-off';
  import Trash2 from '@lucide/svelte/icons/trash-2';
  import UserX from '@lucide/svelte/icons/user-x';
  import { patch } from '$lib/api';
  import { gigabytes, utc8DateTime } from '$lib/format';
  import type { Poll } from '$lib/poll.svelte';
  import { href, router } from '$lib/router.svelte';
  import type { AccountSave, AccountsList } from '$lib/types';
  import Alert from '$ui/Alert.svelte';
  import Badge from '$ui/Badge.svelte';
  import Button from '$ui/Button.svelte';
  import EmptyState from '$ui/EmptyState.svelte';
  import Loading from '$ui/Loading.svelte';
  import Page from '../../layout/Page.svelte';
  import { canLogin, expiry, STATUS, status, usedTotal } from './account-logic';
  import type { AccountActions } from './actions.svelte';
  import BasicCard from './BasicCard.svelte';
  import CycleCard from './CycleCard.svelte';
  import NodesCard from './NodesCard.svelte';

  let { id, list, manage }: { id: number; list: Poll<AccountsList>; manage: AccountActions } = $props();

  const data = $derived(list.data);
  const account = $derived(data?.accounts.find((a) => a.id === id));
  const nodes = $derived(data?.nodes ?? []);
  const now = $derived(Math.floor(list.loadedAt / 1000));
  const badge = $derived(account ? STATUS[status(account)] : null);
  const until = $derived(expiry(account?.expires_at ?? null, now, account?.expired));

  let basicDirty = $state(false);
  let cycleDirty = $state(false);
  let nodesDirty = $state(false);
  let inFlight = $state(false);
  /** Revision the last save was sent with: saves stay locked until the list shows a newer one. */
  let pending = $state<number | null>(null);
  /** A section save is in flight, or its result is not in the list yet (the reload failed or was overtaken). */
  const saving = $derived(inFlight || (pending !== null && !!account && account.revision <= pending));
  let leaving = false;

  async function commit(body: AccountSave, draftRevision?: number): Promise<number> {
    if (!account) throw new Error('子账户不存在或已删除');
    const revision = draftRevision ?? account.revision;
    inFlight = true;
    try {
      await patch(`accounts/${id}`, { ...body, revision });
      pending = revision;
      await list.refresh();
      return revision;
    } finally {
      inFlight = false;
    }
  }

  async function login() {
    if (!account) return;
    if (!(await manage.login(account, basicDirty || cycleDirty || nodesDirty, () => (leaving = true)))) leaving = false;
  }

  async function remove() {
    if (!account || !(await manage.remove(account))) return;
    leaving = true;
    router.go('accounts');
  }

  $effect(() =>
    router.block(() => {
      if (leaving || !account || account.deleting) return null;
      const cards = [basicDirty && '基本信息', cycleDirty && '流量周期', nodesDirty && '节点与额度'].filter(Boolean);
      return cards.length
        ? { title: '放弃未保存的修改？', body: `「${cards.join('」和「')}」中的修改尚未保存。`, confirmLabel: '放弃修改', cancelLabel: '继续编辑', danger: true }
        : null;
    }),
  );
</script>

{#if !data || !account}
  <Page title="子账户" back="accounts" backLabel="用户">
    {#if !data && list.error}
      <Alert tone="danger">
        {list.error}
        {#snippet actions()}<Button size="sm" onclick={list.refresh}>重试</Button>{/snippet}
      </Alert>
    {:else if !data}
      <Loading />
    {:else}
      <div class="rounded-lg border border-dashed bg-surface">
        <EmptyState icon={UserX} title="子账户不存在或已删除">
          <Button href={href('accounts')}>返回用户列表</Button>
        </EmptyState>
      </div>
    {/if}
  </Page>
{:else}
  <Page
    title={account.username}
    subtitle={[
      account.note,
      `创建于 ${account.created_at ? utc8DateTime(account.created_at) : '—'}`,
      account.last_login ? `最近登录 ${utc8DateTime(account.last_login)}` : '从未登录',
      `${account.node_ids.length} 个节点`,
      `配置 ${account.config_count}${account.max_configs === null ? '' : ` / ${account.max_configs}`}`,
      `${account.cycle ? '本期已用' : '已用'} ${gigabytes(usedTotal(account))}`,
    ].filter(Boolean).join(' · ')}
    back="accounts"
    backLabel="用户"
  >
    {#snippet meta()}
      {#if badge}<Badge tone={badge.tone}>{badge.label}</Badge>{/if}
      <span class="tabular text-xs {until.warn ? 'text-warn-text' : 'text-fg-subtle'}">
        {#if account.expired}{utc8DateTime(account.expires_at ?? 0)} 已到期（UTC+8）
        {:else}{until.label}{#if account.expires_at} · {utc8DateTime(account.expires_at)} 到期（UTC+8）{/if}{/if}
      </span>
    {/snippet}
    {#snippet actions()}
      {#if !account.deleting}
        {#if canLogin(account)}
          <Button onclick={login} disabled={manage.busy}><LogIn />以此账户登录</Button>
        {/if}
        {#if account.enabled}
          <Button onclick={() => manage.setEnabled(account, false)} disabled={manage.busy || saving}><PowerOff />停用</Button>
        {:else}
          <Button onclick={() => manage.setEnabled(account, true)} disabled={manage.busy || saving}><Power />启用</Button>
        {/if}
        <Button variant="danger-ghost" onclick={remove} disabled={manage.busy || saving}><Trash2 />删除</Button>
      {/if}
    {/snippet}

    {#if list.error}
      <Alert tone="warn">刷新失败：{list.error}。显示的是上一次的数据。</Alert>
    {/if}
    {#if account.deleting}
      <Alert tone="warn" title="正在删除此子账户">
        登录和订阅已停止。{account.cleanup_nodes ? `等待 ${account.cleanup_nodes} 个节点确认撤回转发规则。` : '正在完成清理。'}清理结束后，账户及其业务数据将永久删除。
      </Alert>
    {:else}
      {#if !account.enabled}
        <Alert tone="info">此账户已停用，登录和订阅已暂停。重新启用后将自动恢复。</Alert>
      {/if}
      {#if account.expired}
        <Alert tone="warn">此账户已到期，登录和订阅已暂停。延长或清除到期时间后将自动恢复。</Alert>
      {/if}
      {#if !account.enabled || account.expired}
        {#if account.cleanup_nodes}
          <Alert tone="warn">等待 {account.cleanup_nodes} 个节点确认撤回转发规则。节点同步前，已有规则可能仍在转发。</Alert>
        {:else}
          <Alert tone="info">转发已暂停。</Alert>
        {/if}
      {/if}
      <div class="grid items-start gap-4 lg:grid-cols-2">
        <div class="flex min-w-0 flex-col gap-4">
          <BasicCard {account} locked={saving || manage.busy} {commit} reload={list.refresh} bind:dirty={basicDirty} />
          <CycleCard {account} locked={saving || manage.busy} {commit} reload={list.refresh} bind:dirty={cycleDirty} />
        </div>
        <NodesCard {account} {nodes} locked={saving || manage.busy} {commit} reload={list.refresh} bind:dirty={nodesDirty} />
      </div>
    {/if}
  </Page>
{/if}

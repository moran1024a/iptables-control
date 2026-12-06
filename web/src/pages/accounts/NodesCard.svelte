<script lang="ts">
  import { untrack } from 'svelte';
  import { confirm } from '$lib/confirm.svelte';
  import { FormState } from '$lib/form.svelte';
  import { gigabytes } from '$lib/format';
  import { MODE_LABEL } from '$lib/status';
  import { toast } from '$lib/toast.svelte';
  import type { Account, AccountNode, AccountSave } from '$lib/types';
  import Alert from '$ui/Alert.svelte';
  import Button from '$ui/Button.svelte';
  import Card from '$ui/Card.svelte';
  import Input from '$ui/Input.svelte';
  import { nodesBody, nodesDirty, nodesDraft, nodesFields, quotaPercent, revoked, visibleHidden } from './account-logic';

  type Props = {
    /** Latest polled account. */
    account: Account;
    nodes: AccountNode[];
    /** Another section is saving; one save at a time. */
    locked: boolean;
    /** Sends the body with the latest revision; resolves with that revision. */
    commit: (body: AccountSave) => Promise<number>;
    reload: () => Promise<void>;
    dirty?: boolean;
  };
  let { account, nodes, locked, commit, reload, dirty = $bindable(false) }: Props = $props();

  const form = new FormState(['node_ids', 'hidden_node_ids', 'node_limits']);
  // `base` is the account as it was when the draft began.
  let base = $state.raw(untrack(() => account));
  let draft = $state(nodesDraft(untrack(() => account)));
  let conflict = $state(false);
  /** Revision of a save not yet reflected in `account`: the draft stays as sent until then. */
  let saved = $state<number | null>(null);
  const changed = $derived(nodesDirty(draft, base, nodes));
  const hidden = $derived(visibleHidden(draft));
  $effect(() => {
    dirty = changed;
  });

  function reset(next: Account) {
    base = next;
    draft = nodesDraft(next);
    conflict = false;
    saved = null;
    form.clear();
  }
  // Follow the server while nothing is being edited; after a save, rebase once the list shows it.
  $effect(() => {
    const next = account;
    const waiting = saved;
    untrack(() => {
      if (waiting !== null ? next.revision > waiting : !changed && !form.busy) reset(next);
    });
  });

  async function reloadSection() {
    await reload();
    reset(account);
  }

  function grant(id: number, enabled: boolean) {
    draft.node_ids = enabled ? [...draft.node_ids, id] : draft.node_ids.filter((n) => n !== id);
  }

  function hideAddress(id: number, enabled: boolean) {
    draft.hidden = enabled ? [...draft.hidden, id] : draft.hidden.filter((n) => n !== id);
  }

  function toggleReset(id: number) {
    draft.resets = draft.resets.includes(id) ? draft.resets.filter((n) => n !== id) : [...draft.resets, id];
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (revoked(draft, base) && !(await confirm({
      title: '撤销节点授权？',
      body: '涉及撤权节点的链路将停用，已有转发规则等待节点清理。',
      confirmLabel: '撤销授权',
      danger: true,
    }))) return;
    // Checked after the confirm: a reload while it was open may have brought another change.
    if (nodesFields(account) !== nodesFields(base)) {
      conflict = true;
      return;
    }
    if (!(await form.run(async () => (saved = await commit(nodesBody(draft, base, nodes)))))) return;
    toast.ok('子账户已更新');
  }
</script>

<Card title="节点与额度" hint="流量额度只对主动节点生效，1 GB 按 10⁹ 字节计">
  <form onsubmit={submit} class="flex flex-col gap-3.5" inert={form.busy || saved !== null} aria-busy={form.busy || saved !== null} novalidate>
    {#each [form.errors.node_ids, form.errors.hidden_node_ids, form.errors.node_limits].filter(Boolean) as error (error)}
      <p class="text-xs text-danger-text" role="alert">{error}</p>
    {/each}
    {#if nodes.length}
      <ul class="-my-2 divide-y">
        {#each nodes as node (node.id)}
          {@const granted = draft.node_ids.includes(node.id)}
          <li class="py-2.5">
            <label class="flex cursor-pointer flex-wrap items-center gap-x-2 gap-y-0.5 text-sm">
              <input type="checkbox" class="size-3.5 shrink-0 rounded-[4px] accent-(--accent)" checked={granted}
                onchange={(event) => grant(node.id, event.currentTarget.checked)} />
              <span class="min-w-0 flex-1 font-medium break-all">{node.name}</span>
              <span class="text-xs text-fg-muted">{MODE_LABEL[node.mode]} · <code>{node.addr}</code></span>
            </label>
            {#if granted}
              <div class="mt-2 ml-5.5 flex flex-col gap-2">
                <label class="flex w-fit cursor-pointer items-center gap-1.5 text-xs text-fg-muted">
                  <input type="checkbox" class="size-3.5 shrink-0 rounded-[4px] accent-(--accent)" aria-label={`隐藏 ${node.name} 地址`}
                    checked={hidden.includes(node.id)} onchange={(event) => hideAddress(node.id, event.currentTarget.checked)} />隐藏地址（仅中转）
                </label>
                {#if node.mode === 'active'}
                  {@const quota = account.traffic[node.id]}
                  {@const percent = quotaPercent(quota)}
                  {@const resetting = draft.resets.includes(node.id)}
                  <div class="flex flex-wrap items-center gap-2">
                    <div class="w-32 shrink-0">
                      <Input aria-label={`${node.name} 流量额度（GB）`} placeholder="不限" class="tabular" inputmode="numeric" pattern="[0-9]+" maxlength={10}
                        value={draft.limits[node.id] ?? ''} oninput={(event) => (draft.limits[node.id] = event.currentTarget.value)} />
                    </div>
                    <span class="text-xs text-fg-muted">GB</span>
                    {#if quota && quota.used !== '0'}
                      <Button size="xs" variant="ghost" onclick={() => toggleReset(node.id)}>{resetting ? '取消重置' : '重置用量'}</Button>
                    {/if}
                  </div>
                  {#if percent !== null && !resetting}
                    <div class="h-1.5 max-w-xs overflow-hidden rounded-full bg-surface-3" role="meter" aria-label={`${node.name} 流量用量`}
                      aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(percent)}>
                      <div class="h-full rounded-full {quota?.exhausted ? 'bg-warn' : 'bg-accent'}" style:width="{Math.max(percent, percent > 0 ? 2 : 0)}%"></div>
                    </div>
                  {/if}
                  <p class="tabular text-xs {quota?.exhausted && !resetting ? 'text-warn-text' : 'text-fg-muted'}">
                    {#if resetting}保存时重置用量{:else}
                      {account.cycle ? '本期已用' : '已用'} {gigabytes(quota?.used ?? '0')}{quota?.limit_gb == null ? ' · 不限额' : ` / ${quota.limit_gb} GB`}{quota?.exhausted ? ' · 额度已用完' : ''}
                    {/if}
                  </p>
                {/if}
              </div>
            {/if}
          </li>
        {/each}
      </ul>
    {:else}
      <p class="text-[0.8667rem] text-fg-muted">暂无可分配节点。</p>
    {/if}
    {#snippet reloadButton()}<Button size="sm" onclick={reloadSection}>重新载入</Button>{/snippet}
    {#if conflict}
      <Alert tone="warn" actions={reloadButton}>这部分设置已在别处修改，未保存。请重新载入后再修改。</Alert>
    {:else if form.error}
      <Alert tone="danger" actions={form.status === 409 ? reloadButton : undefined}>{form.error}</Alert>
    {/if}
    <div class="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 border-t pt-3.5">
      <p class="text-xs text-fg-muted">撤销授权后，经过该节点的链路将停用。</p>
      <div class="ml-auto flex gap-2">
        {#if changed}<Button variant="ghost" onclick={() => reset(account)} disabled={form.busy}>取消</Button>{/if}
        <Button type="submit" variant="primary" loading={form.busy} disabled={!changed || locked}>{form.busy ? '处理中…' : '保存'}</Button>
      </div>
    </div>
  </form>
</Card>

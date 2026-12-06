<script lang="ts">
  import { untrack } from 'svelte';
  import { FormState } from '$lib/form.svelte';
  import { utc8Date, utc8DateTime } from '$lib/format';
  import { toast } from '$lib/toast.svelte';
  import type { Account, AccountSave } from '$lib/types';
  import Alert from '$ui/Alert.svelte';
  import Button from '$ui/Button.svelte';
  import Card from '$ui/Card.svelte';
  import { cycleBody, cycleDirty, cycleDraft, cycleFields, cycleLabel, today } from './account-logic';
  import CycleField from './CycleField.svelte';

  type Props = {
    /** Latest polled account. */
    account: Account;
    /** Another section is saving; one save at a time. */
    locked: boolean;
    /** Sends the body with the latest revision; resolves with that revision. */
    commit: (body: AccountSave) => Promise<number>;
    reload: () => Promise<void>;
    dirty?: boolean;
  };
  let { account, locked, commit, reload, dirty = $bindable(false) }: Props = $props();

  const form = new FormState(['cycle']);
  // `base` is the account as it was when the draft began.
  let base = $state.raw(untrack(() => account));
  let draft = $state(cycleDraft(untrack(() => account.cycle), today()));
  let conflict = $state(false);
  /** Revision of a save not yet reflected in `account`: the draft stays as sent until then. */
  let saved = $state<number | null>(null);
  const changed = $derived(cycleDirty(draft, base));
  $effect(() => {
    dirty = changed;
  });

  function reset(next: Account) {
    base = next;
    draft = cycleDraft(next.cycle, today());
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

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (cycleFields(account) !== cycleFields(base)) {
      conflict = true;
      return;
    }
    if (!(await form.run(async () => (saved = await commit(cycleBody(draft)))))) return;
    toast.ok('流量周期已更新');
  }
</script>

<Card title="流量周期" hint={cycleLabel(account.cycle)}>
  <form onsubmit={submit} class="flex flex-col gap-3.5" inert={form.busy || saved !== null} aria-busy={form.busy || saved !== null} novalidate>
    {#if account.cycle && account.cycle_start !== null && account.cycle_end !== null}
      <dl class="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 text-[0.8667rem]">
        <dt class="text-fg-muted">本期</dt>
        <dd class="tabular">{utc8Date(account.cycle_start)} 至 {utc8Date(account.cycle_end - 1)}</dd>
        <dt class="text-fg-muted">下次重置</dt>
        <dd class="tabular">{utc8DateTime(account.cycle_end)}</dd>
      </dl>
    {:else}
      <p class="text-[0.8667rem] text-fg-muted">未设置周期：已用流量只在「节点与额度」中手动重置时清零。</p>
    {/if}
    <CycleField bind:draft error={form.errors.cycle} />
    {#snippet reloadButton()}<Button size="sm" onclick={reloadSection}>重新载入</Button>{/snippet}
    {#if conflict}
      <Alert tone="warn" actions={reloadButton}>这部分设置已在别处修改，未保存。请重新载入后再修改。</Alert>
    {:else if form.error}
      <Alert tone="danger" actions={form.status === 409 ? reloadButton : undefined}>{form.error}</Alert>
    {/if}
    <div class="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 border-t pt-3.5">
      <p class="text-xs text-fg-muted">修改周期不会清零已用流量，下一次按新周期的重置日重置。时间均为 UTC+8。</p>
      <div class="ml-auto flex gap-2">
        {#if changed}<Button variant="ghost" onclick={() => reset(account)} disabled={form.busy}>取消</Button>{/if}
        <Button type="submit" variant="primary" loading={form.busy} disabled={!changed || locked}>{form.busy ? '处理中…' : '保存'}</Button>
      </div>
    </div>
  </form>
</Card>

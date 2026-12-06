<script lang="ts">
  import { untrack } from 'svelte';
  import { FormState } from '$lib/form.svelte';
  import { toast } from '$lib/toast.svelte';
  import type { Account, AccountSave } from '$lib/types';
  import Alert from '$ui/Alert.svelte';
  import Button from '$ui/Button.svelte';
  import Card from '$ui/Card.svelte';
  import Field from '$ui/Field.svelte';
  import Input from '$ui/Input.svelte';
  import { basicBody, basicDirty, basicDraft, basicFields } from './account-logic';
  import ExpiryField from './ExpiryField.svelte';
  import PasswordField from './PasswordField.svelte';

  type Props = {
    /** Latest polled account. */
    account: Account;
    /** Another section is saving; one save at a time. */
    locked: boolean;
    /** Sends the body with the latest revision; resolves with that revision. */
    commit: (body: AccountSave, draftRevision?: number) => Promise<number>;
    reload: () => Promise<void>;
    dirty?: boolean;
  };
  let { account, locked, commit, reload, dirty = $bindable(false) }: Props = $props();

  const form = new FormState(['username', 'password', 'note', 'expires_at', 'max_configs']);
  // `base` is the account as it was when the draft began.
  let base = $state.raw(untrack(() => account));
  let draft = $state(basicDraft(untrack(() => account)));
  let showPassword = $state(false);
  let conflict = $state(false);
  /** Revision of a save not yet reflected in `account`: the draft stays as sent until then. */
  let saved = $state<number | null>(null);
  const changed = $derived(basicDirty(draft, base));
  $effect(() => {
    dirty = changed;
  });

  function reset(next: Account) {
    base = next;
    draft = basicDraft(next);
    showPassword = false;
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
    if (basicFields(account) !== basicFields(base)) {
      conflict = true;
      return;
    }
    // Passwords are absent from the list, so a newer revision cannot safely rebase a password draft.
    if (!(await form.run(async () => (saved = await commit(basicBody(draft, base), draft.password ? base.revision : undefined))))) return;
    toast.ok('子账户已更新');
  }
</script>

<Card title="基本信息">
  <form onsubmit={submit} class="flex flex-col gap-3.5" inert={form.busy || saved !== null} aria-busy={form.busy || saved !== null} novalidate>
    <Field label="用户名" hint="1-32 位字母、数字或 _ . @ -" error={form.errors.username}>
      {#snippet children({ id, invalid })}
        <Input {id} {invalid} required maxlength={32} bind:value={draft.username} autocomplete="off" spellcheck={false} autocapitalize="off" />
      {/snippet}
    </Field>
    <Field label="备注" optional hint="最长 64 个字符，只有管理员可见" error={form.errors.note}>
      {#snippet children({ id, invalid })}
        <Input {id} {invalid} maxlength={64} bind:value={draft.note} autocomplete="off" />
      {/snippet}
    </Field>
    <PasswordField bind:value={draft.password} bind:show={showPassword} label="重置密码" hint="留空时保留当前密码" error={form.errors.password} />
    <ExpiryField bind:value={draft.expiry} error={form.errors.expires_at} />
    <Field label="配置数量上限" hint="C 和 E 合计，留空为不限" error={form.errors.max_configs}>
      {#snippet children({ id, invalid })}
        <div class="flex items-center gap-2">
          <div class="w-32 shrink-0">
            <Input {id} {invalid} inputmode="numeric" pattern="[0-9]+" maxlength={7} bind:value={draft.max_configs} placeholder="不限" class="tabular" />
          </div>
          <span class="text-[0.8667rem] text-fg-muted">当前已用 <span class="tabular">{account.config_count}</span> 个</span>
        </div>
      {/snippet}
    </Field>
    {#snippet reloadButton()}<Button size="sm" onclick={reloadSection}>重新载入</Button>{/snippet}
    {#if conflict}
      <Alert tone="warn" actions={reloadButton}>这部分设置已在别处修改，未保存。请重新载入后再修改。</Alert>
    {:else if form.error}
      <Alert tone="danger" actions={form.status === 409 ? reloadButton : undefined}>{form.error}</Alert>
    {/if}
    <div class="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 border-t pt-3.5">
      <p class="text-xs text-fg-muted">修改用户名或重置密码后，该账户需要重新登录。</p>
      <div class="ml-auto flex gap-2">
        {#if changed}<Button variant="ghost" onclick={() => reset(account)} disabled={form.busy}>取消</Button>{/if}
        <Button type="submit" variant="primary" loading={form.busy} disabled={!changed || !draft.username.trim() || locked}>
          {form.busy ? '处理中…' : '保存'}
        </Button>
      </div>
    </div>
  </form>
</Card>

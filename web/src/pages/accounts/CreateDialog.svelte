<script lang="ts">
  import { post } from '$lib/api';
  import { FormState } from '$lib/form.svelte';
  import { MODE_LABEL } from '$lib/status';
  import { toast } from '$lib/toast.svelte';
  import type { AccountNode } from '$lib/types';
  import Field from '$ui/Field.svelte';
  import FormDialog from '$ui/FormDialog.svelte';
  import Input from '$ui/Input.svelte';
  import { createBody, cycleDraft, today, type CreateDraft } from './account-logic';
  import CycleField from './CycleField.svelte';
  import ExpiryField from './ExpiryField.svelte';
  import PasswordField from './PasswordField.svelte';

  type Props = { open?: boolean; nodes: AccountNode[]; oncreated: (id: number) => void };
  let { open = $bindable(false), nodes, oncreated }: Props = $props();

  const form = new FormState(['username', 'password', 'note', 'expires_at', 'cycle', 'node_ids']);
  const blank = (): CreateDraft => ({ username: '', password: '', note: '', expiry: '', cycle: cycleDraft(null, today()), node_ids: [] });
  let draft = $state(blank());
  let showPassword = $state(false);
  const dirty = $derived(!!draft.username || !!draft.password || !!draft.note || !!draft.expiry || !!draft.cycle.unit || draft.node_ids.length > 0);

  // Every opening starts empty.
  $effect(() => {
    if (!open) return;
    draft = blank();
    showPassword = false;
    form.clear();
  });

  function grant(id: number, enabled: boolean) {
    draft.node_ids = enabled ? [...draft.node_ids, id] : draft.node_ids.filter((n) => n !== id);
  }

  async function save() {
    let id = 0;
    if (await form.run(async () => (id = (await post<{ id: number }>('accounts', createBody(draft))).id))) {
      open = false;
      draft.password = '';
      toast.ok('子账户已创建');
      oncreated(id);
    }
  }
</script>

<FormDialog bind:open title="新建子账户" description="流量额度、隐藏地址和配置数量上限在创建后的详情页设置。" {form} {dirty}
  submitDisabled={!draft.username.trim() || !draft.password} onsubmit={save} onclose={() => (draft.password = '')}>
  <Field label="用户名" hint="1-32 位字母、数字或 _ . @ -" error={form.errors.username}>
    {#snippet children({ id, invalid })}
      <Input {id} {invalid} required maxlength={32} bind:value={draft.username} autocomplete="off" spellcheck={false} autocapitalize="off" />
    {/snippet}
  </Field>
  <PasswordField bind:value={draft.password} bind:show={showPassword} label="密码" hint="8–128 位" required error={form.errors.password} />
  <Field label="备注" optional hint="最长 64 个字符，只有管理员可见" error={form.errors.note}>
    {#snippet children({ id, invalid })}
      <Input {id} {invalid} maxlength={64} bind:value={draft.note} autocomplete="off" />
    {/snippet}
  </Field>
  <ExpiryField bind:value={draft.expiry} error={form.errors.expires_at} />
  <CycleField bind:draft={draft.cycle} error={form.errors.cycle} />
  <fieldset class="min-w-0 rounded-md border p-2.5">
    <legend class="px-1 text-sm font-medium">可使用的节点</legend>
    {#if form.errors.node_ids}<p class="text-xs text-danger-text">{form.errors.node_ids}</p>{/if}
    {#if nodes.length}
      <div class="max-h-60 divide-y overflow-y-auto">
        {#each nodes as node (node.id)}
          <label class="flex cursor-pointer flex-wrap items-center gap-x-2 gap-y-0.5 py-2 text-sm">
            <input type="checkbox" class="size-3.5 shrink-0 rounded-[4px] accent-(--accent)" checked={draft.node_ids.includes(node.id)}
              onchange={(event) => grant(node.id, event.currentTarget.checked)} />
            <span class="min-w-0 flex-1 break-all">{node.name}</span>
            <span class="text-xs text-fg-muted">{MODE_LABEL[node.mode]} · {node.addr}</span>
          </label>
        {/each}
      </div>
    {:else}
      <p class="text-xs text-fg-muted">暂无可分配节点。</p>
    {/if}
  </fieldset>
</FormDialog>

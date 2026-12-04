<script lang="ts">
  import Button from '$ui/Button.svelte';
  import CopyButton from '$ui/CopyButton.svelte';
  import Field from '$ui/Field.svelte';
  import Input from '$ui/Input.svelte';
  import { randomPassword } from './account-logic';

  type Props = { value: string; show?: boolean; label: string; hint: string; required?: boolean; error?: string };
  let { value = $bindable(), show = $bindable(false), label, hint, required = false, error }: Props = $props();
</script>

<Field {label} {hint} {error}>
  {#snippet children({ id, invalid })}
    <div class="flex flex-wrap gap-1.5">
      <Input {id} {invalid} type={show ? 'text' : 'password'} {required} minlength={8} maxlength={128}
        bind:value autocomplete="new-password" class="flex-1 basis-48" />
      <Button size="sm" onclick={() => ((value = randomPassword()), (show = true))}>生成</Button>
      <Button size="sm" onclick={() => (show = !show)} disabled={!value}>{show ? '隐藏' : '显示'}</Button>
      {#if value}<CopyButton text={value} label="复制密码" />{/if}
    </div>
  {/snippet}
</Field>

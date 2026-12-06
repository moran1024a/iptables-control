<script lang="ts">
  import Button from '$ui/Button.svelte';
  import Field from '$ui/Field.svelte';
  import Input from '$ui/Input.svelte';
  import { EXTENSIONS, extend } from './account-logic';

  let { value = $bindable(), error }: { value: string; error?: string } = $props();
</script>

<Field label="到期时间" hint="按 UTC+8 时间。留空长期有效；到期后暂停登录、订阅和转发，数据保留，续期后自动恢复。" {error}>
  {#snippet children({ id, invalid })}
    <Input {id} {invalid} type="datetime-local" step="1" bind:value />
    <div class="flex flex-wrap gap-1.5">
      {#each EXTENSIONS as extension (extension.label)}
        <Button size="xs" onclick={() => (value = extend(value, Date.now() / 1000, extension))}>{extension.label}</Button>
      {/each}
      <Button size="xs" variant="ghost" onclick={() => (value = '')} disabled={!value}>长期有效</Button>
    </div>
  {/snippet}
</Field>

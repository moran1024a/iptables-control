<script lang="ts">
  import Field from '$ui/Field.svelte';
  import Input from '$ui/Input.svelte';
  import Select from '$ui/Select.svelte';
  import { CYCLE_UNITS, CYCLE_WORD, type CycleDraft } from './account-logic';

  let { draft = $bindable(), error }: { draft: CycleDraft; error?: string } = $props();
</script>

<Field label="流量重置周期" hint="重置日从所选日期按周期推算，例如按月、所选日期为 15 日，则每月 15 日 00:00（UTC+8）重置，各节点的已用流量从零开始计算。" {error}>
  {#snippet children({ id, invalid })}
    <div class="flex flex-wrap items-center gap-x-2 gap-y-1.5 text-[0.8667rem] text-fg-muted">
      <Select {id} {invalid} bind:value={draft.unit} options={CYCLE_UNITS} class="w-24" />
      {#if draft.unit}
        <span class="flex items-center gap-2 whitespace-nowrap">
          每<span class="w-16"><Input aria-label="重置间隔" {invalid} inputmode="numeric" pattern="[0-9]+" maxlength={3} bind:value={draft.count} class="tabular" /></span>{CYCLE_WORD[draft.unit]}
        </span>
        <span class="flex items-center gap-2 whitespace-nowrap">
          按<span class="w-40"><Input aria-label="周期对齐日期" {invalid} type="date" min="2000-01-01" max="9999-12-31" bind:value={draft.anchor} /></span>推算
        </span>
      {/if}
    </div>
  {/snippet}
</Field>

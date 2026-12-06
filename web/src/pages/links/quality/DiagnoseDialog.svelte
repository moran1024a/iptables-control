<script lang="ts">
  // One-off TCP latency test along a configuration's path. Runs when opened; closing drops the request and the result.
  import { untrack } from 'svelte';
  import { ApiError, errorMessage, post } from '$lib/api';
  import { clock } from '$lib/format';
  import type { Diagnosis } from '$lib/types';
  import Alert from '$ui/Alert.svelte';
  import Button from '$ui/Button.svelte';
  import Dialog from '$ui/Dialog.svelte';
  import Spinner from '$ui/Spinner.svelte';
  import Tooltip from '$ui/Tooltip.svelte';
  import { chain, latency } from './diagnosis';

  type Props = { open?: boolean; linkId: number; configuration: number; name: string };
  let { open = $bindable(false), linkId, configuration, name }: Props = $props();

  let busy = $state(false);
  let error = $state('');
  let result = $state<Diagnosis | null>(null);
  let controller: AbortController | undefined;

  const view = $derived(result ? chain(result) : null);

  async function run() {
    controller?.abort();
    const current = (controller = new AbortController());
    busy = true;
    error = '';
    result = null;
    try {
      // The server may take up to ~15 s.
      const reply = await post<Diagnosis>(`topologies/${linkId}/diagnose`, { configuration }, { timeout: 25000, signal: current.signal });
      if (controller === current) result = reply;
    } catch (err) {
      if (controller !== current) return;
      error = err instanceof ApiError && err.status === 0 && err.message.startsWith('请求超时') ? '诊断超时，请重试' : errorMessage(err);
    } finally {
      if (controller === current) busy = false;
    }
  }

  $effect(() => {
    if (!open) return;
    untrack(run);
    return () => {
      controller?.abort();
      controller = undefined;
    };
  });
</script>

<Dialog bind:open title="链路诊断" description="{name} · 从入口逐跳测量到目标的 TCP 连接延迟，结果不保存" size="lg">
  {#if busy}
    <div class="flex items-center justify-center gap-2 py-10 text-[0.8667rem] text-fg-muted" role="status"><Spinner />正在诊断，最长约 15 秒…</div>
  {:else if error}
    <Alert tone="danger" title="诊断失败">{error}</Alert>
  {:else if result && view}
    <div class="flex flex-col gap-3">
      <div class="flex flex-wrap items-center gap-x-1.5 gap-y-2 rounded-lg border bg-surface-2 px-3 py-3 text-[0.8667rem]" aria-label="诊断路径" role="group">
        {#each view.items as item, index (index)}
          {#if item.kind === 'node'}
            <span class="inline-flex min-w-0 items-center gap-1.5 rounded-md border bg-surface px-2 py-0.5 font-medium shadow-sm">
              <span class="truncate">{item.name}</span>
              {#if item.passive}<span class="shrink-0 text-xs font-normal text-fg-subtle">被动</span>{/if}
            </span>
          {:else if item.status !== 'ok'}
            <Tooltip text={item.error}>
              <!-- svelte-ignore a11y_no_noninteractive_tabindex: keyboard users reach the reason through the tooltip -->
              <span
                tabindex="0"
                class="tabular inline-flex items-center gap-1 rounded-sm text-xs {item.status === 'failed' ? 'font-medium text-danger-text' : 'text-fg-subtle'}"
              >
                <span class="w-3 border-t border-dashed border-current" aria-hidden="true"></span>{item.label}<span
                  class="w-3 border-t border-dashed border-current"
                  aria-hidden="true"
                ></span>
              </span>
            </Tooltip>
          {:else}
            <span class="tabular inline-flex items-center gap-1 text-xs text-fg-muted">
              <span class="h-px w-3 bg-current" aria-hidden="true"></span>{item.label}<span class="h-px w-3 bg-current" aria-hidden="true"></span>
            </span>
          {/if}
        {/each}
      </div>
      {#if view.failures.length}
        <ul class="flex flex-col gap-0.5 text-xs leading-relaxed text-danger-text">
          {#each view.failures as failure, index (index)}
            <li class="break-words">{failure.from} → {failure.to}：{failure.error}</li>
          {/each}
        </ul>
      {/if}
      <div class="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 border-t pt-3">
        <p class="text-[0.8667rem]">
          全段：<span class="tabular font-semibold {result.total.rtt == null ? 'text-danger-text' : ''}">{latency(result.total.rtt)}</span>
          {#if result.total.rtt == null && result.total.error}<span class="text-xs text-fg-muted">（{result.total.error}）</span>{/if}
        </p>
        <p class="tabular text-xs text-fg-muted">完成于 {clock(result.at)}</p>
      </div>
    </div>
  {/if}
  {#snippet footer()}
    <Button onclick={() => (open = false)}>关闭</Button>
    <Button variant="primary" loading={busy} onclick={run}>重新诊断</Button>
  {/snippet}
</Dialog>

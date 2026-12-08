<script lang="ts">
  // The configurations of a link: entry and target, the path in use, the entry address and the state.
  import ArrowRight from '@lucide/svelte/icons/arrow-right';
  import { href } from '$lib/router.svelte';
  import { entryStyles } from '$lib/topology/colors';
  import type { Catalog } from '$lib/topology/model';
  import { configLabel, pathSummary } from '$lib/topology/runtime';
  import type { Topology } from '$lib/types';
  import CopyButton from '$ui/CopyButton.svelte';
  import LinkStateBadge from '$ui/LinkStateBadge.svelte';

  let { link, cat }: { link: Topology; cat: Catalog } = $props();

  const design = $derived(link.view_graph ?? link.graph);
  const styles = $derived(entryStyles(design));
  const counts = $derived({
    entries: design.vertices.filter((v) => v.kind === 'entry' && !v.runtime_only).length,
    targets: design.vertices.filter((v) => v.kind === 'target' && !v.runtime_only).length,
  });
  const failoverText = (c: Topology['configurations'][number]) => ('message' in c.failover ? c.failover : null);
</script>

<section class="rounded-lg border bg-surface shadow-sm" aria-label="路径状态">
  <header class="flex flex-wrap items-center gap-x-3 gap-y-1 border-b px-4 py-2.5">
    <h2 class="text-[0.8667rem] font-semibold">路径状态</h2>
    <span class="text-xs text-fg-muted">{counts.entries} 个入口 · {counts.targets} 个目标</span>
    <span class="flex-1"></span>
    <a href={href('configs')} class="inline-flex items-center gap-1 text-xs font-medium text-accent-text hover:underline">
      查看配置 · {link.configurations.length}<ArrowRight class="size-3.5" />
    </a>
  </header>
  {#if !link.configurations.length}
    <p class="px-4 py-6 text-center text-[0.8667rem] text-fg-muted">还没有配置。入口连通到目标并保存后，每对入口和目标生成一项配置。</p>
  {:else}
    <ul class="divide-y">
      {#each link.configurations as c (c.id)}
        {@const label = configLabel(c, design, cat)}
        {@const path = pathSummary(c.active_path, design, cat)}
        {@const next = c.pending_path.length > 1 && c.pending_path.join('/') !== c.active_path.join('/') ? pathSummary(c.pending_path, design, cat) : null}
        {@const style = styles.get(c.entry)}
        {@const failover = failoverText(c)}
        <li class="grid grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-x-2.5 gap-y-0.5 px-4 py-2.5 text-[0.8667rem] lg:grid-cols-[auto_minmax(0,1.1fr)_minmax(0,1.4fr)_auto_auto] lg:items-center">
          <span class="tabular mt-0.5 flex size-5 items-center justify-center rounded-full text-2xs font-bold text-white lg:mt-0" style:background={style?.color ?? 'var(--idle)'}>
            {style?.ordinal ?? ''}
          </span>
          <div class="min-w-0">
            <p class="truncate font-medium">
              {label.entry} <span class="text-fg-subtle">→</span>
              {label.target}{#if label.address}<span class="font-normal text-fg-muted"> · {label.address}</span>{/if}
            </p>
            <p class="truncate text-xs text-fg-muted">{c.code} · {c.name}</p>
          </div>
          <div class="col-start-2 min-w-0 lg:col-start-3">
            <p class="truncate {c.active_path.length ? '' : 'text-fg-muted'}" title={path.full}>
              {#if c.active_path.length > 1}<span class="mr-1 text-xs text-fg-muted">经</span>{/if}{path.text}
            </p>
            {#if next}<p class="truncate text-xs text-warn-text" title={next.full}>正在切换到：{next.text}</p>{/if}
            {#if c.error}
              <p class="text-xs break-words text-danger-text">{c.error}</p>
            {:else if failover}
              <p class="text-xs break-words {failover.phase === 'done' ? 'text-fg-muted' : 'text-warn-text'}">
                自动灾备：{failover.message}{failover.phase === 'paused' ? '（重试同步、切换线路或重新开关自动灾备可恢复）' : ''}
              </p>
            {/if}
          </div>
          <div class="col-start-2 flex min-w-0 items-center gap-1 lg:col-start-4">
            {#if c.tunnel}
              <span class="shrink-0 rounded-sm border px-1 text-2xs leading-4 font-medium text-fg-muted" title="入口经节点的隧道转发，不占用入口端口">隧道</span>
            {/if}
            {#if c.connection}
              <code class="truncate text-xs text-fg-muted" title={c.tunnel ? '隧道连接地址' : '入口地址'}>{c.connection.host}:{c.connection.port}</code>
              <CopyButton text={c.connection.uri} size="xs" />
            {:else if c.port}
              <code class="text-xs text-fg-muted" title="入口端口">:{c.port}</code>
            {/if}
          </div>
          <div class="col-start-3 row-start-1 justify-self-end lg:col-start-5"><LinkStateBadge state={c.state} /></div>
        </li>
      {/each}
    </ul>
  {/if}
</section>

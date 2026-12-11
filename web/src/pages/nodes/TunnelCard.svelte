<script lang="ts">
  // Xray tunnel entry of an active node (admin only): a CDN pulls from it, links can switch their entry to it.
  import KeyRound from '@lucide/svelte/icons/key-round';
  import Pencil from '@lucide/svelte/icons/pencil';
  import PowerOff from '@lucide/svelte/icons/power-off';
  import { del, errorMessage, post } from '$lib/api';
  import { confirm } from '$lib/confirm.svelte';
  import { dateTime } from '$lib/format';
  import { toast } from '$lib/toast.svelte';
  import { AUTO, type NodeDetail, type NodeTunnel } from '$lib/types';
  import Alert from '$ui/Alert.svelte';
  import Badge from '$ui/Badge.svelte';
  import Button from '$ui/Button.svelte';
  import Card from '$ui/Card.svelte';
  import Menu, { type MenuItem } from '$ui/Menu.svelte';
  import { hostPort } from '../configs/model';
  import { certExpiry, TUNNEL_PROTOCOLS, TUNNEL_TRANSPORTS, tunnelLabel, tunnelState } from './node-logic';
  import TunnelDialog from './TunnelDialog.svelte';

  type Props = { detail: NodeDetail; onchange: () => void };
  let { detail, onchange }: Props = $props();

  const node = $derived(detail.node);
  const tunnel = $derived(detail.tunnel);
  const on = $derived(tunnel.enabled ? tunnel : null);
  const egress = $derived.by(() => {
    if (!on || on.settings.egress === AUTO) return '自动出口';
    const address = node.addresses.find((a) => a.id === on.settings.egress);
    return address ? address.host + (address.name ? ` · ${address.name}` : '') : on.settings.egress;
  });

  /** XHTTP settings changed from Xray's defaults, xmux ones counted one by one. */
  const xhttpChanged = $derived.by(() => {
    const { mode: _, xmux, ...rest } = on?.settings.xhttp ?? {};
    return Object.keys(rest).length + Object.keys(xmux ?? {}).length;
  });

  let open = $state(false);
  let busy = $state<'' | 'rotate' | 'disable'>('');
  /** The server's refusal to disable, naming the links that still use the tunnel. */
  let refusal = $state('');

  function saved(_: NodeTunnel) {
    refusal = '';
    onchange();
  }

  async function rotate() {
    if (busy) return;
    const ok = await confirm({
      title: '重置凭据',
      body: `将为经过「${node.name}」隧道的所有链路生成新的连接凭据，旧的分享链接随即失效。客户端需要更新订阅后才能继续连接。`,
      confirmLabel: '重置',
      danger: true,
    });
    if (!ok) return;
    busy = 'rotate';
    try {
      await post<NodeTunnel>(`nodes/${node.id}/tunnel/rotate`);
      toast.ok('已重置凭据，请让客户端更新订阅');
      onchange();
    } catch (err) {
      toast.error(errorMessage(err));
    } finally {
      busy = '';
    }
  }

  async function disable() {
    if (busy) return;
    const ok = await confirm({
      title: '停用隧道转发',
      body: `节点「${node.name}」将停止并卸载 Xray。仍在使用隧道转发的链路需要先改为内核转发。`,
      confirmLabel: '停用',
      danger: true,
    });
    if (!ok) return;
    busy = 'disable';
    refusal = '';
    try {
      await del(`nodes/${node.id}/tunnel`);
      toast.ok('已停用隧道转发');
      onchange();
    } catch (err) {
      refusal = errorMessage(err);
    } finally {
      busy = '';
    }
  }

  const menu = $derived<MenuItem[]>([
    { label: '重置凭据', icon: KeyRound, onselect: rotate, disabled: !!busy },
    'separator',
    { label: '停用', icon: PowerOff, onselect: disable, danger: true, disabled: !!busy },
  ]);
</script>

<Card title="隧道转发" hint={on ? `${tunnelLabel(TUNNEL_PROTOCOLS, on.settings.protocol)} + ${tunnelLabel(TUNNEL_TRANSPORTS, on.settings.transport)}` : undefined}>
  {#snippet actions()}
    {#if on}
      <Button size="sm" onclick={() => (open = true)} disabled={!!busy}><Pencil />编辑</Button>
      <Menu items={menu} label="隧道转发的更多操作" />
    {/if}
  {/snippet}

  {#if !on}
    <div class="flex flex-col items-start gap-3 text-[0.8667rem]">
      <p class="leading-relaxed text-fg-muted">
        在节点上运行 Xray，作为 CDN 回源的入口。启用后，入口在此节点的链路可以改用隧道转发：客户端通过 CDN 的域名连接，由 Xray 转发到下一跳。
      </p>
      <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
        <Button size="sm" variant="primary" disabled={!tunnel.supported || node.status === 'deleting'} onclick={() => (open = true)}>启用隧道转发</Button>
        {#if !tunnel.supported}<span class="text-xs text-fg-muted">需要先更新 Agent</span>{/if}
      </div>
    </div>
  {:else}
    {@const s = on.settings}
    {@const phase = tunnelState(on.status)}
    <div class="flex flex-col gap-3">
      <div class="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-fg-muted">
        <Badge tone={phase.tone} dot pulse={on.status.state === 'installing'}>{phase.label}</Badge>
        {#if on.status.state}
          <span class={on.status.current ? '' : 'text-warn-text'}>{on.status.current ? '已应用最新设置' : '最新设置尚未生效'}</span>
        {/if}
        {#if on.status.version}<span>Xray {on.status.version}</span>{/if}
        {#if on.status.at}<span class="tabular">{dateTime(on.status.at)}</span>{/if}
      </div>
      {#if on.status.error}<Alert tone="danger">{on.status.error}</Alert>{/if}
      {#each on.warnings as warning (warning)}<Alert tone="warn">{warning}</Alert>{/each}
      {#if refusal}<Alert tone="danger">{refusal}</Alert>{/if}
      <dl class="kv">
        <dt>CDN 回源</dt>
        <dd>{s.origin === 'https' ? `HTTPS · ${s.cert === 'pem' ? '粘贴的证书' : '自签证书'}` : 'HTTP'}</dd>
        <dt>监听</dt>
        <dd class="break-all">{#if s.listen}<code class="font-mono">{hostPort(s.listen, s.port)}</code>{:else}全部地址 · 端口 <code class="font-mono">{s.port}</code>{/if}</dd>
        <dt>{s.transport === 'grpc' ? 'serviceName' : '路径'}</dt>
        <dd class="font-mono break-all">{s.path}</dd>
        {#if s.transport === 'xhttp'}
          <dt>XHTTP</dt>
          <dd>{s.xhttp.mode ?? 'auto'} 模式 · {xhttpChanged ? `${xhttpChanged} 项参数已调整` : '参数均为默认值'}</dd>
        {/if}
        <dt>出口</dt>
        <dd>{egress}</dd>
        <dt>客户端连接</dt>
        <dd><code class="font-mono break-all">{hostPort(s.domain, s.client_port)}</code> · {s.client_tls ? 'TLS' : '不加密'}</dd>
        {#if s.client_tls && s.sni}<dt>SNI</dt><dd class="font-mono break-all">{s.sni}</dd>{/if}
        {#if s.transport !== 'grpc' && s.host}<dt>Host</dt><dd class="font-mono break-all">{s.host}</dd>{/if}
        {#if on.status.cert_domain || on.status.cert_expires}
          <dt>证书</dt>
          <dd>{on.status.cert_domain || '-'}{#if on.status.cert_expires}<span class="text-fg-muted"> · 到期 {certExpiry(on.status.cert_expires)}</span>{/if}</dd>
        {/if}
        <dt>使用中的链路</dt>
        <dd>{on.users.join('、') || '暂无'}</dd>
      </dl>
    </div>
  {/if}
</Card>

<TunnelDialog bind:open {node} settings={on?.settings ?? null} xhttp={tunnel.xhttp} onsaved={saved} />

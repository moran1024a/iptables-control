<script lang="ts">
  import { tick, untrack } from 'svelte';
  import { post } from '$lib/api';
  import { FormState, snapshot } from '$lib/form.svelte';
  import { toast } from '$lib/toast.svelte';
  import { AUTO, type NodeDetail, type NodeTunnel, type TunnelSettings } from '$lib/types';
  import Disclosure from '$ui/Disclosure.svelte';
  import Field from '$ui/Field.svelte';
  import FormDialog from '$ui/FormDialog.svelte';
  import Input from '$ui/Input.svelte';
  import Select from '$ui/Select.svelte';
  import Switch from '$ui/Switch.svelte';
  import Textarea from '$ui/Textarea.svelte';
  import { LISTEN_CUSTOM, listenChoices, TUNNEL_PROTOCOLS, TUNNEL_TRANSPORTS, tunnelBody, tunnelDraft, tunnelErrors, type TunnelDraft } from './node-logic';

  type Props = {
    open?: boolean;
    node: NodeDetail['node'];
    /** The saved settings when editing; null enables a new tunnel. */
    settings: TunnelSettings | null;
    onsaved: (tunnel: NodeTunnel) => void;
  };
  let { open = $bindable(false), node, settings, onsaved }: Props = $props();

  const ADVANCED = ['listen', 'port', 'path', 'egress', 'sni', 'host'];
  const form = new FormState(['protocol', 'transport', 'origin', 'cert', 'cert_pem', 'key_pem', 'domain', 'client_port', 'client_tls', ...ADVANCED]);

  let v = $state<TunnelDraft>(tunnelDraft({ addr: '', addresses: [] }));
  let initial = $state('');
  let advancedOpen = $state(false);

  // Start from the saved settings each time the dialog opens; a background refresh must not reset typed input.
  $effect(() => {
    if (!open) return;
    untrack(() => {
      v = tunnelDraft(node, settings);
      initial = snapshot(v);
      advancedOpen = false;
      form.clear();
    });
  });

  const keepKey = $derived(!!settings && settings.cert === 'pem' && settings.has_key);
  const grpc = $derived(v.transport === 'grpc');
  const domain = $derived(v.domain.trim() || node.addr);
  const listenOptions = $derived(listenChoices(node));
  const egressOptions = $derived([
    { value: AUTO, label: '自动出口' },
    ...node.addresses.map((a) => ({ value: a.id, label: a.host + (a.name ? ` · ${a.name}` : a.primary ? ' · 主 IP' : '') })),
    ...(v.egress !== AUTO && !node.addresses.some((a) => a.id === v.egress) ? [{ value: v.egress, label: '已删除的地址' }] : []),
  ]);

  async function reveal() {
    if (ADVANCED.some((field) => form.errors[field])) advancedOpen = true;
    await tick();
    const first = document.querySelector<HTMLElement>('[data-tunnel-form] [aria-invalid="true"], [data-tunnel-form] [role="alert"]');
    first?.scrollIntoView({ block: 'center' });
    if (first?.matches('input, select, textarea')) first.focus({ preventScroll: true });
  }

  async function submit() {
    const errors = tunnelErrors(v, keepKey);
    if (Object.keys(errors).length) {
      form.clear();
      form.errors = errors;
      await reveal();
      return;
    }
    let result: NodeTunnel | null = null;
    const ok = await form.run(async () => {
      result = await post<NodeTunnel>(`nodes/${node.id}/tunnel`, tunnelBody(v, settings));
    });
    if (!ok || !result) {
      await reveal();
      return;
    }
    open = false;
    toast.ok(settings ? '已保存，节点会自动更新 Xray 配置' : '已启用隧道转发，节点会自动安装 Xray');
    onsaved(result);
  }
</script>

<FormDialog bind:open title={settings ? '编辑隧道转发' : '启用隧道转发'} size="lg" {form} dirty={snapshot(v) !== initial} submitLabel={settings ? '保存' : '启用'} onsubmit={submit}>
  <div class="flex flex-col gap-5" data-tunnel-form>
    <div class="grid gap-x-4 gap-y-3 sm:grid-cols-2">
      <Field label="协议" error={form.errors.protocol}>
        {#snippet children({ id, invalid })}
          <Select {id} {invalid} bind:value={v.protocol} options={[...TUNNEL_PROTOCOLS]} class="w-full" />
        {/snippet}
      </Field>
      <Field label="传输方式" error={form.errors.transport}>
        {#snippet children({ id, invalid })}
          <Select {id} {invalid} bind:value={v.transport} options={[...TUNNEL_TRANSPORTS]} class="w-full" />
        {/snippet}
      </Field>
      <Field label="CDN 回源" error={form.errors.origin} hint={v.origin === 'http' ? 'CDN 用 HTTP 连接节点，这一段不加密。' : 'CDN 用 HTTPS 连接节点，节点需要证书。'}>
        {#snippet children({ id, invalid })}
          <Select
            {id}
            {invalid}
            bind:value={v.origin}
            options={[
              { value: 'http', label: 'HTTP 回源' },
              { value: 'https', label: 'HTTPS 回源' },
            ]}
            class="w-full"
          />
        {/snippet}
      </Field>
      {#if v.origin === 'https'}
        <Field label="证书" error={form.errors.cert} hint={v.cert === 'self' ? 'CDN 回源时需要关闭证书校验。' : '例如 CDN 提供的源站证书。'}>
          {#snippet children({ id, invalid })}
            <Select
              {id}
              {invalid}
              bind:value={v.cert}
              options={[
                { value: 'self', label: '自签证书' },
                { value: 'pem', label: '粘贴证书' },
              ]}
              class="w-full"
            />
          {/snippet}
        </Field>
        {#if v.cert === 'pem'}
          <Field label="证书链（PEM）" error={form.errors.cert_pem} class="sm:col-span-2">
            {#snippet children({ id, invalid })}
              <Textarea {id} {invalid} mono bind:value={v.cert_pem} rows={4} spellcheck={false} placeholder="-----BEGIN CERTIFICATE-----" />
            {/snippet}
          </Field>
          <Field label="私钥（PEM）" error={form.errors.key_pem} hint={keepKey ? '已保存私钥，留空保留原私钥。私钥保存后不再显示。' : '私钥保存后不再显示。'} class="sm:col-span-2">
            {#snippet children({ id, invalid })}
              <Textarea {id} {invalid} mono bind:value={v.key_pem} rows={4} spellcheck={false} autocomplete="off" placeholder={keepKey ? '留空保留已保存的私钥' : '-----BEGIN PRIVATE KEY-----'} />
            {/snippet}
          </Field>
        {/if}
      {/if}
    </div>

    <section class="flex flex-col gap-3">
      <div>
        <h3 class="text-[0.8667rem] font-medium">客户端连接</h3>
        <p class="mt-0.5 text-xs text-fg-muted">写入分享链接和订阅，通常填 CDN 上的域名。</p>
      </div>
      <div class="grid gap-x-4 gap-y-3 sm:grid-cols-[minmax(0,1fr)_8rem]">
        <Field label="域名或 IP" error={form.errors.domain} hint="留空使用节点主 IP。">
          {#snippet children({ id, invalid })}
            <Input {id} {invalid} mono bind:value={v.domain} placeholder={node.addr} autocomplete="off" spellcheck={false} />
          {/snippet}
        </Field>
        <Field label="端口" error={form.errors.client_port}>
          {#snippet children({ id, invalid })}
            <Input {id} {invalid} bind:value={v.client_port} inputmode="numeric" maxlength={5} placeholder="443" autocomplete="off" class="tabular" />
          {/snippet}
        </Field>
        <Field label="客户端 TLS" error={form.errors.client_tls} class="sm:col-span-2">
          {#snippet children({ id })}
            <div class="flex h-8 items-center gap-2 text-sm">
              <Switch {id} bind:checked={v.client_tls} />
              <span class="text-fg-muted">{v.client_tls ? '开启：客户端用 TLS 连接 CDN（默认）' : '关闭：客户端用明文连接 CDN'}</span>
            </div>
          {/snippet}
        </Field>
      </div>
    </section>

    <Disclosure title="高级设置" hint="可以填写，不填自动生成" bind:open={advancedOpen} card={false} class="-mx-4 border-t">
      <div class="grid gap-x-4 gap-y-3 px-4 sm:grid-cols-2">
        <Field label="监听地址" error={form.errors.listen}>
          {#snippet children({ id, invalid })}
            <Select {id} {invalid} bind:value={v.listen} options={listenOptions} class="w-full" />
          {/snippet}
        </Field>
        {#if v.listen === LISTEN_CUSTOM}
          <Field label="监听 IP" hint="节点本机的 IPv4 或 IPv6 地址。">
            {#snippet children({ id, invalid })}
              <Input {id} invalid={invalid || !!form.errors.listen} mono bind:value={v.listen_custom} placeholder="2001:db8::1" autocomplete="off" spellcheck={false} />
            {/snippet}
          </Field>
        {/if}
        <Field label="监听端口" error={form.errors.port} hint="留空在允许端口 {node.ports} 内随机分配。如需 443 等端口，请先在节点设置中把它加入允许端口。" class={v.listen === LISTEN_CUSTOM ? 'sm:col-span-2' : ''}>
          {#snippet children({ id, invalid })}
            <Input {id} {invalid} bind:value={v.port} inputmode="numeric" maxlength={5} placeholder="随机" autocomplete="off" class="tabular" />
          {/snippet}
        </Field>
        <Field label={grpc ? 'gRPC serviceName' : '路径'} error={form.errors.path} hint={grpc ? '留空随机生成。' : '以 / 开头，留空随机生成。'}>
          {#snippet children({ id, invalid })}
            <Input {id} {invalid} mono bind:value={v.path} placeholder="随机生成" autocomplete="off" spellcheck={false} />
          {/snippet}
        </Field>
        <Field label="出口 IP" error={form.errors.egress} hint="Xray 连接下一跳时使用的源地址。">
          {#snippet children({ id, invalid })}
            <Select {id} {invalid} bind:value={v.egress} options={egressOptions} class="w-full" />
          {/snippet}
        </Field>
        {#if v.client_tls}
          <Field label="SNI" error={form.errors.sni} hint="留空与域名相同。">
            {#snippet children({ id, invalid })}
              <Input {id} {invalid} mono bind:value={v.sni} placeholder={domain} autocomplete="off" spellcheck={false} />
            {/snippet}
          </Field>
        {/if}
        {#if !grpc}
          <Field label="Host" error={form.errors.host} hint="留空与域名相同。">
            {#snippet children({ id, invalid })}
              <Input {id} {invalid} mono bind:value={v.host} placeholder={domain} autocomplete="off" spellcheck={false} />
            {/snippet}
          </Field>
        {/if}
      </div>
    </Disclosure>
  </div>
</FormDialog>

// Pure helpers for the node pages: install command, address rows, validation and result formatting.
import { dateTime, shellQuote } from '$lib/format';
import type { Tone } from '$ui/Badge.svelte';
import { AUTO, type MetricWindow, type NodeAddress, type NodeDetail, type NodeRule, type TunnelSave, type TunnelSettings, type TunnelStatus, type TunnelXhttp } from '$lib/types';

type Node = NodeDetail['node'];
type Network = Node['network'];

export const RELAY_STATUS = { offline: '离线', pending: '等待监听', ready: '监听中', error: '监听失败' };

/** Address the agent syncs with: the configured public URL, else wherever the panel is open. */
export const syncUrl = (publicUrl: string, syncPath: string, origin: string) => (publicUrl || origin) + syncPath;

export const KEY_MASK = '••••••';

/** One-line installer; the template is part of the product contract, keep it byte for byte. */
export function installCommand(installerUrl: string, url: string, key: string, mode: string, route?: string): string {
  const relay = mode === 'passive' && route ? ' --relay ' + shellQuote(route) : '';
  const kind = installerUrl ? ` --kind ${shellQuote(mode)}` : '';
  return `(f=$(mktemp) && trap 'rm -f "$f"' EXIT && curl -fsSL ${shellQuote(installerUrl)} -o "$f" && sudo bash "$f" --url ${shellQuote(url)} --key ${shellQuote(key)}${kind}${relay})`;
}

export const AGENT_UPDATE_TEXT: Partial<Record<Node['agent_update'], string>> = {
  pending: '等待节点自动更新',
  disabled: '节点已关闭自动更新，可在节点上运行 sudo ictl --update 更新',
  manual: '请在节点上运行 sudo ictl --update 更新被动 Agent',
  switch: '请在节点上运行 sudo ictl --sync 确认安装模式',
  newer: '节点端版本高于目标版本',
};

export const installed = (node: Pick<Node, 'installed_agent'>) => !!node.installed_agent && node.installed_agent !== 'unknown';

// ---- address rows -------------------------------------------------------------------------------

export interface AddressRow {
  id: string;
  primary: boolean;
  host: string;
  name: string;
  local: string;
  device: string;
  gateway: string;
}
export type RowErrors = Partial<Record<'host' | 'name' | 'local' | 'device' | 'gateway', string>>;
export const MAX_SECONDARY = 32;

export function newRowId(): string {
  // crypto.randomUUID is missing on plain-HTTP panels; getRandomValues is not.
  const bytes = crypto.getRandomValues(new Uint8Array(8));
  return 'ip-' + [...bytes].map((b) => b.toString(16).padStart(2, '0')).join('');
}

export const emptyRow = (primary = false): AddressRow => ({ id: newRowId(), primary, host: '', name: '', local: '', device: '', gateway: '' });

/** Editable copy of a node's addresses; a source IP equal to the address itself is the default and shown empty. */
export function initialRows(node: Pick<Node, 'addr' | 'addresses'> | null | undefined): AddressRow[] {
  const rows: AddressRow[] = (node?.addresses ?? []).map((a: NodeAddress) => ({
    id: a.id,
    primary: !!a.primary,
    host: a.host ?? '',
    name: a.name ?? '',
    local: a.local && a.local !== a.host ? a.local : '',
    device: a.device ?? '',
    gateway: a.gateway ?? '',
  }));
  if (!rows.length) rows.push({ ...emptyRow(true), host: node?.addr ?? '' });
  const first = rows.findIndex((row) => row.primary);
  return rows.map((row, index) => ({ ...row, primary: index === Math.max(first, 0) }));
}

/** The NIC that carries `ip`, when the inventory is complete and exactly one does. */
export function deviceFor(ip: string, network: Network | null | undefined): string {
  if (!network?.complete || !ip) return '';
  const devices = [...new Set(network.addresses.filter((a) => a.local === ip && a.device).map((a) => a.device))];
  return devices.length === 1 ? devices[0] : '';
}

/** Fill empty NIC fields from the inventory. Returns the same array when nothing changed. */
export function autofillDevices(rows: AddressRow[], network: Network | null | undefined): AddressRow[] {
  let changed = false;
  const next = rows.map((row) => {
    if (row.device.trim()) return row;
    const device = deviceFor(row.local.trim() || row.host.trim(), network);
    if (!device) return row;
    changed = true;
    return { ...row, device };
  });
  return changed ? next : rows;
}

const IPV4 = /^(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}$/;
export const isIPv4 = (value: string) => IPV4.test(value);
/** IPv4 a peer can actually connect to: not unspecified, loopback or multicast. */
export function usableIPv4(value: string): boolean {
  if (!isIPv4(value)) return false;
  const first = Number(value.split('.')[0]);
  return value !== '0.0.0.0' && first !== 0 && first !== 127 && first < 224;
}
const DOMAIN = /^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$/i;
const DEVICE = /^[A-Za-z0-9_.:-]{1,15}$/;

/**
 * Cheap mirror of the server's address rules. `original` are the stored addresses: an unchanged
 * secondary host is accepted as is, like the server does. The server stays the authority.
 */
export function validateRows(rows: AddressRow[], original: NodeAddress[] = []): { rows: Record<string, RowErrors>; list: string } {
  const out: Record<string, RowErrors> = {};
  const stored = new Map(original.map((a) => [a.id, a.host]));
  let list = '';
  if (rows.filter((row) => !row.primary).length > MAX_SECONDARY) list = `每个节点最多配置 ${MAX_SECONDARY} 个副 IP`;
  if (rows.filter((row) => row.primary).length !== 1) list = '请选择一个主 IP';
  for (const row of rows) {
    const errors: RowErrors = {};
    const host = row.host.trim();
    if (!host) errors.host = '请填写地址';
    else if (/\s/.test(host)) errors.host = '地址不能包含空格';
    else if (row.primary) {
      if (/^[\d.]+$/.test(host) ? !usableIPv4(host) : !DOMAIN.test(host)) errors.host = '请填写有效的 IPv4 地址或域名';
    } else if (stored.get(row.id) !== host && !usableIPv4(host)) errors.host = '副 IP 须为可用的 IPv4 地址';
    if (row.name.trim().length > 64) errors.name = '名称最长 64 个字符';
    if (row.local.trim() && !isIPv4(row.local.trim())) errors.local = '请填写 IPv4 地址';
    if (row.gateway.trim() && !isIPv4(row.gateway.trim())) errors.gateway = '请填写 IPv4 地址';
    if (row.device.trim() && !DEVICE.test(row.device.trim())) errors.device = '网卡名称最长 15 个字符，仅限字母、数字和 _ . : -';
    if (Object.keys(errors).length) out[row.id] = errors;
  }
  return { rows: out, list };
}

export const isPort = (value: unknown, allowZero = true) =>
  typeof value === 'number' && Number.isInteger(value) && value >= (allowZero ? 0 : 1) && value <= 65535;

// ---- telemetry ----------------------------------------------------------------------------------

export interface HistorySlot {
  time: number;
  cpu: number | null;
  memory: number | null;
  samples: number;
}

/** The last `minutes` one-minute windows ending at `now`; minutes without samples stay empty rather than zero. */
export function recentHistory(history: MetricWindow[], now: number, minutes = 20): HistorySlot[] {
  const end = Math.floor(now / 60) * 60;
  const byTime = new Map(history.map((w) => [Math.floor(w.time / 60) * 60, w]));
  const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : null);
  return Array.from({ length: minutes }, (_, i) => {
    const time = end - (minutes - 1 - i) * 60;
    const data = byTime.get(time)?.data;
    return {
      time,
      cpu: num(data?.values?.cpu_percent?.mean),
      memory: num(data?.values?.memory_used_percent?.mean),
      samples: num(data?.samples) ?? 0,
    };
  });
}

/** Share used, 0–100, from decimal-string or numeric totals; null when unknown. */
export function usedPercent(available: unknown, total: unknown): number | null {
  const a = Number(available);
  const t = Number(total);
  if (available === null || available === undefined || available === '' || !Number.isFinite(a) || !Number.isFinite(t) || t <= 0) return null;
  return Math.min(100, Math.max(0, ((t - a) / t) * 100));
}

// ---- diagnostics --------------------------------------------------------------------------------

export const QUERY_KINDS = [
  { value: 'inventory', label: '系统信息' },
  { value: 'ports', label: '端口快照' },
  { value: 'port_detail', label: '端口详情（含防火墙规则导出）' },
  { value: 'network', label: '网络信息' },
  { value: 'rules', label: '当前规则' },
  { value: 'logs', label: '最近日志' },
  { value: 'diagnose', label: '转发诊断' },
  { value: 'connections', label: '转发连接' },
] as const;
export type QueryKind = (typeof QUERY_KINDS)[number]['value'];
export const needsRule = (kind: string) => kind === 'diagnose' || kind === 'connections';

const LABELS: Record<string, string> = {
  sampled_at: '采样时间',
  kind: '检查项目',
  note: '说明',
  dns_ms: 'DNS 解析耗时 (ms)',
  tcp_connect_ms: 'TCP 连接耗时 (ms)',
  resolved_ip: '解析到的 IP',
  reachable: '可达',
  addresses: '地址',
  routes: '路由',
  dns: 'DNS',
  rules: '规则',
  logs: '日志',
  connections: '连接',
  error: '错误',
};

function block(value: unknown): string {
  if (typeof value === 'string') {
    const text = value.trim();
    if (/^[[{]/.test(text)) {
      try {
        return JSON.stringify(JSON.parse(text), null, 2);
      } catch {
        // not JSON after all: show the raw text
      }
    }
    return value.replace(/\s+$/, '');
  }
  return JSON.stringify(value, null, 2);
}

/** Readable text for a query result: short values as a header, long text and structures as titled sections. */
export function formatQueryResult(data: unknown): string {
  if (data === null || typeof data !== 'object' || Array.isArray(data)) return block(data);
  const head: string[] = [];
  const sections: string[] = [];
  for (const [key, value] of Object.entries(data as Record<string, unknown>)) {
    const label = LABELS[key] ? `${LABELS[key]} (${key})` : key;
    if (value === null || value === undefined || value === '') continue;
    if (key === 'sampled_at' && typeof value === 'number') head.push(`${label}: ${dateTime(Math.floor(value / 1000))}`);
    else if (typeof value === 'number' || typeof value === 'boolean') head.push(`${label}: ${value}`);
    else if (typeof value === 'string' && value.length <= 120 && !value.includes('\n') && !/^\s*[[{]/.test(value)) head.push(`${label}: ${value}`);
    else if (Array.isArray(value) && value.length <= 8 && value.every((v) => typeof v === 'string' || typeof v === 'number'))
      head.push(`${label}: ${value.join(', ') || '-'}`);
    else if (typeof value === 'object' && !Array.isArray(value) && Object.values(value as object).every((v) => typeof v === 'string'))
      for (const [sub, text] of Object.entries(value as Record<string, string>)) sections.push(`── ${label} · ${sub} ──\n${block(text) || '（空）'}`);
    else sections.push(`── ${label} ──\n${block(value) || '（空）'}`);
  }
  return [head.join('\n'), ...sections].filter(Boolean).join('\n\n');
}

// ---- tunnel -------------------------------------------------------------------------------------

/** Listen port of a rule as shown: tunnel rules hold no port of their own. */
export const rulePort = (rule: Pick<NodeRule, 'kind' | 'port'>) => (rule.kind === 'tunnel' ? '隧道' : String(rule.port));

export const TUNNEL_PROTOCOLS = [
  { value: 'vmess', label: 'VMess' },
  { value: 'vless', label: 'VLESS' },
  { value: 'trojan', label: 'Trojan' },
] as const;
export const TUNNEL_TRANSPORTS = [
  { value: 'ws', label: 'WebSocket' },
  { value: 'httpupgrade', label: 'HTTPUpgrade' },
  { value: 'grpc', label: 'gRPC' },
  { value: 'xhttp', label: 'XHTTP' },
] as const;
export const XHTTP_MODES = ['auto', 'packet-up', 'stream-up', 'stream-one'] as const;

/** XHTTP form values: mode, every field below by Xray's name (xmux ones too), headers as "Name: value" lines. */
export type XhttpDraft = Record<string, string | boolean>;

/**
 * An XHTTP setting in the form. Blank means Xray's default, which `fallback` gives as the form shows it.
 * side: who reads it. "both" goes to the node and into the link, "node" to the node, "client" and "xmux" into the link.
 */
export interface XhttpField {
  key: string;
  label: string;
  side: 'both' | 'node' | 'client' | 'xmux';
  kind: 'text' | 'switch' | 'select' | 'headers';
  options?: readonly string[];
  fallback: (x: XhttpDraft) => string;
  /** Only shown, and only sent, while it has an effect. */
  shown?: (x: XhttpDraft) => boolean;
  hint?: string;
}

const PLACEMENTS = ['path', 'cookie', 'header', 'query'] as const;
const filled = (x: XhttpDraft, key: string) => String(x[key] ?? '').trim();
const fixed = (value: string) => () => value;
const obfs = (x: XhttpDraft) => x.xPaddingObfsMode === true;
const headerUplink = (x: XhttpDraft) => ['cookie', 'header'].includes(filled(x, 'uplinkDataPlacement'));
const keyFor = (placement: string, cookie: string, header: string) => (placement === 'header' ? header : cookie);

export const XHTTP_FIELDS: readonly XhttpField[] = [
  { key: 'xPaddingBytes', label: '填充长度（字节）', side: 'both', kind: 'text', fallback: fixed('100-1000') },
  { key: 'xPaddingObfsMode', label: '填充混淆', side: 'both', kind: 'switch', fallback: fixed('关闭') },
  { key: 'xPaddingKey', label: '填充参数名', side: 'both', kind: 'text', fallback: fixed('x_padding'), shown: obfs },
  { key: 'xPaddingHeader', label: '填充请求头', side: 'both', kind: 'text', fallback: fixed('X-Padding'), shown: obfs },
  { key: 'xPaddingPlacement', label: '填充位置', side: 'both', kind: 'select', options: ['queryInHeader', 'header', 'cookie', 'query'], fallback: fixed('queryInHeader'), shown: obfs },
  { key: 'xPaddingMethod', label: '填充方式', side: 'both', kind: 'select', options: ['repeat-x', 'tokenish'], fallback: fixed('repeat-x'), shown: obfs },
  { key: 'uplinkHTTPMethod', label: '上行请求方法', side: 'both', kind: 'select', options: ['POST', 'PUT', 'PATCH', 'GET'], fallback: fixed('POST'), hint: 'GET 只能用于 packet-up' },
  { key: 'sessionIDPlacement', label: '会话 ID 位置', side: 'both', kind: 'select', options: PLACEMENTS, fallback: fixed('path') },
  { key: 'sessionIDKey', label: '会话 ID 键名', side: 'both', kind: 'text', fallback: (x) => keyFor(filled(x, 'sessionIDPlacement'), 'x_session', 'X-Session'), shown: (x) => !['', 'path'].includes(filled(x, 'sessionIDPlacement')) },
  { key: 'sessionIDTable', label: '会话 ID 字符集', side: 'both', kind: 'text', fallback: fixed('UUID'), hint: '预设 hex、Base62、number 等，或自定义字符' },
  { key: 'sessionIDLength', label: '会话 ID 长度', side: 'both', kind: 'text', fallback: fixed('16'), shown: (x) => filled(x, 'sessionIDTable') !== '', hint: '最大 64' },
  { key: 'seqPlacement', label: '序号位置', side: 'both', kind: 'select', options: PLACEMENTS, fallback: fixed('path') },
  { key: 'seqKey', label: '序号键名', side: 'both', kind: 'text', fallback: (x) => keyFor(filled(x, 'seqPlacement'), 'x_seq', 'X-Seq'), shown: (x) => !['', 'path'].includes(filled(x, 'seqPlacement')) },
  { key: 'uplinkDataPlacement', label: '上行数据位置', side: 'both', kind: 'select', options: ['auto', 'body', 'cookie', 'header'], fallback: fixed('auto'), hint: 'cookie、header 只能用于 packet-up' },
  { key: 'uplinkDataKey', label: '上行数据键名', side: 'both', kind: 'text', fallback: (x) => (filled(x, 'uplinkDataPlacement') === 'cookie' ? 'x_data' : 'X-Data'), shown: (x) => filled(x, 'uplinkDataPlacement') !== 'body' },
  {
    key: 'uplinkChunkSize', label: '上行分块大小', side: 'both', kind: 'text',
    fallback: (x) => ({ cookie: '2048-3072', header: '3000-4000' })[filled(x, 'uplinkDataPlacement')] ?? (filled(x, 'scMaxEachPostBytes') || '1000000'),
  },
  // Xray's 1000000 would not fit its own header limit once uploads go in headers or cookies: the panel uses 4000 there, which also fits HTTP/2.
  { key: 'scMaxEachPostBytes', label: '单次上行最大字节', side: 'both', kind: 'text', fallback: (x) => (headerUplink(x) ? '4000' : '1000000') },
  { key: 'scMaxBufferedPosts', label: '最多缓存上行包', side: 'node', kind: 'text', fallback: fixed('30') },
  { key: 'scStreamUpServerSecs', label: 'stream-up 保活（秒）', side: 'node', kind: 'text', fallback: fixed('20-80') },
  { key: 'serverMaxHeaderBytes', label: '最大请求头字节', side: 'node', kind: 'text', fallback: fixed('8192') },
  { key: 'noSSEHeader', label: '不发送 SSE 响应头', side: 'node', kind: 'switch', fallback: fixed('关闭') },
  { key: 'scMinPostsIntervalMs', label: '上行最小间隔（毫秒）', side: 'client', kind: 'text', fallback: fixed('30') },
  { key: 'noGRPCHeader', label: '不发送 gRPC 请求头', side: 'client', kind: 'switch', fallback: fixed('关闭') },
  { key: 'headers', label: '自定义请求头', side: 'client', kind: 'headers', fallback: fixed(''), hint: '每行一个，例如 User-Agent: Mozilla/5.0' },
  { key: 'maxConcurrency', label: '单连接最大并发', side: 'xmux', kind: 'text', fallback: fixed('不限'), hint: '0 表示不限；与最大连接数只能设置一个' },
  { key: 'maxConnections', label: '最大连接数', side: 'xmux', kind: 'text', fallback: (x) => (Number(filled(x, 'maxConcurrency').split('-').pop()) ? '不限' : '3'), hint: '0 表示不限' },
  { key: 'cMaxReuseTimes', label: '单连接最多复用次数', side: 'xmux', kind: 'text', fallback: fixed('不限'), hint: '0 表示不限' },
  { key: 'hMaxRequestTimes', label: '单连接最多请求数', side: 'xmux', kind: 'text', fallback: fixed('600-900'), hint: '0 表示不限' },
  { key: 'hMaxReusableSecs', label: '单连接最长复用（秒）', side: 'xmux', kind: 'text', fallback: fixed('1800-3000'), hint: '0 表示不限' },
  { key: 'hKeepAlivePeriod', label: '保活间隔（秒）', side: 'xmux', kind: 'text', fallback: fixed('45'), hint: '-1 关闭保活；HTTP/3 默认 10' },
];

/** XHTTP form values from the saved settings, blank where Xray's default applies. */
export function xhttpDraft(saved: TunnelXhttp = {}): XhttpDraft {
  const out: XhttpDraft = { mode: saved.mode ?? 'auto' };
  for (const field of XHTTP_FIELDS) {
    const value = field.side === 'xmux' ? saved.xmux?.[field.key] : saved[field.key];
    if (field.kind === 'switch') out[field.key] = value === true;
    else if (field.kind === 'headers') out[field.key] = Object.entries((value ?? {}) as Record<string, string>).map(([k, v]) => `${k}: ${v}`).join('\n');
    else out[field.key] = value === undefined ? '' : String(value);
  }
  return out;
}

/** "Name: value" lines as headers, or the first line that is not one. */
export function parseHeaders(lines: string): { headers: Record<string, string>; bad?: string } {
  const headers: Record<string, string> = {};
  for (const line of lines.split('\n').map((l) => l.trim()).filter(Boolean)) {
    const at = line.indexOf(':');
    if (at <= 0) return { headers, bad: line };
    headers[line.slice(0, at).trim()] = line.slice(at + 1).trim();
  }
  return { headers };
}

/** The XHTTP settings to save: the mode, and only the fields filled in that have an effect. */
export function xhttpBody(x: XhttpDraft): TunnelXhttp {
  const out: TunnelXhttp = { mode: (x.mode || 'auto') as TunnelXhttp['mode'] };
  const xmux: Record<string, string> = {};
  for (const field of XHTTP_FIELDS) {
    if (field.shown && !field.shown(x)) continue;
    const value = x[field.key];
    if (field.kind === 'switch') {
      if (value === true) out[field.key] = true;
    } else if (field.kind === 'headers') {
      const { headers } = parseHeaders(String(value ?? ''));
      if (Object.keys(headers).length) out.headers = headers;
    } else if (filled(x, field.key)) {
      if (field.side === 'xmux') xmux[field.key] = filled(x, field.key);
      else out[field.key] = filled(x, field.key);
    }
  }
  if (Object.keys(xmux).length) out.xmux = xmux;
  return out;
}
export const tunnelLabel = (list: readonly { value: string; label: string }[], value: string) => list.find((item) => item.value === value)?.label ?? value;

export const TUNNEL_STATE: Record<NonNullable<TunnelStatus['state']>, { label: string; tone: Tone }> = {
  installing: { label: '安装中', tone: 'info' },
  running: { label: '运行中', tone: 'ok' },
  error: { label: '异常', tone: 'danger' },
  stopped: { label: '已停止', tone: 'idle' },
};
export const tunnelState = (status: TunnelStatus) => (status.state ? TUNNEL_STATE[status.state] : { label: '等待节点上报', tone: 'idle' as Tone });

/** Certificate expiry as reported by the agent: epoch seconds (or ms) are formatted, any other text is shown as is. */
/** The agent reports the certificate's expiry as an RFC 3339 time. */
export function certExpiry(value: string | undefined): string {
  if (!value) return '';
  const ms = Date.parse(value);
  return Number.isNaN(ms) ? value : dateTime(Math.floor(ms / 1000));
}

/** The value of the listen select that switches to a typed IP. */
export const LISTEN_CUSTOM = '@custom';

export interface TunnelDraft {
  protocol: TunnelSettings['protocol'];
  transport: TunnelSettings['transport'];
  origin: TunnelSettings['origin'];
  cert: 'self' | 'pem';
  cert_pem: string;
  key_pem: string;
  /** '' = all addresses, an IP of the node, or LISTEN_CUSTOM. */
  listen: string;
  listen_custom: string;
  port: string;
  path: string;
  egress: string;
  domain: string;
  client_port: string;
  client_tls: boolean;
  sni: string;
  host: string;
  xhttp: XhttpDraft;
}

const isIP = (value: string) => isIPv4(value) || (value.includes(':') && /^[0-9a-f:.]+$/i.test(value));

/** Listen address choices: all addresses, the node's IPs (the machine-local one when known), or a typed IP. */
export function listenChoices(node: Pick<Node, 'addresses'>): { value: string; label: string }[] {
  const seen = new Set<string>();
  const options = [{ value: '', label: '全部地址（IPv4 + IPv6）' }];
  for (const address of node.addresses) {
    const ip = address.local || address.host;
    if (!isIP(ip) || seen.has(ip)) continue;
    seen.add(ip);
    options.push({ value: ip, label: ip + (address.name ? ` · ${address.name}` : address.primary ? ' · 主 IP' : '') });
  }
  options.push({ value: LISTEN_CUSTOM, label: '填写其他 IP' });
  return options;
}

/** Form values from the saved settings, or the defaults for a new tunnel. */
export function tunnelDraft(node: Pick<Node, 'addr' | 'addresses'>, settings?: TunnelSettings | null): TunnelDraft {
  if (!settings)
    return {
      protocol: 'vmess', transport: 'ws', origin: 'http', cert: 'self', cert_pem: '', key_pem: '',
      listen: '', listen_custom: '', port: '', path: '', egress: AUTO,
      domain: node.addr, client_port: '443', client_tls: true, sni: '', host: '', xhttp: xhttpDraft(),
    };
  const listed = listenChoices(node).some((option) => option.value === settings.listen);
  return {
    protocol: settings.protocol,
    transport: settings.transport,
    origin: settings.origin,
    cert: settings.cert === 'pem' ? 'pem' : 'self',
    cert_pem: settings.cert_pem,
    key_pem: '',
    listen: listed ? settings.listen : LISTEN_CUSTOM,
    listen_custom: listed ? '' : settings.listen,
    port: String(settings.port),
    path: settings.path,
    egress: settings.egress,
    domain: settings.domain,
    client_port: String(settings.client_port),
    client_tls: settings.client_tls,
    sni: settings.sni,
    host: settings.host,
    xhttp: xhttpDraft(settings.xhttp),
  };
}

const portError = (text: string) => {
  const value = text.trim();
  return value && !(/^[1-9]\d{0,4}$/.test(value) && Number(value) <= 65535) ? '端口必须是 1-65535 的整数' : '';
};

/** Cheap checks before the server sees the form; it stays the authority. `keepKey`: a saved key is reused when none is pasted. */
export function tunnelErrors(draft: TunnelDraft, keepKey: boolean): Record<string, string> {
  const errors: Record<string, string> = {};
  const port = portError(draft.port);
  if (port) errors.port = port;
  const clientPort = portError(draft.client_port);
  if (clientPort) errors.client_port = clientPort;
  if (draft.listen === LISTEN_CUSTOM && !draft.listen_custom.trim()) errors.listen = '请填写监听 IP';
  if (draft.origin === 'https' && draft.cert === 'pem') {
    if (!draft.cert_pem.trim()) errors.cert_pem = '请粘贴 PEM 格式的证书内容';
    if (!draft.key_pem.trim() && !keepKey) errors.key_pem = '请粘贴 PEM 格式的私钥内容';
  }
  if (draft.transport === 'xhttp') {
    const { bad } = parseHeaders(String(draft.xhttp.headers ?? ''));
    if (bad) errors['xhttp.headers'] = `「${bad}」不是「名称: 值」格式`;
  }
  return errors;
}

/**
 * The request body. Blank listen port and path ask the server for new random ones; an empty key keeps the saved key.
 * A path left over from the other transport kind (a WS path is no gRPC serviceName) is regenerated too.
 */
export function tunnelBody(draft: TunnelDraft, original?: TunnelSettings | null): TunnelSave {
  let path = draft.path.trim();
  if (original && path === original.path && (original.transport === 'grpc') !== (draft.transport === 'grpc')) path = '';
  const port = draft.port.trim();
  const body: TunnelSave = {
    protocol: draft.protocol,
    transport: draft.transport,
    origin: draft.origin,
    listen: draft.listen === LISTEN_CUSTOM ? draft.listen_custom.trim() : draft.listen,
    port: port ? Number(port) : '',
    path,
    egress: draft.egress,
    domain: draft.domain.trim(),
    client_port: Number(draft.client_port.trim() || 443),
    client_tls: draft.client_tls,
    sni: draft.sni.trim(),
    host: draft.host.trim(),
  };
  if (draft.transport === 'xhttp') body.xhttp = xhttpBody(draft.xhttp);
  if (draft.origin === 'https') {
    body.cert = draft.cert;
    if (draft.cert === 'pem') {
      body.cert_pem = draft.cert_pem;
      if (draft.key_pem.trim()) body.key_pem = draft.key_pem;
    }
  }
  return body;
}

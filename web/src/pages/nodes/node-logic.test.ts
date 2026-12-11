import { describe, expect, it } from 'vitest';
import type { TunnelSettings } from '$lib/types';
import { dateTime } from '$lib/format';
import {
  autofillDevices,
  certExpiry,
  formatQueryResult,
  initialRows,
  installCommand,
  LISTEN_CUSTOM,
  listenChoices,
  recentHistory,
  rulePort,
  syncUrl,
  tunnelBody,
  tunnelDraft,
  tunnelErrors,
  tunnelState,
  parseHeaders,
  XHTTP_FIELDS,
  usableIPv4,
  usedPercent,
  validateRows,
  type AddressRow,
} from './node-logic';

const row = (over: Partial<AddressRow>): AddressRow => ({ id: 'a', primary: false, host: '', name: '', local: '', device: '', gateway: '', ...over });

describe('install command', () => {
  it('matches the product template and quotes values', () => {
    expect(installCommand('https://x/install-agent.sh', "https://p/s'x", 'k', 'passive')).toBe(
      `(f=$(mktemp) && trap 'rm -f "$f"' EXIT && curl -fsSL 'https://x/install-agent.sh' -o "$f" && sudo bash "$f" --url 'https://p/s'\\''x' --key 'k' --kind 'passive')`,
    );
  });
  it('falls back to the page origin', () => {
    expect(syncUrl('', '/abc', 'http://h:1')).toBe('http://h:1/abc');
    expect(syncUrl('https://pub', '/abc', 'http://h:1')).toBe('https://pub/abc');
  });
});

describe('address rows', () => {
  it('creates a primary row for a new node and hides a default source IP', () => {
    expect(initialRows(null)).toMatchObject([{ primary: true, host: '' }]);
    const rows = initialRows({
      addr: '1.1.1.1',
      addresses: [
        { id: 'main', primary: false, name: '', host: '1.1.1.1', local: '1.1.1.1', device: 'eth0', gateway: '' },
        { id: 'b', primary: false, name: 'x', host: '2.2.2.2', local: '10.0.0.2', device: '', gateway: '' },
      ],
    });
    expect(rows.map((r) => [r.primary, r.local])).toEqual([[true, ''], [false, '10.0.0.2']]);
  });
  it('auto-fills the NIC only from a complete inventory with a single match', () => {
    const network = { complete: true, sampled_at: 1, addresses: [{ local: '10.0.0.2', device: 'eth1' }, { local: '9.9.9.9', device: 'a' }, { local: '9.9.9.9', device: 'b' }] };
    const rows = [row({ id: '1', host: '2.2.2.2', local: '10.0.0.2' }), row({ id: '2', host: '9.9.9.9' }), row({ id: '3', host: '10.0.0.2', device: 'keep' })];
    expect(autofillDevices(rows, network).map((r) => r.device)).toEqual(['eth1', '', 'keep']);
    expect(autofillDevices(rows, { ...network, complete: false })).toBe(rows);
  });
  it('validates like the server', () => {
    expect(usableIPv4('127.0.0.1')).toBe(false);
    expect(usableIPv4('224.0.0.1')).toBe(false);
    expect(usableIPv4('192.0.2.1')).toBe(true);
    const rows = [
      row({ id: 'p', primary: true, host: 'de.example.com' }),
      row({ id: 's', host: 'example.com' }),
      row({ id: 'kept', host: 'old.example.com' }),
      row({ id: 'adv', host: '192.0.2.9', local: 'x', device: 'a b', gateway: '1.2.3' }),
    ];
    const original = [{ id: 'kept', primary: false, name: '', host: 'old.example.com', local: '', device: '', gateway: '' }];
    const result = validateRows(rows, original);
    expect(result.list).toBe('');
    expect(Object.keys(result.rows)).toEqual(['s', 'adv']);
    expect(Object.keys(result.rows.adv)).toEqual(['local', 'gateway', 'device']);
    expect(validateRows([row({ primary: true, host: '300.1.1.1' })]).rows.a.host).toBeTruthy();
    expect(validateRows([row({ host: '1.1.1.1' })]).list).toBe('请选择一个主 IP');
  });
});

describe('telemetry', () => {
  it('keeps missing minutes empty', () => {
    const win = (time: number, cpu: number) => ({ time, data: { samples: 3, first_at: time, last_at: time, values: { cpu_percent: { count: 3, sum: 0, min: 0, max: 0, mean: cpu } } } });
    const slots = recentHistory([win(600, 5), win(480, 7), win(0, 99)], 650, 4);
    expect(slots.map((s) => [s.time, s.cpu, s.samples])).toEqual([[420, null, 0], [480, 7, 3], [540, null, 0], [600, 5, 3]]);
  });
  it('computes usage', () => {
    expect(usedPercent('25', '100')).toBe(75);
    expect(usedPercent(undefined, 100)).toBeNull();
    expect(usedPercent(1, 0)).toBeNull();
  });
});

describe('query result', () => {
  it('lists short values first and pretty-prints embedded JSON', () => {
    const text = formatQueryResult({ kind: 'network', dns: 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n', routes: '[{"dst":"default"}]', reachable: true });
    expect(text).toContain('检查项目 (kind): network');
    expect(text).toContain('可达 (reachable): true');
    expect(text).toContain('── DNS (dns) ──\nnameserver 1.1.1.1\nnameserver 8.8.8.8');
    expect(text).toContain('"dst": "default"');
  });
});

describe('tunnel', () => {
  const node = {
    addr: 'hk.example.com',
    addresses: [
      { id: 'main', primary: true, name: '', host: 'hk.example.com', local: '', device: '', gateway: '' },
      { id: 'b', primary: false, name: '电信', host: '192.0.2.9', local: '10.0.0.9', device: 'eth1', gateway: '' },
      { id: 'c', primary: false, name: '', host: '192.0.2.10', local: '', device: '', gateway: '' },
    ],
  };
  const saved: TunnelSettings = {
    protocol: 'vless', transport: 'ws', listen: '2001:db8::1', port: 10050, path: '/abc', origin: 'https', cert: 'pem',
    cert_pem: 'CERT', key_pem: '', has_key: true, egress: 'b', domain: 'cdn.example.com', client_port: 8443, client_tls: true, sni: '', host: 'h.example.com', xhttp: {},
  };

  it('labels tunnel rules and states', () => {
    expect(rulePort({ kind: 'tunnel', port: 0 })).toBe('隧道');
    expect(rulePort({ kind: 'kernel', port: 10001 })).toBe('10001');
    expect(tunnelState({ current: false, at: null }).label).toBe('等待节点上报');
    expect(tunnelState({ state: 'error', current: true, at: 1 })).toEqual({ label: '异常', tone: 'danger' });
    expect(certExpiry('2027-01-15T08:00:00Z')).toBe(dateTime(Date.UTC(2027, 0, 15, 8) / 1000));
    expect(certExpiry(undefined)).toBe('');
    expect(certExpiry('soon')).toBe('soon');
  });

  it('offers all addresses, the IPs of the node and a typed IP', () => {
    expect(listenChoices(node).map((o) => o.value)).toEqual(['', '10.0.0.9', '192.0.2.10', LISTEN_CUSTOM]);
    expect(listenChoices(node)[1].label).toBe('10.0.0.9 · 电信');
  });

  it('starts from defaults or the saved settings', () => {
    expect(tunnelDraft(node)).toMatchObject({ protocol: 'vmess', transport: 'ws', origin: 'http', listen: '', port: '', egress: '@auto', domain: 'hk.example.com', client_port: '443', client_tls: true });
    const draft = tunnelDraft(node, saved);
    expect(draft).toMatchObject({ listen: LISTEN_CUSTOM, listen_custom: '2001:db8::1', port: '10050', cert: 'pem', key_pem: '', client_port: '8443' });
    expect(tunnelDraft(node, { ...saved, listen: '192.0.2.10' })).toMatchObject({ listen: '192.0.2.10', listen_custom: '' });
  });

  it('checks ports, the typed IP and the pasted certificate', () => {
    const draft = { ...tunnelDraft(node), port: '70000', client_port: 'x', listen: LISTEN_CUSTOM, origin: 'https' as const, cert: 'pem' as const };
    expect(Object.keys(tunnelErrors(draft, false)).sort()).toEqual(['cert_pem', 'client_port', 'key_pem', 'listen', 'port']);
    // An edit may leave the key blank to keep the saved one.
    expect(tunnelErrors({ ...tunnelDraft(node, saved) }, true)).toEqual({});
    expect(tunnelErrors({ ...tunnelDraft(node, saved) }, false)).toEqual({ key_pem: '请粘贴 PEM 格式的私钥内容' });
  });

  it('builds the request body', () => {
    const fresh = tunnelBody(tunnelDraft(node));
    expect(fresh).toEqual({
      protocol: 'vmess', transport: 'ws', origin: 'http', listen: '', port: '', path: '', egress: '@auto',
      domain: 'hk.example.com', client_port: 443, client_tls: true, sni: '', host: '',
    });
    const edited = tunnelBody({ ...tunnelDraft(node, saved), port: ' 10060 ', client_port: '' }, saved);
    expect(edited).toMatchObject({ listen: '2001:db8::1', port: 10060, path: '/abc', client_port: 443, cert: 'pem', cert_pem: 'CERT' });
    expect('key_pem' in edited).toBe(false);
    expect(tunnelBody({ ...tunnelDraft(node, saved), key_pem: 'KEY' }, saved).key_pem).toBe('KEY');
    expect('cert' in tunnelBody({ ...tunnelDraft(node, saved), origin: 'http' }, saved)).toBe(false);
    // A WS path is no gRPC serviceName: switching kinds asks for a new one unless the user typed one.
    expect(tunnelBody({ ...tunnelDraft(node, saved), transport: 'grpc' }, saved).path).toBe('');
    expect(tunnelBody({ ...tunnelDraft(node, saved), transport: 'grpc', path: 'svc' }, saved).path).toBe('svc');
    expect(tunnelBody({ ...tunnelDraft(node, saved), transport: 'httpupgrade' }, saved).path).toBe('/abc');
    expect('xhttp' in edited).toBe(false);
  });

  it('round-trips XHTTP settings and sends only what has an effect', () => {
    const xhttp = { mode: 'stream-one' as const, xPaddingBytes: '200-800', noGRPCHeader: true, sessionIDTable: 'hex', sessionIDLength: 16,
      headers: { 'User-Agent': 'Mozilla/5.0' }, xmux: { maxConcurrency: '16-32', hKeepAlivePeriod: -1 } };
    const draft = tunnelDraft(node, { ...saved, transport: 'xhttp', xhttp });
    expect(draft.xhttp).toMatchObject({ mode: 'stream-one', xPaddingBytes: '200-800', noGRPCHeader: true, noSSEHeader: false,
      sessionIDLength: '16', headers: 'User-Agent: Mozilla/5.0', maxConcurrency: '16-32', hKeepAlivePeriod: '-1', scMaxBufferedPosts: '' });
    expect(tunnelBody(draft, saved).xhttp).toEqual({ ...xhttp, sessionIDLength: '16', xmux: { maxConcurrency: '16-32', hKeepAlivePeriod: '-1' } });
    // Fields without effect are not sent: obfuscation settings while it is off, a key for the path, a length without a table.
    const hidden = { ...draft.xhttp, xPaddingKey: 'k', sessionIDKey: 'k', sessionIDTable: '', seqPlacement: 'path', seqKey: 'k' };
    expect(Object.keys(tunnelBody({ ...draft, xhttp: hidden }, saved).xhttp ?? {}).sort()).toEqual(['headers', 'mode', 'noGRPCHeader', 'seqPlacement', 'xPaddingBytes', 'xmux']);
    // Defaults follow the other fields.
    const field = (key: string) => XHTTP_FIELDS.find((f) => f.key === key)!;
    expect(field('sessionIDKey').fallback({ sessionIDPlacement: 'header' })).toBe('X-Session');
    expect(field('uplinkChunkSize').fallback({ uplinkDataPlacement: 'cookie' })).toBe('2048-3072');
    expect(field('uplinkChunkSize').fallback({ scMaxEachPostBytes: '500000' })).toBe('500000');
    expect(field('maxConnections').fallback({ maxConcurrency: '8' })).toBe('不限');
    expect(field('maxConnections').fallback({ maxConcurrency: '0' })).toBe('3');
    expect(field('scMaxEachPostBytes').fallback({ uplinkDataPlacement: 'header' })).toBe('4000');
    expect(field('scMaxEachPostBytes').fallback({})).toBe('1000000');
    expect(tunnelDraft(node).xhttp).toMatchObject({ mode: 'auto', xPaddingBytes: '', xPaddingObfsMode: false });
    expect(tunnelErrors({ ...draft, xhttp: { ...draft.xhttp, headers: 'nocolon' } }, true)).toEqual({ 'xhttp.headers': '「nocolon」不是「名称: 值」格式' });
    expect(parseHeaders('A: 1\n\n B : x:y ')).toEqual({ headers: { A: '1', B: 'x:y' } });
  });
});

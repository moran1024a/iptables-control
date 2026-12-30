// Shapes of the panel API, transcribed from the server contract. Timestamps are epoch seconds unless noted.
/* eslint-disable */

export type Me = {
  username: string; version: string; must_change: boolean; admin: boolean;
  expires_at: number | null;                 // the signed-in sub-account's expiry; null for the admin or no expiry
  cycle_end: number | null;                  // next traffic reset of the signed-in sub-account; null for the admin or no cycle
};

export type Epoch = number;                         // seconds
export type Group = { id: number; name: string; builtin: 0 | 1 };      // builtin group cannot be deleted
export type Tag = { id: number; name: string; color: string };        // color "#rrggbb", lower-cased by server

/** Node address ("IP") — stored JSON; also the value type of address_book for node vertices. */
export interface NodeAddress {
  id: string;          // /^[A-Za-z0-9_-]{1,48}$/, unique per node; auto-created primary is "main"
  primary: boolean;    // exactly one true. [R] rows imported from 0.5.x may lack it until the node is saved once
  name: string;        // label, "" if none (<=64)
  host: string;        // advertised address peers connect to; primary may be a domain, others IPv4
  local: string;       // IPv4 on the machine ("" if unknown, e.g. domain primary)
  device: string;      // NIC name, "" until resolved from inventory
  gateway: string;     // optional IPv4 or ""
}
/** Target endpoint; id "main" is synthesized from target.host/port and always first. */
export interface TargetAddress { id: string; name: string; host: string; port: number }   // main: name "默认"

export type NodeStatus = 'new' | 'offline' | 'skew' | 'syncing' | 'synced' | 'error' | 'deleting';
// new: active node never connected · offline: active, no report for >30 s · skew: clock off by >60 s
// syncing: generation/rules not yet confirmed, or waiting for manual sync / wake · error: port conflict,
// failed/timed-out wake, runtime rule fault · deleting: waiting for the agent to clear rules

export interface NodesList { now: Epoch; kind: 'forward'; groups: Group[]; nodes: NodeSummary[]; tags: Tag[] }

export type TrafficQuota = { limit_gb: number | null; used: string; remaining: string | null; exhausted: boolean };

export type NodeSummary = Pick<NodeBrief, 'id' | 'name' | 'note' | 'weight' | 'tags' | 'addr' | 'group_id' | 'status' | 'last_seen' | 'desired_mode'
  | 'relay' | 'relay_name' | 'relay_pending' | 'relay_applied_name' | 'relay_detached'> & {
  addresses: Pick<NodeAddress, 'id' | 'name' | 'host' | 'primary'>[];
  bar: NodeBar;
  manual_required?: boolean;
  err?: string;
  wake?: NodeBrief['wake'];
  traffic_quota?: TrafficQuota | null;
  addresses_hidden?: boolean;
};

export interface NodeBrief {
  id: number; kind: 'forward';
  name: string; note: string; weight: number;          // weight: path preference, -100000..100000
  tags: Tag[];
  addr: string;                                        // primary host (== primary address .host)
  addresses: NodeAddress[];
  ports: string;                                       // allowed listen ports, normalized e.g. "10000-10100,20000"
  group_id: number;
  status: NodeStatus;
  last_seen: Epoch | null;
  desired_mode: 'active' | 'passive';                  // active = websocket agent, passive = manual/bash sync
  reported_mode: string | null;
  manual_required: boolean;                            // mode switch pending a manual sync on the machine
  protocol_version: number;
  desired_generation: number; applied_generation: number;   // equal when the node has confirmed its config
  err: string;                                         // last node error, or current runtime-rule error, or ""
  installed_agent: 'unknown' | 'active' | 'passive';
  backend: string;                                     // 'iptables' | 'nftables'
  connection_state: 'unknown' | 'connected' | 'disconnected' | 'paused';
  quality_port: number;                                // UDP probe port, 0 = probing disabled (default 33445)
  relay?: { ingress: string; egress: string; host: string; listen: string; bound_ip: string; port: number; members: number[]; state: 'offline' | 'pending' | 'ready' | 'error'; error: string };
  relay_id?: number | null;
  relay_name?: string;
  relay_applied_id?: number | null;
  relay_applied_name?: string;
  relay_detached?: boolean;
  relay_route?: string;
  relay_pending?: boolean;
  wake_enabled: boolean; wake_port: number;            // remote wake, only meaningful for passive nodes
  wake: null | { state: 'waiting' | 'confirmed' | 'failed' | 'timeout'; error: string; started: Epoch; attempts: number; generation: number };
}

/** Last 60 windows, oldest first; levels.length === 60. start = epoch of first window. */
export type NodeBar =
  | { start: Epoch; window: 20; levels: ('ok' | 'fault' | 'lost' | 'none')[] }                                   // desired_mode active
  | { start: Epoch; window: 60; levels: ('ok' | 'white')[]; counts: number[]; times: (Epoch | null)[] };         // passive: manual-sync activity

export interface NodeCreate {
  name: string;                    // required, trimmed, 1..64 chars, no control chars
  addr: string;                    // required: IPv4 or domain (lower-cased)
  note?: string;                   // <=500 chars
  ports?: string;                  // default "10000-65535"; "a-b,c" (full-width comma ok), <=300 chars, 1..65535
  kind?: 'forward';
  group_id?: number | null;        // null/""/absent -> default group; must be a `nodes` group
  desired_mode?: 'active' | 'passive';   // default active
  quality_port?: number;           // default 33445; 0 disables; else 1..65535
  addresses?: NodeAddressInput[];  // default []: server creates primary "main" from addr
  weight?: number;                 // integer -100000..100000 (strings rejected)
  tag_ids?: number[];
  relay?: { ingress: string; egress: string; listen: string; port: number | null } | null;
  relay_id?: number | null;
  wake_enabled?: boolean;          // must be a real boolean; forced false unless passive
  wake_port?: number;              // 0 or 1..65535; required non-zero when enabled; must not collide with forwards
}
export interface NodeAddressInput {
  id: string;                      // required, /^[A-Za-z0-9_-]{1,48}$/, unique
  primary?: boolean;               // if ANY item carries `primary`, exactly one must be true and its host must equal `addr` (when addr is sent)
  name?: string; host: string;     // non-primary host must be a usable IPv4 (not 0.0.0.0/loopback/multicast)
  local?: string; device?: string; // device /^[A-Za-z0-9_.:-]{1,15}$/
  gateway?: string;
}
export type NodeCreated = { id: number };

export interface NodeRemoval {
  name: string;
  confirm: string;
  accounts: { username: string }[];
  clients: { id: number; name: string; applied_id: number | null }[];
  tunnel: boolean;
  links: {
    name: string; owner: string | null; remove: boolean;
    configurations: { id: number; name: string; action: 'remove' | 'reroute' | 'cleanup'; subscriptions: number[] }[];
  }[];
}

export interface NodeDetail {
  now: Epoch;
  sync_path: string;            // secret agent path, for building install commands
  public_url: string;           // "" if unset
  version: string;              // server version
  forward_version: string;      // agent version expected for this node's desired_mode
  installer_url: string;
  telemetry: Telemetry;
  node: NodeBrief & {
    relay_clients?: { id: number; name: string; last_seen: Epoch | null; applied: boolean; selected: boolean }[];
    network: { addresses: { local: string; device: string }[]; sampled_at: Epoch | null; complete: boolean };  // IPv4s seen on the machine
    bar: NodeBar;
    key: string;                // 64-hex node secret (sensitive)
    first_seen: Epoch | null; src_ip: string | null; skew: number | null;   // skew: node clock - server clock, seconds
    agent: string | null;       // installed agent version
    reported_v: string | null; want_v: string;      // 12-hex rule-set hashes; equal when in sync
    state: 'init' | 'ok' | 'error' | null;          // raw agent state
    group: string;              // group name
    agent_update: 'uninstalled' | 'switch' | 'manual' | 'pending' | 'disabled' | 'newer' | 'same';
    // uninstalled: no agent yet · switch: mode change needs manual sync · manual: passive agent outdated ·
    // pending: active agent outdated, auto-update on · disabled: outdated, auto-update off · newer/same: vs expected version
  };
  rules: NodeRule[];
  tunnel: NodeTunnel;                               // admin only
  configs: { id: number; name: string }[];          // one per rule (configuration id/name)
  events: { ts: Epoch; text: string }[];            // newest first, max 50
}
export interface NodeRule {
  id: number; configuration_id: number; configuration_name: string;
  phase: 'stage' | 'live';
  kind: 'kernel' | 'tunnel';                        // tunnel: the entry of a configuration through the node's Xray tunnel
  node_id: number; port: number;                    // listen port on this node; 0 for tunnel rules
  host: string; tport: number;                      // next hop
  route: string;                                    // "v2,<inHost>,<srcLocal|->,<device|->,<gateway|->" or ""
}

/** Xray tunnel entry of an active node, for CDN origin pull (admin only). */
export type TunnelProtocol = 'vmess' | 'vless' | 'trojan';
export type TunnelTransport = 'ws' | 'httpupgrade' | 'grpc' | 'xhttp';
export type XhttpMode = 'auto' | 'packet-up' | 'stream-up' | 'stream-one';
/** XHTTP settings by Xray's names (VLESS only): the client mode, and only what is set away from Xray's defaults. */
export interface TunnelXhttp {
  mode?: XhttpMode;
  headers?: Record<string, string>;
  xmux?: Record<string, string | number>;
  [key: string]: string | number | boolean | Record<string, string | number> | undefined;
}
export interface TunnelSettings {
  protocol: TunnelProtocol; transport: TunnelTransport;
  listen: string;                   // "" = all IPv4 and IPv6 addresses, else an IP literal
  port: number;                     // listen port, within the node's allowed ports
  path: string;                     // WS/HTTPUpgrade path, or the gRPC serviceName
  origin: 'http' | 'https';         // how the CDN pulls from the node
  cert: 'self' | 'pem' | '';        // '' when origin is http
  cert_pem: string;
  key_pem: string;                  // write-only: always "" in responses
  has_key: boolean;
  egress: string;                   // "@auto" or a node address id
  domain: string;                   // host clients connect to
  client_port: number; client_tls: boolean;
  sni: string; host: string;        // "" = same as domain
  xhttp: TunnelXhttp;               // {} unless the transport is xhttp
}
export interface TunnelStatus {
  state?: 'installing' | 'running' | 'error' | 'stopped';   // absent until the agent reports
  error?: string; version?: string;
  cert_domain?: string; cert_expires?: string;
  current: boolean;                 // the agent runs the latest settings
  at: Epoch | null;                 // when the state last changed
}
export type NodeTunnel =
  | { enabled: false; supported: boolean; xhttp: boolean }   // supported: the agent can run a tunnel; xhttp: and XHTTP
  | { enabled: true; supported: boolean; xhttp: boolean; settings: TunnelSettings; warnings: string[];
      users: string[];                              // links and configurations using the tunnel
      status: TunnelStatus; xray: string };         // xray: the version the panel deploys
/** POST nodes/{id}/tunnel: blank or omitted fields are generated or keep their value; key_pem "" keeps the stored key. */
export type TunnelSave = Partial<Omit<TunnelSettings, 'port' | 'client_port' | 'has_key'>> & { port?: number | ''; client_port?: number };
/** What the link editor shows of a node's tunnel. */
export interface TunnelSummary {
  protocol: TunnelProtocol; transport: TunnelTransport;
  listen: string;                   // "全部地址" when listening on all addresses
  port: number; egress: string; domain: string;
}

export interface Telemetry {
  node_id?: number;                                  // absent when there is no snapshot row at all
  inventory: Partial<Inventory>; metrics: Partial<Metrics>; ports: Partial<PortSnapshot>;
  inventory_at?: Epoch | null; metrics_at?: Epoch | null; ports_at?: Epoch | null;
  traffic: TrafficTotal[];
  history: MetricWindow[];                           // 60-s windows, oldest first, max 120; time = window start
  hourly_history: MetricWindow[];                    // 3600-s windows, max 720
}
export interface Inventory {
  sampled_at: number /* ms */; version: string; os: string /* raw /etc/os-release text */; kernel: string; arch: string; cpus: number;
  boot_id: string; installation_id: string; backend: string; cgroup: string; nft_version?: string;
  interfaces: { name: string; mtu?: number; addresses: string[] /* CIDR, v4+v6 */; flags?: string }[];
  network_complete: boolean;
}
export interface Metrics {
  sampled_at: number /* ms */; scope: string;
  memory: Record<string, number>;                    // /proc/meminfo in bytes: MemTotal, MemAvailable, …
  agent_rss: number; load: string[]; uptime: string[];           // raw /proc/loadavg, /proc/uptime fields
  cpu_percent?: number; cpu_parts_percent?: Record<'user'|'nice'|'system'|'idle'|'iowait'|'irq'|'softirq'|'steal', number>;
  agent_cpu_percent?: number;
  disk?: { total: string; available: string; files: number; files_free: number };       // byte counts are strings
  interfaces: Record<string, { rx_bytes: string; rx_packets: string; rx_errors: string; rx_dropped: string;
                               tx_bytes: string; tx_packets: string; tx_errors: string; tx_dropped: string;
                               rx_bytes_per_second?: number; tx_bytes_per_second?: number }>;
  conntrack_count: string; conntrack_max: string; diskstats: string; error: string; traffic_quality: string;
}
export interface PortSnapshot { sampled_at: number /* ms */; rows: PortRow[]; errors: string[]; total: number; truncated: boolean }
export type PortRow =
  | { source: 'socket'; protocol: 'tcp' | 'udp'; address: string; port: number; detail: string }     // raw `ss` line
  | { source: 'ictl'; rule_id: number; protocol: string; port: number; target: string };             // "host:port"
export interface TrafficTotal { rule_id: number; protocol: 'tcp' | 'udp'; up: string; down: string; up_packets: string; down_packets: string;
                         updated: Epoch; quality: string /* "ok" or a Chinese gap note */ }
export interface MetricWindow { time: Epoch; data: { samples: number; first_at: Epoch; last_at: Epoch;
  values: Partial<Record<'cpu_percent' | 'agent_rss' | 'memory_used_percent', { count: number; sum: number; min: number; max: number; mean: number }>> } }

export type NodeEdited = { upstream: string[] };   // names of nodes forwarding to this one, only when addr changed

export type NodeDeleted = { deleted: boolean };   // true: row removed now (never connected, or forced). false: marked `deleting`, disappears once the agent confirms

/** 200 body is the agent's websocket frame verbatim. */
export type QueryOk = { type: 'query_result'; id: string; session: string; data?: QueryData; error?: string };

export type QueryData =
  | Inventory                                                                                   // inventory (no `kind` key); also refreshes the stored snapshot
  | (PortSnapshot & { nft?: string; nft_error?: string; 'iptables-save'?: string; 'iptables-save_error'?: string })   // ports, port_detail (no `kind`)
  | { sampled_at: number; kind: 'network'; addresses: string; routes: string; dns: string }     // addresses/routes are JSON *text* of `ip -j`
  | { sampled_at: number; kind: 'rules'; rules: string }                                        // JSON text of `nft -j list table`
  | { sampled_at: number; kind: 'logs'; logs: string }                                          // last 200 journal lines
  | { sampled_at: number; kind: 'connections'; connections?: Partial<Record<'tcp' | 'udp', string>> }   // raw conntrack output
  | { sampled_at: number; kind: 'diagnose'; dns_ms?: number; addresses?: string[]; note?: string; resolved_ip?: string; tcp_connect_ms?: number; reachable?: true }
  | { sampled_at: number; error: string; truncated: true };                                     // result >900 KB

export interface TargetsList { targets: Target[]; groups: Group[] }
export interface Target {
  id: number; name: string;
  type: 'endpoint' | 'shadowsocks' | 'vless-enc';
  host: string; port: number;
  params: {} | { method: string; password: string; share_query: [string, string][] }      // shadowsocks
             | { uuid: string; share_query: [string, string][] };                         // vless-enc
  addresses: TargetAddress[];         // [0] is always {id:"main", name:"默认", host, port}
  group_id: number; sort: number;
  configs: { id: number; remark: string }[];   // configurations using it (remark = configuration name)
  uri: string;                        // endpoint: "host:port"; otherwise the share link renamed to `name` (contains secrets)
}

export type TargetSave =
  | { uri: string; name?: string; group_id?: number | null; addresses?: TargetAddressInput[] }      // SS / SS2022 / VLESS-ENC share link (<=8192 chars)
  | { host: string; port: number; name?: string; type?: 'endpoint'; group_id?: number | null; addresses?: TargetAddressInput[] };   // plain endpoint
export interface TargetAddressInput { id: string; name?: string; host: string; port: number }
// id /^[A-Za-z0-9_-]{1,64}$/, not "main", unique; (host,port) unique incl. main; max 32. Do NOT send the synthesized "main" entry back.

export type VertexId = string;                 // /^[A-Za-z0-9_-]{1,64}$/, unique in the graph; server may emit "applied-<cfgId>-<vid>" in view_graph
export type EdgeKey = `${VertexId}/${VertexId}`;
export const AUTO = '@auto';                   // "let the kernel pick the source address"

export interface Graph {                       // as returned
  version: 2; routing_version: 2;
  vertices: Vertex[];
  edges: [VertexId, VertexId][];        // directed a -> b
  bindings: Record<EdgeKey, { from: Record<VertexId, string | null>; to: Record<VertexId, string | null> }>;
  // from[a] = address id a sends from (or "@auto"); to[b] = address id of b that receives. A `direct` endpoint has no entry on its side ({}).
  // null only appears in layout_only previews of incomplete graphs.
  address_book: Record<VertexId, Record<string, NodeAddress | TargetAddress>>;   // server-generated snapshot per vertex; ignored on input
  ports: Record<EdgeKey, number>;       // key "<entryVid>/<targetVid>" -> entry listen port (server fills allocated ports on save)
}
export interface Vertex {
  id: VertexId;
  kind: 'entry' | 'node' | 'target' | 'direct';   // direct = weight-only modifier sitting on a wire (exactly 1 in, 1 out, never adjacent to another direct)
  disabled: false;                      // always false
  x: number; y: number;                 // canvas coords; default 40; |v| <= 1e6
  node_id?: number;                     // entry, node
  target_id?: number;                   // target
  weight?: number;                      // entry/node: copied from the node (read-only); direct: own weight (-100000..100000)
  address?: string | null;              // entry only: receiving address id (auto-selected when the node has exactly one); optional in tunnel mode
  forward?: 'tunnel';                   // entry only, admins: forward through the node's Xray tunnel; absent = kernel. address and outgoing bindings are kept but unused
  in_address?: string; out_address?: string;   // optional UI defaults, kept only if valid (out may be "@auto")
  layer?: number | null;                // set by arrange(): column index, null for direct / unplaced
  runtime_only?: true;                  // view_graph only: vertex removed from the design but still in an applied route
}

export interface TopologyResources {
  groups: Group[];                 // topology groups
  node_groups: Group[]; target_groups: Group[];
  nodes: PaletteNode[];            // ALL nodes, display order
  targets: PaletteTarget[];        // ALL targets
}
export interface PaletteNode {
  addresses_hidden?: boolean;
  id: number; name: string; addr: string; weight: number; group_id: number; tags: Tag[];
  addresses: NodeAddress[];
  network: { addresses: { local: string; device: string }[]; sampled_at: Epoch | null; complete: boolean };
  mode: 'active' | 'passive'; status: NodeStatus;
  tunnel?: TunnelSummary | null;   // admins only: null = no tunnel; absent for sub-accounts
}
export interface PaletteTarget {          // raw row: NOTE params is a JSON *string* here, and there is no uri/configs
  id: number; name: string; type: Target['type']; host: string; port: number;
  params: string; addresses: TargetAddress[]; group_id: number; sort: number;
}
export interface TopologiesList extends TopologyResources { topologies: Topology[] }   // includes topologies being deleted

export interface Topology {
  suspended: 0 | 1;
  id: number; name: string; group_id: number; sort: number;
  revision: number;                // echo on every write
  deleted: 0 | 1; failover_enabled: 0 | 1;
  graph: Graph;                    // the design (editable)
  view_graph: Graph;               // design + still-applied vertices/edges that were removed from it (runtime_only)
  configurations: ConfigView[];    // includes ones being deleted
  state: TopologyState;            // 'deleting' if deleted; else first config in 'error', else first non-'active' config state, else 'active'; 'pending' if no configs
  error: string;                   // first non-empty configuration error
  events: { ts: Epoch; message: string }[];     // newest first, max 30 (key is `message`, node events use `text`)
  cleanup: { configuration_id: number; node_id: number; port: number | null }[];   // ports awaiting release on nodes
  sync: { retry: boolean; state: TopologyState };   // retry: show the "retry sync" action (state here ignores `deleted`)
  warnings: { vertex: VertexId; message: string }[];   // vertices not on any entry->target path
}
export type ConfigState = 'pending' | 'preparing' | 'switching' | 'waiting' | 'error' | 'active' | 'deleting' | 'suspended'
  | 'quota' | 'quota_cleaning' | 'quota_waiting' | 'paused';
// pending: queued · preparing: downstream rules being installed · switching: entry rule being swapped ·
// waiting: blocked on a node (offline, upgrading, manual sync…), `error` says why · error: needs user action / retry ·
// active: applied; reported as 'error' ("路径节点异常或离线") when any hop node is error/offline/skew ·
// paused: the owning sub-account is disabled or expired, `error` is "账户已停用" / "账户已到期" (or "等待节点确认清理后恢复" right after re-enable); rules withdrawn,
// entry port kept, no connection, sync.retry false (not the same as failover phase 'paused')
export type TopologyState = ConfigState;

export interface ConfigView {
  id: number;
  entry: VertexId; target: VertexId;   // vertex ids, not node/target ids
  name: string;                    // default "配置 0001"
  code: string;                    // "C0001"
  state: ConfigState; error: string;
  switching: boolean;              // an execution job is in flight
  active_path: VertexId[];         // applied route ([] if never applied)
  pending_path: VertexId[];        // desired route when state != 'active' ([] otherwise)
  active_graph: Graph | null;      // sub-graph of the applied path (snapshot at apply time)
  pending_graph: Graph | null;     // sub-graph of the desired path, when state != 'active'
  port: number | null;             // entry listen port (applied, else desired, else null); null for tunnel entries
  tunnel: boolean;                 // the entry forwards through its node's Xray tunnel
  connection: Connection | null;   // how clients reach it; null until applied / while deleting
  target_address: TargetAddress | null;   // effective target endpoint
  failover: FailoverStatus;
}
export interface Connection {
  protocol: 'endpoint' | 'shadowsocks' | 'vless-enc' | TunnelProtocol;   // tunnel entries speak the tunnel's protocol
  host: string; port: number;      // entry node host + entry port; for tunnels the connection domain and port
  uri: string;                     // "host:port" for endpoint, else share link named after the configuration
  method?: string; password?: string; uuid?: string;
  tunnel?: true;
}
export type FailoverStatus = {} | {
  phase: 'pending' | 'retry' | 'unavailable' | 'paused' | 'done';
  message: string; at?: Epoch; next_try?: Epoch;
  attempts?: VertexId[][];         // candidate paths already tried
};

export type PreviewResult =
  | { graph: Graph }                                                   // layout_only
  | {
      graph: Graph;                                                    // normalized: bindings/address_book filled in
      paths: { entry: VertexId; target: VertexId; path: VertexId[]; unchanged: boolean }[];   // best path per pair; unchanged vs current desired
      path: VertexId[];                                                // paths[0].path or []
      prefix: VertexId[];
      options: VertexId[];                                             // valid next vertices after prefix (empty if no prefix)
      complete: boolean;                                               // prefix given and nothing left to choose
      skipped: [];                                                     // always empty
      warnings: { vertex: VertexId; message: string }[];
    };

export type TopologySaved =
  | { id: number; configurations: number; warnings: { vertex: VertexId; message: string }[] }
  | { id: number; changed: number; skipped: [] };          // switch_only: number of configurations re-pointed

export interface FailoverPreview {
  vertex: VertexId; node_id: number; revision: number;
  at: Epoch; offline_seconds: number;          // configured failover_offline_seconds
  message: string;                             // non-empty = preview not applicable (then paths is []), or "当前没有使用此节点的配置"
  graph: Graph;
  paths: {
    id: number; name: string; entry: VertexId; target: VertexId;      // configuration
    active_path: VertexId[];
    state: 'available' | 'unavailable' | 'blocked';
    path: VertexId[];                          // replacement path ([] unless available)
    message: string;                           // reason when blocked/unavailable
    switch_at?: VertexId;                      // last common real vertex (available only)
    weight?: number;                           // weight of the replacement path
    target_address?: TargetAddress;
  }[];
}

export interface ConfigsList {
  configs: (TopologyConfig | ExternalConfig)[];     // topology configs first (topology order, then id), then external (display order)
  groups: (Group & { source: 'topology' | 'external' })[];
  quota?: { used: number; limit: number | null };
}
export interface TopologyConfig extends ConfigView {       // deleted ones are excluded
  source: 'topology';
  topology_id: number; topology_name: string; group_id: number;     // the topology's group
  entry_name: string; entry_tags: Tag[]; target_name: string;
}
export interface ExternalConfig {
  source: 'external';
  id: number; name: string; uri: string;            // uri as imported (original fragment)
  group_id: number; sort: number; revision: number;
  code: string;                                     // "E0001"
  state: 'imported'; error: '';
  connection: { protocol: ExternalProtocol; host: string; port: number; uri: string };   // uri renamed to `name`
}
export type ExternalProtocol = 'shadowsocks' | 'vmess' | 'vless' | 'trojan' | 'hysteria2' | 'tuic' | 'anytls' | 'socks5' | 'http';

export interface ExternalSave {
  uri?: string;                 // required on create
  name?: string;                // default: link name (64 chars) on create, old name on edit
  group_id?: number | null;     // `external_configurations` group
  revision?: number;            // REQUIRED integer on PATCH
}

export interface SubscriptionsList {
  subscriptions: Subscription[];
  configs: SubscriptionCandidate[];                 // everything selectable (same order as GET configs)
  groups: (Group & { source: 'topology' | 'external' })[];
  public_url: string;                               // "" if unset -> fall back to location.origin
}
export interface Subscription {
  id: number; name: string; token: string;          // 64 hex
  enabled: boolean;
  configuration_ids: number[];                      // topology configuration ids
  external_configuration_ids: number[];
  path: string;                                     // "/sub/<token>" — at the server ROOT, not under panel_path
  counts: { v2ray: number; clash: number };         // members exportable in each format
}
export interface SubscriptionCandidate {
  id: number; source: 'topology' | 'external'; name: string; code: string; group_id: number;
  error: string;        // "" or why it cannot be exported as v2ray links ("配置尚未生效", "仅有地址和端口，缺少代理协议", …)
  clash_error: string;  // "" or why it cannot be exported for Clash/Mihomo
}

export interface SubscriptionSave {
  name?: string;                          // required on create
  enabled?: boolean;                      // real boolean; default true
  configuration_ids?: number[];           // replaces the set when present; unique ints, <=512, must exist
  external_configuration_ids?: number[];
  reset_token?: boolean;                  // PATCH: issue a new token (old URL dies)
}

export interface Settings {
  failover_offline_seconds: number;      // 30..3600, default 60
  public_url: string;                    // "" or "http(s)://host[:port]"
  sync_path: string; panel_path: string; // secret prefixes (read-only)
  username: string; version: string;
  components: { api: number; supported_apis: number[]; server: string; active_agent: string; passive_agent: string;
                wake_agent: string; manager: string; standalone: string };
}

/** GET accounts (admin only). */
export interface AccountsList { accounts: Account[]; nodes: AccountNode[] }   // nodes: every node not being deleted
export interface Account {
  id: number; username: string; enabled: boolean;
  revision: number;                          // PATCH/DELETE and login-as must echo it; stale -> 409
  note: string;                              // trimmed, <=64 chars, "" if none
  node_ids: number[]; hidden_node_ids: number[];   // granted nodes; granted nodes shown "仅中转"
  expires_at: Epoch | null;                  // null = no expiry
  expired: boolean;                          // expires_at <= now: paused (no login, subscriptions or forwarding), data kept, still editable
  deleting: boolean;                         // being deleted, waiting for node cleanup; read-only
  created_at: Epoch | null;                  // null for accounts created before 0.7.0-rc.3
  last_login: Epoch | null;                  // last password sign-in of the account itself
  cycle: Cycle | null;                       // traffic reset cycle; null = never reset automatically
  cycle_start: Epoch | null; cycle_end: Epoch | null;   // current period [start, end), boundaries at 00:00 UTC+8
  cleanup_nodes: number;                     // nodes that still have to confirm rule removal
  config_count: number; max_configs: number | null;   // null = unlimited
  traffic: Record<number, TrafficQuota>;     // by node id; may hold nodes no longer granted; with a cycle `used` is this period's
}
export type CycleUnit = 'day' | 'month' | 'quarter' | 'year';
/** count 1..999; anchor "YYYY-MM-DD", a date in UTC+8 (year 2000..9999) from which the boundaries are counted. */
export type Cycle = { unit: CycleUnit; count: number; anchor: string };
export type AccountNode = { id: number; name: string; addr: string; mode: 'active' | 'passive' };
/** POST accounts / PATCH accounts/{id}: omitted fields keep their value; PATCH requires `revision`. */
export interface AccountSave {
  username?: string; password?: string; enabled?: boolean; note?: string;
  node_ids?: number[]; hidden_node_ids?: number[];
  expires_at?: Epoch | null;                 // validated (future or null) only when it changes
  max_configs?: number | null;
  cycle?: Cycle | null;                      // null = no reset; a change keeps this period's usage, new boundaries apply from the next reset
  node_limits?: { node_id: number; limit_gb: number | null; reset: boolean }[];   // granted active nodes only
  revision?: number;
}

export type Range = 900 | 3600 | 86400 | 604800;            // seconds; bucket step 10 / 60 / 300 / 1800

export interface LinkQuality {
  name: string;                                     // topology name
  now: Epoch; interval: 10;                         // probe interval, seconds
  configurations: { id: number; name: string }[];   // selectable (non-deleted) configurations
  configuration: number | null;                     // the one shown (default: first); null if none
  sections: {
    id: string;                                     // "config:<cfgId>:full" | "config:<cfgId>:stage:<vertexId>"
    kind: '全段' | '子段';                            // whole path / one hop
    label: string;                                  // "relay-a → web"
    labels: { name: string; node_id?: number; tags?: Tag[]; target_id?: number; address?: TargetAddress | null }[];
    series: LinkSeries[];                           // always 3: tcp-connect-v1, udp-echo-v1, icmp-echo-v1
  }[];
}
export interface LinkSeries extends History {
  protocol: 'tcp-connect-v1' | 'udp-echo-v1' | 'icmp-echo-v1';
  state: 'collecting' | 'waiting' | 'unknown' | 'disabled' | 'unsupported' | 'offline' | 'stopped' | 'error';
  note: string;                                     // reason when state != collecting
  path_key: string;                                 // identity of the currently measured path (24 hex)
}

/** One-off TCP latency test along a configuration's path (POST topologies/<id>/diagnose); never stored. */
export interface DiagnosisNode { node_id: number; name: string; mode: 'active' | 'passive'; rtt: number | null; error: string }   // rtt: ms from this node to the target
export interface DiagnosisPart { rtt: number | null; error: string }                                                             // rtt null = failed, error says why
export interface Diagnosis {
  configuration: number;
  name: string;                    // configuration name
  at: Epoch;                       // when the test finished
  nodes: DiagnosisNode[];          // path order, entry first
  target: { name: string };
  segments: DiagnosisPart[];       // same length as nodes: nodes[i] → nodes[i+1], the last one nodes[last] → target
  total: DiagnosisPart;            // whole path from the entry
}

export interface History {
  step: number;                    // bucket seconds
  points: Point[];                 // oldest first; ~range/step+1 (91 for 900 s); a bucket may split into several points at failures
  summary: Stats;                  // last 300 s
  latest: Sample | null;           // most recent raw row
}
export interface Stats { samples: number; lost: number; loss: number | null /* % */; mean: number | null; peak: number | null; p95: number | null; jitter: number | null }   // RTT in ms
export interface Point extends Stats {
  time: Epoch; end: Epoch;         // [time, end) covered by the point
  status: 'ok' | 'timeout' | 'error' | 'missing' | LinkSeries['state'];   // 'missing' = no data; a state name = not measurable in that interval
  error: string; failures: number;
  resolved_ip: string;
  first_slot: Epoch | null; last_slot: Epoch | null;
  gap: boolean;                    // contains a failure or discontinuity -> break the line
  endpoint_change: boolean;        // measured path/IP changed inside the point
  connect: boolean;                // continuous with the previous point -> draw a connecting line
  path_key: string | null; path_label: string;      // sections mode only (null/"" in pair mode)
  interval: number | null;         // seconds since the previous sample
}
export type Sample =
  | { task_id: string; slot: Epoch; status: 'ok' | 'timeout' | 'error'; rtt: number | null; error: string; resolved_ip: string;
      epoch: string | null; previous_slot: Epoch | null; path_key?: string; path_label?: string }
  | { slot: Epoch; last_slot: Epoch; count: number; status: string; rtt: null; error: string; resolved_ip: ''; path_key: string; path_label: string };   // synthesized "not measurable" interval


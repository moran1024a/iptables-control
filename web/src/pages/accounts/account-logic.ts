// Pure helpers for the user pages: status, expiry, filters, traffic and the edit sections of the detail page.
// Account dates use a fixed UTC+8 calendar, like the server's traffic cycles.
import { FieldError, snapshot } from '$lib/form.svelte';
import { parseUtc8, UTC8, utc8Date, utc8Input } from '$lib/format';
import type { Account, AccountNode, AccountSave, Cycle, CycleUnit, TrafficQuota } from '$lib/types';
import type { Tone } from '$ui/Badge.svelte';

export const DAY = 86400;
/** Accounts expiring within this many days are flagged. */
export const SOON_DAYS = 7;
export const MAX_CONFIGS = 1_000_000;
export const MAX_GB = 1_000_000_000;

// ---- status -------------------------------------------------------------------------------------

export type Status = 'deleting' | 'disabled' | 'expired' | 'enabled';
export const STATUS: Record<Status, { label: string; tone: Tone }> = {
  deleting: { label: '删除中', tone: 'warn' },
  disabled: { label: '已停用', tone: 'idle' },
  expired: { label: '已到期', tone: 'warn' },
  enabled: { label: '已启用', tone: 'ok' },
};
type Flags = Pick<Account, 'enabled' | 'expired' | 'deleting'>;
/** Being deleted wins over disabled, which wins over expired, which wins over enabled. */
export const status = (account: Flags): Status =>
  account.deleting ? 'deleting' : !account.enabled ? 'disabled' : account.expired ? 'expired' : 'enabled';
/** Logging in as the account works only while it is usable. */
export const canLogin = (account: Flags) => status(account) === 'enabled';

// ---- expiry -------------------------------------------------------------------------------------

export const expiringSoon = (account: Pick<Account, 'deleting' | 'expired' | 'expires_at'>, now: number) =>
  !account.deleting && !account.expired && account.expires_at !== null && account.expires_at - now <= SOON_DAYS * DAY;

/** Day number in the UTC+8 calendar. */
const day8 = (ts: number) => Math.floor((ts + UTC8) / DAY);

/** "剩 N 天" counted in UTC+8 calendar days; `warn` within SOON_DAYS. 已到期 follows the server's flag, not the browser clock. */
export function expiry(expiresAt: number | null, now: number, expired = expiresAt !== null && expiresAt <= now): { label: string; warn: boolean } {
  if (expiresAt === null) return { label: '长期有效', warn: false };
  const days = day8(expiresAt) - day8(now);
  return {
    label: expired ? '已到期' : days <= 0 ? '今天到期' : `剩 ${days} 天`,
    warn: expiresAt - now <= SOON_DAYS * DAY,
  };
}

/** Value for the expiry datetime-local input, in UTC+8. */
export const toInput = utc8Input;

/** Epoch seconds from a UTC+8 datetime-local value; empty means no expiry. */
export function parseExpiry(input: string): number | null {
  if (!input) return null;
  const ts = parseUtc8(input);
  if (ts === null || !input.includes('T')) throw new FieldError('到期时间无效', 'expires_at');
  return ts;
}

export type Extension = { label: string; days: number } | { label: string; years: number };
export const EXTENSIONS: Extension[] = [
  { label: '+30 天', days: 30 },
  { label: '+90 天', days: 90 },
  { label: '+1 年', years: 1 },
];

/** Extend from the later of now and the current input, keeping the UTC+8 time of day. */
export function extend(input: string, now: number, by: Extension): string {
  const base = Math.max(Math.floor(now), parseUtc8(input) ?? 0);
  if ('days' in by) return toInput(base + by.days * DAY);
  // UTC+8 has no daylight saving, so shifting the UTC fields of the shifted instant is exact.
  const d = new Date((base + UTC8) * 1000);
  d.setUTCFullYear(d.getUTCFullYear() + by.years);
  return toInput(d.getTime() / 1000 - UTC8);
}

/** Today in UTC+8, for date inputs. */
export const today = (now = Date.now() / 1000) => utc8Date(now);

// ---- traffic cycle ------------------------------------------------------------------------------

export const CYCLE_UNITS: { value: CycleUnit | ''; label: string }[] = [
  { value: '', label: '不重置' },
  { value: 'day', label: '天' },
  { value: 'month', label: '月' },
  { value: 'quarter', label: '季' },
  { value: 'year', label: '年' },
];
/** "每 N …" wording per unit. */
export const CYCLE_WORD: Record<CycleUnit, string> = { day: '天', month: '个月', quarter: '个季度', year: '年' };

/** `unit` "" means no automatic reset; count and anchor are kept as typed. */
export interface CycleDraft {
  unit: CycleUnit | '';
  count: string;
  anchor: string;
}
/** The draft for a saved cycle; without one, a count of 1 counted from `start` (today in UTC+8) is offered. */
export const cycleDraft = (cycle: Cycle | null, start: string): CycleDraft => ({
  unit: cycle?.unit ?? '',
  count: String(cycle?.count ?? 1),
  anchor: cycle?.anchor ?? start,
});

/** The cycle a draft describes, checked like the server does. */
export function cycleValue(draft: CycleDraft): Cycle | null {
  if (!draft.unit) return null;
  if (!/^[0-9]{1,3}$/.test(draft.count) || Number(draft.count) < 1) throw new FieldError('重置间隔须为 1～999 的整数', 'cycle');
  const year = Number(draft.anchor.slice(0, 4));
  if (parseUtc8(draft.anchor) === null || draft.anchor.includes('T') || year < 2000)
    throw new FieldError('请选择有效的周期起始日期', 'cycle');
  return { unit: draft.unit, count: Number(draft.count), anchor: draft.anchor };
}

/** "每 1 个月" for a saved cycle. */
export const cycleLabel = (cycle: Cycle | null) => (cycle ? `每 ${cycle.count} ${CYCLE_WORD[cycle.unit]}` : '不重置');

export const cycleFields = (account: Account) => snapshot(account.cycle);
export const cycleDirty = (draft: CycleDraft, base: Account) =>
  draft.unit
    ? !base.cycle || draft.unit !== base.cycle.unit || draft.count !== String(base.cycle.count) || draft.anchor !== base.cycle.anchor
    : base.cycle !== null;
export const cycleBody = (draft: CycleDraft): AccountSave => ({ cycle: cycleValue(draft) });

// ---- traffic ------------------------------------------------------------------------------------

/** Granted active nodes whose quota is used up; quotas apply only to active nodes. */
export function exhaustedNodes(account: Pick<Account, 'node_ids' | 'traffic'>, nodes: AccountNode[]): number {
  const active = new Set(nodes.filter((node) => node.mode === 'active').map((node) => node.id));
  return account.node_ids.filter((id) => active.has(id) && account.traffic[id]?.exhausted).length;
}

/** Bytes used on all granted nodes, as a decimal string (counters may exceed 2^53). */
export function usedTotal(account: Pick<Account, 'node_ids' | 'traffic'>): string {
  let total = 0n;
  for (const id of account.node_ids) {
    try {
      total += BigInt(account.traffic[id]?.used ?? '0');
    } catch {
      /* malformed counter: skip */
    }
  }
  return String(total);
}

/** 0–100 fill of the quota meter, or null when unlimited. */
export function quotaPercent(quota: Pick<TrafficQuota, 'limit_gb' | 'used'> | undefined): number | null {
  if (!quota || quota.limit_gb === null) return null;
  if (quota.limit_gb === 0) return 100;
  return Math.min(100, Math.max(0, (Number(quota.used) / (quota.limit_gb * 1e9)) * 100));
}

// ---- list filters -------------------------------------------------------------------------------

export type Filter = '' | 'enabled' | 'disabled' | 'expired' | 'soon' | 'exhausted' | 'deleting';
export const FILTERS: { value: Filter; label: string }[] = [
  { value: '', label: '全部' },
  { value: 'enabled', label: '启用' },
  { value: 'disabled', label: '停用' },
  { value: 'expired', label: '已到期' },
  { value: 'soon', label: '即将到期' },
  { value: 'exhausted', label: '额度用尽' },
  { value: 'deleting', label: '删除中' },
];

/** 启用 and 停用 follow the status badge; 已到期 lists every account to renew, disabled ones included. */
export function inFilter(account: Account, filter: Filter, now: number, nodes: AccountNode[]): boolean {
  switch (filter) {
    case 'enabled':
    case 'disabled':
    case 'deleting':
      return status(account) === filter;
    case 'expired':
      return account.expired && !account.deleting;
    case 'soon':
      return expiringSoon(account, now);
    case 'exhausted':
      return !account.deleting && exhaustedNodes(account, nodes) > 0;
    default:
      return true;
  }
}

export const filterCounts = (accounts: Account[], now: number, nodes: AccountNode[]) =>
  Object.fromEntries(FILTERS.map(({ value }) => [value, accounts.filter((account) => inFilter(account, value, now, nodes)).length])) as Record<
    Filter,
    number
  >;

// ---- form values --------------------------------------------------------------------------------

/** A whole number within 0…maximum, or null when blank. */
export function amount(value: string, maximum: number, field: string): number | null {
  if (!value) return null;
  const n = Number(value);
  if (!/^[0-9]+$/.test(value) || n > maximum) throw new FieldError(`请输入 0～${maximum} 的整数，或留空`, field);
  return n;
}

/** 18 random bytes as hex. */
export const randomPassword = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(18)), (value) => value.toString(16).padStart(2, '0')).join('');

export interface CreateDraft {
  username: string;
  password: string;
  note: string;
  expiry: string;
  cycle: CycleDraft;
  node_ids: number[];
}
export const createBody = (draft: CreateDraft): AccountSave => ({
  username: draft.username.trim(),
  password: draft.password,
  node_ids: draft.node_ids,
  ...(draft.note.trim() ? { note: draft.note.trim() } : {}),
  ...(draft.expiry ? { expires_at: parseExpiry(draft.expiry) } : {}),
  ...(draft.cycle.unit ? { cycle: cycleValue(draft.cycle) } : {}),
});

// ---- detail page: basic section -----------------------------------------------------------------

export interface BasicDraft {
  username: string;
  password: string;
  note: string;
  expiry: string;
  max_configs: string;
}
export const basicDraft = (account: Account): BasicDraft => ({
  username: account.username,
  password: '',
  note: account.note,
  expiry: toInput(account.expires_at),
  max_configs: String(account.max_configs ?? ''),
});
/** The server values this section edits: when they differ from the draft's starting point, saving would overwrite someone else. */
export const basicFields = (account: Account) => snapshot([account.username, account.note, account.expires_at, account.max_configs]);
/** The browser may drop ":00" seconds from a datetime-local value; compare the instant instead. */
function sameExpiry(input: string, expiresAt: number | null) {
  try {
    return parseExpiry(input) === expiresAt;
  } catch {
    return false;
  }
}
export const basicDirty = (draft: BasicDraft, base: Account) =>
  !!draft.password ||
  draft.username !== base.username ||
  draft.note !== base.note ||
  !sameExpiry(draft.expiry, base.expires_at) ||
  draft.max_configs !== String(base.max_configs ?? '');
/** Expiry is sent only when changed, so an untouched past-due value never blocks a save. */
export function basicBody(draft: BasicDraft, base: Account): AccountSave {
  return {
    username: draft.username.trim(),
    note: draft.note.trim(),
    ...(!sameExpiry(draft.expiry, base.expires_at) ? { expires_at: parseExpiry(draft.expiry) } : {}),
    max_configs: amount(draft.max_configs, MAX_CONFIGS, 'max_configs'),
    ...(draft.password ? { password: draft.password } : {}),
  };
}

// ---- detail page: nodes section -----------------------------------------------------------------

export interface NodesDraft {
  node_ids: number[];
  hidden: number[];
  /** Quota input per node, "" for unlimited. */
  limits: Record<number, string>;
  /** Nodes whose usage is reset on save. */
  resets: number[];
}
export const nodesDraft = (account: Account): NodesDraft => ({
  node_ids: [...account.node_ids],
  hidden: [...account.hidden_node_ids],
  limits: Object.fromEntries(Object.entries(account.traffic).map(([id, quota]) => [id, String(quota.limit_gb ?? '')])),
  resets: [],
});
const sorted = (ids: number[]) => [...ids].sort((a, b) => a - b);
export const nodesFields = (account: Account) =>
  snapshot([
    sorted(account.node_ids),
    sorted(account.hidden_node_ids),
    // Only set limits: the server adds a row without one when usage first arrives, without a new revision.
    Object.entries(account.traffic).flatMap(([id, quota]) => (quota.limit_gb === null ? [] : [[id, quota.limit_gb]])),
  ]);
const sameSet = (a: number[], b: number[]) => a.length === b.length && a.every((id) => b.includes(id));
/** Hidden addresses only count for granted nodes. */
export const visibleHidden = (draft: NodesDraft) => draft.hidden.filter((id) => draft.node_ids.includes(id));
/** Granted active nodes whose quota input differs from the saved limit, or whose usage is to be reset. */
export const limitChanges = (draft: NodesDraft, base: Account, nodes: AccountNode[]) =>
  nodes
    .filter(
      (node) =>
        node.mode === 'active' &&
        draft.node_ids.includes(node.id) &&
        ((draft.limits[node.id] ?? '') !== String(base.traffic[node.id]?.limit_gb ?? '') || draft.resets.includes(node.id)),
    )
    .map((node) => node.id);
export const nodesDirty = (draft: NodesDraft, base: Account, nodes: AccountNode[]) =>
  !sameSet(draft.node_ids, base.node_ids) ||
  !sameSet(visibleHidden(draft), base.hidden_node_ids) ||
  limitChanges(draft, base, nodes).length > 0;
export const revoked = (draft: NodesDraft, base: Account) => base.node_ids.some((id) => !draft.node_ids.includes(id));
export function nodesBody(draft: NodesDraft, base: Account, nodes: AccountNode[]): AccountSave {
  const limits = limitChanges(draft, base, nodes).map((id) => ({
    node_id: id,
    limit_gb: amount(draft.limits[id] ?? '', MAX_GB, 'node_limits'),
    reset: draft.resets.includes(id),
  }));
  return { node_ids: draft.node_ids, hidden_node_ids: visibleHidden(draft), ...(limits.length ? { node_limits: limits } : {}) };
}

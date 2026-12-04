// Pure helpers for the user pages: status, expiry, filters, traffic and the two edit sections of the detail page.
import { FieldError, snapshot } from '$lib/form.svelte';
import { dateTime } from '$lib/format';
import type { Account, AccountNode, AccountSave, TrafficQuota } from '$lib/types';
import type { Tone } from '$ui/Badge.svelte';

export const DAY = 86400;
/** Accounts expiring within this many days are flagged. */
export const SOON_DAYS = 7;
export const MAX_CONFIGS = 1_000_000;
export const MAX_GB = 1_000_000_000;

// ---- status -------------------------------------------------------------------------------------

export type Status = 'expiring' | 'disabled' | 'enabled';
export const STATUS: Record<Status, { label: string; tone: Tone }> = {
  expiring: { label: '清理中', tone: 'warn' },
  disabled: { label: '已停用', tone: 'idle' },
  enabled: { label: '已启用', tone: 'ok' },
};
type Flags = Pick<Account, 'enabled' | 'expiring'>;
/** Being cleaned up wins over disabled, which wins over enabled. */
export const status = (account: Flags): Status => (account.expiring ? 'expiring' : account.enabled ? 'enabled' : 'disabled');
/** Logging in as the account works only while it is usable. */
export const canLogin = (account: Flags) => account.enabled && !account.expiring;

// ---- expiry -------------------------------------------------------------------------------------

export const expiringSoon = (account: Pick<Account, 'expiring' | 'expires_at'>, now: number) =>
  !account.expiring && account.expires_at !== null && account.expires_at - now <= SOON_DAYS * DAY;

const midnight = (ts: number) => new Date(ts * 1000).setHours(0, 0, 0, 0);

/** "剩 N 天" counted in local calendar days; `warn` within SOON_DAYS. */
export function expiry(expiresAt: number | null, now: number): { label: string; warn: boolean } {
  if (expiresAt === null) return { label: '长期有效', warn: false };
  const days = Math.round((midnight(expiresAt) - midnight(now)) / 86_400_000);
  return {
    label: expiresAt <= now ? '已到期' : days <= 0 ? '今天到期' : `剩 ${days} 天`,
    warn: expiresAt - now <= SOON_DAYS * DAY,
  };
}

/** Value for a datetime-local input, in local time. */
export const toInput = (ts: number | null) => (ts ? dateTime(ts).replace(' ', 'T') : '');

/** Epoch seconds from a datetime-local value; empty means no expiry. */
export function parseExpiry(input: string): number | null {
  if (!input) return null;
  const ts = new Date(input).getTime() / 1000;
  if (!Number.isSafeInteger(ts)) throw new FieldError('到期时间无效', 'expires_at');
  return ts;
}

export type Extension = { label: string; days: number } | { label: string; years: number };
export const EXTENSIONS: Extension[] = [
  { label: '+30 天', days: 30 },
  { label: '+90 天', days: 90 },
  { label: '+1 年', years: 1 },
];

/** Extend from the later of now and the current input, keeping the local time of day. */
export function extend(input: string, now: number, by: Extension): string {
  const current = input ? new Date(input).getTime() : NaN;
  const base = new Date(Math.max(Math.floor(now) * 1000, Number.isFinite(current) ? current : 0));
  if ('years' in by) base.setFullYear(base.getFullYear() + by.years);
  else base.setDate(base.getDate() + by.days);
  return toInput(Math.floor(base.getTime() / 1000));
}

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

export type Filter = '' | 'enabled' | 'disabled' | 'soon' | 'exhausted' | 'expiring';
export const FILTERS: { value: Filter; label: string }[] = [
  { value: '', label: '全部' },
  { value: 'enabled', label: '启用' },
  { value: 'disabled', label: '停用' },
  { value: 'soon', label: '即将到期' },
  { value: 'exhausted', label: '额度用尽' },
  { value: 'expiring', label: '清理中' },
];

export function inFilter(account: Account, filter: Filter, now: number, nodes: AccountNode[]): boolean {
  switch (filter) {
    case 'enabled':
      return account.enabled && !account.expiring;
    case 'disabled':
      return !account.enabled && !account.expiring;
    case 'soon':
      return expiringSoon(account, now);
    case 'exhausted':
      return !account.expiring && exhaustedNodes(account, nodes) > 0;
    case 'expiring':
      return account.expiring;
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
  expiry: string;
  node_ids: number[];
}
export const createBody = (draft: CreateDraft): AccountSave => ({
  username: draft.username.trim(),
  password: draft.password,
  node_ids: draft.node_ids,
  ...(draft.expiry ? { expires_at: parseExpiry(draft.expiry) } : {}),
});

// ---- detail page: basic section -----------------------------------------------------------------

export interface BasicDraft {
  username: string;
  password: string;
  expiry: string;
  max_configs: string;
}
export const basicDraft = (account: Account): BasicDraft => ({
  username: account.username,
  password: '',
  expiry: toInput(account.expires_at),
  max_configs: String(account.max_configs ?? ''),
});
/** The server values this section edits: when they differ from the draft's starting point, saving would overwrite someone else. */
export const basicFields = (account: Account) => snapshot([account.username, account.expires_at, account.max_configs]);
export const basicDirty = (draft: BasicDraft, base: Account) =>
  !!draft.password ||
  draft.username !== base.username ||
  draft.expiry !== toInput(base.expires_at) ||
  draft.max_configs !== String(base.max_configs ?? '');
/** Expiry is sent only when changed, so an untouched past-due value never blocks a save. */
export function basicBody(draft: BasicDraft, base: Account): AccountSave {
  return {
    username: draft.username.trim(),
    ...(draft.expiry !== toInput(base.expires_at) ? { expires_at: parseExpiry(draft.expiry) } : {}),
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

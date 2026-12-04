import { describe, expect, it } from 'vitest';
import type { Account, AccountNode } from '$lib/types';
import {
  amount,
  basicBody,
  basicDirty,
  basicDraft,
  basicFields,
  canLogin,
  createBody,
  expiringSoon,
  expiry,
  extend,
  exhaustedNodes,
  filterCounts,
  inFilter,
  limitChanges,
  nodesBody,
  nodesDirty,
  nodesDraft,
  nodesFields,
  parseExpiry,
  quotaPercent,
  randomPassword,
  revoked,
  status,
  toInput,
  usedTotal,
} from './account-logic';

const DAY = 86400;
/** Local wall-clock time as epoch seconds, so the tests do not depend on the time zone. */
const at = (y: number, m: number, d: number, h = 0, min = 0, s = 0) => new Date(y, m - 1, d, h, min, s).getTime() / 1000;
const NOW = at(2026, 12, 4, 10, 0, 0);

const account = (over: Partial<Account> = {}): Account => ({
  id: 1,
  username: 'alice',
  enabled: true,
  revision: 3,
  node_ids: [],
  hidden_node_ids: [],
  expires_at: null,
  expiring: false,
  cleanup_nodes: 0,
  config_count: 0,
  max_configs: null,
  traffic: {},
  ...over,
});
const quota = (limit_gb: number | null, used: string, exhausted = false) => ({ limit_gb, used, remaining: null, exhausted });
const nodes: AccountNode[] = [
  { id: 1, name: '香港入口', addr: '192.0.2.1', mode: 'active' },
  { id: 2, name: '东京中转', addr: '192.0.2.2', mode: 'active' },
  { id: 3, name: '被动节点', addr: '192.0.2.3', mode: 'passive' },
];
const field = (run: () => unknown) => {
  try {
    run();
  } catch (err) {
    return (err as { field?: string; message: string }).field ?? (err as Error).message;
  }
  return null;
};

describe('status', () => {
  it('ranks cleanup over disabled over enabled', () => {
    expect(status({ enabled: true, expiring: true })).toBe('expiring');
    expect(status({ enabled: false, expiring: true })).toBe('expiring');
    expect(status({ enabled: false, expiring: false })).toBe('disabled');
    expect(status({ enabled: true, expiring: false })).toBe('enabled');
  });
  it('allows login only for usable accounts', () => {
    expect(canLogin({ enabled: true, expiring: false })).toBe(true);
    expect(canLogin({ enabled: false, expiring: false })).toBe(false);
    expect(canLogin({ enabled: true, expiring: true })).toBe(false);
  });
});

describe('expiry', () => {
  it('counts local calendar days and warns within a week', () => {
    expect(expiry(null, NOW)).toEqual({ label: '长期有效', warn: false });
    expect(expiry(at(2026, 12, 4, 23, 59, 59), NOW)).toEqual({ label: '今天到期', warn: true });
    expect(expiry(at(2026, 12, 5, 0, 30), NOW)).toEqual({ label: '剩 1 天', warn: true });
    expect(expiry(NOW + 7 * DAY, NOW)).toEqual({ label: '剩 7 天', warn: true });
    expect(expiry(NOW + 7 * DAY + 1, NOW)).toEqual({ label: '剩 7 天', warn: false });
    expect(expiry(at(2027, 12, 4, 10), NOW).label).toBe('剩 365 天');
    expect(expiry(NOW - 1, NOW).label).toBe('已到期');
  });
  it('flags accounts expiring soon unless already being cleaned up', () => {
    expect(expiringSoon(account({ expires_at: NOW + 3 * DAY }), NOW)).toBe(true);
    expect(expiringSoon(account({ expires_at: NOW + 8 * DAY }), NOW)).toBe(false);
    expect(expiringSoon(account({ expires_at: NOW + DAY, expiring: true }), NOW)).toBe(false);
    expect(expiringSoon(account(), NOW)).toBe(false);
  });
  it('round-trips datetime-local values in local time', () => {
    expect(toInput(null)).toBe('');
    expect(toInput(at(2026, 1, 2, 3, 4, 5))).toBe('2026-01-02T03:04:05');
    expect(parseExpiry('2026-01-02T03:04:05')).toBe(at(2026, 1, 2, 3, 4, 5));
    expect(parseExpiry('2026-01-02T03:04')).toBe(at(2026, 1, 2, 3, 4));
    expect(parseExpiry('')).toBeNull();
    expect(field(() => parseExpiry('garbage'))).toBe('expires_at');
  });
  it('extends from the later of now and the current value', () => {
    const days30 = { label: '+30 天', days: 30 };
    const year = { label: '+1 年', years: 1 };
    expect(extend('', NOW, days30)).toBe('2027-01-03T10:00:00');
    expect(extend('2026-12-01T08:00:00', NOW, days30)).toBe('2027-01-03T10:00:00');
    expect(extend('2027-02-01T08:00:00', NOW, days30)).toBe('2027-03-03T08:00:00');
    expect(extend('2027-02-01T08:00:00', NOW, year)).toBe('2028-02-01T08:00:00');
    expect(extend('nonsense', NOW + 0.7, { label: '+90 天', days: 90 })).toBe('2027-03-04T10:00:00');
  });
});

describe('traffic', () => {
  const a = account({
    node_ids: [1, 2, 3],
    traffic: { 1: quota(10, '12000000000', true), 2: quota(null, '3000000000'), 3: quota(1, '9', true), 4: quota(1, '99999999999', true) },
  });
  it('counts exhausted quotas on granted active nodes only', () => {
    expect(exhaustedNodes(a, nodes)).toBe(1);
    expect(exhaustedNodes(account({ node_ids: [2], traffic: { 1: quota(1, '2', true) } }), nodes)).toBe(0);
  });
  it('sums usage on granted nodes beyond 2^53', () => {
    expect(usedTotal(a)).toBe('15000000009');
    expect(usedTotal(account({ node_ids: [1, 2], traffic: { 1: quota(null, '9007199254740993'), 2: quota(null, '9007199254740993') } }))).toBe(
      '18014398509481986',
    );
    expect(usedTotal(account({ node_ids: [1] }))).toBe('0');
  });
  it('fills the quota meter', () => {
    expect(quotaPercent(undefined)).toBeNull();
    expect(quotaPercent(quota(null, '5'))).toBeNull();
    expect(quotaPercent(quota(10, '2500000000'))).toBe(25);
    expect(quotaPercent(quota(10, '25000000000'))).toBe(100);
    expect(quotaPercent(quota(0, '0'))).toBe(100);
  });
});

describe('filters', () => {
  const list = [
    account({ id: 1 }),
    account({ id: 2, enabled: false }),
    account({ id: 3, expires_at: NOW + DAY }),
    account({ id: 4, node_ids: [1], traffic: { 1: quota(1, '2000000000', true) } }),
    account({ id: 5, expiring: true, enabled: false, expires_at: NOW + DAY, node_ids: [1], traffic: { 1: quota(1, '2000000000', true) } }),
  ];
  it('counts every bucket by its definition', () => {
    expect(filterCounts(list, NOW, nodes)).toEqual({ '': 5, enabled: 3, disabled: 1, soon: 1, exhausted: 1, expiring: 1 });
  });
  it('selects matching accounts', () => {
    const ids = (filter: Parameters<typeof inFilter>[1]) => list.filter((a) => inFilter(a, filter, NOW, nodes)).map((a) => a.id);
    expect(ids('enabled')).toEqual([1, 3, 4]);
    expect(ids('soon')).toEqual([3]);
    expect(ids('exhausted')).toEqual([4]);
    expect(ids('expiring')).toEqual([5]);
  });
});

describe('form values', () => {
  it('parses whole-number limits', () => {
    expect(amount('', 10, 'x')).toBeNull();
    expect(amount('0', 10, 'x')).toBe(0);
    expect(amount('10', 10, 'x')).toBe(10);
    for (const bad of ['11', '1.5', '-1', ' 1', '1e3', 'abc']) expect(field(() => amount(bad, 10, 'x'))).toBe('x');
    expect(field(() => amount('1000001', 1_000_000, 'max_configs'))).toBe('max_configs');
  });
  it('generates 18 random bytes as hex', () => {
    const one = randomPassword();
    expect(one).toMatch(/^[0-9a-f]{36}$/);
    expect(randomPassword()).not.toBe(one);
  });
  it('creates with expiry only when set', () => {
    expect(createBody({ username: ' bob ', password: 'p'.repeat(8), expiry: '', node_ids: [1] })).toEqual({
      username: 'bob',
      password: 'pppppppp',
      node_ids: [1],
    });
    expect(createBody({ username: 'bob', password: 'x', expiry: '2027-01-02T03:04:05', node_ids: [] }).expires_at).toBe(at(2027, 1, 2, 3, 4, 5));
  });
});

describe('basic section', () => {
  const base = account({ expires_at: at(2027, 1, 2, 3, 4, 5), max_configs: 5 });
  it('starts clean and detects each change', () => {
    const draft = basicDraft(base);
    expect(draft).toEqual({ username: 'alice', password: '', expiry: '2027-01-02T03:04:05', max_configs: '5' });
    expect(basicDirty(draft, base)).toBe(false);
    for (const change of [{ username: 'bob' }, { password: 'x' }, { expiry: '' }, { max_configs: '' }])
      expect(basicDirty({ ...draft, ...change }, base)).toBe(true);
  });
  it('sends expiry and password only when changed', () => {
    const draft = basicDraft(base);
    expect(basicBody({ ...draft, username: ' bob ' }, base)).toEqual({ username: 'bob', max_configs: 5 });
    expect(basicBody({ ...draft, expiry: '', password: 'secret-pass', max_configs: '' }, base)).toEqual({
      username: 'alice',
      expires_at: null,
      max_configs: null,
      password: 'secret-pass',
    });
    expect(field(() => basicBody({ ...draft, max_configs: '1000001' }, base))).toBe('max_configs');
  });
  it('notices server changes to its own fields only', () => {
    expect(basicFields(base)).toBe(basicFields({ ...base, revision: 9, enabled: false, node_ids: [1] }));
    expect(basicFields(base)).not.toBe(basicFields({ ...base, max_configs: 6 }));
    expect(basicFields(base)).not.toBe(basicFields({ ...base, expires_at: null }));
  });
});

describe('nodes section', () => {
  const base = account({ node_ids: [1, 3], hidden_node_ids: [3], traffic: { 1: quota(10, '5') } });
  it('starts clean and ignores quota inputs of passive or ungranted nodes', () => {
    const draft = nodesDraft(base);
    expect(draft).toEqual({ node_ids: [1, 3], hidden: [3], limits: { 1: '10' }, resets: [] });
    expect(nodesDirty(draft, base, nodes)).toBe(false);
    expect(nodesDirty({ ...draft, limits: { 1: '10', 2: '5', 3: '7' } }, base, nodes)).toBe(false);
    expect(nodesDirty({ ...draft, node_ids: [3, 1] }, base, nodes)).toBe(false);
  });
  it('sends only changed quotas, with resets', () => {
    const draft = { ...nodesDraft(base), node_ids: [1, 2, 3], limits: { 1: '10', 2: '' }, resets: [1] };
    expect(limitChanges(draft, base, nodes)).toEqual([1]);
    expect(nodesBody(draft, base, nodes)).toEqual({
      node_ids: [1, 2, 3],
      hidden_node_ids: [3],
      node_limits: [{ node_id: 1, limit_gb: 10, reset: true }],
    });
    expect(nodesBody({ ...draft, resets: [], limits: { 1: '', 2: '20' } }, base, nodes).node_limits).toEqual([
      { node_id: 1, limit_gb: null, reset: false },
      { node_id: 2, limit_gb: 20, reset: false },
    ]);
    expect(nodesBody(nodesDraft(base), base, nodes)).toEqual({ node_ids: [1, 3], hidden_node_ids: [3] });
    expect(field(() => nodesBody({ ...draft, limits: { 1: '1000000001' } }, base, nodes))).toBe('node_limits');
  });
  it('drops hidden addresses of revoked nodes and flags the revocation', () => {
    const draft = { ...nodesDraft(base), node_ids: [1] };
    expect(nodesBody(draft, base, nodes).hidden_node_ids).toEqual([]);
    expect(revoked(draft, base)).toBe(true);
    expect(revoked({ ...draft, node_ids: [1, 2, 3] }, base)).toBe(false);
    expect(nodesDirty(draft, base, nodes)).toBe(true);
  });
  it('notices server changes to grants, hidden addresses and limits but not usage', () => {
    const same = nodesFields(base);
    expect(nodesFields({ ...base, node_ids: [3, 1], traffic: { 1: quota(10, '999', true) }, username: 'x' })).toBe(same);
    expect(nodesFields({ ...base, node_ids: [1] })).not.toBe(same);
    expect(nodesFields({ ...base, hidden_node_ids: [] })).not.toBe(same);
    expect(nodesFields({ ...base, traffic: { 1: quota(20, '5') } })).not.toBe(same);
  });
  it('ignores the unlimited usage row the server adds when traffic first arrives', () => {
    const same = nodesFields(base);
    expect(nodesFields({ ...base, traffic: { ...base.traffic, 3: quota(null, '123') } })).toBe(same);
    expect(nodesFields({ ...base, traffic: { ...base.traffic, 3: quota(5, '123') } })).not.toBe(same);
  });
});

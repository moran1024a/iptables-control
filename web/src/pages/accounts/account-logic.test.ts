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
  cycleBody,
  cycleDirty,
  cycleDraft,
  cycleFields,
  cycleLabel,
  cycleValue,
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
  today,
  usedTotal,
} from './account-logic';

const DAY = 86400;
/** UTC+8 wall-clock time as epoch seconds; the panel shows account dates in UTC+8 whatever the machine's zone. */
const at = (y: number, m: number, d: number, h = 0, min = 0, s = 0) => Date.UTC(y, m - 1, d, h, min, s) / 1000 - 8 * 3600;
const NOW = at(2026, 12, 4, 10, 0, 0);

const account = (over: Partial<Account> = {}): Account => ({
  id: 1,
  username: 'alice',
  enabled: true,
  revision: 3,
  note: '',
  node_ids: [],
  hidden_node_ids: [],
  expires_at: null,
  expired: false,
  deleting: false,
  created_at: null,
  last_login: null,
  cycle: null,
  cycle_start: null,
  cycle_end: null,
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
  const flags = (enabled: boolean, expired: boolean, deleting: boolean) => ({ enabled, expired, deleting });
  it('ranks deleting over disabled over expired over enabled', () => {
    expect(status(flags(true, true, true))).toBe('deleting');
    expect(status(flags(false, false, true))).toBe('deleting');
    expect(status(flags(false, true, false))).toBe('disabled');
    expect(status(flags(false, false, false))).toBe('disabled');
    expect(status(flags(true, true, false))).toBe('expired');
    expect(status(flags(true, false, false))).toBe('enabled');
  });
  it('allows login only for usable accounts', () => {
    expect(canLogin(flags(true, false, false))).toBe(true);
    expect(canLogin(flags(false, false, false))).toBe(false);
    expect(canLogin(flags(true, true, false))).toBe(false);
    expect(canLogin(flags(true, false, true))).toBe(false);
  });
});

describe('expiry', () => {
  it('counts UTC+8 calendar days and warns within a week', () => {
    expect(expiry(null, NOW)).toEqual({ label: '长期有效', warn: false });
    expect(expiry(at(2026, 12, 4, 23, 59, 59), NOW)).toEqual({ label: '今天到期', warn: true });
    expect(expiry(at(2026, 12, 5, 0, 30), NOW)).toEqual({ label: '剩 1 天', warn: true });
    expect(expiry(NOW + 7 * DAY, NOW)).toEqual({ label: '剩 7 天', warn: true });
    expect(expiry(NOW + 7 * DAY + 1, NOW)).toEqual({ label: '剩 7 天', warn: false });
    expect(expiry(at(2027, 12, 4, 10), NOW).label).toBe('剩 365 天');
    expect(expiry(NOW - 1, NOW).label).toBe('已到期');
  });
  it("says 已到期 only when the server says so, whatever the browser clock", () => {
    expect(expiry(NOW - 60, NOW, false).label).toBe('今天到期');
    expect(expiry(NOW + 60, NOW, true).label).toBe('已到期');
  });
  it('turns the day at midnight UTC+8, not at local midnight', () => {
    // 23:30 and 00:30 UTC+8 straddle the UTC+8 day boundary but share one UTC day.
    expect(expiry(at(2026, 12, 5, 0, 30), at(2026, 12, 4, 23, 30)).label).toBe('剩 1 天');
    expect(expiry(at(2026, 12, 4, 23, 50), at(2026, 12, 4, 0, 10)).label).toBe('今天到期');
    // Month and year ends.
    expect(expiry(at(2027, 3, 1, 0, 0), at(2027, 2, 28, 23, 59)).label).toBe('剩 1 天');
    expect(expiry(at(2027, 1, 1, 8), at(2026, 12, 31, 20)).label).toBe('剩 1 天');
  });
  it('flags accounts expiring soon unless expired or being deleted', () => {
    expect(expiringSoon(account({ expires_at: NOW + 3 * DAY }), NOW)).toBe(true);
    expect(expiringSoon(account({ expires_at: NOW + 8 * DAY }), NOW)).toBe(false);
    expect(expiringSoon(account({ expires_at: NOW + DAY, deleting: true }), NOW)).toBe(false);
    expect(expiringSoon(account({ expires_at: NOW - DAY, expired: true }), NOW)).toBe(false);
    expect(expiringSoon(account(), NOW)).toBe(false);
  });
  it('round-trips datetime-local values in UTC+8', () => {
    expect(toInput(null)).toBe('');
    expect(toInput(at(2026, 1, 2, 3, 4, 5))).toBe('2026-01-02T03:04:05');
    expect(toInput(Date.UTC(2026, 0, 1, 16) / 1000)).toBe('2026-01-02T00:00:00');
    expect(parseExpiry('2026-01-02T03:04:05')).toBe(at(2026, 1, 2, 3, 4, 5));
    expect(parseExpiry('2026-01-02T03:04')).toBe(at(2026, 1, 2, 3, 4));
    expect(parseExpiry('2026-01-02T00:00')).toBe(Date.UTC(2026, 0, 1, 16) / 1000);
    expect(parseExpiry('')).toBeNull();
    for (const bad of ['garbage', '2026-02-30T00:00', '2026-01-02', '2026-01-02T24:00']) expect(field(() => parseExpiry(bad))).toBe('expires_at');
  });
  it('extends from the later of now and the current value, keeping the UTC+8 time of day', () => {
    const days30 = { label: '+30 天', days: 30 };
    const year = { label: '+1 年', years: 1 };
    expect(extend('', NOW, days30)).toBe('2027-01-03T10:00:00');
    expect(extend('2026-12-01T08:00:00', NOW, days30)).toBe('2027-01-03T10:00:00');
    expect(extend('2027-02-01T08:00:00', NOW, days30)).toBe('2027-03-03T08:00:00');
    expect(extend('2027-02-01T08:00:00', NOW, year)).toBe('2028-02-01T08:00:00');
    expect(extend('2028-02-29T23:30:00', NOW, year)).toBe('2029-03-01T23:30:00');
    expect(extend('nonsense', NOW + 0.7, { label: '+90 天', days: 90 })).toBe('2027-03-04T10:00:00');
    // Across the dates where US and EU clocks change: still the same UTC+8 time of day.
    expect(extend('2027-03-01T23:30:00', NOW, days30)).toBe('2027-03-31T23:30:00');
    expect(extend('2027-10-20T00:15:00', NOW, days30)).toBe('2027-11-19T00:15:00');
  });
  it('gives today in UTC+8', () => {
    expect(today(at(2026, 12, 31, 23, 59, 59))).toBe('2026-12-31');
    expect(today(at(2027, 1, 1))).toBe('2027-01-01');
    expect(today()).toMatch(/^\d{4}-\d{2}-\d{2}$/);
  });
});

describe('traffic cycle', () => {
  const monthly = { unit: 'month' as const, count: 1, anchor: '2026-12-01' };
  it('starts a draft from the saved cycle, or offers one from today', () => {
    expect(cycleDraft(null, '2026-12-06')).toEqual({ unit: '', count: '1', anchor: '2026-12-06' });
    expect(cycleDraft({ unit: 'quarter', count: 2, anchor: '2026-01-31' }, '2026-12-06')).toEqual({ unit: 'quarter', count: '2', anchor: '2026-01-31' });
  });
  it('validates like the server', () => {
    expect(cycleValue({ unit: '', count: 'x', anchor: '' })).toBeNull();
    expect(cycleValue({ unit: 'day', count: '999', anchor: '2026-12-06' })).toEqual({ unit: 'day', count: 999, anchor: '2026-12-06' });
    for (const count of ['0', '1000', '', '1.5', '-1', ' 1']) expect(field(() => cycleValue({ unit: 'day', count, anchor: '2026-12-06' }))).toBe('cycle');
    for (const anchor of ['', '1999-12-31', '2026-02-29', '2026-13-01', '2026-12-06T00:00', '26-12-06'])
      expect(field(() => cycleValue({ unit: 'month', count: '1', anchor }))).toBe('cycle');
    expect(cycleValue({ unit: 'year', count: '1', anchor: '2028-02-29' })).toEqual({ unit: 'year', count: 1, anchor: '2028-02-29' });
  });
  it('sends null for no reset', () => {
    expect(cycleBody({ unit: '', count: '1', anchor: '2026-12-06' })).toEqual({ cycle: null });
    expect(cycleBody({ unit: 'month', count: '1', anchor: '2026-12-01' })).toEqual({ cycle: monthly });
  });
  it('is dirty only when the cycle it describes differs', () => {
    const none = account();
    expect(cycleDirty(cycleDraft(null, '2026-12-06'), none)).toBe(false);
    expect(cycleDirty({ unit: '', count: '7', anchor: '2020-01-01' }, none)).toBe(false);
    expect(cycleDirty({ unit: 'day', count: '1', anchor: '2026-12-06' }, none)).toBe(true);
    const base = account({ cycle: monthly });
    const draft = cycleDraft(monthly, '2026-12-06');
    expect(cycleDirty(draft, base)).toBe(false);
    for (const change of [{ unit: '' as const }, { unit: 'day' as const }, { count: '2' }, { count: '01' }, { anchor: '2026-12-02' }])
      expect(cycleDirty({ ...draft, ...change }, base)).toBe(true);
  });
  it('notices server changes to the cycle only', () => {
    const base = account({ cycle: monthly, cycle_start: 1, cycle_end: 2 });
    expect(cycleFields(base)).toBe(cycleFields({ ...base, revision: 9, cycle_start: 5, cycle_end: 6, note: 'x' }));
    expect(cycleFields(base)).not.toBe(cycleFields({ ...base, cycle: { ...monthly, count: 2 } }));
    expect(cycleFields(base)).not.toBe(cycleFields({ ...base, cycle: null }));
  });
  it('describes a cycle', () => {
    expect(cycleLabel(null)).toBe('不重置');
    expect(cycleLabel(monthly)).toBe('每 1 个月');
    expect(cycleLabel({ unit: 'quarter', count: 2, anchor: '2026-01-01' })).toBe('每 2 个季度');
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
    account({ id: 5, deleting: true, enabled: false, expires_at: NOW + DAY, node_ids: [1], traffic: { 1: quota(1, '2000000000', true) } }),
    account({ id: 6, expired: true, expires_at: NOW - DAY }),
    account({ id: 7, expired: true, enabled: false, expires_at: NOW - DAY }),
    account({ id: 8, deleting: true, expired: true, expires_at: NOW - DAY }),
  ];
  it('counts every bucket by its definition', () => {
    expect(filterCounts(list, NOW, nodes)).toEqual({ '': 8, enabled: 3, disabled: 2, expired: 2, soon: 1, exhausted: 1, deleting: 2 });
  });
  it('selects matching accounts', () => {
    const ids = (filter: Parameters<typeof inFilter>[1]) => list.filter((a) => inFilter(a, filter, NOW, nodes)).map((a) => a.id);
    expect(ids('enabled')).toEqual([1, 3, 4]);
    expect(ids('disabled')).toEqual([2, 7]);
    expect(ids('expired')).toEqual([6, 7]);
    expect(ids('soon')).toEqual([3]);
    expect(ids('exhausted')).toEqual([4]);
    expect(ids('deleting')).toEqual([5, 8]);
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
  it('creates with note, expiry and cycle only when set', () => {
    const draft = { username: ' bob ', password: 'p'.repeat(8), note: ' ', expiry: '', cycle: cycleDraft(null, '2026-12-06'), node_ids: [1] };
    expect(createBody(draft)).toEqual({ username: 'bob', password: 'pppppppp', node_ids: [1] });
    expect(createBody({ ...draft, note: ' 测试 ', expiry: '2027-01-02T03:04:05', cycle: { unit: 'month', count: '1', anchor: '2026-12-06' } })).toEqual({
      username: 'bob',
      password: 'pppppppp',
      node_ids: [1],
      note: '测试',
      expires_at: at(2027, 1, 2, 3, 4, 5),
      cycle: { unit: 'month', count: 1, anchor: '2026-12-06' },
    });
    expect(field(() => createBody({ ...draft, cycle: { unit: 'day', count: '0', anchor: '2026-12-06' } }))).toBe('cycle');
  });
});

describe('basic section', () => {
  const base = account({ expires_at: at(2027, 1, 2, 3, 4, 5), max_configs: 5, note: '老客户' });
  it('starts clean and detects each change', () => {
    const draft = basicDraft(base);
    expect(draft).toEqual({ username: 'alice', password: '', note: '老客户', expiry: '2027-01-02T03:04:05', max_configs: '5' });
    expect(basicDirty(draft, base)).toBe(false);
    for (const change of [{ username: 'bob' }, { password: 'x' }, { note: '' }, { expiry: '' }, { max_configs: '' }])
      expect(basicDirty({ ...draft, ...change }, base)).toBe(true);
  });
  it('treats an expiry re-entered without its zero seconds as unchanged', () => {
    const whole = account({ expires_at: at(2027, 1, 2, 3, 4) });
    const draft = basicDraft(whole);
    expect(draft.expiry).toBe('2027-01-02T03:04:00');
    expect(basicDirty({ ...draft, expiry: '2027-01-02T03:04' }, whole)).toBe(false);
    expect(basicBody({ ...draft, expiry: '2027-01-02T03:04' }, whole)).not.toHaveProperty('expires_at');
    expect(basicDirty({ ...draft, expiry: '2027-01-02T03:05' }, whole)).toBe(true);
    expect(basicDirty({ ...draft, expiry: 'garbage' }, whole)).toBe(true);
  });
  it('sends expiry and password only when changed, the note trimmed', () => {
    const draft = basicDraft(base);
    expect(basicBody({ ...draft, username: ' bob ' }, base)).toEqual({ username: 'bob', note: '老客户', max_configs: 5 });
    expect(basicBody({ ...draft, expiry: '', password: 'secret-pass', max_configs: '', note: ' 续费 ' }, base)).toEqual({
      username: 'alice',
      note: '续费',
      expires_at: null,
      max_configs: null,
      password: 'secret-pass',
    });
    expect(field(() => basicBody({ ...draft, max_configs: '1000001' }, base))).toBe('max_configs');
  });
  it('keeps a passed expiry out of the body so an expired account stays editable', () => {
    const expired = account({ expires_at: NOW - DAY, expired: true });
    expect(basicBody({ ...basicDraft(expired), note: '待续费' }, expired)).toEqual({ username: 'alice', note: '待续费', max_configs: null });
    expect(basicBody({ ...basicDraft(expired), expiry: '2027-06-01T00:00' }, expired).expires_at).toBe(at(2027, 6, 1));
  });
  it('notices server changes to its own fields only', () => {
    expect(basicFields(base)).toBe(basicFields({ ...base, revision: 9, enabled: false, node_ids: [1], last_login: 5, cycle: { unit: 'day', count: 1, anchor: '2026-01-01' } }));
    expect(basicFields(base)).not.toBe(basicFields({ ...base, note: '' }));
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

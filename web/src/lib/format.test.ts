import { describe, expect, it } from 'vitest';
import { ago, bytes, matches, parseUtc8, percent, rate, shellQuote, signed, utc8Date, utc8DateTime, utc8Input } from './format';

describe('bytes', () => {
  it('truncates to two decimals with binary units', () => {
    expect(bytes(0)).toBe('0.00 B');
    expect(bytes(1023)).toBe('1023.00 B');
    expect(bytes(1536)).toBe('1.50 KiB');
    expect(bytes(1024 * 1024 - 1)).toBe('1023.99 KiB');
    expect(bytes('18446744073709551615')).toBe('16383.99 PiB');
  });
  it('shows a dash for missing or malformed counters', () => {
    for (const value of [null, undefined, '', 'abc', -1]) expect(bytes(value as never)).toBe('-');
  });
});

describe('small formatters', () => {
  it('formats rates, percentages and signs', () => {
    expect(rate(1536.4)).toBe('1.50 KiB/s');
    expect(rate(null)).toBe('-');
    expect(percent(12.345)).toBe('12.3%');
    expect(percent(undefined)).toBe('-');
    expect(signed(5)).toBe('+5');
    expect(signed(0)).toBe('0');
    expect(signed(-3)).toBe('-3');
  });
  it('describes elapsed time against the server clock', () => {
    expect(ago(null, 100)).toBe('从未上报');
    expect(ago(100, 90)).toBe('0 秒前');
    expect(ago(100, 159)).toBe('59 秒前');
    expect(ago(100, 160)).toBe('1 分钟前');
    expect(ago(100, 100 + 7200)).toBe('2 小时前');
    expect(ago(100, 100 + 3 * 86400)).toBe('3 天前');
  });
  it('matches case-insensitively and quotes for the shell', () => {
    expect(matches('Tokyo-01', ' tok ')).toBe(true);
    expect(matches('Tokyo-01', 'osaka')).toBe(false);
    expect(matches(null, '')).toBe(true);
    expect(shellQuote("a'b")).toBe(`'a'\\''b'`);
  });
});

describe('UTC+8 dates', () => {
  // 2026-12-31 16:00:00 UTC is 2027-01-01 00:00:00 in UTC+8.
  const newYear = Date.UTC(2026, 11, 31, 16) / 1000;
  it('formats in UTC+8 whatever the machine time zone', () => {
    expect(utc8Date(newYear)).toBe('2027-01-01');
    expect(utc8Date(newYear - 1)).toBe('2026-12-31');
    expect(utc8DateTime(newYear + 3723.9)).toBe('2027-01-01 01:02');
    expect(utc8Input(newYear + 59)).toBe('2027-01-01T00:00:59');
    expect(utc8Input(null)).toBe('');
    expect(utc8Date(Date.UTC(2028, 1, 28, 16) / 1000)).toBe('2028-02-29');
  });
  it('parses UTC+8 date and datetime-local values', () => {
    expect(parseUtc8('2027-01-01')).toBe(newYear);
    expect(parseUtc8('2027-01-01T00:00')).toBe(newYear);
    expect(parseUtc8('2027-01-01T01:02:03')).toBe(newYear + 3723);
    expect(parseUtc8('2026-03-08T02:30')).toBe(Date.UTC(2026, 2, 7, 18, 30) / 1000);   // a skipped hour in New York
    expect(parseUtc8('2026-11-01T01:30')).toBe(Date.UTC(2026, 9, 31, 17, 30) / 1000);  // a repeated hour in New York
    expect(parseUtc8('2028-02-29')).toBe(Date.UTC(2028, 1, 28, 16) / 1000);
    for (const bad of ['', '2027-1-1', '2027-02-29', '2027-04-31', '2027-00-10', '2027-01-01T24:00', '2027-01-01T10:60', '2027-01-01 10:00', 'x'])
      expect(parseUtc8(bad)).toBeNull();
  });
  it('round-trips', () => {
    for (const ts of [0, newYear, 1_700_000_000, 253402271999]) expect(parseUtc8(utc8Input(ts))).toBe(ts);
  });
});

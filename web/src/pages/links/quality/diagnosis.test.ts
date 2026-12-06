import { describe, expect, it } from 'vitest';
import type { Diagnosis } from '$lib/types';
import { chain, latency } from './diagnosis';

describe('latency', () => {
  it('formats failures, sub-millisecond, small and large values', () => {
    expect(latency(null)).toBe('失败');
    expect(latency(0)).toBe('<1 ms');
    expect(latency(0.96)).toBe('<1 ms');
    expect(latency(1)).toBe('1.0 ms');
    expect(latency(3.24)).toBe('3.2 ms');
    expect(latency(9.94)).toBe('9.9 ms');
    expect(latency(9.97)).toBe('10 ms');
    expect(latency(10)).toBe('10 ms');
    expect(latency(32.4)).toBe('32 ms');
    expect(latency(32.5)).toBe('33 ms');
    expect(latency(1234.2)).toBe('1234 ms');
  });
});

const base: Diagnosis = {
  configuration: 7,
  name: '配置 0007',
  at: 1_794_550_000,
  nodes: [
    { node_id: 1, name: 'A', mode: 'passive', rtt: null, error: '唤醒未响应' },
    { node_id: 2, name: 'B', mode: 'active', rtt: 50, error: '' },
    { node_id: 3, name: 'C', mode: 'active', rtt: 18, error: '' },
  ],
  target: { name: '目标' },
  segments: [
    { rtt: null, error: '唤醒未响应' },
    { rtt: 32, error: '' },
    { rtt: 18, error: '' },
  ],
  total: { rtt: null, error: '唤醒未响应' },
};

describe('chain', () => {
  it('interleaves nodes and segments and ends with the target', () => {
    const { items, failures } = chain(base);
    expect(items).toEqual([
      { kind: 'node', name: 'A', passive: true },
      { kind: 'segment', label: '失败', status: 'failed', error: '唤醒未响应' },
      { kind: 'node', name: 'B', passive: false },
      { kind: 'segment', label: '32 ms', status: 'ok', error: '' },
      { kind: 'node', name: 'C', passive: false },
      { kind: 'segment', label: '18 ms', status: 'ok', error: '' },
      { kind: 'node', name: '目标', passive: false },
    ]);
    expect(failures).toEqual([{ from: 'A', to: 'B', error: '唤醒未响应' }]);
  });

  it('names the target as the far end of the last segment', () => {
    const { failures } = chain({
      ...base,
      nodes: [{ node_id: 1, name: 'A', mode: 'active', rtt: null, error: '连接超时' }],
      segments: [{ rtt: null, error: '' }],
    });
    expect(failures).toEqual([{ from: 'A', to: '目标', error: '原因未知' }]);
  });

  it('marks a segment between two measured nodes as not estimable, not failed', () => {
    const { items, failures } = chain({
      ...base,
      nodes: base.nodes.map((node) => ({ ...node, rtt: node.rtt ?? 20, error: '' })),
      segments: [{ rtt: null, error: '测量结果波动，无法估算此段延迟' }, ...base.segments.slice(1)],
      total: { rtt: 20, error: '' },
    });
    expect(items[1]).toEqual({ kind: 'segment', label: '无法估算', status: 'unknown', error: '测量结果波动，无法估算此段延迟' });
    expect(failures).toEqual([]);
  });

  it('treats a missing segment as failed', () => {
    const { items, failures } = chain({ ...base, segments: base.segments.slice(0, 2) });
    expect(items[5]).toEqual({ kind: 'segment', label: '失败', status: 'failed', error: '' });
    expect(failures.map((item) => `${item.from} → ${item.to}`)).toEqual(['A → B', 'C → 目标']);
  });
});

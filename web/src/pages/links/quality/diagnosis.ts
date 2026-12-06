// Pure formatting of a one-off path diagnosis: latency labels and the chain drawn in the dialog.
import type { Diagnosis } from '$lib/types';

/** "失败" for no answer, "<1 ms", one decimal below 10 ms, whole milliseconds above. */
export function latency(rtt: number | null): string {
  if (rtt == null) return '失败';
  if (rtt < 1) return '<1 ms';
  // Compare after rounding so 9.97 reads "10 ms", not "10.0 ms".
  if (Math.round(rtt * 10) < 100) return rtt.toFixed(1) + ' ms';
  return Math.round(rtt) + ' ms';
}

export type ChainItem =
  | { kind: 'node'; name: string; passive: boolean }
  | { kind: 'segment'; label: string; failed: boolean; error: string };
export interface Failure { from: string; to: string; error: string }

/** Nodes interleaved with the segments between them, ending with the target, plus every failed segment. */
export function chain(diagnosis: Diagnosis): { items: ChainItem[]; failures: Failure[] } {
  const items: ChainItem[] = [];
  const failures: Failure[] = [];
  diagnosis.nodes.forEach((node, index) => {
    items.push({ kind: 'node', name: node.name, passive: node.mode === 'passive' });
    const segment = diagnosis.segments[index] ?? { rtt: null, error: '' };
    const failed = segment.rtt == null;
    items.push({ kind: 'segment', label: latency(segment.rtt), failed, error: segment.error });
    const to = diagnosis.nodes[index + 1]?.name ?? diagnosis.target.name;
    if (failed) failures.push({ from: node.name, to, error: segment.error || '原因未知' });
  });
  items.push({ kind: 'node', name: diagnosis.target.name, passive: false });
  return { items, failures };
}

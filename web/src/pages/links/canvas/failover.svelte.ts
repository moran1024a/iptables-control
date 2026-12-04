// Failover preview of the link view: hovering (or tapping) a relay node asks the server where every configuration
// through it would move if that node went offline. Late answers and answers for an older revision are dropped.
import { untrack } from 'svelte';
import { ApiError, errorMessage, get } from '$lib/api';
import type { FailoverPreview, Topology, VertexId } from '$lib/types';
import type { PreviewState } from './FailoverPanel.svelte';

export class FailoverPreviewer {
  state = $state.raw<PreviewState | null>(null);
  private openTimer: ReturnType<typeof setTimeout> | undefined;
  private closeTimer: ReturnType<typeof setTimeout> | undefined;
  private request = 0;

  constructor(
    private link: () => Topology,
    /** Where the panel goes for a card, in viewport pixels. */
    private place: (id: VertexId) => { left: number; top: number },
  ) {}

  open = (id: VertexId, pinned = false) => {
    clearTimeout(this.closeTimer);
    if (this.state?.vertex === id) return;
    this.state = { vertex: id, pinned, loading: true, data: null, error: '', selected: 0, at: 0, ...this.place(id) };
    void this.load();
  };

  close = () => {
    clearTimeout(this.openTimer);
    clearTimeout(this.closeTimer);
    this.request++;
    this.state = null;
  };

  /** Reload an open preview whose answer is older than 2 s. */
  refresh = () => {
    if (this.state && !this.state.loading && Date.now() - this.state.at > 2000) void this.load();
  };

  select = (index: number) => {
    if (this.state) this.state = { ...this.state, selected: index };
  };

  /** The pointer entered or left a card; `eligible` cards open the preview after a short delay. */
  hover = (id: VertexId, inside: boolean, eligible: boolean) => {
    if (this.state?.pinned) return;
    clearTimeout(this.openTimer);
    if (inside && eligible) {
      clearTimeout(this.closeTimer);
      if (this.state?.vertex !== id) this.openTimer = setTimeout(() => this.open(id), 250);
    } else if (!inside && this.state) {
      clearTimeout(this.closeTimer);
      this.closeTimer = setTimeout(this.close, 160);
    }
  };

  /** The pointer is over the panel itself. */
  stay = () => clearTimeout(this.closeTimer);

  leave = () => {
    if (!this.state?.pinned) this.closeTimer = setTimeout(this.close, 160);
  };

  private async load() {
    const current = this.state;
    if (!current) return;
    const mine = ++this.request;
    const link = this.link();
    const revision = link.revision;
    this.state = { ...current, loading: true };
    try {
      const data = await get<FailoverPreview>(`topologies/${link.id}/failover-preview?vertex=${encodeURIComponent(current.vertex)}&revision=${revision}`, { timeout: 5000 });
      if (mine !== this.request || !this.state || data.revision !== untrack(() => this.link().revision)) return;
      this.state = { ...this.state, loading: false, data, error: '', selected: Math.min(this.state.selected, Math.max(0, data.paths.length - 1)), at: Date.now() };
    } catch (err) {
      if (mine !== this.request || !this.state) return;
      this.state = { ...this.state, loading: false, data: null, at: Date.now(), error: err instanceof ApiError && err.status === 409 ? '拓扑已变化，等待刷新' : errorMessage(err) };
    }
  }
}

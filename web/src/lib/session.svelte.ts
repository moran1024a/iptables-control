import { ApiError, get, onUnauthorized, post } from './api';
import type { Me } from './types';

export type SessionStatus = 'loading' | 'offline' | 'anonymous' | 'must-change' | 'ready';

class Session {
  status = $state<SessionStatus>('loading');
  username = $state('');
  admin = $state(false);
  version = $state('');
  /** A sub-account's own expiry and next traffic reset; null for the admin or when unset. */
  expiresAt = $state<number | null>(null);
  cycleEnd = $state<number | null>(null);
  error = $state('');
  private changes = typeof window !== 'undefined' && typeof BroadcastChannel !== 'undefined'
    ? new BroadcastChannel('ictl-session:' + window.location.pathname)
    : null;

  constructor() {
    if (this.changes) this.changes.onmessage = () => location.reload();
    onUnauthorized((mustChange) => {
      this.status = mustChange ? 'must-change' : 'anonymous';
    });
  }

  async load() {
    try {
      const me = await get<Me>('me', { quiet: true });
      this.username = me.username;
      this.admin = me.admin;
      this.version = me.version;
      this.expiresAt = me.expires_at ?? null;
      this.cycleEnd = me.cycle_end ?? null;
      this.status = me.must_change ? 'must-change' : 'ready';
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) this.status = 'anonymous';
      else {
        this.error = err instanceof Error ? err.message : String(err);
        this.status = 'offline';
      }
    }
  }

  /** Re-read the sub-account's term; pages that show it poll this with their quotas. */
  async refreshTerm(signal?: AbortSignal) {
    const me = await get<Me>('me', { quiet: true, signal });
    this.expiresAt = me.expires_at ?? null;
    this.cycleEnd = me.cycle_end ?? null;
  }

  async login(username: string, password: string) {
    await post('login', { username, password }, { quiet: true });
    this.changes?.postMessage('changed');
    await this.load();
  }

  async loginAsChild(id: number, revision: number) {
    await post(`accounts/${id}/login`, { revision });
    this.changes?.postMessage('changed');
    history.replaceState(null, '', '#/');
    location.reload();
  }

  async logout() {
    try {
      await post('logout', {}, { quiet: true });
      this.changes?.postMessage('changed');
    } finally {
      this.status = 'anonymous';
    }
  }

  /** The server keeps this session and drops the account's other sessions. */
  async changeAccount(body: { current_password: string; username: string; password: string }) {
    const result = await post<{ username: string }>('account', body, { quiet: true });
    this.username = result.username;
    if (this.status === 'must-change') this.status = 'ready';
  }
}

export const session = new Session();

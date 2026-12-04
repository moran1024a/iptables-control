// Account actions shared by the list and the detail page: one at a time, each confirmed where the old card confirmed it.
import { del, errorMessage, patch } from '$lib/api';
import { confirm } from '$lib/confirm.svelte';
import { session } from '$lib/session.svelte';
import { toast, toasts } from '$lib/toast.svelte';
import type { Account } from '$lib/types';

export const DISABLE_PROMPT = {
  title: '停用子账户？',
  body: '该账户会立即退出登录，现有订阅链接失效，转发规则等待节点清理。',
  confirmLabel: '停用账户',
  danger: true,
};

export class AccountActions {
  busy = $state(false);

  constructor(private refresh: () => Promise<void>) {}

  /** Runs one action; failures show a toast and reload the list. Resolves true when it went through. */
  private async run(action: () => Promise<boolean>): Promise<boolean> {
    if (this.busy) return false;
    this.busy = true;
    try {
      return await action();
    } catch (err) {
      toast.error(errorMessage(err));
      await this.refresh();
      return false;
    } finally {
      this.busy = false;
    }
  }

  /** `leave` runs once confirmed, before the page reloads: the detail page uses it to drop its unsaved-edits guard. */
  login = (account: Account, unsaved = false, leave?: () => void) =>
    this.run(async () => {
      const ok = await confirm({
        title: `登录子账户「${account.username}」？`,
        confirmLabel: '切换登录',
        body: '当前浏览器将使用该子账户的权限。返回管理员面板时需重新登录。' + (unsaved ? '未保存的修改将被放弃。' : ''),
      });
      if (!ok) return false;
      leave?.();
      await session.loginAsChild(account.id, account.revision);
      return true;
    });

  /** Disabling asks first; enabling does not, but restores neither links nor subscriptions. */
  setEnabled = (account: Account, enabled: boolean) =>
    this.run(async () => {
      if (!enabled && !(await confirm(DISABLE_PROMPT))) return false;
      await patch(`accounts/${account.id}`, { enabled, revision: account.revision });
      if (enabled) toasts.push('子账户已启用。链路需由该账户重新保存，订阅需重新启用。', 'ok', 6000);
      else toast.ok('子账户已停用');
      await this.refresh();
      return true;
    });

  remove = (account: Account) =>
    this.run(async () => {
      const ok = await confirm({
        title: `删除子账户「${account.username}」？`,
        confirmLabel: '删除子账户',
        danger: true,
        body: '登录和订阅将立即失效。节点确认清除该账户的转发规则后，其链路、目标、配置和账户将永久删除。',
      });
      if (!ok) return false;
      await del(`accounts/${account.id}`, { revision: account.revision });
      toast.ok('已开始清理子账户');
      await this.refresh();
      return true;
    });
}

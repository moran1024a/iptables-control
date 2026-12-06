// Account actions shared by the list and the detail page: one at a time, each confirmed where the old card confirmed it.
import { del, errorMessage, patch } from '$lib/api';
import { confirm } from '$lib/confirm.svelte';
import { session } from '$lib/session.svelte';
import { toast, toasts } from '$lib/toast.svelte';
import type { Account } from '$lib/types';

export const DISABLE_PROMPT = {
  title: '停用子账户？',
  body: '该账户会立即退出登录，订阅和转发随即暂停。链路、入口端口和订阅链接都会保留，重新启用后自动恢复。',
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

  /** Disabling asks first; enabling does not: the server resumes forwarding by itself, unless the account has expired. */
  setEnabled = (account: Account, enabled: boolean) =>
    this.run(async () => {
      if (!enabled && !(await confirm(DISABLE_PROMPT))) return false;
      await patch(`accounts/${account.id}`, { enabled, revision: account.revision });
      if (!enabled) toast.ok('子账户已停用，转发已暂停');
      else if (account.expired) toasts.push('子账户已启用，但已到期：延长到期时间后才会恢复登录、订阅和转发。', 'info', 6000);
      else toast.ok('子账户已启用，转发和订阅将自动恢复');
      await this.refresh();
      return true;
    });

  remove = (account: Account) =>
    this.run(async () => {
      const ok = await confirm({
        title: `删除子账户「${account.username}」？`,
        confirmLabel: '删除子账户',
        danger: true,
        body: '删除无法撤销：登录、订阅和转发立即停止，节点确认清除该账户的转发规则后，其链路、目标、配置、订阅和账户将永久删除。如只想暂时停止使用，请改为停用。',
      });
      if (!ok) return false;
      await del(`accounts/${account.id}`, { revision: account.revision });
      toast.ok('已开始删除子账户，等待节点清理转发规则');
      await this.refresh();
      return true;
    });
}

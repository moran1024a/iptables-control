// End-to-end smoke test: the built panel against the real server with sample data.
//   npm run build && npm run e2e
// Starts web/dev/demo_server.py on a free port, drives the system Chrome through the main
// flows of every page and fails on any assertion, uncaught page error or console error.
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createServer } from 'node:net';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const here = dirname(fileURLToPath(import.meta.url));
const repo = resolve(here, '../..');
const python = process.env.ICTL_PYTHON || 'python3';
const webDir = process.env.ICTL_WEB_OUT || resolve(repo, 'server/web');

const freePort = () =>
  new Promise((done) => {
    const probe = createServer().listen(0, '127.0.0.1', () => {
      const { port } = probe.address();
      probe.close(() => done(port));
    });
  });

async function startServer() {
  const port = await freePort();
  const child = spawn(python, [resolve(repo, 'web/dev/demo_server.py'), '--port', String(port), '--web', webDir], {
    stdio: ['ignore', 'pipe', 'pipe'],
    env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' },
  });
  let log = '';
  child.stderr.on('data', (chunk) => (log += chunk));
  const url = await new Promise((done, fail) => {
    const timer = setTimeout(() => fail(new Error('demo server did not start:\n' + log)), 30000);
    child.stdout.on('data', (chunk) => {
      const match = /PANEL (\S+)/.exec(String(chunk));
      if (match) {
        clearTimeout(timer);
        done(match[1]);
      }
    });
    child.on('exit', (code) => fail(new Error(`demo server exited (${code}):\n` + log)));
  });
  return { url, stop: () => child.kill() };
}

function assert(condition, message) {
  if (!condition) throw new Error('assertion failed: ' + message);
}

const server = await startServer();
// The system Chrome by default; ICTL_BROWSER_CHANNEL=bundled uses a browser installed by playwright-core.
const channel = process.env.ICTL_BROWSER_CHANNEL || 'chrome';
const browser = await chromium.launch({ channel: channel === 'bundled' ? undefined : channel, headless: true });
const problems = [];
let step = 'start';
try {
  const context = await browser.newContext({ viewport: { width: 1366, height: 900 }, timezoneId: 'America/New_York' });
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  page.on('pageerror', (error) => problems.push(`[${step}] page error: ${error.message}`));
  page.on('console', (message) => {
    const expected401 = /status of 401/.test(message.text());
    const expected409 = step === 'password edit conflict' && /status of 409/.test(message.text());
    if (message.type() === 'error' && !expected401 && !expected409) problems.push(`[${step}] console: ${message.text()}`);
  });
  const go = async (hash) => {
    await page.evaluate((h) => (location.hash = h), hash);
  };
  const heading = (name) => page.getByRole('heading', { name, level: 1 });

  step = 'static files';
  const root = await page.request.get(server.url);
  assert(root.status() === 200 && /script-src 'self'/.test(root.headers()['content-security-policy'] ?? ''), 'entry document with CSP');
  assert((await page.request.get(server.url + 'assets/../../etc/passwd')).status() === 404, 'no path traversal');
  assert((await page.request.get(server.url + 'nope.js')).status() === 404, 'unknown file is 404');

  step = 'sign in';
  await page.goto(server.url);
  await page.getByLabel('用户名').fill('admin');
  await page.getByLabel('密码').fill('wrong-password');
  await page.getByRole('button', { name: '登录' }).click();
  await page.getByRole('alert').waitFor();
  await page.getByLabel('密码').fill('ictl-demo-pass');
  await page.getByRole('button', { name: '登录' }).click();
  await heading('总览').waitFor();

  step = 'overview';
  await page.getByRole('heading', { name: '需要处理' }).waitFor();
  await page.getByRole('main').locator('a[href="#/nodes"]').first().click();
  await heading('节点').waitFor();

  step = 'nodes';
  await page.getByRole('link', { name: /香港入口/ }).click();
  await page.getByText('接入信息').waitFor();
  await page.getByText('转发规则').first().waitFor();
  await go('#/nodes');
  await page.getByPlaceholder('搜索名称或标签').fill('东京');
  await page.getByRole('link', { name: /东京中转/ }).waitFor();
  assert((await page.getByRole('link', { name: /香港入口/ }).count()) === 0, 'search filters the node list');
  await page.getByRole('button', { name: '清除', exact: true }).click();

  step = 'tag order';
  await page.getByRole('button', { name: '标签', exact: true }).click();
  const tagDialog = page.getByRole('dialog', { name: '节点标签' });
  await tagDialog.getByRole('button', { name: '排序' }).click();
  await tagDialog.getByRole('button', { name: '移动 HK' }).focus();
  for (let i = 0; i < 2; i++) {
    await page.keyboard.press('ArrowDown');
    // The handle moves with its row and takes the focus back on the next frame.
    await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === '移动 HK');
  }
  await tagDialog.getByRole('button', { name: '完成' }).click();
  await tagDialog.getByRole('button', { name: '排序' }).waitFor();
  const tagOrder = await tagDialog.locator('li').allInnerTexts();
  assert(/^JP/.test(tagOrder[0]) && /^高优先级/.test(tagOrder[1]) && /^HK/.test(tagOrder[2]), `tags reordered: ${JSON.stringify(tagOrder)}`);
  await tagDialog.getByRole('button', { name: '关闭' }).last().click();
  const hkRow = (await page.getByRole('link', { name: /香港入口/ }).innerText()).replace(/\s+/g, ' ');
  assert(hkRow.indexOf('高优先级') < hkRow.indexOf('HK'), `node row follows the tag order: ${hkRow}`);

  step = 'create node';
  await page.getByRole('button', { name: '新增节点' }).click();
  const nodeDialog = page.getByRole('dialog', { name: '新增节点' });
  await nodeDialog.getByLabel('名称', { exact: true }).fill('冒烟测试节点');
  await nodeDialog.getByLabel('IP 地址或域名').fill('192.0.2.200');
  await nodeDialog.getByRole('button', { name: '添加副 IP' }).click();
  await nodeDialog.getByLabel('IP 地址', { exact: true }).fill('10.1.0.3');
  const firstAddress = nodeDialog.locator('[data-address-host]').first();
  const handle = nodeDialog.getByRole('button', { name: '移动地址 10.1.0.3' });
  await handle.dragTo(nodeDialog.getByRole('button', { name: '移动地址 192.0.2.200' }));
  assert(await firstAddress.inputValue() === '10.1.0.3', 'dragging a secondary above the primary works');
  await handle.press('ArrowDown');
  assert(await firstAddress.inputValue() === '192.0.2.200', 'arrow keys reorder IPs');
  await handle.press('ArrowUp');
  await nodeDialog.getByLabel('可作为中继节点').check();
  await nodeDialog.getByLabel('TCP 监听端口').fill('36543');
  await nodeDialog.getByRole('button', { name: '保存' }).click();
  await heading('冒烟测试节点').waitFor();
  await page.getByText('一键接入').first().waitFor();
  assert(/#\/nodes\/\d+$/.test(page.url()), 'new node opens its detail page');

  step = 'bind passive node to management relay';
  await page.getByText('192.0.2.200:36543', { exact: true }).first().waitFor();
  const relayPage = new URL(page.url()).hash;
  await page.getByRole('button', { name: '编辑', exact: true }).click();
  const editNode = page.getByRole('dialog', { name: '编辑节点' });
  assert(await editNode.locator('[data-address-host]').first().inputValue() === '10.1.0.3', 'address order persists');
  assert(await editNode.getByLabel('IP 地址或域名').inputValue() === '192.0.2.200', 'sorting keeps the primary');
  await editNode.getByRole('button', { name: '取消' }).click();
  await go('#/nodes');
  await page.getByRole('button', { name: '新增节点' }).click();
  await nodeDialog.getByLabel('名称', { exact: true }).fill('被动中继测试');
  await nodeDialog.getByLabel('IP 地址或域名').fill('192.0.2.201');
  await nodeDialog.getByLabel('同步模式').selectOption('passive');
  const relays = nodeDialog.getByLabel('管理中继');
  assert((await relays.locator('option').count()) === 2, 'only enabled relays and direct mode are selectable');
  await relays.selectOption({ label: '冒烟测试节点 · 离线' });
  await nodeDialog.getByRole('button', { name: '保存' }).click();
  await heading('被动中继测试').waitFor();
  await page.getByText(/--relay .*@192\.0\.2\.200:36543/).first().waitFor();
  await page.getByText(/冒烟测试节点 · 等待同步确认/).waitFor();
  await go(relayPage);
  await page.getByText('查看绑定的被动节点').click();
  await page.getByRole('link', { name: '被动中继测试' }).waitFor();
  await page.getByRole('button', { name: '编辑', exact: true }).click();
  assert(await editNode.getByLabel('中继入口 IP').isDisabled(), 'bound ingress locked');
  await editNode.getByLabel('本机监听 IP').fill('10.1.0.3');
  await editNode.getByRole('button', { name: '保存' }).click();
  await page.getByText('本机监听 10.1.0.3').first().waitFor();

  step = 'force delete with affected relay clients';
  await page.getByRole('button', { name: '更多操作' }).first().click();
  await page.getByText('强制删除', { exact: true }).click();
  await page.getByText(/取消待切换 · 被动中继测试/).waitFor();
  await page.getByRole('button', { name: '继续', exact: true }).click();
  await page.getByRole('button', { name: '确认强制删除' }).click();
  await page.waitForURL(/#\/nodes$/);
  await page.getByRole('heading', { name: '节点', level: 1, exact: true }).waitFor();
  await page.getByRole('link', { name: /被动中继测试/ }).waitFor();
  assert(await page.getByRole('link', { name: /冒烟测试节点/ }).count() === 0, 'deleted relay is removed');

  step = 'targets';
  await go('#/targets');
  await heading('目标').waitFor();
  await page.getByText('业务服务').first().waitFor();
  await page.getByRole('button', { name: '添加目标' }).click();
  const targetDialog = page.getByRole('dialog');
  await targetDialog.getByLabel(/^名称/).fill('冒烟测试目标');
  await targetDialog.getByPlaceholder('203.0.113.10').fill('198.51.100.200');
  await targetDialog.getByPlaceholder('443', { exact: true }).fill('8443');
  await targetDialog.locator('button[type="submit"]').click();
  await page.getByText('冒烟测试目标').first().waitFor();

  step = 'links';
  await go('#/routes');
  await heading('链路').waitFor();
  await page.getByRole('link', { name: /主线路/ }).first().click();
  await heading('主线路').waitFor();
  await page.getByText('东京中转').first().waitFor();
  await page.getByText('路径状态').waitFor();
  const linkId = /#\/routes\/(\d+)/.exec(page.url())[1];

  step = 'link editor';
  await page.getByRole('button', { name: '编辑' }).click();
  await page.getByRole('button', { name: '保存', exact: true }).waitFor();
  await page.getByRole('button', { name: '取消', exact: true }).click();
  await page.getByRole('button', { name: '编辑' }).waitFor();

  step = 'quality';
  await go(`#/routes/${linkId}/quality`);
  await page.getByRole('heading', { name: /网络质量/ }).waitFor();
  let weekRequests = 0;
  const countWeek = (req) => {
    if (req.url().endsWith('/api/quality') && req.postDataJSON()?.range === 604800) weekRequests++;
  };
  page.on('request', countWeek);
  await Promise.all([
    page.waitForResponse((r) => r.url().endsWith('/api/quality') && r.request().postDataJSON()?.range === 604800 && r.ok()),
    page.getByRole('tab', { name: '7 天' }).click(),
  ]);
  page.off('request', countWeek);
  assert(weekRequests === 1, 'a single range change must fetch the week exactly once');

  step = 'configs';
  await go('#/configs');
  await heading('配置').waitFor();
  await page.getByText('配置 0001').first().waitFor();

  step = 'generated configuration order';
  const sortConfigs = async () => {
    await page.getByRole('main').getByRole('button', { name: '更多操作', exact: true }).first().click();
    await page.getByRole('menuitem', { name: '链路配置排序' }).click();
    await page.locator('[data-sort-item]').first().waitFor();
  };
  await sortConfigs();
  const rows = page.locator('[data-sort-item]');
  const handles = page.getByRole('button', { name: '移动此项' });
  await handles.first().press('ArrowDown');
  await page.getByRole('button', { name: '取消', exact: true }).click();
  await page.getByRole('button', { name: '放弃', exact: true }).click();
  await sortConfigs();
  assert((await rows.first().innerText()).includes('C0001'), 'cancel restores configuration order');
  assert(await page.getByRole('button', { name: /移动分组/ }).count() === 0, 'configuration groups are fixed');
  const first = await handles.first().boundingBox();
  const last = await rows.last().boundingBox();
  await page.mouse.move(first.x + first.width / 2, first.y + first.height / 2);
  await page.mouse.down();
  await page.mouse.move(first.x + first.width / 2, last.y + last.height - 2);
  await page.mouse.up();
  const [refreshed] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith('/api/configs') && r.request().method() === 'GET'),
    page.getByRole('button', { name: '完成', exact: true }).click(),
  ]);
  const order = (await refreshed.json()).configs.filter((c) => c.source === 'topology').map((c) => c.code);
  assert(order.join() === 'C0002,C0003,C0001', 'drag persists order across links in the same group');
  const choices = await (await page.request.get(server.url + 'api/subscriptions')).json();
  assert(choices.subscriptions[0].configuration_ids.join() === '2,1', 'subscription follows configuration order');

  step = 'subscriptions';
  await go('#/subscriptions');
  await heading('订阅').waitFor();
  await page.getByText('手机客户端').first().waitFor();
  const subscription = await page.locator('input[readonly]').first().inputValue();
  assert(/\/sub\/[0-9a-f]{64}/.test(subscription), 'subscription URL is shown');
  const fetched = await page.request.get(subscription.replace(/^https?:\/\/[^/]+/, new URL(server.url).origin));
  assert(fetched.status() === 200 && (await fetched.text()).length > 20, 'subscription URL returns content');

  step = 'settings';
  await go('#/settings');
  await heading('设置').waitFor();
  const { version } = await (await page.request.get(server.url + 'api/me')).json();
  await page.getByText(version, { exact: true }).first().waitFor();

  step = 'subaccount';
  await page.getByRole('link', { name: '打开用户' }).click();
  await heading('用户').waitFor();
  await page.getByRole('button', { name: '新建子账户' }).first().click();
  const accountDialog = page.getByRole('dialog', { name: '新建子账户' });
  await accountDialog.getByLabel('用户名').fill('smoke-member');
  await accountDialog.getByRole('button', { name: '生成', exact: true }).click();
  assert((await accountDialog.getByLabel('密码', { exact: false }).inputValue()).length >= 16, 'password generation');
  await accountDialog.getByRole('button', { name: '隐藏', exact: true }).click();
  await accountDialog.getByLabel('密码').fill('smoke-member-password');
  // Account dates are entered and shown in UTC+8, whatever the browser's time zone.
  const utc8 = (seconds) => new Date((seconds + 8 * 3600) * 1000).toISOString();
  const expiry = Math.floor(Date.now() / 1000) + 7 * 86400;
  await accountDialog.getByLabel('到期时间').fill(utc8(expiry).slice(0, 19));
  await accountDialog.getByLabel('备注').fill('冒烟备注');
  await accountDialog.getByLabel('流量重置周期').selectOption('month');
  const anchor = utc8(Math.floor(Date.now() / 1000)).slice(0, 10);
  assert((await accountDialog.getByLabel('周期对齐日期').inputValue()) === anchor, 'cycle starts today in UTC+8');
  await accountDialog.getByRole('checkbox', { name: /香港入口/ }).check();
  await accountDialog.getByRole('checkbox', { name: /东京中转/ }).check();
  await accountDialog.getByRole('button', { name: '保存' }).click();
  await heading('smoke-member').waitFor();
  assert(/#\/accounts\/\d+$/.test(page.url()), 'new account opens its detail page');
  await page.getByText(/冒烟备注 · 创建于 .* · 从未登录/).waitFor();
  const section = (name) => page.locator('section').filter({ has: page.getByRole('heading', { name, exact: true }) });
  await section('流量周期').getByText('每 1 个月').waitFor();
  await section('流量周期').getByText(anchor, { exact: false }).first().waitFor();
  await section('基本信息').getByLabel('配置数量上限').fill('2');
  await section('基本信息').getByRole('button', { name: '保存' }).click();
  await section('节点与额度').getByLabel('香港入口 流量额度（GB）').fill('10');
  await section('节点与额度').getByLabel('隐藏 东京中转 地址', { exact: true }).check();
  // Waits until the first save and its reload are done, then saves the second section.
  await section('节点与额度').getByRole('button', { name: '保存' }).click();
  await section('节点与额度').getByRole('button', { name: '取消' }).waitFor({ state: 'detached' });
  await section('流量周期').getByLabel('重置间隔').fill('2');
  await section('流量周期').getByRole('button', { name: '保存' }).click();
  await section('流量周期').getByText('每 2 个月').waitFor();
  await section('节点与额度').getByText(/本期已用/).first().waitFor();
  const accounts = await (await page.request.get(server.url + 'api/accounts')).json();
  const saved = accounts.accounts.find((a) => a.username === 'smoke-member');
  const nodeId = (name) => accounts.nodes.find((n) => n.name === name)?.id;
  assert(saved?.expires_at === expiry, 'account expiry is saved in epoch seconds');
  assert(saved.note === '冒烟备注' && saved.cycle?.unit === 'month' && saved.cycle.count === 2 && saved.cycle.anchor === anchor && saved.cycle_end > Date.now() / 1000,
    'note and cycle are saved');
  assert(saved.max_configs === 2 && saved.traffic[nodeId('香港入口')]?.limit_gb === 10 && saved.hidden_node_ids.includes(nodeId('东京中转')),
    'both detail sections are saved');
  step = 'password edit conflict';
  const basic = section('基本信息');
  await basic.getByLabel('重置密码', { exact: true }).fill('stale-draft-password');
  const reloaded = page.waitForResponse(async (response) =>
    response.url() === server.url + 'api/accounts' && response.request().method() === 'GET' &&
    (await response.json()).accounts.find((a) => a.id === saved.id)?.revision === saved.revision + 1);
  assert((await page.request.patch(server.url + 'api/accounts/' + saved.id, {
    data: { password: 'smoke-member-password', revision: saved.revision },
  })).ok(), 'another administrator resets the password');
  await (await reloaded).finished();
  await basic.getByRole('button', { name: '保存' }).click();
  await basic.getByText('账户已变更，请刷新后重试').waitFor();
  await basic.getByRole('button', { name: '重新载入' }).click();
  await basic.getByRole('button', { name: '取消' }).waitFor({ state: 'hidden' });

  step = 'subaccount';
  assert((await page.request.post(server.url + 'api/accounts', { data: { username: 'smoke-other', password: 'smoke-other-password' } })).ok(),
    'second account for the search');
  await page.getByRole('link', { name: '用户', exact: true }).first().click();
  await heading('用户').waitFor();
  const accountRows = page.getByRole('list', { name: '子账户' }).getByRole('listitem');
  await accountRows.filter({ hasText: 'smoke-other' }).waitFor();
  await page.getByPlaceholder('搜索用户名').fill('SMOKE-M');
  await accountRows.filter({ hasText: 'smoke-other' }).waitFor({ state: 'detached' });
  assert((await accountRows.count()) === 1 && (await accountRows.filter({ hasText: 'smoke-member' }).count()) === 1, 'search narrows the list to the member');
  await accountRows.filter({ hasText: '冒烟备注' }).filter({ hasText: '从未登录' }).waitFor();
  const member = await browser.newPage();
  try {
    await member.goto(server.url);
    await member.getByLabel('用户名').fill('smoke-member');
    await member.getByLabel('密码').fill('smoke-member-password');
    await member.getByRole('button', { name: '登录' }).click();
    await member.getByRole('heading', { name: '总览', level: 1 }).waitFor();
    await member.evaluate(() => (location.hash = '#/nodes'));
    await member.getByText(/账户 .* 到期 · 流量额度 .* 重置（UTC\+8）/).waitFor();
    await member.getByRole('link', { name: /香港入口/ }).getByText(/本期已用/).waitFor();
    await member.getByRole('link', { name: /香港入口/ }).click();
    await member.getByRole('heading', { name: '连接地址' }).waitFor();
    await member.getByText(/剩余 10 GB/).waitFor();
    assert(!(await member.getByText('接入信息').count()), 'shared node has read-only details');
    await member.evaluate(() => (location.hash = '#/nodes'));
    await member.getByRole('link', { name: /东京中转/ }).click();
    await member.getByText('地址已隐藏 · 仅中转').waitFor();
    assert(!(await member.getByText('192.0.2.2', { exact: true }).count()), 'relay IP is hidden');
    await member.evaluate(() => (location.hash = '#/targets'));
    await member.getByRole('heading', { name: '目标', level: 1 }).waitFor();
    const targets = await member.request.get(server.url + 'api/targets');
    assert(targets.ok() && (await targets.json()).targets.length === 0, 'subaccount has independent targets');
    await member.evaluate(() => (location.hash = '#/configs'));
    await member.getByText('0 / 2 项', { exact: true }).waitFor();
    await member.evaluate(() => (location.hash = '#/settings'));
    await member.getByRole('heading', { name: '账号', exact: true }).waitFor();
    assert(!(await member.getByRole('button', { name: '新建子账户' }).count()), 'subaccount cannot manage accounts');
    assert(!(await member.locator('a[href="#/accounts"]').count()), 'subaccount has no 用户 menu');
    await member.evaluate(() => (location.hash = '#/accounts'));
    await member.getByRole('heading', { name: '总览', level: 1 }).waitFor();
    await member.evaluate(() => (location.hash = '#/routes/new'));
    await member.getByRole('heading', { name: '资源库' }).waitFor();
    await member.getByRole('tab', { name: '入口', exact: true }).click();
    assert(!(await member.getByRole('button', { name: /东京中转/ }).count()), 'private relay stays out of entry picker');
    await member.getByRole('tab', { name: '节点', exact: true }).click();
    await member.getByRole('button', { name: /东京中转/ }).click();
    await member.getByText('地址 1', { exact: true }).first().waitFor();
  } finally {
    await member.close();
  }

  step = 'admin login as member';
  const memberRow = page.getByRole('listitem').filter({ hasText: 'smoke-member' });
  const accountsTab = await context.newPage();
  await accountsTab.goto(server.url + '#/accounts');
  await accountsTab.getByRole('button', { name: '新建子账户' }).first().waitFor();
  await memberRow.getByRole('button', { name: '以此账户登录' }).click();
  await page.getByRole('dialog').getByRole('button', { name: '切换登录' }).click();
  await heading('总览').waitFor();
  await accountsTab.locator('aside').getByText('smoke-member', { exact: true }).waitFor();
  assert(!(await accountsTab.getByRole('button', { name: '新建子账户' }).count()), 'other tab drops admin controls');
  await accountsTab.close();
  const me = await (await page.request.get(server.url + 'api/me')).json();
  assert(me.username === 'smoke-member' && !me.admin, 'browser uses an ordinary member session');
  await page.getByRole('button', { name: '退出登录' }).first().click();
  await page.getByLabel('用户名').fill('admin');
  await page.getByLabel('密码').fill('ictl-demo-pass');
  await page.getByRole('button', { name: '登录' }).click();
  await heading('总览').waitFor();

  step = 'delete subaccount';
  await go('#/accounts');
  await memberRow.getByRole('button', { name: '更多操作' }).click();
  await page.getByRole('menuitem', { name: '删除' }).click();
  await page.getByRole('dialog').getByRole('button', { name: '取消' }).click();
  await memberRow.getByRole('button', { name: '更多操作' }).click();
  await page.getByRole('menuitem', { name: '删除' }).click();
  await page.getByRole('dialog').getByRole('button', { name: '删除子账户' }).click();
  await memberRow.waitFor({ state: 'detached' });

  step = 'unknown route';
  await go('#/does-not-exist');
  await heading('总览').waitFor();

  step = 'mobile layout';
  await page.setViewportSize({ width: 390, height: 800 });
  for (const [hash, title] of [['#/routes', '链路'], ['#/accounts', '用户']]) {
    await go(hash);
    await heading(title).waitFor();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert(overflow <= 1, `no horizontal overflow on a phone at ${hash} (got ${overflow}px)`);
  }
  await page.setViewportSize({ width: 1366, height: 900 });

  step = 'sign out';
  await page.getByRole('button', { name: '退出登录' }).first().click();
  await page.getByRole('button', { name: '登录', exact: true }).waitFor();
  assert((await page.request.get(server.url + 'api/nodes')).status() === 401, 'session ended on the server');
} catch (error) {
  problems.push(`[${step}] ${error.message.split('\n').slice(0, 4).join('\n')}`);
} finally {
  await browser.close();
  server.stop();
}
if (problems.length) {
  console.error('SMOKE TEST FAILED\n' + problems.join('\n'));
  process.exit(1);
}
console.log('smoke test passed');

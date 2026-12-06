#!/usr/bin/env node
/**
 * 腾讯云秒杀 —— 浏览器兜底通道（CDP 连接你自己开的 Chrome）
 *
 *   node qcloud_snipe_ui.js export   从 9222 的 Chrome 导出登录 Cookie → cookies.json
 *   node qcloud_snipe_ui.js ui       轮询点「立即抢购」→「立即购买」，然后停手交给人
 *   node qcloud_snipe_ui.js pay      打开待支付订单页
 *
 * 前置：先彻底退出所有 Chrome，再用调试端口启动（别用日常 profile）：
 *   Windows : "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir=%TEMP%\cdp-cloud
 *   macOS   : "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --remote-debugging-port=9222 --user-data-dir=/tmp/cdp-cloud
 *   Linux   : google-chrome --remote-debugging-port=9222 --user-data-dir=/tmp/cdp-cloud
 *
 * 环境变量：
 *   CDP_URL       默认 http://127.0.0.1:9222
 *   ACTIVITY_URL  默认轻量活动页
 *   CARD_MATCH    卡片文案正则，默认 3.1x元/月|4核4G|4H4G
 *   POLL_MS       轮询间隔，默认 30
 */
const { chromium } = require('playwright');
const fs = require('fs');
const net = require('net');
const path = require('path');

const CDP_URL = process.env.CDP_URL || 'http://127.0.0.1:9222';
const ACTIVITY_URL =
  process.env.ACTIVITY_URL ||
  'https://cloud.tencent.com/act/pro/lhsale?page=lighthouse2021';
const PAY_URL = 'https://console.cloud.tencent.com/expense/deal';
const CARD_MATCH = new RegExp(process.env.CARD_MATCH || '3\\.1\\d?\\s*元/月|4核4G|4H4G|4c4g', 'i');
const POLL_MS = Number(process.env.POLL_MS || 30);
const BUY_TEXT = /立即抢购|马上抢|立即秒杀|立即购买|去抢购/;
const SOLD_TEXT = /售罄|已抢光|抢完|无库存|已结束|已下架/;
const DIALOG_BTN = /立即购买|确认下单|去下单|确认/;
const STATE = path.join(__dirname, 'state');
const COOKIE_FILE = path.join(__dirname, 'cookies.json');

const log = (...a) => console.log(new Date().toISOString().slice(11, 23), ...a);

function portOpen(port) {
  return new Promise((resolve) => {
    const s = net.createConnection(port, '127.0.0.1', () => {
      s.destroy();
      resolve(true);
    });
    s.on('error', () => resolve(false));
    s.setTimeout(600, () => {
      s.destroy();
      resolve(false);
    });
  });
}

async function connect() {
  if (!(await portOpen(9222))) {
    console.error('[!] 9222 无响应，说明没有带调试端口的 Chrome。按文件顶部注释启动 Chrome 后重试。');
    process.exit(1);
  }
  const browser = await chromium.connectOverCDP(CDP_URL);
  const context = browser.contexts()[0] || (await browser.newContext());
  return { browser, context };
}

async function pickPage(context) {
  for (const p of context.pages()) {
    try {
      const u = p.url();
      if (u.includes('cloud.tencent.com') && u.includes('/act')) return p;
    } catch (_) {}
  }
  const p = await context.newPage();
  await p.goto(ACTIVITY_URL, { waitUntil: 'domcontentloaded' });
  return p;
}

async function findCard(page) {
  const cards = page.locator('.uno3-buy-card, [class*="buy-card"], [class*="goods-card"]');
  const n = await cards.count().catch(() => 0);
  for (let i = 0; i < n; i++) {
    const c = cards.nth(i);
    const t = ((await c.innerText().catch(() => '')) || '').replace(/\s+/g, ' ');
    if (CARD_MATCH.test(t)) return { card: c, text: t.slice(0, 100) };
  }
  return null;
}

async function modeExport() {
  const { browser, context } = await connect();
  const page = await pickPage(context);
  const uin = await page
    .evaluate(() => (document.cookie.match(/(?:^|;\s*)uin=([^;]+)/) || [])[1] || '')
    .catch(() => '');
  log(`页面 ${page.url()}`);
  log(`uin=${uin || '(未登录)'}`);
  if (!/skey=/.test(await page.evaluate(() => document.cookie).catch(() => ''))) {
    log('[!] document.cookie 里没有 skey（多半是 HttpOnly）。只要页面右上角已登录即可，继续导出。');
  }
  const cookies = await context.cookies([
    'https://cloud.tencent.com',
    'https://act-api.cloud.tencent.com',
  ]);
  fs.writeFileSync(COOKIE_FILE, JSON.stringify(cookies, null, 2));
  const names = cookies.map((c) => c.name);
  log(`已写 ${COOKIE_FILE}：${cookies.length} 条`);
  log(`skey=${names.includes('skey') ? 'OK' : '缺失'}  uin=${names.includes('uin') ? 'OK' : '缺失'}`);
  if (!names.includes('skey')) {
    log('[!] 缺 skey → 在浏览器里登录 cloud.tencent.com，登录完再跑一次 export');
    process.exitCode = 2;
  }
  await browser.close().catch(() => {});
}

async function modeUi() {
  const { context } = await connect();
  const page = await pickPage(context);
  log(`目标页 ${page.url()}`);
  let last = '';
  let i = 0;
  let fired = false;

  while (!fired) {
    const found = await findCard(page);
    if (found) {
      const btn = found.card.locator('button, .uno3-buy-card__btn').first();
      const state = ((await btn.innerText().catch(() => '')) || '').trim() || '(空)';
      if (state !== last) {
        log(`卡片 ${found.text}`);
        log(`按钮 ${state}`);
        last = state;
      }
      if (BUY_TEXT.test(state) && !SOLD_TEXT.test(state)) {
        log('[!] 可抢，点击');
        await btn.click({ timeout: 2500 }).catch((e) => log('[x] 点击失败', e.message));
        fired = true;
        break;
      }
      if (SOLD_TEXT.test(state) && i % 200 === 0) log(`[.] ${state}，继续守`);
    } else if (i === 0 || i % 400 === 0) {
      log('[.] 未匹配到卡片（页面没加载完或文案变了，可用 CARD_MATCH 覆盖）');
    }
    await new Promise((r) => setTimeout(r, POLL_MS));
    i++;
  }

  const dlgBtn = page
    .locator('.uno3-buy-dialog button.uno3-button--primary, .uno3-dialog-footer-btn button')
    .filter({ hasText: DIALOG_BTN })
    .first();
  try {
    await dlgBtn.waitFor({ state: 'visible', timeout: 15000 });
    await dlgBtn.click({ timeout: 3000 });
    log('[!] 已点「立即购买」，后面选配置/付款请你手动完成');
  } catch (e) {
    log('[!] 没等到侧栏按钮，请手动点：' + e.message);
  }

  fs.mkdirSync(STATE, { recursive: true });
  await page
    .screenshot({ path: path.join(STATE, `ui-${Date.now()}.png`) })
    .catch(() => {});
  log('[!] Chrome 保持打开。订单 30 分钟内付款：' + PAY_URL);
  process.exit(0); // 只断开 CDP，不关浏览器
}

async function modePay() {
  const { context } = await connect();
  const page = await context.newPage();
  await page.goto(PAY_URL, { waitUntil: 'domcontentloaded' });
  log('[!] 已打开待支付订单页，请手动付款');
}

(async () => {
  const mode = process.argv[2] || 'ui';
  if (mode === 'export') return modeExport();
  if (mode === 'pay') return modePay();
  if (mode === 'ui') return modeUi();
  console.error('用法: node qcloud_snipe_ui.js [export|ui|pay]');
  process.exit(64);
})().catch((e) => {
  console.error('[x]', e && e.message ? e.message : e);
  process.exit(1);
});

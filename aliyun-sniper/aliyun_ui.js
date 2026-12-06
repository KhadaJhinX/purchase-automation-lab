#!/usr/bin/env node
/**
 * aliyun_ui.js —— 阿里云抢购「页面层」执行器
 *
 * 为什么必须有这一层：阿里云下单走 common-buy 下单页，必须有登录态，
 * 接口层（queryPrice / queryActivityInventory）只能看不能买。所以真正点下去
 * 这件事只能借你自己已经登录的 Chrome 去做。
 *
 * 特点：零依赖。只用 Node 内置的 fetch 和 WebSocket（Node ≥ 22），
 *       不需要 playwright / puppeteer / selenium。
 *
 * 用法
 *   node aliyun_ui.js plan  --cdp http://127.0.0.1:9222 --url <活动页> --match 2核2G
 *   node aliyun_ui.js snipe --cdp http://127.0.0.1:9222 --url <活动页> --match 2核2G
 *                            --target 38 [--fallback 68] [--max-ms 45000] [--at <epochMs>]
 *
 * 前提：Chrome 必须先带调试端口启动（见 README「准备浏览器」）：
 *       把原窗口全关掉后执行 —— 否则调试端口不生效。
 */
'use strict';

const [, , CMD, ...rest] = process.argv;

// ------------------------------------------------------------ 参数
function parseArgs(argv) {
  const o = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith('--')) continue;
    const k = a.slice(2);
    const v = argv[i + 1] && !argv[i + 1].startsWith('--') ? argv[++i] : 'true';
    o[k] = v;
  }
  return o;
}
const A = parseArgs(rest);
const CDP = (A.cdp || 'http://127.0.0.1:9222').replace(/\/$/, '');

// ------------------------------------------------------------ 日志
const T0 = Date.now();
function log(msg) {
  const t = ((Date.now() - T0) / 1000).toFixed(2).padStart(6);
  console.log(`[+${t}s] ${msg}`);
}
function die(msg) {
  console.error(`[FATAL] ${msg}`);
  process.exit(2);
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ------------------------------------------------------------ CDP 客户端
class CDPClient {
  constructor(url) {
    this.ws = null;
    this.url = url;
    this.id = 0;
    this.pending = new Map();
    this.events = [];
  }
  async connect() {
    this.ws = new WebSocket(this.url);
    await new Promise((res, rej) => {
      this.ws.onopen = res;
      this.ws.onerror = (e) => rej(new Error('ws error: ' + (e.message || 'open failed')));
    });
    this.ws.onmessage = (ev) => {
      let m;
      try { m = JSON.parse(ev.data); } catch { return; }
      if (m.id && this.pending.has(m.id)) {
        const { res, rej } = this.pending.get(m.id);
        this.pending.delete(m.id);
        if (m.error) rej(new Error(m.error.message || JSON.stringify(m.error)));
        else res(m.result);
      } else if (m.method) {
        this.events.push(m);
        if (this.events.length > 400) this.events.shift();
      }
    };
    this.ws.onclose = () => { this.closed = true; };
  }
  send(method, params = {}, timeoutMs = 20000) {
    if (this.closed) return Promise.reject(new Error('ws closed'));
    const id = ++this.id;
    return new Promise((res, rej) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        rej(new Error(`${method} 超时`));
      }, timeoutMs);
      this.pending.set(id, {
        res: (v) => { clearTimeout(timer); res(v); },
        rej: (e) => { clearTimeout(timer); rej(e); },
      });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  /** 在页面里跑一段表达式，返回 JS 值 */
  async eval(expression, timeoutMs = 15000) {
    const r = await this.send('Runtime.evaluate', {
      expression, returnByValue: true, awaitPromise: true,
    }, timeoutMs);
    if (r && r.exceptionDetails) {
      throw new Error('页面异常: ' + (r.exceptionDetails.text || '') +
        ' ' + (r.exceptionDetails.exception?.description || '').slice(0, 200));
    }
    return r?.result?.value;
  }
  close() { try { this.ws.close(); } catch {} }
}

// ------------------------------------------------------------ 拿页面
async function listTargets() {
  const r = await fetch(`${CDP}/json/list`);
  return r.json();
}

async function pickPage() {
  const ts = await listTargets();
  const pages = ts.filter((t) => t.type === 'page');
  if (!pages.length) return null;
  // 优先已登录的 aliyun 页面
  const aliyun = pages.find((p) => /aliyun\.com/.test(p.url || ''));
  return aliyun || pages[0];
}

async function openPage(url) {
  const u = `${CDP}/json/new?${encodeURIComponent(url)}`;
  let r;
  try {
    r = await fetch(u, { method: 'PUT' });
    if (!r.ok) r = await fetch(u);
  } catch {
    r = await fetch(u);
  }
  const j = await r.json();
  await sleep(400);
  return j;
}

// ------------------------------------------------------------ 等待工具
/** 等 DOM ready；返回最终 readyState */
async function waitReady(c, timeoutMs = 20000, softAfterMs = 7000) {
  // 不等 'complete' —— 阿里云活动页挂了一堆第三方脚本，complete 常常要 20s+，
  // DOM 早就 interactive 了，卡片其实已经能点。interactive 撑过 softAfterMs 就走。
  const t0 = Date.now();
  let st = '', interactiveSince = 0;
  while (Date.now() - t0 < timeoutMs) {
    st = await c.eval('document.readyState').catch(() => '');
    if (st === 'complete') return st;
    if (st === 'interactive') {
      if (!interactiveSince) interactiveSince = Date.now();
      if (Date.now() - interactiveSince > softAfterMs) return st + '(soft)';
    }
    await sleep(180);
  }
  return st || 'timeout';
}

/** 反复滚动 + 探测，直到找到目标卡片；返回最后一次探测结果 */
async function waitCard(c, match, prefer, timeoutMs = 25000) {
  const t0 = Date.now();
  let last = { found: 0, hits: [] };
  let dir = 1;
  while (Date.now() - t0 < timeoutMs) {
    last = await c.eval(findCardJs(match, prefer)).catch(() => last);
    if (last && last.found > 0) return last;
    // 上下扫，把懒加载的卡片都逼出来
    await c.eval(`window.scrollBy(0, ${dir * 600})`).catch(() => {});
    if (Date.now() - t0 > 4000 && dir === 1) {
      const atBottom = await c.eval(
        'window.scrollY + window.innerHeight >= document.body.scrollHeight - 20'
      ).catch(() => false);
      if (atBottom) dir = -1;
    }
    await sleep(260);
  }
  return last;
}

// ------------------------------------------------------------ 页面内脚本片段
/**
 * 选卡器（FIND / CLICK 共用同一套判定，避免"看的是一张、点的是另一张"）
 * 规则：
 *   1) 卡片文案必须包含 --match，且长度 10~900（太外层的大容器排除）
 *   2) 按钮文案优先「抢购」类，其次「购买」类
 *   3) 同一优先级里选文案最短的那张 —— 那才是真正的单张商品卡
 */
const PICKER_SRC = `
  const M = __MATCH__;
  const PREFER = __PREFER__;
  const RX_GRAB = /^(立即抢购|马上抢|立即秒杀|去抢购|抢购|立即领取)$/;
  const RX_BUY  = /^(立即购买|去购买|查看详情)$/;
  function rank(t) { return RX_GRAB.test(t) ? 0 : (RX_BUY.test(t) ? 1 : 9); }
  function pick() {
    const cands = [];
    // 三套卡片结构都要覆盖：
    //   普通商品卡 .goods-item / .ace-marketing-*goods-card
    //   秒杀卡     .flash-sale-card-wrapper > .ace-flash-sale-single-sku-card(.mobile-sku-good-card)
    const nodes = document.querySelectorAll([
      '.goods-item',
      '[class*="goods-item"]',
      '[class*="goods-card"]',
      '[class*="flash-sale-card"]',
      '[class*="ace-flash-sale"]',
      '[class*="sku-good-card"]'
    ].join(','));
    for (const c of nodes) {
      const t = (c.innerText || '').replace(/\\s+/g, ' ').trim();
      if (t.length < 10 || t.length > 900) continue;
      if (!t.includes(M)) continue;
      let best = null;
      for (const e of c.querySelectorAll('a,button,div,span')) {
        const x = (e.innerText || '').replace(/\\s+/g, ' ').trim();
        const r = rank(x);
        if (r === 9) continue;
        if (!best || r < best.r || (r === best.r && x.length < best.x.length)) {
          best = { el: e, x, r };
        }
      }
      if (!best) continue;
      cands.push({ el: c, btn: best.el, btnText: best.x, r: best.r,
                   len: t.length, text: t });
    }
    if (!cands.length) return null;
    const pr = PREFER === 'buy' ? 1 : 0;
    cands.sort((a, b) => {
      const pa = a.r === pr ? 0 : 1, pb = b.r === pr ? 0 : 1;
      return pa - pb || a.len - b.len;
    });
    const top = cands[0];
    // 关键安全闸门：要抢购（rank0）却只找到「立即购买」（rank1）时，直接放弃。
    // 否则会按非活动价下单（380/540），比没抢到更糟。
    if (pr === 0 && top.r !== 0) {
      return { best: null, total: cands.length, onlyBuy: true, buyText: top.btnText };
    }
    return { best: top, total: cands.length };
  }
`;

function render(src, match, prefer) {
  return src
    .replace('__MATCH__', JSON.stringify(match))
    .replace('__PREFER__', JSON.stringify(prefer || 'grab'));
}

/** 诊断：找到哪张卡、按钮什么状态（不点击） */
function findCardJs(match, prefer) {
  return `(() => {
    ${render(PICKER_SRC, match, prefer)}
    const g = pick();
    if (!g) return { url: location.href, found: 0, readyState: document.readyState };
    if (!g.best && g.onlyBuy) {
      return { url: location.href, found: g.total, onlyBuy: true,
               btnText: g.buyText, readyState: document.readyState };
    }
    const b = g.best;
    let raw = '';
    const pb = b.el.querySelector('[class*="sale-progress"], [class*="progress-bar"]');
    if (pb && pb.innerText) raw = pb.innerText;
    if (!raw) { const m = b.text.match(/已抢\s*([0-9.]+%)/); raw = m ? m[1] : ''; }
    const pm = String(raw).match(/([0-9.]+%)/);
    return {
      url: location.href, found: g.total, readyState: document.readyState,
      btnText: b.btnText,
      btnDisabled: !!b.btn.disabled || b.btn.getAttribute('aria-disabled') === 'true',
      progress: pm ? pm[1] : null,
      cardText: b.text.slice(0, 220),
    };
  })()`;
}

/**
 * 两段式点击 —— 这是整套东西快不快的分水岭。
 *
 * 为什么不能每轮都重新选卡：pick() 要对十几个候选节点读 innerText，而 innerText
 * 会强制回流，实测每轮 130~750ms，等于把「快」全赔进去。
 * 所以拆成：
 *   primeJs   —— 重活只干一次：选卡、把按钮和进度条元素挂到 window.__asni 上
 *   fastClick —— 每轮只读 disabled + textContent（都不触发回流）+ 派发点击
 * 元素被 React 重渲染换掉时（document.contains 为 false）自动回到 primeJs。
 */
const primeJs = (match, prefer) => `(() => {
  ${render(PICKER_SRC, match, prefer)}
  const g = pick();
  if (!g) return { primed: false, why: 'card-not-found' };
  if (!g.best) {
    // 只看到「立即购买」类按钮，按非活动价下单的风险太大 → 不点
    return { primed: false, why: 'only-buy', buyText: g.buyText };
  }
  const b = g.best;
  window.__asni = {
    card: b.el,
    btn: b.btn,
    // 进度文案优先取提示元素（._hash_tip 里是「已抢 0%」），进度条本身往往是空 div
  prog: b.el.querySelector('[class*="_hash_tip"], [class*="sale-tip"]') ||
        b.el.querySelector('[class*="sale-progress"], [class*="progress-bar"]'),
    btnText: b.btnText,
  };
  return { primed: true, total: g.total, btnText: b.btnText,
           disabled: !!b.btn.disabled || b.btn.getAttribute('aria-disabled') === 'true' };
})()`;

const fastClickJs = `(() => {
  const s = window.__asni;
  if (!s || !s.btn || !document.contains(s.btn)) return { stale: true };
  const dis = !!s.btn.disabled || s.btn.getAttribute('aria-disabled') === 'true';
  let prog = null;
  try {
    if (s.prog && document.contains(s.prog)) {
      const m = (s.prog.textContent || '').match(/([0-9.]+%)/);
      prog = m ? m[1] : null;
    }
  } catch (e) {}
  try { s.btn.click(); } catch (e) {}
  try {
    for (const ty of ['pointerdown', 'mousedown', 'pointerup', 'mouseup']) {
      s.btn.dispatchEvent(new MouseEvent(ty, { bubbles: true, cancelable: true, view: window }));
    }
  } catch (e) {}
  return { ok: true, wasDisabled: dis, progress: prog, btnText: s.btnText };
})()`;

/** 读当前页面的「已抢」进度（不点击，低成本） */
const fastProbeJs = `(() => {
  const s = window.__asni;
  if (!s || !s.btn || !document.contains(s.btn)) return { stale: true };
  const dis = !!s.btn.disabled || s.btn.getAttribute('aria-disabled') === 'true';
  let prog = null;
  try {
    if (s.prog && document.contains(s.prog)) {
      const m = (s.prog.textContent || '').match(/([0-9.]+%)/);
      prog = m ? m[1] : null;
    }
  } catch (e) {}
  return { ok: true, wasDisabled: dis, progress: prog };
})()`;

/** 在下单/确认页里找「确认订单」类按钮并点击 */
const CONFIRM_JS = `(() => {
  const RX = /^(确认订单|提交订单|立即购买|确认购买|去结算|结算|立即支付|确认支付|创建订单)$/;
  const nodes = [...document.querySelectorAll('a,button,div,span')];
  for (const e of nodes) {
    const x = (e.innerText || '').trim();
    if (!RX.test(x)) continue;
    if (e.offsetParent === null && getComputedStyle(e).display === 'none') continue;
    const dis = !!e.disabled || e.getAttribute('aria-disabled') === 'true' ||
                /disabled|forbid/.test((e.className || '').toString());
    return { found: true, text: x, disabled: dis,
             cls: (e.className || '').toString().slice(0, 100),
             href: e.getAttribute && e.getAttribute('href') };
  }
  return { found: false };
})()`;

const CLICK_CONFIRM_JS = `(() => {
  const RX = /^(确认订单|提交订单|立即购买|确认购买|去结算|结算|立即支付|确认支付|创建订单)$/;
  const nodes = [...document.querySelectorAll('a,button,div,span')];
  for (const e of nodes) {
    const x = (e.innerText || '').trim();
    if (!RX.test(x)) continue;
    if (e.disabled || e.getAttribute('aria-disabled') === 'true') {
      return { clicked: false, why: 'disabled', text: x };
    }
    try { e.scrollIntoView({ block: 'center' }); e.click();
          return { clicked: true, text: x }; }
    catch (err) { return { clicked: false, why: String(err).slice(0, 100) }; }
  }
  return { clicked: false, why: 'no-confirm-button' };
})()`;

/** 抓页面上所有像价格的数字 */
const PRICE_JS = `(() => {
  // 为什么不能「取页面上最小的数字」：
  // 下单页必然还有 原价 540、标准价 380、活动优惠 -502、折合单价 3.17/月、抵扣券 0.00 …
  // 取最小值几乎必然命中 3.17 或 0.00，于是「还没抢就报成功」。
  // 正确做法：先找带「应付/实付/合计/订单金额」这种标签的那一行，标签和金额通常就在同一个
  // 元素里（<div>应付总额：<b>¥38.00</b></div>），取其中最紧凑（textContent 最短）的那个。
  const STRONG_LBL = /(应付总额|应付金额|应付款|实付金额|实付|需支付|待支付|订单金额|合计|总价|支付金额|优惠后|券后价)/;
  const STRONG_RX  = new RegExp(STRONG_LBL.source + '[^0-9]{0,18}([0-9]+(?:\\.[0-9]{1,2})?)');
  const WEAK_LBL   = /(省|优惠|抵扣|立减|折|原价|标准价|划线|单价|每月|月仅|返|赠|预估|参考)/;

  const out = { url: location.href, title: document.title,
                strong: [], weak: [], plain: [], prices: [], labels: [],
                chosen: null };

  const norm = (x) => (x || '').replace(/\\s+/g, ' ').trim();

  // 1) 带合计类标签的行
  let best = null;
  const all = document.body ? document.body.querySelectorAll('*') : [];
  for (const el of all) {
    if (el.children && el.children.length > 60) continue;   // 跳过超大容器
    const t = norm(el.textContent);
    if (!t || t.length > 220) continue;
    // 「优惠后单价 ¥10.55/月」也含合计类词，必须排除，否则它会盖过真正的合计
    if (/单价|\\/月|每月|每台|起|省/.test(t)) continue;
    const m = STRONG_RX.exec(t);
    if (!m) continue;
    const v = parseFloat(m[2]);
    if (!isFinite(v) || v <= 0 || v >= 100000) continue;
    const row = { v: v, text: t.slice(0, 90) };
    out.strong.push(row);
    // 最紧凑的那行最可能是「这一单要付多少」
    if (!best || t.length < best.len) best = { v: v, len: t.length, from: 'strong', text: row.text };
  }

  // 2) 全部 ¥ 金额，用于兜底与日志
  const flat = norm(document.body ? document.body.innerText : '');
  const rx = /[¥￥]\\s*([0-9]+(?:\\.[0-9]{1,2})?)|([0-9]+(?:\\.[0-9]{1,2})?)\\s*元/g;
  let m2, guard = 0;
  while ((m2 = rx.exec(flat)) && guard++ < 400) {
    const v = parseFloat(m2[1] || m2[2]);
    if (isFinite(v) && v > 0 && v < 100000) out.prices.push(v);
  }
  out.plain = out.prices.slice(0, 30);

  // 3) 兜底：若没有合计行，取被排除项之外的最小金额
  if (!best && out.prices.length) {
    const weakNums = new Set();
    for (const el of all) {
      const t = norm(el.textContent);
      if (!t || t.length > 120 || !WEAK_LBL.test(t)) continue;
      for (const mm of t.matchAll(/([0-9]+(?:\\.[0-9]{1,2})?)/g)) {
        const v = parseFloat(mm[1]);
        if (isFinite(v)) weakNums.add(v);
      }
    }
    const cand = out.prices.filter((v) => !weakNums.has(v));
    const pool = cand.length ? cand : out.prices;
    best = { v: Math.min.apply(null, pool), from: cand.length ? 'plain' : 'plain-weak', text: '(无合计行，取最小)' };
  }
  out.chosen = best ? { price: best.v, from: best.from, text: best.text } : null;
  out.snippet = flat.slice(0, 700);
  return out;
})()`;


// 只有真正在「下单/结算」页上才允许点确认按钮。
// 否则一旦点击没跳转，它会在活动页上点「立即购买」，买成完全不同的配置。
const ORDER_URL_RX = /common-buy|buy\.aliyun|cart\.aliyun|\/order|\/trade|billing/i;

// ------------------------------------------------------------ 主流程：snipe
async function cmdSnipe() {
  const url = A.url || 'https://www.aliyun.com/minisite/goods';
  const match = A.match || '2核2G';
  const target = parseFloat(A.target || '38');
  const fallback = A.fallback ? parseFloat(A.fallback) : null;
  const maxMs = parseInt(A.maxMs || A['max-ms'] || '45000', 10);
  const atMs = A.at ? parseInt(A.at, 10) : 0;
  const prefer = A.prefer || 'grab';   // grab=优先抢购按钮, buy=优先立即购买

  log(`参数 match="${match}" target=¥${target}` +
      (fallback ? ` fallback=¥${fallback}` : '') + ` max=${maxMs}ms`);

  let page = await pickPage();
  if (!page) {
    log('没有可用的页面，新建一个');
    page = await openPage(url);
  } else {
    log(`复用页面：${(page.url || '').slice(0, 90)}`);
  }
  if (!page?.webSocketDebuggerUrl) die('拿不到 webSocketDebuggerUrl');

  const c = new CDPClient(page.webSocketDebuggerUrl);
  await c.connect();
  await c.send('Page.enable');
  await c.send('Runtime.enable');
  // 必须：后台标签页会被 Chrome 限速到 ~1Hz，站点自己的倒计时/启用逻辑也会跟着卡，
  // 一定要把活动页顶到前台（实测 hidden 时 100ms 定时器 1.5s 只跑 2 次）。
  try { await c.send('Page.bringToFront'); } catch (e) {}
  const vis = await c.eval('document.visibilityState').catch(() => '?');
  log(`标签页可见性：${vis}` + (vis === 'hidden' ? '（被后台限速，可能影响按钮启用！）' : ''));

  // 1) 到活动页
  log('打开活动页…');
  await c.send('Page.navigate', { url });
  const rs = await waitReady(c, 22000);
  log(`DOM readyState=${rs}`);
  await sleep(600);

  let info = await waitCard(c, match, prefer, 25000);
  if (info && info.found > 0) {
    log(`选中卡片（共 ${info.found} 个候选）：按钮="${info.btnText}" ` +
        `disabled=${info.btnDisabled} 已抢=${info.progress || '?'}`);
    log(`卡片文案：${(info.cardText || '').slice(0, 130)}`);
  } else {
    log('没找到目标卡片 —— 页面可能还没渲染完，或 match 文案不对');
    const t = await c.eval(PRICE_JS).catch(() => null);
    if (t) log('页面片段：' + (t.snippet || '').slice(0, 300));
  }

  // 2) 等到 T-0（若给了 --at）
  if (atMs) {
    const lead = parseInt(A.lead || '0', 10);
    const fireAt = atMs - lead;
    while (Date.now() < fireAt - 300) {
      const left = fireAt - Date.now();
      if (left > 5000) {
        log(`距起手 ${(left / 1000).toFixed(1)}s`);
        await sleep(Math.min(3000, left - 4000));
      } else {
        await sleep(40);
      }
    }
  }

  // 3) 狂点阶段
  const tStart = Date.now();
  let clicks = 0, navigated = false, lastWhy = '', lastSig = '';
  const knownTargets = new Set((await listTargets()).map((t) => t.id));

  while (Date.now() - tStart < maxMs) {
    // 出现新页面（target=_blank 下单页）就转过去
    const ts = await listTargets().catch(() => []);
    const fresh = ts.filter((t) => t.type === 'page' && !knownTargets.has(t.id) &&
                                    /aliyun\.com/.test(t.url || ''));
    if (fresh.length) {
      log(`冒出新页面：${fresh[0].url.slice(0, 110)}`);
      navigated = true;
      const nc = new CDPClient(fresh[0].webSocketDebuggerUrl);
      await nc.connect();
      await nc.send('Page.enable');
      await nc.send('Runtime.enable');
      try { await nc.send('Page.bringToFront'); } catch (e) {}
      c.close();
      return await orderPhase(nc, { target, fallback, maxMs, match });
    }

    // 当前页跳转到 common-buy / buy 也转过去
    const cur = await c.eval('location.href').catch(() => null);
    if (cur && ORDER_URL_RX.test(cur)) {
      log(`跳转到下单页：${cur.slice(0, 110)}`);
      navigated = true;
      return await orderPhase(c, { target, fallback, maxMs, match });
    }

    let r = await c.eval(fastClickJs).catch(() => ({ stale: true }));
    if (!r || r.stale) {
      // 元素被重渲染换掉了，重新选一次卡（重活）
      const pr = await c.eval(primeJs(match, prefer)).catch(() => ({ primed: false }));
      if (!pr.primed) {
        const why = pr.why || 'card-not-found';
        if (lastWhy !== why) {
          lastWhy = why;
          if (why === 'only-buy') {
            log(`只找到「${pr.buyText || '立即购买'}」的卡（非秒杀价），不点，继续等抢购按钮出现`);
            log('  → 若确实想按原价买，加 --prefer buy 显式允许');
          } else {
            log('卡片暂时找不到，继续扫…');
          }
        }
        await sleep(200);
        continue;
      }
      lastWhy = '';
      r = await c.eval(fastClickJs).catch(() => ({ stale: true }));
      if (!r || r.stale) { await sleep(120); continue; }
    }
    clicks++;
    const sig = `${r.wasDisabled}|${r.progress}`;
    if (sig !== lastSig) {
      lastSig = sig;
      log(`状态变化：按钮${r.wasDisabled ? '禁用中' : '可点'}  已抢=${r.progress || '?'}`);
    }
    if (clicks <= 3 || clicks % 100 === 0) {
      log(`点击 #${clicks}  「${r.btnText}」${r.wasDisabled ? '（disabled，事件已派发）' : ''}`);
    }
    await sleep(clicks < 8 ? 60 : 75);
  }

  if (!navigated) {
    log(`超时：${maxMs}ms 内点了 ${clicks} 次，页面始终没进下单页`);
    log('可能原因：还没到点（按钮未激活）/ 已抢光 / 卡片文案变了');
    const t = await c.eval(PRICE_JS).catch(() => null);
    if (t) log('页面片段：' + (t.snippet || '').slice(0, 260));
    c.close();
    return;
  }
}

// ------------------------------------------------------------ 下单页阶段
async function orderPhase(c, { target, fallback, maxMs, match }) {
  try { await c.send('Page.bringToFront'); } catch (e) {}
  const here = await c.eval('location.href').catch(() => '');
  log(`进入下单阶段（${ORDER_URL_RX.test(here || '') ? '已在下单页' : '等待跳转到下单页'}）`);
  const deadline = Date.now() + maxMs;
  let lastLog = 0;
  let clickedOnce = false;
  while (Date.now() < deadline) {
    const url = await c.eval('location.href').catch(() => '');
    const onOrderPage = ORDER_URL_RX.test(url || '');
    const st = await c.eval(CONFIRM_JS).catch(() => ({ found: false }));
    const pr = await c.eval(PRICE_JS).catch(() => null);

    const chosen = pr?.chosen;
    if (chosen) {
      const hit0 = judge(chosen.price, target, fallback);
      // 没有「合计/应付」这类标签兜着的时候，只认精确命中目标价，避免把某个边角数字当成功
      const exact = Math.abs(chosen.price - target) <= 0.02 ||
                    (fallback != null && Math.abs(chosen.price - fallback) <= 0.02);
      const trusted = chosen.from === 'strong' || exact;
      const hit = trusted ? hit0 : null;
      if (!hit && hit0 && !trusted) {
        if (Date.now() - lastLog > 1500) {
          lastLog = Date.now();
          log(`¥${chosen.price} 像命中但不报成功（无合计标签且不等于目标价）`);
        }
      }
      if (!hit && chosen.price < MIN_SANE_PRICE) {
        if (Date.now() - lastLog > 1500) {
          lastLog = Date.now();
          log(`忽略 ¥${chosen.price}（低于 ${MIN_SANE_PRICE} 元，判定为单价/手续费，继续等真实合计）`);
        }
      }
      if (Date.now() - lastLog > 1200) {
        lastLog = Date.now();
        log(`价格 ¥${chosen.price}（${chosen.from}：${(chosen.text || '').slice(0, 40)}）` +
            `  合计候选 ${JSON.stringify((pr.strong || []).slice(0, 5).map((x) => x.v))}` +
            `  页面金额 ${JSON.stringify((pr.prices || []).slice(0, 8))}` +
            (hit ? `  ★${hit}` : ''));
      }
      if (hit === 'target' || hit === 'fallback') {
        log(`=== 命中 ${hit} ¥${chosen.price} ===`);
        log(`URL: ${(pr.url || '').slice(0, 160)}`);
        log('交给人工：核对配置后付款即可（本脚本不代付）。');
        c.close();
        return;
      }
    }

    if (st?.found && !onOrderPage) {
      if (Date.now() - lastLog > 2000) {
        lastLog = Date.now();
        log(`看到「${st.text}」但当前不在下单页，不点（防止买错配置）`);
      }
    } else if (st?.found) {
      if (st.disabled) {
        if (Date.now() - lastLog > 1200) {
          lastLog = Date.now();
          log(`「${st.text}」按钮不可点（可能未开始/售罄），继续等`);
        }
      } else {
        const r = await c.eval(CLICK_CONFIRM_JS).catch((e) => ({ clicked: false, why: String(e) }));
        if (r?.clicked) { clickedOnce = true; log(`点了「${r.text}」`); }
        else log(`确认按钮点不动：${r?.why}`);
        await sleep(1200);
        continue;
      }
    } else if (Date.now() - lastLog > 2000) {
      lastLog = Date.now();
      log('等下单页渲染… ' + ((pr?.snippet || '').slice(0, 120)));
    }
    await sleep(400);
  }
  log('下单阶段超时退出');
  c.close();
}

// 下限保护：页面上的「¥3.17/月」「¥1.58/月」这类单价绝不能算成抢到了。
// 没有这一步，只要 chosen 落到单价上，脚本就会立刻误报成功并停机。
const MIN_SANE_PRICE = parseFloat(A.minPrice || A['min-price'] || '5');

function judge(price, target, fallback) {
  if (!isFinite(price)) return null;
  if (price < MIN_SANE_PRICE) return null;      // 明显是单价/手续费，不是订单金额
  if (price <= target + 1e-9) return 'target';
  if (fallback != null && price <= fallback + 1e-9) return 'fallback';
  return null;
}

// ------------------------------------------------------------ plan
async function cmdPlan() {
  const url = A.url || 'https://www.aliyun.com/minisite/goods';
  const match = A.match || '2核2G';
  const prefer = A.prefer || 'grab';
  let page = await pickPage();
  if (!page) page = await openPage(url);
  const c = new CDPClient(page.webSocketDebuggerUrl);
  await c.connect();
  await c.send('Page.enable');
  await c.send('Runtime.enable');
  try { await c.send('Page.bringToFront'); } catch (e) {}
  const cur = await c.eval('location.href').catch(() => '?');
  log(`当前页面：${cur}`);
  if (!cur || !cur.includes('aliyun')) {
    log('导航到活动页…');
    await c.send('Page.navigate', { url });
  } else {
    log('重载活动页…');
    await c.send('Page.reload', {});
  }
  const rs = await waitReady(c, 22000);
  log(`DOM readyState=${rs}`);
  await sleep(600);
  const info = await waitCard(c, match, prefer, 25000);
  console.log(JSON.stringify(info, null, 2));
  const pr = await c.eval(PRICE_JS).catch(() => null);
  if (pr) console.log('价格候选：', pr.prices.slice(0, 10).join(', '));
  const logged = await c.eval(
    `fetch('https://t.aliyun.com/abs/promotion/queryActivityInventory?activityIds=1913055633380818',` +
    `{credentials:'include'}).then(r=>r.json()).then(d=>d.success).catch(()=>false)`).catch(() => null);
  log(`登录态探测（能带 cookie 请求 abs 接口）：${logged}`);
  c.close();
}

// ------------------------------------------------------------ 入口
(async () => {
  try {
    if (CMD === 'snipe') return await cmdSnipe();
    if (CMD === 'plan') return await cmdPlan();
    if (CMD === 'targets') {
      const ts = await listTargets();
      for (const t of ts) console.log(`${t.type}\t${t.id}\t${(t.url || '').slice(0, 120)}`);
      return;
    }
    console.log(`用法：
  node aliyun_ui.js targets [--cdp http://127.0.0.1:9222]
  node aliyun_ui.js plan    --url <活动页> --match 2核2G [--prefer grab|buy]
  node aliyun_ui.js snipe   --url <活动页> --match 2核2G --target 38 [--fallback 68]
                            [--max-ms 45000] [--at <epochMs>] [--lead 2000]
                            [--prefer grab|buy]`);
    process.exit(1);
  } catch (e) {
    die(e && e.stack ? e.stack.split('\n').slice(0, 4).join(' | ') : String(e));
  }
})();

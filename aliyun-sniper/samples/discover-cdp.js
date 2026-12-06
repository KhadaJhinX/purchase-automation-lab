#!/usr/bin/env node
/**
 * discover-cdp.js —— 用浏览器跑一遍活动页，从真实网络活动里扒参数
 *
 * 为什么需要它：活动页是 Next.js/低代码渲染的，静态 HTML 里几乎没有 activityId
 * 和商品参数（只有 JS 加载后才会请求 queryPrice / queryActivityInventory）。
 * aliyun_sniper.py discover 只能看静态 HTML，抓不到就换这个。
 *
 * 用法：
 *   node samples/discover-cdp.js [活动页URL]
 *
 * 前提：浏览器已带 --remote-debugging-port=9222 启动（见 README「准备浏览器」）。
 *
 * 输出：
 *   - 页面真实发出的 activityIds（queryActivityInventory / query-price 里出现的）
 *   - 商品参数（commodityId / specCode / version_type / app_image / region）
 *   - 直接验证这些 activityId 现在还有没有场次
 */
'use strict';

const CDP = (process.env.CDP || 'http://127.0.0.1:9222').replace(/\/$/, '');
const URL_ARG = process.argv[2] || 'https://www.aliyun.com/minisite/goods';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// 阿里云的活动接口会校验来源，裸请求（无 Origin/Referer）会被拒
const ALI_HEADERS = {
  Accept: 'application/json, text/plain, */*',
  'Accept-Language': 'zh-CN,zh;q=0.9',
  Origin: 'https://www.aliyun.com',
  Referer: 'https://www.aliyun.com/minisite/goods',
  'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ' +
    '(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36',
};

async function main() {
  // 1) 开一个新标签
  let page;
  try {
    const r = await fetch(`${CDP}/json/new?${encodeURIComponent(URL_ARG)}`, { method: 'PUT' });
    page = await r.json();
  } catch {
    const r = await fetch(`${CDP}/json/new?${encodeURIComponent(URL_ARG)}`);
    page = await r.json();
  }
  if (!page?.webSocketDebuggerUrl) throw new Error('拿不到 webSocketDebuggerUrl，浏览器没开调试端口？');

  const ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('ws 连接失败')); });

  let id = 0;
  const pend = new Map();
  const netUrls = [];
  const bodies = [];
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pend.has(m.id)) { pend.get(m.id)(m); pend.delete(m.id); return; }
    if (m.method === 'Network.requestWillBeSent') {
      const u = m.params?.request?.url || '';
      if (/aliyun\.com/.test(u)) netUrls.push(u);
      const post = m.params?.request?.postData;
      if (post && /param=/.test(post)) bodies.push({ url: u, post });
    }
    if (m.method === 'Network.responseReceived') {
      const u = m.params?.response?.url || '';
      if (/aliyun\.com/.test(u)) netUrls.push(u);
    }
  };
  const send = (method, params = {}, t = 30000) => new Promise((res, rej) => {
    const i = ++id;
    pend.set(i, res);
    ws.send(JSON.stringify({ id: i, method, params }));
    setTimeout(() => rej(new Error(method + ' 超时')), t);
  });

  await send('Network.enable');
  await send('Page.enable');
  await send('Runtime.enable');
  await send('Page.bringToFront');

  console.log(`[*] 打开 ${URL_ARG}，等 6 秒收网络活动…`);
  await send('Page.navigate', { url: URL_ARG });
  await sleep(6000);

  // 滚一滚，逼出懒加载模块
  for (let i = 0; i < 8; i++) {
    await send('Runtime.evaluate', { expression: 'window.scrollBy(0,800)' }).catch(() => {});
    await sleep(320);
  }
  await sleep(3500);   // 库存接口有时是滚动后才发，多等一会儿

  // 2) 汇总 activityIds
  const acts = new Set();
  for (const u of netUrls) {
    for (const m of u.matchAll(/activityIds?=(\d{15,20})/g)) acts.add(m[1]);
    for (const m of u.matchAll(/"activityId"\s*:\s*"?(\d{15,20})/g)) acts.add(m[1]);
  }
  for (const b of bodies) {
    for (const m of b.post.matchAll(/activityIds?\\?":?\s*\\?"?(\d{15,20})/g)) acts.add(m[1]);
  }
  console.log('\n=== 抓到的 abs 接口请求 ===');
  const absUrls = [...new Set(netUrls.filter((u) => /\/abs\//.test(u)))].slice(0, 25);
  if (absUrls.length) {
    for (const u of absUrls) console.log('  ' + u.replace(/^https?:\/\//, '').slice(0, 150));
  } else {
    console.log('  （没有 /abs/ 请求）');
  }

  console.log('\n=== activityId ===');
  if (acts.size) {
    for (const a of acts) console.log('  ' + a);
  } else {
    console.log('  （没抓到，可能活动页结构变了）');
  }

  // 3) 从所有 queryPrice 请求体里抽商品参数
  console.log('\n=== queryPrice 请求体（商品参数） ===');
  const found = [];
  for (const b of bodies) {
    if (!/queryPrice/.test(b.url)) continue;
    for (const m of b.post.matchAll(/param=([^&]+)/g)) {
      try {
        const j = JSON.parse(decodeURIComponent(m[1]));
        const c0 = (j.commodities || [])[0];
        if (j && j.commodityId && c0) {
          const comps = {};
          for (const comp of (c0.components || [])) {
            comps[comp.componentCode] = ((comp.instanceProperty || [])[0] || {}).value;
          }
          found.push({
            commodityId: j.commodityId, specCode: c0.specCode, code: c0.commodityCode,
            chargeType: c0.chargeType, cycle: c0.pricingCycle, duration: c0.duration,
            region: comps.region, version: comps.version_type, image: comps.app_image,
          });
        }
      } catch { /* 不是这条 */ }
    }
  }
  // 去重
  const seen = new Set();
  const uniq = found.filter((f) => {
    const k = `${f.commodityId}|${f.specCode}|${f.version || ''}`;
    if (seen.has(k)) return false;
    seen.add(k); return true;
  });
  if (!uniq.length) {
    console.log('  页面没发 queryPrice。把商品卡滚到可视区再试，或直接看下面的 abs 请求列表。');
  }
  // 轻量（swas）的排前面
  uniq.sort((a, b) => (/^swas/.test(b.specCode || '') ? 1 : 0) - (/^swas/.test(a.specCode || '') ? 1 : 0));
  for (const f of uniq) {
    const isSwas = /^swas/.test(f.specCode || '');
    console.log(`  ${isSwas ? '★ 轻量' : '  其他'}  commodityId=${f.commodityId}  specCode=${f.specCode}`);
    console.log(`         version_type=${f.version || '—'}  region=${f.region || '—'}`);
    console.log(`         image=${(f.image || '—')}  ${f.chargeType}/${f.cycle}/${f.duration}`);
  }
  const swas = uniq.find((f) => /^swas/.test(f.specCode || ''));
  if (swas) {
    console.log(`\n[*] 轻量参数：commodityId=${swas.commodityId} specCode=${swas.specCode} version_type=${swas.version}`);
  }

  // 4) 顺手验证场次
  if (acts.size) {
    console.log('\n=== 这些 activityId 现在还有没有场次 ===');
    const ids = [...acts].join(',');
    // 注意：不带 Origin/Referer/UA 会被闸掉，返回
    // "illegal origin, cannot access cross-origin resource"（看起来像「无场次」，其实是没进去）
    const r = await fetch(`https://t.aliyun.com/abs/promotion/queryActivityInventory?activityIds=${ids}&preView=true`,
      { headers: ALI_HEADERS });
    if (!r.ok) console.log(`  [!] 库存接口 HTTP ${r.status}`);
    const j = await r.json().catch(() => ({}));
    if (j.success === false) console.log(`  [!] 库存接口拒绝：${j.message || j.code}`);
    for (const a of acts) {
      const rows = (j.data || {})[a] || [];
      if (!rows.length) { console.log(`  ${a}: 无场次（已失效）`); continue; }
      console.log(`  ${a}:`);
      for (const row of rows) {
        const t = (ms) => new Date(ms).toLocaleString('zh-CN', { hour12: false });
        console.log(`     ${t(row.startTime)} → ${t(row.endTime)}  已售 ${row.progress}%`);
      }
    }
    const live = [...acts].filter((a) => ((j.data || {})[a] || []).length);
    if (live.length) {
      console.log(`\n[*] 有场次的活动写进 state/config.json： "activity_ids": [${live.map((x) => `"${x}"`).join(', ')}]`);
    } else {
      console.log('\n[!] 抓到的 activityId 都已无场次——活动换了，把上面的提示当成线索再找。');
    }
  }

  ws.close();
  process.exit(0);
}

main().catch((e) => { console.error('[FATAL]', e.message || e); process.exit(1); });

/**
 * page-snippet.js —— 阿里云抢购「零配置版」（F12 控制台直接粘）
 *
 * 什么时候用它：不想开调试端口、不想装任何东西，只想在已经登录的浏览器里
 * 到点猛点。把本文件全文复制，粘到活动页的 Console 里回车即可。
 *
 * 用法：
 *   1. 登录 aliyun.com，打开 https://www.aliyun.com/minisite/goods
 *   2. 控制台跑：__asniper.go({ match: '2核2G', target: 38, fallback: 68 })
 *      —— 到点前几分钟跑就行，它会自己等着
 *   3. 想停：__asniper.stop()
 *
 * 原理：阿里云的抢购按钮 <button> 在未开始时是 disabled 的，点它没有任何副作用，
 * 但一旦 JS 把它改成可点，我们那一下就已经落在正确位置 —— 这就是攻略里那句
 * 「不用等按钮出现再点」的技术解释。所以本脚本无视 disabled 一路点。
 *
 * 它不改任何页面样式，不发送任何请求，只是模拟点击。
 */
(() => {
  // ---------------------------------------------------------- 配置
  const DEFAULTS = {
    match: '2核2G',       // 卡片文案关键字
    prefer: 'grab',       // grab=优先「立即抢购」, buy=优先「立即购买」
    target: 38,           // 目标价（元）
    fallback: 68,         // 保底价（元），设 null 关闭
    intervalMs: 110,      // 点击间隔；太快没必要，阿里云按钮有防抖
    giveUpMin: 30,        // 最长跑多少分钟
    verbose: true,
  };

  let cfg = { ...DEFAULTS };
  let timer = null, deadline = 0, clicks = 0, lastState = '', stopped = false;
  let CACHE = null;   // {card, btn, btnText, prog}，避免每轮重选卡

  const RX_GRAB = /^(立即抢购|马上抢|立即秒杀|去抢购|抢购|立即领取)$/;
  const RX_BUY = /^(立即购买|去购买|查看详情)$/;
  const RX_CONFIRM = /^(确认订单|提交订单|立即购买|确认购买|去结算|结算|立即支付|确认支付|创建订单)$/;

  function log(...a) { if (cfg.verbose) console.log('%c[asniper]', 'color:#ff6a00;font-weight:bold', ...a); }

  // ---------------------------------------------------------- 选卡
  // 注意：统一用 textContent 而不是 innerText。
  // innerText 会强制同步回流，十几张卡每轮读一遍能把间隔从 70ms 拖到 700ms。
  function txt(el) {
    return ((el && el.textContent) || '').replace(/\s+/g, ' ').trim();
  }

  function pick() {
    const nodes = document.querySelectorAll([
      '.goods-item', '[class*="goods-item"]', '[class*="goods-card"]',
      '[class*="flash-sale-card"]', '[class*="ace-flash-sale"]', '[class*="sku-good-card"]',
    ].join(','));
    const cands = [];
    for (const c of nodes) {
      const t = txt(c);
      if (t.length < 10 || t.length > 900) continue;
      if (!t.includes(cfg.match)) continue;
      let best = null;
      for (const e of c.querySelectorAll('a,button,div,span')) {
        const x = txt(e);
        const r = RX_GRAB.test(x) ? 0 : (RX_BUY.test(x) ? 1 : 9);
        if (r === 9) continue;
        if (!best || r < best.r || (r === best.r && x.length < best.x.length)) {
          best = { el: e, x, r };
        }
      }
      if (best) cands.push({ el: c, btn: best.el, btnText: best.x, r: best.r, len: t.length, text: t });
    }
    if (!cands.length) return null;
    const pr = cfg.prefer === 'buy' ? 1 : 0;
    cands.sort((a, b) => (a.r === pr ? 0 : 1) - (b.r === pr ? 0 : 1) || a.len - b.len);
    const top = cands[0];
    // 要抢购却只找到「立即购买」→ 放弃。点了就是按 ¥380/¥540 原价下单。
    if (pr === 0 && top.r !== 0) {
      return { best: null, total: cands.length, onlyBuy: true, buyText: top.btnText };
    }
    return { best: top, total: cands.length };
  }

  function progressOf(cardText) {
    const m = cardText.match(/已抢\s*([0-9.]+%)/);
    return m ? m[1] : null;
  }

  // ---------------------------------------------------------- 下单页
  function findConfirm() {
    for (const e of document.querySelectorAll('a,button,div,span')) {
      const x = (e.innerText || '').trim();
      if (!RX_CONFIRM.test(x)) continue;
      return e;
    }
    return null;
  }

  function readPrices() {
    const txt = document.body ? document.body.innerText : '';
    const out = [];
    const rx = /[¥￥]\s*([0-9]+(?:\.[0-9]{1,2})?)|([0-9]+(?:\.[0-9]{1,2})?)\s*元/g;
    let m, n = 0;
    while ((m = rx.exec(txt)) && n++ < 300) {
      const v = parseFloat(m[1] || m[2]);
      if (isFinite(v) && v > 0 && v < 100000) out.push(v);
    }
    return out;
  }

  // 下单页上还有 原价 540 / 标准价 380 / 优惠 -342 / 折合单价 3.17/月 …
  // 直接取最小金额会把「¥3.17/月」当成成交价，然后误报「抢到了」。所以按合计标签取。
  const STRONG_RX = /(应付总额|应付金额|应付款|实付金额|实付|需支付|待支付|订单金额|合计|总价|支付金额|优惠后|券后价)[^0-9]{0,18}([0-9]+(?:\.[0-9]{1,2})?)/;

  function pickTotal() {
    let best = null;
    const all = document.body ? document.body.querySelectorAll('*') : [];
    for (const el of all) {
      if (el.children && el.children.length > 60) continue;
      const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
      if (!t || t.length > 220) continue;
      if (/单价|\/月|每月|每台|起|省/.test(t)) continue;
      const m = STRONG_RX.exec(t);
      if (!m) continue;
      const v = parseFloat(m[2]);
      if (!isFinite(v) || v <= 0 || v >= 100000) continue;
      if (!best || t.length < best.len) best = { v: v, len: t.length, from: 'strong', text: t.slice(0, 90) };
    }
    if (best) return best;
    const ps = readPrices();
    if (!ps.length) return null;
    return { v: Math.min.apply(null, ps), len: 0, from: 'plain', text: '(无合计行，取最小)' };
  }

  function judge(p) {
    if (!isFinite(p)) return null;
    if (p < (cfg.minPrice != null ? cfg.minPrice : 5)) return null;   // 单价/手续费，不算
    if (p <= cfg.target + 1e-9) return 'target';
    if (cfg.fallback != null && p <= cfg.fallback + 1e-9) return 'fallback';
    return null;
  }

  // ---------------------------------------------------------- 主循环
  let hiddenWarned = false;
  let warnedOnlyBuy = false;
  let ticks = 0;
  function tick() {
    if (stopped) return;
    if (Date.now() > deadline) { stop('到时，已停止'); return; }
    if (document.hidden && !hiddenWarned) {
      hiddenWarned = true;
      console.warn('[asniper] 标签页进入后台，点击频率会被限速！请切回前台。');
    } else if (!document.hidden) {
      hiddenWarned = false;
    }

    const onBuyPage = /common-buy|buy\.aliyun|cart\.aliyun|\/order|\/trade|billing/i.test(location.href);

    if (onBuyPage) {
      // 下单页：先看价格，再看按钮
      const tot = pickTotal();
      if (tot) {
        const hit0 = judge(tot.v);
        // 没有合计标签兜着时，只认精确命中目标价，避免把边角数字当成功
        const exact = Math.abs(tot.v - cfg.target) <= 0.02 ||
                      (cfg.fallback != null && Math.abs(tot.v - cfg.fallback) <= 0.02);
        const hit = (tot.from === 'strong' || exact) ? hit0 : null;
        if (hit) {
          stop(`★ 打到 ${hit} 价 ¥${tot.v}（${tot.text}）—— 核对配置后付款！（${location.href}）`);
          return;
        }
        if (hit0 && !hit && !dbgOnce) {
          dbgOnce = true;
          console.warn(`[asniper] 看到 ¥${tot.v} 但无合计标签、也不等于目标价，不报成功`);
        }
      }
      const btn = findConfirm();
      if (btn) {
        const dis = !!btn.disabled || btn.getAttribute('aria-disabled') === 'true';
        if (!dis) {
          try { btn.scrollIntoView({ block: 'center' }); btn.click(); } catch (e) {}
          if (clicks % 20 === 1) log(`点了「${btn.innerText.trim()}」`);
        }
      } else if (clicks % 40 === 1) {
        log('下单页渲染中… 价格候选', ps.slice(0, 6).join(','));
      }
      clicks++;
      return;
    }

    // 活动页：猛点（缓存按钮元素，别每轮重新选卡）
    let cache = CACHE;
    if (!cache || !cache.btn || !document.contains(cache.btn)) {
      const g = pick();
      if (!g) {
        if (clicks % 40 === 1) log('还没找到卡片，等页面渲染…');
        clicks++;
        return;
      }
      if (!g.best) {
        if (!warnedOnlyBuy) {
          warnedOnlyBuy = true;
          log(`只看到「${g.buyText || '立即购买'}」（非秒杀价），不点；等抢购按钮出现。`);
        }
        ticks++;          // 只是扫了一轮，没点，别算进 clicks
        return;
      }
      const b = g.best;
      cache = CACHE = {
        card: b.el, btn: b.btn, btnText: b.btnText,
        prog: b.el.querySelector('[class*="_hash_tip"], [class*="sale-tip"]') ||
              b.el.querySelector('[class*="sale-progress"], [class*="progress-bar"]'),
      };
      log(`锁定卡片（共 ${g.total} 个候选）：「${b.btnText}」  ${txt(b.el).slice(0, 90)}`);
    }
    const btn = cache.btn;
    const dis = !!btn.disabled || btn.getAttribute('aria-disabled') === 'true';
    let prog = null;
    try {
      if (cache.prog && document.contains(cache.prog)) {
        const m = (cache.prog.textContent || '').match(/([0-9.]+%)/);
        prog = m ? m[1] : null;
      }
    } catch (e) {}
    const st = `${dis}|${prog}`;
    if (st !== lastState) {
      lastState = st;
      log(`状态：按钮${dis ? '禁用中' : '可点'}  已抢=${prog || '?'}`);
    }
    try { btn.click(); } catch (e) {}
    try {
      for (const ty of ['pointerdown', 'mousedown', 'pointerup', 'mouseup']) {
        btn.dispatchEvent(new MouseEvent(ty, { bubbles: true, cancelable: true, view: window }));
      }
    } catch (e) {}
    clicks++;
    if (clicks % 200 === 0) log(`已点 ${clicks} 次（已抢=${prog || '?'}）`);
  }

  function stop(msg) {
    stopped = true;
    if (timer) { clearInterval(timer); timer = null; }
    console.log('%c[asniper] 停止', 'color:#d00;font-weight:bold', msg || `共点 ${clicks} 次`);
    if (msg && /★/.test(msg)) {
      try {
        // 长响一声，人不在屏幕前也能听见
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const o = ctx.createOscillator(); const g2 = ctx.createGain();
        o.connect(g2); g2.connect(ctx.destination);
        o.frequency.value = 880; o.start();
        setTimeout(() => { o.stop(); ctx.close(); }, 1400);
      } catch (e) {}
    }
  }

  function go(opts) {
    Object.assign(cfg, opts || {});
    stopped = false; clicks = 0; lastState = '';
    // 这一条非常关键：Chrome 会把后台标签页的定时器限速到 ~1Hz
    // （实测 hidden 时 setInterval(100) 在 1.5s 内只跑 2 次）。
    // 阿里云自己的倒计时/按钮启用也走定时器，后台标签页里它自己都会慢半拍。
    if (document.hidden) {
      console.warn('%c[asniper] 警告：当前标签页在后台，会被限速到约 1 次/秒！' +
        '请点一下这个标签页让它到前台，再重新 go()。', 'color:#d00;font-weight:bold;font-size:14px');
    }
    deadline = Date.now() + cfg.giveUpMin * 60000;
    log(`启动 match="${cfg.match}" target=¥${cfg.target}` +
        (cfg.fallback != null ? ` fallback=¥${cfg.fallback}` : '') +
        ` 最长 ${cfg.giveUpMin} 分钟`);
    if (timer) clearInterval(timer);
    timer = setInterval(tick, cfg.intervalMs);
    tick();
    return '已启动；停止用 __asniper.stop()';
  }

  const handle = {
    go,
    stop: (m) => stop(m),
    get clicks() { return clicks; },
    get ticks() { return ticks; },
    cfg,
    /** 看它现在把哪个金额当成「这一单要付多少」——下单页上用来核对，免得被单价骗 */
    prices() {
      const tot = pickTotal();
      const hit0 = tot ? judge(tot.v) : null;
      const exact = tot ? (Math.abs(tot.v - cfg.target) <= 0.02 ||
        (cfg.fallback != null && Math.abs(tot.v - cfg.fallback) <= 0.02)) : false;
      return {
        chosen: tot,
        judge: hit0,
        trusted: tot ? (tot.from === 'strong' || exact) : false,
        all: readPrices().slice(0, 20),
        url: location.href,
      };
    },
    /** 只探测不点击，用来验证 match 对不对 */
    probe(opts) {
      Object.assign(cfg, opts || {});
      const g = pick();
      if (!g) return { found: 0, url: location.href };
      if (!g.best) return { found: g.total, onlyBuy: true, btnText: g.buyText,
                            url: location.href,
                            hint: '只找到「立即购买」类按钮（非秒杀价），已拒绝；等抢购按钮出现再跑' };
      const b = g.best;
      return {
        found: g.total,
        btnText: b.btnText,
        btnDisabled: !!b.btn.disabled || b.btn.getAttribute('aria-disabled') === 'true',
        progress: (txt(b.el).match(/已抢\s*([0-9.]+%)/) || [])[1] || null,
        cardText: txt(b.el).slice(0, 200),
      };
    },
  };
  window.__asniper = handle;
  console.log('%c[asniper] 已装载', 'color:#0a0;font-weight:bold',
    '用法：__asniper.probe() 先探一下，再 __asniper.go({match:"2核2G",target:38})');
  if (document.hidden) {
    console.warn('[asniper] 注意：当前标签页在后台。开抢前必须让它在前台可见，' +
      '否则 Chrome 会把定时器限速到约 1 次/秒。');
  }
  return 'ok';
})();
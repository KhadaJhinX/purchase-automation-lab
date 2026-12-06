// 页面级兜底：F12 Console 直接粘贴运行（无需油猴、无需 Playwright、无需 9222 端口）
// 原理：在你自己已登录的活动页上下文里轮询卡片状态，可抢即点，再点侧栏「立即购买」。
// 用法：活动页 → F12 → Console → 粘贴本文件全文 → 回车。停止：__sniper.stop()

(() => {
  if (window.__sniper) {
    console.log('[sniper] 已在运行，先 __sniper.stop() 再重来');
    return;
  }

  const CFG = {
    cardMatch: /3\.1\d?\s*元\/月|4核4G|4H4G|4c4g/i, // 目标套餐特征
    buyText: /立即抢购|马上抢|立即秒杀|去抢购/,
    soldText: /售罄|已抢光|抢完|无库存|已结束|已下架/,
    waitText: /未开始|即将开始|预约|提醒|关注/,
    dialogText: /立即购买|确认下单|去下单|确认/,
    pollMs: 30,
    dialogPollMs: 30,
    giveUpMs: 10 * 60 * 1000, // 兜底守卫最长 10 分钟
  };

  const log = (...a) => console.log('%c[sniper]', 'color:#0a7', ...a);
  const nano = () => performance.now().toFixed(1);

  // 用 class 前缀而非固定文案定位，页面改版时最先失效的就是文案
  const btnOf = (card) =>
    card.querySelector('.uno3-buy-card__btn, [class*="card__btn"], button');

  function cardState(card) {
    const btn = btnOf(card);
    if (!btn) return { state: '未知', el: null };
    const text = (btn.innerText || btn.textContent || '').trim();
    const disabled =
      btn.disabled ||
      btn.getAttribute('aria-disabled') === 'true' ||
      btn.className.includes('is-disabled');
    if (disabled || CFG.waitText.test(text)) return { state: '未开始', text, el: btn };
    if (CFG.soldText.test(text)) return { state: '售罄', text, el: btn };
    if (CFG.buyText.test(text)) return { state: '可抢', text, el: btn };
    return { state: '未知', text, el: btn };
  }

  function findCard() {
    const cards = document.querySelectorAll(
      '.uno3-buy-card, [class*="buy-card"]:not([class*="tab"]):not([class*="wrap"])'
    );
    for (const c of cards) {
      const t = (c.innerText || '').replace(/\s+/g, ' ');
      if (CFG.cardMatch.test(t)) return { card: c, text: t.slice(0, 90) };
    }
    return null;
  }

  const stats = { 售罄: 0, 未开始: 0, 未知: 0 };
  let lastLine = '';
  let timer = 0;
  let phase = 'watch';
  const t0 = Date.now();

  function stop(reason) {
    clearTimeout(timer);
    window.__sniper = null;
    log('已停止', reason || '');
  }

  function tick() {
    if (Date.now() - t0 > CFG.giveUpMs) return stop('超时');

    if (phase === 'watch') {
      const found = findCard();
      if (!found) {
        stats.未知++;
      } else {
        const st = cardState(found.card);
        stats[st.state] = (stats[st.state] || 0) + 1;
        const line = `${st.state} | ${st.text || '(空)'} | ${found.text}`;
        if (line !== lastLine) {
          log(line);
          lastLine = line;
        }
        if (st.state === '可抢') {
          log('🎯 点击抢购 @', nano());
          st.el.click();
          phase = 'dialog';
          return (timer = setTimeout(tick, CFG.dialogPollMs));
        }
      }
      return (timer = setTimeout(tick, CFG.pollMs));
    }

    // phase = dialog：侧栏出现就点「立即购买」
    const dlgBtn = [...document.querySelectorAll(
      '.uno3-buy-dialog button, .uno3-dialog-footer button, [class*="dialog"] button'
    )].find((b) => CFG.dialogText.test((b.innerText || '').trim()) && !b.disabled);

    if (dlgBtn) {
      log('🎯 点击侧栏「立即购买」 @', nano());
      dlgBtn.click();
      return stop('已成交付按钮，剩下手动选配置+付款');
    }
    return (timer = setTimeout(tick, CFG.dialogPollMs));
  }

  window.__sniper = { stop, stats, cfg: CFG };
  log('开始守护，目标卡片正则', String(CFG.cardMatch));
  tick();
})();

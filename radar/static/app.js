(() => {
  const body = document.body;
  const menu = document.querySelector('.nav-toggle');
  if (menu) {
    menu.hidden = false;
    menu.addEventListener('click', () => {
      menu.setAttribute('aria-expanded', String(menu.getAttribute('aria-expanded') !== 'true'));
    });
  }
  const exports = document.querySelector('.paper-tools');
  if (exports) {
    document.addEventListener('click', event => {
      if (exports.open && !exports.contains(event.target)) exports.open = false;
    });
  }
  const storage = (() => {
    try { return typeof localStorage !== 'undefined' ? localStorage : null; } catch { return null; }
  })();
  document.querySelectorAll?.('[data-hide-read-toggle]')?.forEach(btn => {
    const scopeId = btn.dataset.hideReadToggle;
    const scopeEl = document.getElementById(scopeId);
    if (!scopeEl) return;
    const key = `radar-hide-read:${scopeId}`;
    const setHidden = hidden => {
      scopeEl.classList.toggle('hide-read', hidden);
      btn.setAttribute('aria-pressed', String(hidden));
      btn.textContent = hidden ? '已隐藏已读' : '隐藏已读';
    };
    if (storage?.getItem(key) === '1') setHidden(true);
    btn.addEventListener('click', () => {
      const next = btn.getAttribute('aria-pressed') !== 'true';
      setHidden(next);
      try { storage?.setItem(key, next ? '1' : '0'); } catch {}
    });
  });
  document.querySelectorAll?.('[data-auto-submit="1"]')?.forEach(el => {
    el.addEventListener('change', () => {
      const form = el.closest?.('form');
      if (!form) return;
      if (typeof form.requestSubmit === 'function') form.requestSubmit();
      else form.submit?.();
    });
  });

  const getVisibleCards = () => Array.from(
    document.querySelectorAll?.('.hot-item, .card, .paper-ranking > li, .brief-card, .brief-item') || []
  ).filter(el => el.offsetParent !== null || typeof el.offsetParent === 'undefined');

  let activeCardIndex = -1;
  document.addEventListener?.('keydown', event => {
    if (document.querySelector('.inspection-panel:popover-open')) return;
    if (event.key === 'Escape') {
      if (menu && menu.getAttribute('aria-expanded') === 'true') {
        menu.setAttribute('aria-expanded', 'false');
        menu.focus();
        return;
      }
      if (exports && exports.open) {
        const restoreFocus = exports.contains(document.activeElement);
        exports.open = false;
        if (restoreFocus) exports.querySelector('summary').focus();
        return;
      }
    }
    const tag = document.activeElement?.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.key === '/') {
      const search = document.querySelector('#global-search-input, input[name="q"]');
      if (search) { event.preventDefault(); search.focus(); search.select?.(); }
    } else if (event.key === '?') {
      const help = document.getElementById('kbd-help');
      if (help && typeof help.togglePopover === 'function') {
        event.preventDefault();
        help.togglePopover();
      }
    } else if (event.key === 'j' || event.key === 'k') {
      const cards = getVisibleCards();
      if (!cards.length) return;
      event.preventDefault();
      document.querySelector('.kbd-focus')?.classList?.remove('kbd-focus');
      activeCardIndex = event.key === 'j'
        ? Math.min(cards.length - 1, activeCardIndex + 1)
        : Math.max(0, activeCardIndex - 1);
      const target = cards[activeCardIndex];
      target.classList.add('kbd-focus');
      target.scrollIntoView?.({block: 'center', behavior: 'smooth'});
    } else if (activeCardIndex >= 0 && (event.key === 'o' || event.key === 'r' || event.key === 's' || event.key === 'Enter')) {
      const focused = document.querySelector('.kbd-focus');
      if (!focused) return;
      if (event.key === 'o') {
        const details = focused.querySelector?.('details');
        if (details) { event.preventDefault(); details.open = !details.open; }
      } else if (event.key === 'r') {
        const btn = focused.querySelector?.('[data-kbd-action="read"]');
        if (btn) { event.preventDefault(); btn.click(); }
      } else if (event.key === 's') {
        const btn = focused.querySelector?.('[data-kbd-action="save"]');
        if (btn) { event.preventDefault(); btn.click(); }
      } else if (event.key === 'Enter') {
        const link = focused.querySelector?.('h3 a, h2 a, .brief-item-title');
        if (link) { event.preventDefault(); link.click(); }
      }
    }
  });
  const openLinkedDetails = () => {
    const target = document.getElementById(location.hash.slice(1));
    const panel = target?.closest?.('.inspection-panel[popover]');
    if (panel && typeof panel.showPopover === 'function') {
      if (!panel.matches(':popover-open')) panel.showPopover();
      if (target !== panel && target.tagName === 'DETAILS') {
        target.open = true;
        panel.scrollTop += target.getBoundingClientRect().top - panel.getBoundingClientRect().top;
      }
    }
  };
  if (typeof location !== 'undefined') {
    openLinkedDetails();
    window.addEventListener('hashchange', openLinkedDetails);
  }
  let wasRunning = body.dataset.running === '1';
  const previousRun = body.dataset.run;
  let aiWasRunning = body.dataset.aiRunning === '1';
  const previousAiRun = body.dataset.aiRun;
  const previousRankingRevision = body.dataset.rankingRevision;
  const libraryPanel = document.getElementById('library-progress');
  let libraryWasRunning = libraryPanel?.dataset?.running === '1';
  const previousLibraryProgress = libraryPanel?.dataset?.progress;
  const eventsPanel = document.getElementById('events-progress');
  let eventsWasRunning = eventsPanel?.dataset?.running === '1';
  const previousEventsRevision = eventsPanel?.dataset?.revision;
  const demandsPanel = document.getElementById('demands-progress');
  let demandsWasRunning = demandsPanel?.dataset?.running === '1';
  const previousDemandsRevision = demandsPanel?.dataset?.revision;
  const confBusy = document.querySelector?.('[data-conference-busy]');
  let confWasRunning = Boolean(confBusy);
  let editing = false;
  let polling = false;
  const preview = document.getElementById('personalization-preview');
  if (preview?.dataset?.url) {
    (async () => {
      try {
        const response = await fetch(preview.dataset.url, {signal: AbortSignal.timeout(60000)});
        if (!response.ok) throw new Error('preview');
        const stats = await response.json();
        preview.textContent = `近 7 天 ${stats.eligible} 条候选；${stats.cached} 条已有当前画像缓存；${stats.pending} 条待评估，本轮最多 ${stats.selected} 条。`;
        const reservation = document.getElementById('personalization-reservation');
        reservation.hidden = !stats.reservation;
        reservation.textContent = `首批保守预留约 ${stats.reservation} tokens；不是实际消耗预测。预算不足时会缩小批次。`;
      } catch {
        preview.textContent = '待处理统计暂时读取失败，刷新页面可重试；画像仍可正常编辑和保存。';
      }
    })();
  }
  document.querySelector('.profile-form')?.addEventListener('input', () => { editing = true; });
  document.querySelectorAll?.('.paper-confirm')?.forEach(form => form.addEventListener('input', () => { editing = true; }));

  // AJAX read/save and demand feedback without full page reload.
  document.addEventListener?.('submit', async event => {
    const form = event.target;
    if (!form || form.tagName !== 'FORM') return;
    const actionPath = form.getAttribute('action') || '';
    if (actionPath !== '/entry' && actionPath !== '/demands/feedback' && actionPath !== '/paper-library/state') return;
    if (typeof FormData === 'undefined') return;
    event.preventDefault();
    const submitter = event.submitter;
    const data = new FormData(form);
    if (submitter?.name) data.set(submitter.name, submitter.value);
    const btn = submitter || form.querySelector('button');
    const paperActions = form.closest('.paper-triage-actions');
    const buttons = paperActions ? [...paperActions.querySelectorAll('button')] : btn ? [btn] : [];
    buttons.forEach(button => { button.disabled = true; });
    try {
      const resp = await fetch(actionPath, {
        method: 'POST',
        headers: {'X-Requested-With': 'fetch'},
        body: data,
        signal: AbortSignal.timeout(15000),
      });
      if (!resp.ok) { form.submit(); return; }
      const result = await resp.json();
      if (actionPath === '/entry') {
        const card = form.closest('.hot-item, .card, .brief-item');
        const nextVal = result.value ? '0' : '1';
        const forms = card?.querySelectorAll?.(`form[action="/entry"]`) || [form];
        forms.forEach(f => {
          const act = f.querySelector?.('input[name="action"]')?.value;
          if (act !== result.action) return;
          const valInput = f.querySelector?.('input[name="value"]');
          const b = f.querySelector?.('button');
          if (valInput) valInput.value = nextVal;
          if (result.action === 'read' && b) {
            b.textContent = result.value ? '已读' : '标为已读';
          } else if (result.action === 'save' && b) {
            b.textContent = result.value ? '★ 已收藏' : '☆ 收藏';
            b.classList.toggle('selected', result.value);
          }
        });
        if (result.action === 'read') {
          card?.classList?.toggle('is-read', result.value);
        }
      } else if (actionPath === '/demands/feedback') {
        const card = form.closest('.brief-card');
        if (result.action === 'follow' || result.action === 'unfollow') {
          const following = result.action === 'follow';
          if (btn) {
            btn.value = following ? 'unfollow' : 'follow';
            btn.textContent = following ? '取消跟踪' : '跟踪';
          }
        } else if (result.action === 'read') {
          if (card) card.classList.add('is-read');
          if (btn) btn.remove();
        } else if (result.action === 'ignore') {
          if (card) card.remove();
        } else if (result.action === 'restore') {
          window.location.reload();
        }
      } else if (actionPath === '/paper-library/state') {
        const card = form.closest('li.card, .brief-item');
        const box = paperActions;
        const mode = box?.dataset?.readingMode || '';
        const reading = result.reading_state;
        const isHidden = reading === 'read' || reading === 'skip';
        if (mode === '' && isHidden) {
          if (card) card.remove();
        } else if (mode === 'star' && !result.starred) {
          if (card) card.remove();
        } else if (mode === 'read' && reading !== 'read') {
          if (card) card.remove();
        } else if (box) {
          const labels = {
            star: ['☆ 收藏', '★ 已收藏'],
            read: ['标为已读', '已读'],
            skip: ['跳过隐藏', '已跳过'],
          };
          box.querySelectorAll('form').forEach(f => {
            const b = f.querySelector('button[data-state-kind]');
            const inp = f.querySelector('input[name="value"]');
            if (!b || !inp) return;
            const kind = b.dataset.stateKind;
            const active = kind === 'star' ? result.starred : reading === kind;
            inp.value = active ? '0' : '1';
            b.setAttribute('aria-pressed', String(active));
            b.classList.toggle('selected', active);
            b.textContent = labels[kind][active ? 1 : 0];
          });
          if (card) card.classList.toggle('is-read', reading === 'read' || (reading === 'skip' && mode !== 'daily'));
        }
      }
    } catch {
      form.submit();
    } finally {
      buttons.forEach(button => { button.disabled = false; });
    }
  });

  const isReadingExpanded = () => {
    const open = document.querySelectorAll?.('#main-content details[open]:not(.advanced-filters):not(.event-advanced), #main-content .inspection-panel:popover-open');
    return Boolean(open && open.length > 0);
  };
  const notifyRefresh = () => {
    if (!isReadingExpanded()) {
      window.location.reload();
      return;
    }
    let banner = document.getElementById('refresh-banner');
    if (!banner && typeof document.createElement === 'function') {
      const main = document.getElementById('main-content');
      if (!main) { window.location.reload(); return; }
      banner = document.createElement('div');
      banner.id = 'refresh-banner';
      banner.className = 'notice refresh-banner';
      banner.setAttribute('role', 'status');
      const text = document.createElement('span');
      text.textContent = '后台采集或评估已完成，页面有最新内容。';
      const reloadBtn = document.createElement('button');
      reloadBtn.type = 'button';
      reloadBtn.className = 'primary';
      reloadBtn.textContent = '立即刷新';
      reloadBtn.addEventListener('click', () => window.location.reload());
      banner.append(text, reloadBtn);
      main.prepend(banner);
    }
  };

  window.setInterval(async () => {
    if (document.hidden || polling) return;
    polling = true;
    try {
      const response = await fetch('/api/status', {signal: AbortSignal.timeout(15000)});
      if (!response.ok) return;
      const state = await response.json();
      const status = document.getElementById('activity-status');
      if (status) {
        status.textContent = state.activity.message;
        if (status.dataset.hideIdle === '1') status.hidden = !state.running && !state.ai.running && !state.rankings?.running;
      }
      const collectButton = document.getElementById('collect-button');
      if (collectButton) {
        collectButton.textContent = state.activity.collect_label;
        collectButton.disabled = state.running || state.ai.running || Boolean(state.library?.running) || Boolean(state.rankings?.running);
      }
      if (libraryPanel && state.library) {
        libraryPanel.hidden = !state.library.running;
        libraryPanel.textContent = state.library.progress || '正在处理…';
      }
      if (eventsPanel && state.events) {
        eventsPanel.hidden = !state.events.running;
        eventsPanel.textContent = state.events.progress || '正在检查活动渠道…';
        const eventsButton = document.getElementById('events-collect');
        if (eventsButton) eventsButton.disabled = state.running || state.events.running || state.ai.running || Boolean(state.library?.running) || Boolean(state.rankings?.running);
        if (!state.events.running && (eventsWasRunning || (previousEventsRevision !== undefined && state.events.revision !== previousEventsRevision))) notifyRefresh();
        eventsWasRunning = Boolean(state.events.running);
      }
      if (demandsPanel && state.demands) {
        demandsPanel.hidden = !state.demands.running;
        demandsPanel.textContent = state.demands.progress || '正在检查需求渠道…';
        const demandsButton = document.getElementById('demands-collect');
        if (demandsButton) demandsButton.disabled = state.running || state.demands.running || state.ai.running;
        if (!state.demands.running && (demandsWasRunning || (previousDemandsRevision !== undefined && state.demands.revision !== previousDemandsRevision))) notifyRefresh();
        demandsWasRunning = Boolean(state.demands.running);
      }
      if (confBusy && state.cloud_conferences) {
        if (!state.cloud_conferences.running && confWasRunning) notifyRefresh();
        confWasRunning = Boolean(state.cloud_conferences.running);
      }
      const aiRun = `${state.ai.last.started || ''}:${state.ai.last.status || ''}:${state.ai.last_result.finished || ''}`;
      if (!editing && ((!state.running && (wasRunning || (state.last_run.started && state.last_run.started !== previousRun))) ||
          (!state.ai.running && !state.demands?.running && (aiWasRunning || aiRun !== previousAiRun)) ||
          (previousRankingRevision && state.rankings?.revision && !state.rankings.running && state.rankings.revision !== previousRankingRevision) ||
          (state.library && !state.library.running && (libraryWasRunning ||
            (previousLibraryProgress !== undefined && state.library.progress !== previousLibraryProgress))))) {
        notifyRefresh();
      }
      wasRunning = state.running;
      aiWasRunning = state.ai.running;
      libraryWasRunning = Boolean(state.library?.running);
    } catch {
      // A temporary disconnect must not interrupt reading.
    } finally {
      polling = false;
    }
  }, 5000);
})();

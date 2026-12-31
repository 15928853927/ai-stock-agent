/* strategy_panel.js — 独立竞价/尾盘策略面板（仅当前页签轮询，不改动主页面 render） */
(function () {
  const API = '/api/strategy/';
  const LABELS = {
    auction_momentum: '竞价选股（09:15-09:25）',
    tail_1430: '尾盘选股（14:30）',
    swing_selector: '波段选股（收盘后，持有5-20日）'
  };
  let active = 'auction_momentum';
  let _timer = null;
  let _lastKey = {};

  function esc(s) {
    if (s == null) return '—';
    return String(s).replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }

  function pct(v) {
    if (v == null || isNaN(Number(v))) return '—';
    return (Number(v) * 100).toFixed(2) + '%';
  }

  function num(v, digits) {
    if (v == null || isNaN(Number(v))) return '—';
    return Number(v).toFixed(digits == null ? 4 : digits);
  }

  function regimeBadge(label) {
    const map = { risk_on: 'badge-green', neutral: 'badge-yellow', risk_off: 'badge-red' };
    return `<span class="badge ${map[label] || 'badge-gray'}">${esc(label || 'unknown')}</span>`;
  }

  function statusBadge(st) {
    const map = { ok: 'badge-green', degraded: 'badge-yellow', stale: 'badge-red',
                  disabled: 'badge-gray', error: 'badge-red', missing: 'badge-gray' };
    const cls = map[st] || 'badge-gray';
    return `<span class="badge ${cls}">${esc(st || 'unknown')}</span>`;
  }

  function isTradingWindow() {
    const d = new Date();
    const day = d.getDay();
    if (day === 0 || day === 6) return false;
    const hm = d.getHours() * 60 + d.getMinutes();
    return hm >= 9 * 60 + 10 && hm <= 15 * 60 + 5;
  }

  function render(plan) {
    const el = document.getElementById('content');
    if (!plan || plan.error) {
      el.innerHTML = `<div class="err">暂无策略产物或加载失败（${esc(plan && plan.error || 'not found')}）。请先运行对应策略脚本。</div>`;
      return;
    }
    const dq = plan.data_quality || {};
    const ev = plan.evolution || {};
    const summary = ev.summary || {};
    const candidates = plan.candidates || [];
    const warnings = plan.warnings || [];
    let html = '';
    if (plan.status !== 'ok') {
      html += `<div class="warn">当前策略状态：${esc(plan.status)}，系统已按风控阻断新信号或降低数据可信度，请谨慎参考。</div>`;
    }
    warnings.forEach(w => { html += `<div class="warn">${esc(w)}</div>`; });
    const mr = plan.market_regime || {};
    if (mr.label) {
      html += `<div class="panel"><h2>市场环境评价（仅影响建议仓位系数，不否决候选）</h2>
        <div class="grid">
          <div class="card"><div class="k">市场评价</div><div class="v">${regimeBadge(mr.label)}</div></div>
          <div class="card"><div class="k">市场阶段</div><div class="v">${esc(mr.phase || mr.label || '—')}${mr.extreme ? '（极端）' : ''}</div></div>
          <div class="card"><div class="k">市场健康分</div><div class="v">${mr.health_score == null ? '—' : esc(mr.health_score)}</div></div>
          <div class="card"><div class="k">上涨家数占比</div><div class="v">${mr.breadth == null ? '—' : (Number(mr.breadth) * 100).toFixed(1) + '%'}</div></div>
          <div class="card"><div class="k">平均涨跌幅</div><div class="v">${pct(mr.avg_change_pct)}</div></div>
          <div class="card"><div class="k">涨停 / 跌停</div><div class="v">${esc(mr.limit_up_count == null ? '—' : mr.limit_up_count)} / ${esc(mr.limit_down_count == null ? '—' : mr.limit_down_count)}</div></div>
          <div class="card"><div class="k">建议仓位系数</div><div class="v">×${mr.exposure_multiplier == null ? '1.00' : Number(mr.exposure_multiplier).toFixed(2)}</div></div>
          <div class="card"><div class="k">是否否决候选</div><div class="v">${mr.veto ? '是' : '否（仅降仓提示）'}</div></div>
        </div>
        <div class="muted" style="margin-top:8px">${esc(mr.summary || '')}<br>${(mr.reasons || []).map(esc).join('；')}
        ${mr.adaptation ? `<br>策略差异化仓位：${Object.values(mr.adaptation).map(a => esc(a.strategy_id) + ' ×' + Number(a.exposure_multiplier).toFixed(2)).join(' · ')}（仅调仓/风控，不否决候选）` : ''}</div>
      </div>`;
    }
    html += `<div class="grid">
      <div class="card"><div class="k">策略状态</div><div class="v">${statusBadge(plan.status)}</div></div>
      <div class="card"><div class="k">交易日 / 截止时点</div><div class="v" style="font-size:13px">${esc(plan.trade_date)}<br>${esc(plan.as_of)}</div></div>
      <div class="card"><div class="k">数据覆盖率</div><div class="v">${dq.coverage == null ? '—' : (Number(dq.coverage) * 100).toFixed(1) + '%'}</div></div>
      <div class="card"><div class="k">快照新鲜度</div><div class="v">${dq.freshness_ok ? '正常' : '已过期/阻断'}</div></div>
      <div class="card"><div class="k">当前进化版本</div><div class="v">${esc(ev.version || summary.active_version || 'v1')}</div></div>
      <div class="card"><div class="k">逻辑剖面</div><div class="v" style="font-size:13px">${esc(ev.logic_profile || 'linear_v1')}</div></div>
      <div class="card"><div class="k">候选数量</div><div class="v">${candidates.length}</div></div>
      <div class="card"><div class="k">已结算经验样本</div><div class="v">${summary.settled_signals == null ? '—' : summary.settled_signals} / ${summary.total_signals == null ? '—' : summary.total_signals}</div></div>
    </div>`;

    const accountMatches = plan.account_matches || [];
    const matching = plan.matching || {};
    html += `<div class="panel"><h2>自动资金匹配（按账户实际可用资金实时匹配，不超配）</h2>`;
    if (matching.auto) {
      html += `<div class="muted">触发：${esc(matching.trigger || '—')} · 匹配时间：${esc(matching.matched_at || '—')} ·
        匹配账户数：${esc(matching.accounts_considered || 0)} · 总匹配金额：${num(matching.total_matched_amount, 2)} 元 ·
        幂等：${matching.idempotent ? '是' : '否'} · 超配校验：${matching.no_overmatch_verified ? '通过' : '异常'}</div>`;
    }
    if (!accountMatches.length) {
      html += `<div class="muted">暂无账户匹配结果（请检查 config/accounts.json 或策略状态）。</div>`;
    }
    accountMatches.forEach(m => {
      const orders = m.orders || [];
      html += `<div class="panel" style="margin:10px 0;border:1px solid #e5e7eb">
        <h3 style="margin:0 0 8px;font-size:14px">${esc(m.name || m.account_id)} <span class="muted">(${esc(m.account_id)})</span></h3>
        <div class="grid">
          <div class="card"><div class="k">实际可用资金</div><div class="v">${num(m.available_cash, 2)}</div></div>
          <div class="card"><div class="k">本次策略额度</div><div class="v">${num(m.strategy_cap_amount, 2)}</div></div>
          <div class="card"><div class="k">已匹配金额</div><div class="v">${num(m.matched_amount, 2)}</div></div>
          <div class="card"><div class="k">剩余可用</div><div class="v">${num(m.remaining_usable_cash, 2)}</div></div>
          <div class="card"><div class="k">匹配只数</div><div class="v">${esc(m.matched_count || 0)}</div></div>
          <div class="card"><div class="k">占账户资金</div><div class="v">${pct(m.position_weight)}</div></div>
        </div>
        ${(m.warnings || []).map(w => `<div class="warn" style="margin-top:6px">${esc(w)}</div>`).join('')}
        ${orders.length ? `<table style="margin-top:8px"><thead><tr>
          <th>#</th><th>代码</th><th>名称</th><th>匹配数量</th><th>匹配金额</th><th>占账户</th><th>备注</th>
        </tr></thead><tbody>${orders.map(o => `<tr>
          <td>${esc(o.rank)}</td><td>${esc(o.code)}</td><td>${esc(o.name)}</td>
          <td>${esc(o.suggested_qty)}</td><td>${num(o.suggested_amount, 2)}</td>
          <td>${pct(o.position_weight)}</td>
          <td>${o.below_min_order_amount ? '<span class="pill">低于最低下单金额（整手约束）</span>' : '—'}</td>
        </tr>`).join('')}</tbody></table>` : `<div class="muted" style="margin-top:6px">该账户本次无匹配委托</div>`}
      </div>`;
    });
    html += `</div>`;

    html += `<div class="panel"><h2>候选股票（100 股整数手 / 1 万元账户预算）</h2>`;
    if (!candidates.length) {
      html += `<div class="muted">当前无通过硬过滤与分值门槛的候选。</div>`;
    } else {
      html += `<table><thead><tr>
        <th>#</th><th>代码</th><th>名称</th><th>分数</th><th>参考价</th><th>建议数量</th>
        <th>仓位</th><th>买入窗口</th><th>止损 / 止盈</th><th>理由</th><th>风险标记</th></tr></thead><tbody>`;
      candidates.forEach(c => {
        const reasons = (c.reasons || []).map(x => `<span class="pill">${esc(x)}</span>`).join('');
        const flags = (c.risk_flags || []).map(x => `<span class="pill">${esc(x)}</span>`).join('');
        let exitTxt = '';
        if (c.stop_loss_pct != null) exitTxt += `止损 ${pct(c.stop_loss_pct)}`;
        if (c.take_profit_pct != null) exitTxt += `<br>止盈 ${pct(c.take_profit_pct)}`;
        else if (c.take_profit_first_pct != null)
          exitTxt += `<br>止盈 ${pct(c.take_profit_first_pct)}~${pct(c.take_profit_max_pct)}`;
        if (c.max_hold_days != null) exitTxt += `<br><span class="muted">最长持有 ${esc(c.max_hold_days)} 日</span>`;
        html += `<tr>
          <td>${esc(c.rank)}</td><td>${esc(c.code)}</td><td>${esc(c.name)}</td>
          <td>${num(c.score)}</td><td>${num(c.reference_price, 2)}</td>
          <td>${esc(c.suggested_qty)}</td><td>${pct(c.position_weight)}</td>
          <td>${esc(c.entry_window || '—')}</td><td>${exitTxt || '—'}</td>
          <td>${reasons}</td><td>${flags}</td></tr>`;
      });
      html += `</tbody></table>`;
    }
    html += `</div>`;

    html += `<div class="panel"><h2>自我进化信息</h2><div class="grid">
      <div class="card"><div class="k">目标函数相对基线提升</div><div class="v">${
        summary.objective_improvement_vs_baseline == null ? '—' :
        (Number(summary.objective_improvement_vs_baseline) >= 0 ? '+' : '') +
        (Number(summary.objective_improvement_vs_baseline) * 100).toFixed(2) + '%'
      }</div></div>
      <div class="card"><div class="k">预算占用</div><div class="v">${
        ev.budget ? pct(ev.budget.allocated_weight) + ' / ' + pct(ev.budget.strategy_room) : '—'
      }</div></div>
      <div class="card"><div class="k">最大回撤（重放）</div><div class="v">${
        summary.metrics ? pct(summary.metrics.max_drawdown) : '—'
      }</div></div>
      <div class="card"><div class="k">生效/上限参数</div><div class="v" style="font-size:12px">${
        Object.entries(ev.params_snapshot || {}).map(([k, v]) => `${esc(k)}=${esc(v)}`).join('<br>') || '—'
      }</div></div>
    </div></div>`;

    html += `<div class="panel"><h2>策略说明</h2><div class="muted">
      ${esc(LABELS[plan.strategy_id] || plan.strategy_id)} · 模式：${esc(plan.session_phase || '—')} ·
      有效期至：${esc(plan.expires_at || '—')} · 数据源：${esc(dq.snapshot_source || '—')}<br>
      ${esc(plan.disclaimer || '')}
    </div></div>`;
    el.innerHTML = html;
  }

  async function loadActive(force) {
    const el = document.getElementById('content');
    try {
      const r = await fetch(API + active + '/latest', { cache: 'no-store' });
      if (!r.ok) {
        render({ error: 'HTTP ' + r.status });
        return;
      }
      const plan = await r.json();
      const key = JSON.stringify([plan.strategy_id, plan.generated_at, plan.status,
        plan.trade_date, (plan.candidates || []).length]);
      if (!force && _lastKey[active] === key) return;
      _lastKey[active] = key;
      render(plan);
      document.getElementById('updated-at').textContent =
        '最后刷新: ' + new Date().toLocaleTimeString() + ' · 当前页签: ' + (LABELS[active] || active);
    } catch (e) {
      el.innerHTML = `<div class="err">加载失败: ${esc(e.message)}</div>`;
    }
  }

  async function refreshPaper() {
    const el = document.getElementById('paper');
    if (!el) return;
    try {
      const r = await fetch('/api/paper', { cache: 'no-store' });
      const d = await r.json();
      if (d.error) { el.innerHTML = `<div class="err">${esc(d.error)}</div>`; return; }
      const s = d.summary || {};
      const pos = d.positions || [];
      const fills = (d.fills || []).slice().reverse().slice(0, 12);
      const navs = d.nav_history || [];
      let html = `<div class="panel"><h2>纸面自动交易（模拟成交 + 每日净值）</h2>
        <div class="grid">
          <div class="card"><div class="k">账户 / 净值日</div><div class="v" style="font-size:13px">${esc(s.account_id || '—')}<br>${esc(s.last_nav_date || '—')}</div></div>
          <div class="card"><div class="k">总权益（元）</div><div class="v">${num(s.equity, 2)}</div></div>
          <div class="card"><div class="k">净值</div><div class="v">${num(s.nav, 4)}</div></div>
          <div class="card"><div class="k">累计收益</div><div class="v">${pct(s.total_return)}</div></div>
          <div class="card"><div class="k">最大回撤</div><div class="v">${pct(s.max_drawdown)}</div></div>
          <div class="card"><div class="k">现金 / 持仓市值</div><div class="v" style="font-size:13px">${num(s.cash, 2)}<br>${num(s.positions_value, 2)}</div></div>
          <div class="card"><div class="k">成交 / 平仓 / 胜率</div><div class="v" style="font-size:13px">${esc(s.fills_total || 0)} / ${esc(s.closed_trades || 0)} / ${pct(s.win_rate)}</div></div>
          <div class="card"><div class="k">累计费用（元）</div><div class="v">${num(s.total_fees, 2)}</div></div>
        </div>
        <div class="muted">${esc(s.note || '')}</div>`;
      if (navs.length) {
        html += `<table style="margin-top:8px"><thead><tr><th>交易日</th><th>现金</th><th>持仓市值</th><th>总权益</th><th>净值</th><th>当日收益</th></tr></thead><tbody>` +
          navs.slice().reverse().map(h => `<tr><td>${esc(h.trade_date)}</td><td>${num(h.cash, 2)}</td><td>${num(h.positions_value, 2)}</td><td>${num(h.equity, 2)}</td><td>${num(h.nav, 4)}</td><td>${pct(h.daily_return)}</td></tr>`).join('') +
          `</tbody></table>`;
      }
      if (pos.length) {
        html += `<table style="margin-top:8px"><thead><tr><th>代码</th><th>名称</th><th>策略</th><th>数量</th><th>买入日</th><th>成本价</th><th>现价</th><th>市值</th><th>浮动盈亏</th></tr></thead><tbody>` +
          pos.map(p => `<tr><td>${esc(p.code)}</td><td>${esc(p.name)}</td><td>${esc(p.strategy_id)}</td><td>${esc(p.qty)}</td><td>${esc(p.entry_date)}</td><td>${num(p.entry_price, 2)}</td><td>${num(p.last_price, 2)}</td><td>${num(p.market_value, 2)}</td><td>${num(p.unrealized_pnl, 2)}</td></tr>`).join('') +
          `</tbody></table>`;
      } else {
        html += `<div class="muted" style="margin-top:8px">当前无持仓（等待下一交易日开盘成交）。</div>`;
      }
      if (fills.length) {
        html += `<table style="margin-top:8px"><thead><tr><th>日期</th><th>方向</th><th>策略</th><th>代码</th><th>名称</th><th>数量</th><th>成交价</th><th>金额</th><th>费用</th><th>原因</th></tr></thead><tbody>` +
          fills.map(f => `<tr><td>${esc(f.trade_date)}</td><td>${f.side === 'buy' ? '买入' : '卖出'}</td><td>${esc(f.strategy_id)}</td><td>${esc(f.code)}</td><td>${esc(f.name)}</td><td>${esc(f.qty)}</td><td>${num(f.price, 2)}</td><td>${num(f.amount, 2)}</td><td>${num((f.fees || {}).total, 2)}</td><td>${esc(f.reason)}${f.proxy_mode ? ' <span class="pill">offline_proxy</span>' : ''}</td></tr>`).join('') +
          `</tbody></table>`;
      }
      html += `</div>`;
      el.innerHTML = html;
    } catch (e) {
      el.innerHTML = `<div class="err">纸面账户加载失败: ${esc(e.message)}</div>`;
    }
  }

  async function refreshAll(force) {
    await Promise.all([loadActive(force), refreshPaper()]);
  }

  function schedule() {
    if (_timer) clearInterval(_timer);
    const interval = isTradingWindow() ? 5000 : 60000;
    _timer = setInterval(() => {
      if (!document.hidden) loadActive(false);
    }, interval);
  }

  document.getElementById('tabs').addEventListener('click', e => {
    const btn = e.target.closest('.tab');
    if (!btn) return;
    active = btn.dataset.id;
    document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b === btn));
    loadActive(true);
  });

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) loadActive(false);
  });

  refreshAll(true);
  schedule();
})();

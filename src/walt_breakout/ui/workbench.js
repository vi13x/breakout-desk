'use strict';

(() => {
  const $ = id => document.getElementById(id);
  // `escape` returns a marked string so a table cell can distinguish
  // pre-escaped text from trusted markup. Raw HTML needs `html()` explicitly.
  const escapeText = value => String(value ?? '').replace(/[&<>"']/g, character => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[character]));
  const escape = value => ({__html: escapeText(value), toString() { return this.__html; }});
  const html = value => ({__html: String(value ?? '')});
  const renderCell = value => value && typeof value === 'object' && '__html' in value
    ? value.__html : escapeText(value);
  const numeric = value => value === null || value === undefined || value === '' ? NaN : Number(value);
  const format = (value, digits = 4) => Number.isFinite(numeric(value))
    ? numeric(value).toLocaleString('ru-RU', {maximumFractionDigits: digits}) : '—';
  const signed = value => Number.isFinite(numeric(value)) ? (numeric(value) > 0 ? '+' : '') + format(value) : '—';
  const timestamp = value => Number.isFinite(numeric(value))
    ? new Date(numeric(value)).toLocaleString('ru-RU', {timeZone: 'Europe/Moscow'}) : '—';
  const state = {
    api: null, context: null, apply: null, select: null, refresh: null, snapshot: null,
    tab: 'analytics', open: false, busy: new Set(), catalog: [], workspace: null,
    applied: false, watchlist: '', dashboard: null, selectedTrade: null,
    alerts: [], job: null, poll: null, exportId: null, generation: {}
  };
  const names = () => window.StrategyPicker?.names() || Object.fromEntries(state.catalog.map(item => [item.id, item.name]));
  const text = (id, value) => { if ($(id)) $(id).textContent = value; };
  const activeWorkspace = () => state.workspace?.workspaces?.find(item => item.id === state.workspace.active_id);
  const strategyName = id => names()[id] || id || 'Не указана';

  async function request(key, method, ...args) {
    if (state.busy.has(key)) return null;
    state.busy.add(key);
    const generation = (state.generation[key] || 0) + 1;
    state.generation[key] = generation;
    document.querySelectorAll('[data-wb-busy="' + key + '"]').forEach(node => { node.disabled = true; });
    text('wb-status', 'Выполняем запрос…');
    try {
      const response = await state.api(method, ...args);
      if (state.generation[key] !== generation) return null;
      if (!response?.ok) throw new Error(response?.message || 'Не удалось выполнить действие');
      text('wb-status', 'Готово');
      return response.result ?? {};
    } catch (error) {
      text('wb-status', error?.message || 'Ответ недоступен. Проверьте данные и повторите запрос.');
      return null;
    } finally {
      state.busy.delete(key);
      document.querySelectorAll('[data-wb-busy="' + key + '"]').forEach(node => { node.disabled = false; });
    }
  }

  function table(id, columns, rows, empty = 'Данных пока нет') {
    $(id).innerHTML = rows.length ? rows.map(row => '<tr>' + row.map(cell => '<td>' + renderCell(cell) + '</td>').join('') + '</tr>').join('')
      : '<tr><td colspan="' + columns + '" class="wb-empty">' + escapeText(empty) + '</td></>';
  }

  function cards(id, rows) {
    $(id).innerHTML = rows.map(([label, value, note]) => '<div class="wb-stat"><span>' + escape(label) + '</span><strong>'
      + escape(value) + '</strong>' + (note ? '<small>' + escape(note) + '</small>' : '') + '</div>').join('');
  }

  function curve(id, points, title = 'Капитал') {
    const clean = points.filter(point => Number.isFinite(numeric(point.equity))).slice(-500);
    if (!clean.length) { $(id).innerHTML = '<p class="wb-empty">Нет точек для графика</p>'; return; }
    const values = clean.map(point => numeric(point.equity));
    const low = Math.min(...values), high = Math.max(...values), span = high - low || Math.max(Math.abs(high) * .01, .01);
    const coordinates = clean.map((point, index) => [32 + index / Math.max(1, clean.length - 1) * 820, 168 - (numeric(point.equity) - low) / span * 132]);
    const path = coordinates.map(([x, y], index) => (index ? 'L' : 'M') + x.toFixed(2) + ',' + y.toFixed(2)).join(' ');
    const dots = coordinates.filter((_, index) => index % Math.max(1, Math.floor(clean.length / 30)) === 0).map(([x, y]) =>
      '<circle cx="' + x.toFixed(2) + '" cy="' + y.toFixed(2) + '" r="2"/>').join('');
    $(id).innerHTML = '<svg viewBox="0 0 880 200" role="img" aria-label="' + escape(title) + '"><title>' + escape(title)
      + ': ' + escape(format(values[0])) + ' → ' + escape(format(values.at(-1))) + '</title><path class="wb-grid-line" d="M32 36H852M32 102H852M32 168H852"/>'
      + '<path class="wb-curve" d="' + path + '"/><g class="wb-curve-dots">' + dots + '</g><text x="36" y="23">' + escape(format(high))
      + '</text><text x="36" y="192">' + escape(format(low)) + '</text><text x="640" y="192">' + clean.length + ' точек · ' + escape(title) + '</text></svg>';
  }

  function filters() {
    const result = {profile: $('wb-profile').value};
    for (const [key, id] of [['symbol', 'wb-symbol'], ['side', 'wb-side'], ['date_from', 'wb-from'], ['date_to', 'wb-to']]) {
      const value = $(id).value.trim();
      if (value) result[key] = key === 'symbol' ? value.toUpperCase() : value;
    }
    return result;
  }

  async function analytics() {
    const result = await request('analytics', 'research_analytics', filters());
    if (!result) return;
    state.dashboard = result;
    const summary = result.summary || {};
    cards('wb-analytics-stats', [
      ['Чистый результат', signed(summary.net_pnl), 'После учтённых издержек'],
      ['Закрытых сделок', format(summary.trades, 0), 'Только выбранный Paper-счёт'],
      ['Прибыльных', format(summary.win_rate_pct, 1) + '%', 'Доля прошлых сделок'],
      ['Profit factor', format(summary.profit_factor, 2), 'При нулевом убытке не определён'],
      ['Ожидание на сделку', signed(summary.expectancy), 'Средний прошлый результат'],
      ['Просадка', format(summary.max_drawdown_pct, 2) + '%', 'По закрытым сделкам'],
      ['Комиссии', format(summary.known_fees), 'Неизвестные сборы не выдумываются'],
      ['Funding', format(summary.known_funding), 'Учтённый в журнале'],
      ['Лучшая / худшая', signed(summary.best_trade) + ' / ' + signed(summary.worst_trade)],
      ['Серии побед / убытков', format(summary.max_win_streak, 0) + ' / ' + format(summary.max_loss_streak, 0)],
      ['Среднее удержание', format(summary.average_hold_minutes, 1) + ' мин'],
      ['Издержки неизвестны', format(summary.unknown_cost_trades, 0), 'Такие записи выделены в данных']
    ]);
    curve('wb-analytics-curve', result.equity_curve || [], 'Капитал по закрытым сделкам');
    const trades = (result.trades || []).slice().reverse().slice(0, 500);
    table('wb-trades', 9, trades.map(trade => [
      escape(timestamp(trade.closed_ms)), escape(trade.symbol), escape(String(trade.side).toUpperCase()),
      escape(strategyName(trade.strategy)), escape(format(trade.entry, 8)), escape(format(trade.exit, 8)),
      html('<span class="' + (numeric(trade.net_pnl) >= 0 ? 'positive' : 'negative') + '">' + escape(signed(trade.net_pnl)) + '</span>'),
      escape((trade.review?.tags || []).join(', ')), html('<button class="wb-link" data-review-trade="' + escape(trade.id) + '">Разобрать</button>')
    ]), 'Закрытых Paper-сделок нет. Исследование стратегии доступно во вкладке «Лаборатория».');
    renderBreakdown('wb-breakdown-symbol', result.by_symbol || []);
    renderBreakdown('wb-breakdown-strategy', result.by_strategy || [], true);
    table('wb-daily', 5, (result.daily || []).slice(-60).reverse().map(row => [escape(row.period), escape(row.trades),
      escape(signed(row.net_pnl)), escape(format(row.return_pct, 2) + '%'), escape(format(row.total_costs))]));
    table('wb-hours', 4, (result.by_hour || []).map(row => [escape(row.key + ':00 UTC'), escape(row.trades),
      escape(signed(row.net_pnl)), escape(format(row.win_rate_pct, 1) + '%')]));
    const execution = result.execution || {};
    text('wb-analytics-scope', 'Результаты Paper по закрытым сделкам. Для Walt без подтверждённого realized PnL доходность не рассчитывается. '
      + (result.ledger?.limited ? 'Показано последнее окно из 10000 событий. ' : '')
      + 'Датированные группы — UTC; время отдельных сделок — Москва. Ошибочных записей: ' + (result.counts?.invalid || 0) + '.');
    $('wb-execution-summary').textContent = 'Операции Walt: ' + JSON.stringify(execution.counts || execution.statuses || execution.states || {});
  }

  function renderBreakdown(id, rows, strategy = false) {
    table(id, 5, rows.map(row => [escape(strategy ? strategyName(row.key) : row.key), escape(row.trades),
      escape(signed(row.net_pnl)), escape(format(row.win_rate_pct, 1) + '%'), escape(format(row.profit_factor, 2))]));
  }

  function openTrade(id) {
    const trade = state.dashboard?.trades?.find(item => item.id === id);
    if (!trade) return;
    state.selectedTrade = id;
    const note = trade.review || {};
    $('wb-review-editor').hidden = false;
    text('wb-review-title', trade.symbol + ' ' + String(trade.side).toUpperCase() + ' · ' + timestamp(trade.closed_ms));
    $('wb-note').value = note.notes || '';
    $('wb-tags').value = (note.tags || []).join(', ');
    $('wb-note-state').value = note.status || 'new';
    $('wb-note-pin').checked = !!note.pinned;
    $('wb-note-favorite').checked = !!note.favorite;
    text('wb-note-status', 'Версия заметки: ' + (note.revision || 0));
  }

  async function saveNote() {
    const id = state.selectedTrade;
    const trade = state.dashboard?.trades?.find(item => item.id === id);
    if (!trade) return;
    const patch = {notes: $('wb-note').value, tags: $('wb-tags').value.split(',').map(item => item.trim()).filter(Boolean),
      status: $('wb-note-state').value, pinned: $('wb-note-pin').checked, favorite: $('wb-note-favorite').checked};
    const result = await request('notes', 'research_note', id, patch, trade.review?.revision || 0);
    if (!result) return;
    trade.review = result;
    if (state.selectedTrade === id) text('wb-note-status', 'Заметка сохранена. Версия ' + result.revision);
  }

  async function exportData(method, ...args) {
    const result = await request('export', method, ...args);
    if (!result) return;
    state.exportId = result.file_id;
    text('wb-export-path', result.path || 'Файл сохранён');
    $('wb-open-export').hidden = !state.exportId;
  }

  function labSpec() {
    const result = {
      symbol: $('wb-lab-symbol').value, mode: $('wb-lab-mode').value, source: $('wb-lab-source').value,
      bars: Number($('wb-lab-bars').value), initial_balance: $('wb-lab-balance').value,
      train_fraction: Number($('wb-lab-train').value) / 100,
      fee_rate: String(Number($('wb-lab-fee').value) / 100),
      slippage_bps: $('wb-lab-slip').value, funding_hourly: String(Number($('wb-lab-funding').value) / 100),
      optimize: $('wb-lab-optimize').checked, walk_forward_folds: Number($('wb-lab-folds').value),
      stress: $('wb-lab-stress').checked, seed: 42
    };
    if (result.mode === 'compare') {
      result.compare_modes = Array.from($('wb-lab-compare').selectedOptions).map(option => option.value);
      if (!result.compare_modes.length || result.compare_modes.length > 4) throw new Error('Выберите от одной до четырёх стратегий для сравнения.');
    }
    return result;
  }

  async function startLab() {
    let spec;
    try { spec = labSpec(); } catch (error) { text('wb-status', error.message); return; }
    const id = await request('lab', 'research_lab_start', spec, spec.source === 'csv' ? $('wb-lab-csv').value : null);
    if (!id) return;
    state.job = {id, status: 'queued'};
    await pollLab();
  }

  async function pollLab() {
    clearTimeout(state.poll);
    if (!state.job?.id) return;
    const result = await request('lab-status', 'research_lab_status', state.job.id);
    if (!result) return;
    state.job = result;
    const progress = Math.min(100, Math.max(0, Number(result.progress) * 100 || 0));
    $('wb-lab-progress').value = progress;
    text('wb-lab-progress-text', ({idle: 'Нет исследования', queued: 'В очереди', running: 'Вычисление',
      completed: 'Завершено', cancelled: 'Отменено', cancelling: 'Отмена', failed: 'Ошибка'}[result.status] || result.status) + ' · ' + format(progress, 0) + '%');
    $('wb-lab-cancel').disabled = !['queued', 'running', 'cancelling'].includes(result.status);
    if (result.error) text('wb-lab-warning', result.error);
    if (result.result) renderLab(result.result);
    if (state.open && state.tab === 'lab' && ['queued', 'running', 'cancelling'].includes(result.status)) state.poll = setTimeout(pollLab, 1500);
  }

  function renderLab(result) {
    const runs = result.runs || [];
    const rows = [];
    for (const run of runs) for (const key of ['training', 'validation']) {
      const metrics = run[key]?.metrics || {};
      rows.push([escape(strategyName(run.mode)), key === 'training' ? 'Обучение' : 'Проверка', escape(metrics.trades ?? 0),
        escape(signed(metrics.net_pnl)), escape(format(numeric(metrics.win_rate) * 100, 1) + '%'),
        escape(format(numeric(metrics.max_drawdown_fraction) * 100, 2) + '%'), escape(format(metrics.profit_factor, 2)),
        escape(format(metrics.total_costs))]);
    }
    table('wb-lab-results', 8, rows, 'Прогон не содержит результатов');
    const select = $('wb-lab-run');
    const previous = select.value;
    select.innerHTML = runs.map((run, index) => '<option value="' + index + '">' + escape(strategyName(run.mode)) + ' · проверка</option>').join('');
    if (runs[Number(previous)]) select.value = previous;
    state.labResult = result;
    renderLabRun();
    text('wb-lab-warning', (result.synthetic_data ? 'Синтетические данные. ' : 'Исторические данные. ')
      + (result.warnings || []).join(' '));
    $('wb-lab-export').disabled = !runs.length;
  }

  function renderLabRun() {
    const run = state.labResult?.runs?.[Number($('wb-lab-run').value) || 0];
    if (!run) return;
    curve('wb-lab-curve', run.validation?.equity_curve || [], 'Отложенный период проверки');
    table('wb-lab-skips', 2, Object.entries(run.validation?.skip_reasons || {}).map(([reason, count]) => [escape(reason), escape(count)]), 'Отклонённых входов нет');
    table('wb-lab-trades', 6, (run.validation?.trades || []).slice(-100).reverse().map(trade => [escape(timestamp(trade.closed_ms)),
      escape(String(trade.side).toUpperCase()), escape(format(trade.entry, 8)), escape(format(trade.exit, 8)), escape(signed(trade.net_pnl)), escape(trade.reason)]));
    table('wb-lab-windows', 5, (run.walk_forward || []).map(window => [escape(window.index), escape(timestamp(window.train_end_ms)),
      escape(timestamp(window.validation_end_ms)), escape(window.validation?.metrics?.trades || 0), escape(signed(window.validation?.metrics?.net_pnl))]), 'Walk-forward не включён');
    text('wb-lab-parameters', 'Выбранные на обучении параметры: ' + JSON.stringify(run.selected_parameters || {}));
  }

  async function riskScenario() {
    const spec = {
      capital: $('wb-risk-capital').value, risk_pct: String(Number($('wb-risk-trade').value) / 100),
      total_risk_pct: String(Number($('wb-risk-total').value) / 100), reserve: $('wb-risk-reserve').value,
      stop_distance_pct: String(Number($('wb-risk-stop').value) / 100), reward_risk: $('wb-risk-rr').value,
      fee_rate: String(Number($('wb-risk-fee').value) / 100), slippage_bps: Number($('wb-risk-slip').value),
      positions: Number($('wb-risk-slots').value), min_margin: $('wb-risk-min').value
    };
    const result = await request('risk', 'research_risk', spec);
    if (!result) return;
    cards('wb-risk-stats', [
      ['Маржа на позицию', format(result.margin_per_position)], ['Общая маржа', format(result.aggregate_margin)],
      ['Плановый убыток на позицию', format(result.estimated_loss_per_position)], ['Все стопы', format(result.aggregate_stop_loss)],
      ['Капитал после стопов', format(result.equity_after_all_stops)], ['Чистое отношение прибыли к риску', format(result.net_reward_risk, 2)],
      ['Движение до безубытка', format(numeric(result.break_even_move) * 100, 3) + '%'], ['Свободные средства', format(result.remaining_cash_after_margin)]
    ]);
    text('wb-risk-blockers', (result.allowed ? 'Сценарий укладывается в заданные модельные ограничения. ' : 'Сценарий заблокирован: ' + (result.blockers || []).join(', ') + '. ')
      + (result.warnings || []).join(' '));
  }

  async function portfolio() {
    const result = await request('portfolio', 'research_portfolio', $('wb-portfolio-mode').value);
    if (!result) return;
    cards('wb-portfolio-stats', [
      ['Позиций', format(result.positions, 0)], ['Суммарный номинал', format(result.gross_notional)],
      ['Чистое направление', signed(result.net_notional)], ['Оценка риска стопов', format(result.estimated_stop_risk)],
      ['Выделенный капитал', format(result.allocated_capital)], ['Использование риска', format(numeric(result.risk_utilization) * 100, 1) + '%']
    ]);
    table('wb-portfolio-shocks', 3, (result.shocks || []).map(row => [escape(signed(row.move_pct) + '%'), escape(signed(row.linear_pnl)), escape(format(row.book_equity_after))]));
    text('wb-portfolio-warning', (result.warnings || []).join(' ') + (result.issues?.length ? ' Неопределённости: ' + result.issues.join(', ') : ''));
  }

  async function stress() {
    const result = await request('stress', 'research_stress', {runs: Number($('wb-stress-runs').value), seed: 42,
      initial_balance: $('wb-risk-capital').value, loss_budget_pct: '.05'}, filters());
    if (!result) return;
    cards('wb-stress-stats', [
      ['Конечный капитал P05', format(result.ending_equity?.p05)], ['Медиана', format(result.ending_equity?.median)],
      ['Конечный капитал P95', format(result.ending_equity?.p95)], ['Доля убыточных прогонов', format(numeric(result.loss_frequency) * 100, 1) + '%'],
      ['Превышение бюджета просадки', format(numeric(result.drawdown_breach_frequency) * 100, 1) + '%'], ['Доля обнулений', format(numeric(result.ruin_frequency) * 100, 1) + '%']
    ]);
    text('wb-stress-warning', (result.warnings || []).join(' '));
  }

  async function quality() {
    const result = await request('quality', 'research_quality');
    if (!result) return;
    const counts = result.counts || {};
    cards('wb-quality-stats', [['Всего рынков', result.total], ['Свежие до 5 с', counts.fresh || 0],
      ['Задержка 5–15 с', counts.aging || 0], ['Устарели', counts.stale || 0], ['Без точного источника', counts.unsupported || 0], ['Медиана возраста', format(result.median_age_ms, 0) + ' мс']]);
    table('wb-quality-rows', 5, (result.rows || []).map(row => [escape(row.symbol), escape(({fresh: 'Свежие', aging: 'Задержка', stale: 'Устарели', unsupported: 'Нет источника', missing: 'Нет цены', disconnected: 'Нет соединения', future: 'Будущее время'})[row.state] || row.state),
      escape(row.age_ms === null ? '—' : format(row.age_ms / 1000, 1) + ' с'), escape(row.provider_symbol || '—'), escape(row.reason)]));
    table('wb-funding', 3, (result.funding_watch || []).map(row => [escape(row.symbol), escape(signed(numeric(row.hourly_fraction) * 100) + '%'), escape(row.payer === 'long' ? 'Платят LONG' : row.payer === 'short' ? 'Платят SHORT' : 'Нулевой') ]));
  }

  async function correlations() {
    const symbols = $('wb-correlation-symbols').value.split(',').map(item => item.trim().toUpperCase()).filter(Boolean);
    const result = await request('correlations', 'research_correlations', symbols, Number($('wb-correlation-bars').value));
    if (!result) return;
    table('wb-correlations', 4, (result.cells || []).map(cell => [escape(cell.left), escape(cell.right), escape(format(cell.correlation, 3)), escape(cell.samples)]));
    text('wb-correlation-warning', result.warning);
  }

  async function loadAlerts() {
    const result = await request('alerts', 'alert_action', 'get', {});
    if (!result) return;
    state.alerts = result.alerts || [];
    table('wb-alerts', 6, state.alerts.map(alert => [escape(alert.symbol), escape(({above: 'Выше', below: 'Ниже', cross_up: 'Пересечение вверх', cross_down: 'Пересечение вниз', change_24h: 'Изменение за 24 ч'})[alert.kind] || alert.kind),
      escape(alert.threshold), escape(alert.enabled ? 'Включено' : 'Выключено'), escape(alert.last_trigger_ms ? timestamp(alert.last_trigger_ms) : 'Ещё не срабатывало'),
      html('<button class="wb-link" data-alert-toggle="' + escape(alert.id) + '">' + (alert.enabled ? 'Выключить' : 'Включить') + '</button> <button class="wb-link" data-alert-delete="' + escape(alert.id) + '">Удалить</button>')]));
    table('wb-alert-history', 4, (result.history || []).slice(0, 100).map(item => [escape(timestamp(item.timestamp_ms)), escape(item.symbol), escape(item.message), escape(item.notify_telegram ? 'Telegram разрешён' : 'В приложении')]));
  }

  async function createAlert() {
    const spec = {symbol: $('wb-alert-symbol').value, kind: $('wb-alert-kind').value, threshold: $('wb-alert-threshold').value,
      enabled: true, repeat: $('wb-alert-repeat').checked, cooldown_seconds: Number($('wb-alert-cooldown').value) * 60,
      notify_telegram: $('wb-alert-telegram').checked};
    const result = await request('alerts', 'alert_action', 'create', {spec});
    if (result) await loadAlerts();
  }

  function setWorkspaces(snapshot, apply = false) {
    if (!snapshot?.workspaces?.length) return;
    if (snapshot.revision < (state.workspace?.revision ?? -1)) return;
    state.workspace = snapshot;
    const select = $('wb-workspace-select');
    select.innerHTML = snapshot.workspaces.map(item => '<option value="' + escape(item.id) + '">' + escape(item.name) + '</option>').join('');
    select.value = snapshot.active_id;
    const active = activeWorkspace();
    $('wb-workspace-name').value = active.name;
    $('wb-workspace-delete').disabled = snapshot.workspaces.length === 1;
    text('wb-workspace-revision', 'Версия личных настроек: ' + snapshot.revision);
    $('wb-favorites').innerHTML = active.favorites.length ? active.favorites.map(symbol => '<button class="wb-chip" data-favorite-symbol="' + escape(symbol) + '">' + escape(symbol) + '</button>').join('') : '<span class="wb-muted">Избранных рынков пока нет.</span>';
    table('wb-watchlists', 3, active.watchlists.map(list => [escape(list.name), escape(list.symbols.join(', ')),
      html('<button class="wb-link" data-watchlist-apply="' + escape(list.id) + '">Показать</button> <button class="wb-link" data-watchlist-remove="' + escape(list.id) + '">Удалить</button>')]));
    if ($('workspace-watchlist')) {
      const selected = state.watchlist;
      $('workspace-watchlist').innerHTML = '<option value="">Все списки</option>' + active.watchlists.map(list => '<option value="' + escape(list.id) + '">' + escape(list.name) + '</option>').join('');
      $('workspace-watchlist').value = active.watchlists.some(list => list.id === selected) ? selected : '';
      state.watchlist = $('workspace-watchlist').value;
    }
    if (apply) $('watch-favorites-only').checked = active.filters.favorites_only;
    if (apply) state.apply?.(active);
    state.refresh?.();
    updateFavoriteButton();
  }

  async function workspaceAction(action, values = {}, apply = false) {
    const result = await request('workspace', 'workspace_action', action, {...values, revision: state.workspace?.revision});
    if (!result) return;
    if (action === 'export') {
      state.exportId = result.file_id;
      text('wb-export-path', result.path);
      $('wb-open-export').hidden = false;
      return;
    }
    setWorkspaces(result, apply);
  }

  async function saveWorkspace() {
    const active = activeWorkspace();
    if (!active) return;
    const context = state.context?.() || {};
    await workspaceAction('save', {id: active.id, patch: {...context, name: $('wb-workspace-name').value}}, false);
  }

  async function toggleFavorite() {
    const active = activeWorkspace(), symbol = state.context?.().selected_symbol;
    if (!active || !symbol) return;
    const favorites = active.favorites.includes(symbol) ? active.favorites.filter(item => item !== symbol) : [...active.favorites, symbol];
    await workspaceAction('save', {id: active.id, patch: {favorites}});
  }

  function updateFavoriteButton() {
    const symbol = state.context?.().selected_symbol;
    text('favorite-current', activeWorkspace()?.favorites?.includes(symbol) ? 'В избранном' : 'В избранное');
  }

  async function addWatchlist() {
    const active = activeWorkspace();
    if (!active) return;
    const symbols = Array.from(new Set($('wb-watchlist-symbols').value.split(',').map(item => item.trim().toUpperCase()).filter(Boolean)));
    const name = $('wb-watchlist-name').value.trim();
    const id = 'list_' + Date.now().toString(36);
    await workspaceAction('save', {id: active.id, patch: {watchlists: [...active.watchlists, {id, name, symbols}]}});
  }

  function selectTab(tab) {
    state.tab = tab;
    document.querySelectorAll('[data-wb-tab]').forEach(button => {
      button.classList.toggle('active', button.dataset.wbTab === tab);
      button.setAttribute('aria-selected', String(button.dataset.wbTab === tab));
    });
    document.querySelectorAll('[data-wb-panel]').forEach(panel => { panel.hidden = panel.dataset.wbPanel !== tab; });
    if (tab === 'analytics') analytics();
    if (tab === 'alerts') loadAlerts();
    if (tab === 'quality') quality();
    if (tab === 'lab' && state.job) pollLab();
  }

  function open(tab = 'analytics') {
    state.open = true;
    $('workbench-modal').hidden = false;
    selectTab(tab);
  }

  function render(snapshot) {
    state.snapshot = snapshot;
    if (snapshot.workbench?.workspaces) {
      const changed = snapshot.workbench.workspaces.revision > (state.workspace?.revision ?? -1);
      if (changed || !state.workspace) setWorkspaces(snapshot.workbench.workspaces, !state.applied);
      state.applied = true;
    }
    const errors = snapshot.workbench?.errors || {};
    text('wb-service-errors', Object.entries(errors).map(([name, message]) => name + ': ' + message).join(' · '));
    text('wb-alert-badge', snapshot.workbench?.alerts_enabled || 0);
    if (!state.job?.id && snapshot.workbench?.lab?.id) state.job = snapshot.workbench.lab;
    const catalog = snapshot.market?.catalog || [];
    if (catalog.length && !state.symbolsLoaded) {
      state.symbolsLoaded = true;
      for (const id of ['wb-lab-symbol', 'wb-alert-symbol']) $(id).innerHTML = catalog.map(row => '<option value="' + escape(row.symbol) + '">' + escape(row.symbol) + (row.available ? '' : ' · нет публичных свечей') + '</option>').join('');
    }
    updateFavoriteButton();
  }

  function isVisible(symbol) {
    const active = activeWorkspace();
    if (!active) return true;
    if ($('watch-favorites-only').checked && !active.favorites.includes(symbol)) return false;
    const list = active.watchlists.find(item => item.id === state.watchlist);
    return !list || list.symbols.includes(symbol);
  }

  async function bind(options) {
    state.api = options.api;
    state.context = options.getContext;
    state.apply = options.applyWorkspace;
    state.select = options.onSymbol;
    state.refresh = options.refreshWatchlist;
    $('nav-workbench').onclick = () => open();
    $('workbench-close').onclick = () => { state.open = false; $('workbench-modal').hidden = true; clearTimeout(state.poll); };
    document.addEventListener('keydown', event => { if (event.key === 'Escape' && state.open) $('workbench-close').click(); });
    document.querySelectorAll('[data-wb-tab]').forEach(button => { button.onclick = () => selectTab(button.dataset.wbTab); });
    $('wb-refresh').onclick = analytics;
    $('wb-export').onclick = () => exportData('research_export', filters());
    $('wb-open-export').onclick = () => request('open-export', 'research_open_export', state.exportId);
    $('wb-trades').onclick = event => { const button = event.target.closest('[data-review-trade]'); if (button) openTrade(button.dataset.reviewTrade); };
    $('wb-note-save').onclick = saveNote;
    $('wb-note-close').onclick = () => { $('wb-review-editor').hidden = true; state.selectedTrade = null; };
    $('wb-lab-start').onclick = startLab;
    $('wb-lab-cancel').onclick = async () => { if (state.job?.id) { await request('lab-cancel', 'research_lab_cancel', state.job.id); await pollLab(); } };
    $('wb-lab-export').onclick = () => exportData('research_lab_export', state.job?.id);
    $('wb-lab-run').onchange = renderLabRun;
    $('wb-lab-source').onchange = () => { $('wb-csv-section').hidden = $('wb-lab-source').value !== 'csv'; };
    $('wb-lab-mode').onchange = () => { $('wb-lab-comparison').hidden = $('wb-lab-mode').value !== 'compare'; };
    $('wb-csv-file').onchange = async event => {
      const file = event.target.files?.[0];
      if (!file) return;
      if (file.size > 3000000) { text('wb-status', 'CSV ограничен 3 МБ'); return; }
      $('wb-lab-csv').value = await file.text();
      text('wb-status', 'CSV загружен в форму. Запуск исследования — отдельной кнопкой.');
    };
    $('wb-risk-calculate').onclick = riskScenario;
    $('wb-portfolio-refresh').onclick = portfolio;
    $('wb-stress-start').onclick = stress;
    $('wb-quality-refresh').onclick = quality;
    $('wb-correlation-start').onclick = correlations;
    $('wb-alert-create').onclick = createAlert;
    $('wb-alert-refresh').onclick = loadAlerts;
    $('wb-alerts').onclick = async event => {
      const toggle = event.target.closest('[data-alert-toggle]'), remove = event.target.closest('[data-alert-delete]');
      const id = toggle?.dataset.alertToggle || remove?.dataset.alertDelete;
      const alert = state.alerts.find(item => item.id === id);
      if (!alert) return;
      const result = await request('alerts', 'alert_action', toggle ? 'update' : 'delete', {id, revision: alert.revision, patch: {enabled: !alert.enabled}});
      if (result !== null) await loadAlerts();
    };
    $('wb-workspace-select').onchange = () => workspaceAction('activate', {id: $('wb-workspace-select').value}, true);
    $('wb-workspace-save').onclick = saveWorkspace;
    $('wb-workspace-create').onclick = () => workspaceAction('create', {name: $('wb-workspace-new').value, copy_from: activeWorkspace()?.id}, true);
    $('wb-workspace-delete').onclick = () => workspaceAction('remove', {id: activeWorkspace()?.id}, true);
    $('wb-workspace-export').onclick = () => workspaceAction('export');
    $('wb-workspace-import').onclick = () => workspaceAction('import', {text: $('wb-workspace-json').value}, true);
    $('wb-watchlist-add').onclick = addWatchlist;
    $('wb-favorites').onclick = event => { const button = event.target.closest('[data-favorite-symbol]'); if (button) { state.select?.(button.dataset.favoriteSymbol); $('workbench-close').click(); } };
    $('favorite-current').onclick = toggleFavorite;
    $('watch-favorites-only').onchange = () => state.refresh?.();
    $('workspace-watchlist').onchange = () => { state.watchlist = $('workspace-watchlist').value; options.refreshWatchlist?.(); };
    $('wb-watchlists').onclick = async event => {
      const apply = event.target.closest('[data-watchlist-apply]'), remove = event.target.closest('[data-watchlist-remove]');
      if (apply) { state.watchlist = apply.dataset.watchlistApply; setWorkspaces(state.workspace); options.refreshWatchlist?.(); $('workbench-close').click(); }
      if (remove) await workspaceAction('save', {id: activeWorkspace()?.id, patch: {watchlists: activeWorkspace().watchlists.filter(item => item.id !== remove.dataset.watchlistRemove)}});
    };
    try {
      const response = await state.api('get_strategies');
      if (response.ok) {
        state.catalog = response.items;
        $('wb-lab-mode').innerHTML = '<option value="compare">Сравнить стратегии</option>' + state.catalog.map(item => '<option value="' + escape(item.id) + '">' + escape(item.name) + '</option>').join('');
        $('wb-lab-compare').innerHTML = state.catalog.map((item, index) => '<option value="' + escape(item.id) + '"' + (index < 4 ? ' selected' : '') + '>' + escape(item.name) + '</option>').join('');
      }
    } catch (_) { text('wb-status', 'Каталог стратегий временно недоступен'); }
  }

  window.ResearchWorkbench = {bind, render, open, isVisible};
})();

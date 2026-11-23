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
  const numeric = value => value === null || value === undefined || value === '' || typeof value === 'boolean' ? NaN : Number(value);
  const format = (value, digits = 4) => Number.isFinite(numeric(value))
    ? numeric(value).toLocaleString('ru-RU', {maximumFractionDigits: digits}) : '—';
  const signed = value => Number.isFinite(numeric(value)) ? (numeric(value) > 0 ? '+' : '') + format(value) : '—';
  const stamp = value => Number.isFinite(numeric(value)) && numeric(value) > 0
    ? new Date(numeric(value)).toLocaleString('ru-RU', {timeZone: 'Europe/Moscow'}) : 'Время не записано';
  const plain = value => typeof value === 'string' ? value.slice(0, 600)
    : typeof value === 'number' && Number.isFinite(value) ? String(value)
      : typeof value === 'boolean' ? (value ? 'Да' : 'Нет') : '—';
  const statuses = {
    signal: 'Сигнал', skipped: 'Вход отклонён', open: 'Paper открыта', closed: 'Paper закрыта',
    prepared: 'Предпросмотр', submitted: 'Отправлена', executing: 'Выполняется', confirmed: 'Операция подтверждена',
    uncertain: 'Требует сверки', cancelled: 'Отменена', expired: 'Истекла', rejected: 'Отклонена', unknown: 'Неизвестно',
    idle: 'Не запускалась', stopped: 'Остановлена', interrupted: 'Прервана', starting: 'Запускается',
    warming: 'Прогрев', running: 'Работает', stopping: 'Останавливается', failed: 'Ошибка', paused: 'Пауза',
    unavailable: 'Раздел недоступен'
  };
  const issueNames = {
    missing_context: 'Снимок условий не сохранён', legacy_context_missing: 'Старая запись без снимка условий',
    capture_failed: 'Не удалось сохранить полный снимок', history_unavailable: 'История свечей недоступна',
    outside_history_window: 'Точка решения находится за пределами доступного окна свечей',
    partial_history: 'В истории есть пропуски', realized_pnl_unavailable: 'Подтверждённый PnL недоступен',
    account_unavailable: 'Счёт ещё не прочитан', unsupported_market: 'Для рынка нет подтверждённого публичного источника',
    decision_context_not_recorded: 'Снимок решения не сохранён в старой записи',
    signal_context_not_recorded: 'Снимок исходного сигнала отсутствует',
    decision_context_capture_failed: 'При сохранении снимка решения возникла ошибка',
    strategy_unknown: 'Стратегия не записана', missing_correlation_key: 'Нет ключа для связи событий этой сделки',
    paper_ledger_unavailable: 'Paper-журнал временно недоступен', invalid_paper_events: 'Некоторые записи Paper-журнала не прошли проверку',
    paper_window_limited: 'Показано ограниченное окно последних событий Paper', walt_history_unavailable: 'История операций Walt недоступна',
    walt_window_limited: 'Показано ограниченное окно операций Walt', signal_context_mismatch: 'Снимок сигнала не соответствует операции',
    walt_realized_pnl_unavailable: 'Подтверждённый результат сделки Walt отсутствует',
    operation_history_not_full_lifecycle: 'События операции Walt не содержат всю историю исполнения позиции',
    confirmation_timestamp_unknown: 'Время подтверждения операции не записано', interval_not_recorded: 'Интервал свечей не записан',
    public_history_unavailable: 'Публичная история свечей недоступна', invalid_public_candles: 'Некоторые свечи не прошли проверку',
    public_history_empty: 'Для этого окна не получены публичные свечи', decision_outside_chart_window: 'Решение находится за пределами доступного окна графика',
    decision_candle_missing: 'Свеча решения отсутствует в доступной истории',
    public_chart_not_venue_execution: 'Публичные свечи показывают рынок Hyperliquid; цены исполнения Walt берутся только из событий операции'
  };
  const reasons = {
    low_volume: 'Недостаточный объём', weak_body: 'Слабое тело свечи', trend_mismatch: 'Тренд не подтвердил направление',
    feed_not_ready: 'Источники ещё не готовы', missing_quote: 'Нет свежей котировки', stale_quote: 'Котировка устарела',
    wide_spread: 'Спред выше лимита', stale_signal: 'Сигнал устарел', price_moved: 'Цена ушла от сигнала',
    position_limit: 'Достигнут лимит позиций', already_open: 'Позиция по инструменту уже открыта',
    daily_loss_limit: 'Дневной лимит убытка', max_drawdown: 'Лимит просадки', cooldown: 'Пауза после сделки',
    daily_entry_limit: 'Лимит входов за день', consecutive_losses: 'Лимит серии убытков', kill_switch: 'Аварийная остановка',
    below_minimum_under_risk_limit: 'Размер по риску ниже минимального', insufficient_net_reward_risk: 'Издержки превышают допустимое отношение прибыли к риску',
    external_account_not_reconciled: 'Открытая экспозиция требует сверки', advanced_history_not_ready: 'Недостаточно истории дополнительных фильтров',
    advanced_trend: 'Тренды не совпали', advanced_momentum: 'Импульс вне диапазона', advanced_chop: 'Слишком шумное движение',
    advanced_quality: 'Оценка условий ниже порога', stop_loss: 'Stop-loss', take_profit: 'Take-profit',
    bar_stop_loss: 'Stop-loss по свече', bar_take_profit: 'Take-profit по свече', time_exit: 'Лимит удержания'
  };
  const reasonName = value => reasons[value] || plain(value);
  const state = {
    api: null, onSymbol: null, snapshot: null, bound: false, visible: false, tab: 'decisions',
    catalog: [], catalogLoaded: false, marketKey: '', busy: new Set(), sequence: {}, timer: null,
    items: [], total: 0, offset: 0, selectedCard: null, card: null,
    league: null, leagueDetail: null, selectedMode: '', mutationEpoch: 0, needsLeagueReload: false
  };
  const text = (id, value) => { if ($(id)) $(id).textContent = value; };
  const strategyName = id => state.catalog.find(item => item.id === id)?.name || window.StrategyPicker?.getName(id) || id || 'Не указана';
  const statusName = value => statuses[value] || plain(value);
  const leagueStatus = value => value === 'closed' ? 'Приложение закрывается' : statuses[value] || reasonName(value);
  const dataStatus = value => ({fresh: 'Котировки и история свежие', waiting_quotes: 'Ожидаем свежие котировки', waiting_history: 'Ожидаем закрытые свечи'})[value] || 'Свежесть ещё не проверена';
  const activeLeague = value => ['starting', 'warming', 'running', 'stopping'].includes(value?.status);
  const validLeague = value => value && typeof value === 'object' && ['idle', 'stopped', 'interrupted', 'starting', 'warming', 'running', 'stopping', 'failed', 'unavailable', 'closed'].includes(value.status)
    && Array.isArray(value.rows) && (value.run_id === null || value.run_id === undefined || typeof value.run_id === 'string');
  const issueText = issues => (Array.isArray(issues) ? issues : []).slice(0, 40).map(issue => {
    const code = typeof issue === 'string' ? issue : issue?.code;
    return issueNames[code] || plain(code);
  }).join('\n');

  function table(id, columns, rows, empty = 'Записей пока нет') {
    $(id).innerHTML = rows.length ? rows.map(row => '<tr>' + row.map(cell => '<td>' + renderCell(cell) + '</td>').join('') + '</tr>').join('')
      : '<tr><td colspan="' + columns + '" class="dl-empty">' + escapeText(empty) + '</td></tr>';
  }

  function facts(id, rows) {
    $(id).innerHTML = rows.map(([name, value]) => '<div><dt>' + escape(name) + '</dt><dd>' + escape(value) + '</dd></div>').join('');
  }

  function cards(id, rows) {
    $(id).innerHTML = rows.map(([name, value, note]) => '<div class="dl-stat"><span>' + escape(name) + '</span><strong>'
      + escape(value) + '</strong>' + (note ? '<small>' + escape(note) + '</small>' : '') + '</div>').join('');
  }

  async function call(key, method, ...args) {
    if (!state.api || state.busy.has(key)) return null;
    state.busy.add(key);
    const sequence = (state.sequence[key] || 0) + 1;
    state.sequence[key] = sequence;
    syncControls();
    text('dl-feedback', 'Выполняем запрос…');
    try {
      const response = await state.api(method, ...args);
      if (state.sequence[key] !== sequence) return null;
      if (response?.ok !== true) throw new Error(response?.message || 'Не удалось выполнить действие');
      text('dl-feedback', 'Готово');
      return response.result ?? {};
    } catch (error) {
      text('dl-feedback', error?.message || 'Ответ недоступен. Обновите состояние перед повтором.');
      return null;
    } finally {
      state.busy.delete(key);
      syncControls();
    }
  }

  function syncControls() {
    document.querySelectorAll('[data-dl-busy]').forEach(node => {
      const key = node.dataset.dlBusy;
      node.disabled = state.busy.has(key) || (key === 'detail' && Array.from(state.busy).some(item => item.startsWith('detail:')));
    });
    const running = activeLeague(state.league), mutating = state.busy.has('league-mutate');
    const unavailable = ['unavailable', 'closed'].includes(state.league?.status) || (state.league?.status === 'failed' && state.league?.issues?.length > 0);
    $('dl-league-start').disabled = !state.catalogLoaded || running || mutating || state.needsLeagueReload || unavailable;
    $('dl-league-stop').disabled = !running || mutating;
    for (const id of ['dl-league-modes', 'dl-league-symbols', 'dl-league-balance', 'dl-league-interval']) $(id).disabled = running || mutating || unavailable;
    $('dl-league-details').disabled = !state.league?.run_id || state.busy.has('league-detail');
    $('dl-league-open-history').disabled = !$('dl-league-history').value || state.busy.has('league-detail');
    $('dl-card-refresh').disabled = !state.selectedCard || Array.from(state.busy).some(item => item.startsWith('detail:'));
    $('dl-load-chart').disabled = !state.card || state.busy.has('chart');
    $('dl-show-market').disabled = !state.card?.symbol;
    $('dl-prev').disabled = state.offset === 0 || state.busy.has('list');
    $('dl-next').disabled = state.offset + 100 >= state.total || state.busy.has('list');
  }

  function listFilters() {
    const filters = {};
    for (const [name, id] of [['source', 'dl-source'], ['profile', 'dl-profile'], ['symbol', 'dl-symbol'], ['status', 'dl-status-filter'], ['strategy', 'dl-strategy']]) {
      const value = $(id).value.trim();
      if (value) filters[name] = name === 'symbol' ? value.toUpperCase() : value;
    }
    return filters;
  }

  async function loadList(reset = false) {
    if (reset) state.offset = 0;
    const result = await call('list', 'decision_list', listFilters(), 100, state.offset);
    if (!result) return;
    state.items = Array.isArray(result.items) ? result.items : [];
    state.total = Number.isInteger(result.total) && result.total >= 0 ? result.total : state.items.length;
    renderList();
    if (result.issues?.length) text('dl-feedback', issueText(result.issues));
  }

  function renderList() {
    $('dl-decisions').innerHTML = state.items.length ? state.items.map(item => {
      const selected = item.id === state.selectedCard;
      return '<tr aria-selected="' + selected + '"><td>' + escape(stamp(item.created_ms)) + '</td><td><button class="dl-link" data-decision-open="'
        + escape(item.id) + '">' + escape(item.symbol || 'Инструмент не записан') + ' ' + escape(String(item.side || '').toUpperCase())
        + '</button><small class="dl-cell-small">' + escape(strategyName(item.strategy)) + '</small></td><td>' + escape(statusName(item.status))
        + '</td><td>' + escape(item.source === 'walt' ? 'Walt' : item.source === 'paper' ? 'Paper · ' + (item.profile || '—') : 'Неизвестен') + '</td></tr>';
    }).join('') : '<tr><td colspan="4" class="dl-empty">По этому фильтру решений нет. Новые записи появятся после работы сканера.</td></tr>';
    text('dl-count', state.total + ' записей');
    text('dl-page', state.total ? (state.offset + 1) + '–' + Math.min(state.offset + state.items.length, state.total) + ' / ' + state.total : '0 записей');
    syncControls();
  }

  async function showDecision(id) {
    if (typeof id !== 'string' || !id || id.length > 300) return;
    open('decisions', false);
    state.selectedCard = id;
    state.card = null;
    text('dl-card-empty', 'Загружаем сохранённый разбор…');
    $('dl-card-empty').hidden = false;
    $('dl-card-content').hidden = true;
    $('dl-decision-chart').innerHTML = '<p class="dl-empty">Свечи загружаются отдельной кнопкой.</p>';
    text('dl-chart-note', '');
    renderList();
    const result = await call('detail:' + id, 'decision_detail', id);
    if (state.selectedCard !== id) return;
    if (!result || result.id !== id) { text('dl-card-empty', 'Карточка недоступна. Обновите список и попробуйте снова.'); return; }
    state.card = result;
    renderCard(result);
  }

  function renderCard(card) {
    $('dl-card-empty').hidden = true;
    $('dl-card-content').hidden = false;
    text('dl-card-source', card.source === 'walt' ? 'WALT · СОБЫТИЯ ОПЕРАЦИИ' : card.source === 'paper' ? 'PAPER · ' + String(card.profile || '—').toUpperCase() : 'ИСТОЧНИК НЕИЗВЕСТЕН');
    text('dl-card-title', (card.symbol || 'Инструмент не записан') + ' ' + String(card.side || '').toUpperCase());
    const operation = ({open: 'Открытие', close: 'Закрытие', protection: 'Изменение SL/TP'})[card.execution?.kind];
    text('dl-card-meta', strategyName(card.strategy) + ' · ' + stamp(card.created_ms) + (operation ? ' · Операция: ' + operation : ''));
    text('dl-card-state', statusName(card.status));
    $('dl-card-state').dataset.state = card.status || 'unknown';
    text('dl-card-issues', issueText(card.issues) + (card.source === 'walt' && card.status === 'confirmed'
      ? '\nСтатус относится к операции Walt. Фактическое исполнение и закрытие требуют отдельных записей.' : ''));
    const pnl = card.pnl || {}, costs = card.costs || {}, risk = card.risk || {}, levels = card.levels || {};
    cards('dl-card-stats', [
      ['Подтверждённый результат', signed(pnl.realized), pnl.basis === 'paper_ledger' ? 'По Paper-журналу' : 'Если не получен, показан прочерк'],
      ['Риск на вход', format(risk.estimated_risk)], ['Маржа', format(risk.margin)],
      ['Учтённые издержки', format(costs.total), 'Неизвестные сборы не считаются нулевыми']
    ]);
    const timeline = Array.isArray(card.timeline) ? card.timeline.slice(0, 200) : [];
    $('dl-timeline').innerHTML = timeline.length ? timeline.map(item => '<li data-status="' + escape(item.status || 'unknown') + '"><div><time>'
      + escape(stamp(item.timestamp_ms)) + '</time><strong>' + escape(item.title || item.stage || 'Событие') + '</strong><p>'
      + escape(plain(item.detail)) + '</p></div></li>').join('') : '<li><div><strong>Ход решения не записан</strong><p>Для этой записи нет подтверждённых этапов.</p></div></li>';
    table('dl-conditions', 5, (Array.isArray(card.conditions) ? card.conditions.slice(0, 100) : []).map(item => [
      escape(item.name), escape(plain(item.value)), escape(plain(item.threshold)),
      html('<span class="' + (item.passed === true ? 'dl-pass' : item.passed === false ? 'dl-fail' : 'dl-unknown') + '">'
      + (item.passed === true ? 'Пройдено' : item.passed === false ? 'Не пройдено' : 'Не записано') + '</span>'), escape(plain(item.note))
    ]), 'Снимок условий отсутствует. Текущие индикаторы не подставляются вместо исторических.');
    facts('dl-risk', [
      ['Количество', format(risk.quantity, 8)], ['Маржа', format(risk.margin)], ['Оценка риска', format(risk.estimated_risk)],
      ['Бюджет риска', format(risk.risk_budget)], ['Риск на вход, %', format(numeric(risk.per_trade_pct) * 100)],
      ['Общий лимит риска, %', format(numeric(risk.total_risk_pct) * 100)], ['Лимит позиций', format(risk.max_positions, 0)]
    ]);
    facts('dl-levels', [
      ['Референс', format(levels.reference, 8)], ['Фактический вход', format(levels.entry, 8)], ['Уровень сигнала', format(levels.level, 8)],
      ['Stop-loss', format(levels.stop, 8)], ['Take-profit', format(levels.target, 8)], ['Выход', format(levels.exit, 8)],
      ['Комиссия входа', format(costs.entry_fee)], ['Комиссия выхода', format(costs.exit_fee)], ['Funding', format(costs.funding)]
    ]);
    renderContext(card.context);
    syncControls();
  }

  function renderContext(context) {
    if (!context || typeof context !== 'object') {
      text('dl-capture-time', 'Снимок параметров для этой записи отсутствует.');
      facts('dl-context-values', []);
      return;
    }
    text('dl-capture-time', 'Снимок: ' + stamp(context.captured_ms) + (context.capture_failed ? ' · снимок неполный' : ''));
    const rows = [];
    const labels = {mode: 'Режим', lookback: 'Окно диапазона', atr_period: 'Период ATR', ema_fast: 'Быстрая EMA', ema_slow: 'Медленная EMA',
      volume_multiplier: 'Множитель объёма', buffer_atr: 'Буфер уровня, ATR', stop_atr: 'Стоп, ATR', reward_risk: 'Прибыль / риск',
      min_atr_pct: 'Минимальный ATR, доля цены', max_atr_pct: 'Максимальный ATR, доля цены', min_body_fraction: 'Доля тела свечи',
      enabled: 'Включены', min_score: 'Минимальная оценка', rsi_period: 'Период RSI', rsi_long_min: 'RSI LONG от', rsi_long_max: 'RSI LONG до',
      rsi_short_min: 'RSI SHORT от', rsi_short_max: 'RSI SHORT до', symbol: 'Инструмент', bid: 'Лучшая покупка', ask: 'Лучшая продажа',
      timestamp_ms: 'Время', cash: 'Баланс', equity: 'Капитал', reserved_margin: 'Занятая маржа', day_entries: 'Входов за день',
      loss_streak: 'Серия убытков', max_quote_age_ms: 'Возраст котировки, мс', max_signal_age_ms: 'Возраст сигнала, мс', candle_grace_ms: 'Ожидание закрытия свечи, мс'};
    const sections = [
      ['parameters', 'Стратегия', ['mode', 'lookback', 'atr_period', 'ema_fast', 'ema_slow', 'volume_multiplier', 'buffer_atr', 'stop_atr', 'reward_risk', 'min_atr_pct', 'max_atr_pct', 'min_body_fraction']],
      ['advanced', 'Дополнительные фильтры', ['enabled', 'min_score', 'rsi_period', 'rsi_long_min', 'rsi_long_max', 'rsi_short_min', 'rsi_short_max']],
      ['quote', 'Котировка', ['symbol', 'bid', 'ask', 'timestamp_ms']],
      ['account', 'Виртуальный счёт', ['cash', 'equity', 'reserved_margin', 'day_entries', 'loss_streak']],
      ['feed', 'Свежесть', ['max_quote_age_ms', 'max_signal_age_ms', 'candle_grace_ms']]
    ];
    for (const [section, label, keys] of sections) {
      for (const key of keys) if (context[section]?.[key] !== undefined) rows.push([label + ' · ' + (labels[key] || key), key === 'timestamp_ms' ? stamp(context[section][key]) : key === 'mode' ? strategyName(context[section][key]) : plain(context[section][key])]);
    }
    if (typeof context.config_fingerprint === 'string') rows.push(['Версия параметров', context.config_fingerprint.slice(0, 100)]);
    facts('dl-context-values', rows);
  }

  function chartSvg(result) {
    const rows = (Array.isArray(result.candles) ? result.candles : []).filter(row =>
      Number.isInteger(row.time) && row.time > 0 && ['open', 'high', 'low', 'close'].every(key => Number.isFinite(numeric(row[key])) && numeric(row[key]) > 0)
      && numeric(row.low) <= Math.min(numeric(row.open), numeric(row.close)) && numeric(row.high) >= Math.max(numeric(row.open), numeric(row.close)))
      .sort((left, right) => left.time - right.time).filter((row, index, all) => !index || row.time > all[index - 1].time).slice(-260);
    if (!rows.length) return '<p class="dl-empty">Нет проверенных свечей для отображения.</p>';
    const labels = {reference: 'Референс', entry: 'Вход', stop: 'SL', target: 'TP', level: 'Уровень', exit: 'Выход'};
    const levels = Object.entries(result.levels || {}).filter(([key, value]) => Object.hasOwn(labels, key) && Number.isFinite(numeric(value)) && numeric(value) > 0);
    const values = [...rows.flatMap(row => [numeric(row.high), numeric(row.low)]), ...levels.map(([, value]) => numeric(value))];
    const minimum = Math.min(...values), maximum = Math.max(...values), span = maximum - minimum || maximum * .001;
    const low = minimum - span * .08, high = maximum + span * .08, y = value => 255 - (value - low) / (high - low) * 225;
    const width = 710 / rows.length, x = index => 32 + (index + .5) * width;
    const bodies = rows.map((row, index) => {
      const up = numeric(row.close) >= numeric(row.open), top = Math.min(y(numeric(row.open)), y(numeric(row.close)));
      return '<line class="dl-wick-' + (up ? 'up' : 'down') + '" x1="' + x(index).toFixed(2) + '" x2="' + x(index).toFixed(2)
        + '" y1="' + y(numeric(row.high)).toFixed(2) + '" y2="' + y(numeric(row.low)).toFixed(2) + '"/><rect class="dl-candle-' + (up ? 'up' : 'down')
        + '" x="' + (x(index) - Math.max(1, width * .65) / 2).toFixed(2) + '" y="' + top.toFixed(2) + '" width="' + Math.max(1, width * .65).toFixed(2)
        + '" height="' + Math.max(.7, Math.abs(y(numeric(row.open)) - y(numeric(row.close)))).toFixed(2) + '"><title>' + escape(stamp(row.time * 1000))
        + ' · O ' + escape(row.open) + ' H ' + escape(row.high) + ' L ' + escape(row.low) + ' C ' + escape(row.close) + '</title></rect>';
    }).join('');
    const lines = levels.map(([key, value], index) => '<line class="dl-chart-level ' + key + '" x1="30" x2="745" y1="' + y(numeric(value)).toFixed(2)
      + '" y2="' + y(numeric(value)).toFixed(2) + '"/><text x="754" y="' + Math.max(18 + index * 13, y(numeric(value)) - 3).toFixed(2) + '">'
      + labels[key] + ' ' + escape(format(value, 7)) + '</text>').join('');
    const first = rows[0].time, last = rows.at(-1).time;
    const markers = (Array.isArray(result.markers) ? result.markers : []).slice(0, 30).filter(marker => Number.isFinite(numeric(marker.price))
      && numeric(marker.price) > 0 && numeric(marker.time) >= first && numeric(marker.time) <= last && ['signal', 'entry', 'exit'].includes(marker.kind))
      .map(marker => {
        const index = rows.findIndex(row => row.time >= numeric(marker.time)), at = x(index < 0 ? rows.length - 1 : index), ordinate = y(numeric(marker.price));
        if (ordinate < 20 || ordinate > 265) return '';
        return '<circle class="dl-chart-marker ' + marker.kind + '" cx="' + at.toFixed(2) + '" cy="' + ordinate.toFixed(2) + '" r="4"><title>'
          + escape(plain(marker.label)) + ' · ' + escape(format(marker.price, 8)) + '</title></circle>';
      }).join('');
    return '<svg viewBox="0 0 900 300" role="img" aria-label="Сохранённые уровни решения на публичных свечах"><title>' + escape(result.symbol) + ' · '
      + escape(result.interval) + '</title><path class="dl-chart-grid" d="M30 45H745M30 120H745M30 195H745M30 255H745"/>' + bodies + lines + markers
      + '<text x="33" y="286">' + escape(stamp(first * 1000)) + '</text><text x="560" y="286">' + escape(stamp(last * 1000)) + '</text></svg>';
  }

  async function loadChart() {
    const id = state.card?.id;
    if (!id) return;
    const result = await call('chart', 'decision_chart', id);
    if (!result || state.card?.id !== id) return;
    $('dl-decision-chart').innerHTML = chartSvg(result);
    text('dl-chart-note', 'Публичные свечи: ' + plain(result.symbol) + ' · ' + plain(result.interval) + '. Уровни — из сохранённого решения. '
      + issueText(result.issues));
  }

  function renderMarkets(snapshot) {
    const markets = (snapshot.market?.catalog || []).filter(item => item.available === true && typeof item.symbol === 'string');
    const key = markets.map(item => item.symbol).join('|');
    if (!key || state.marketKey === key) return;
    const old = new Set(Array.from($('dl-league-symbols').selectedOptions || []).map(option => option.value));
    const first = !state.marketKey;
    state.marketKey = key;
    const defaults = ['BTC', 'ETH', 'SOL'].filter(symbol => markets.some(item => item.symbol === symbol));
    if (!defaults.length && markets.length) defaults.push(markets[0].symbol);
    $('dl-league-symbols').innerHTML = markets.map(item => '<option value="' + escape(item.symbol) + '"'
      + (old.has(item.symbol) || (first && defaults.includes(item.symbol)) ? ' selected' : '') + '>' + escape(item.symbol) + '</option>').join('');
  }

  async function loadCatalog() {
    if (state.busy.has('catalog')) return;
    state.busy.add('catalog');
    try {
      const response = await state.api('get_strategies');
      if (response?.ok !== true || !Array.isArray(response.items) || !response.items.length) throw new Error('Каталог стратегий недоступен. Нажмите «Обновить состояние».');
      const ids = new Set();
      const catalog = response.items.filter(item => typeof item?.id === 'string' && /^[a-z][a-z0-9_]{0,63}$/.test(item.id)
        && typeof item.name === 'string' && item.name.length <= 120 && !ids.has(item.id) && ids.add(item.id));
      if (catalog.length !== response.items.length || catalog.length > 64) throw new Error('Каталог стратегий не прошёл проверку.');
      state.catalog = catalog;
      state.catalogLoaded = true;
      $('dl-strategy').innerHTML = '<option value="">Все стратегии</option>' + catalog.map(item => '<option value="' + escape(item.id) + '">' + escape(item.name) + '</option>').join('');
      $('dl-league-modes').innerHTML = catalog.map((item, index) => '<option value="' + escape(item.id) + '"' + (index < 3 ? ' selected' : '') + '>' + escape(item.name) + '</option>').join('');
    } catch (error) { text('dl-feedback', error.message); }
    finally { state.busy.delete('catalog'); syncControls(); }
  }

  function applyLeague(league) {
    if (!validLeague(league)) return;
    if (state.league?.run_id && league.run_id === state.league.run_id && numeric(league.updated_ms) < numeric(state.league.updated_ms)) return;
    if (state.league?.started_ms && numeric(league.started_ms) < numeric(state.league.started_ms)) return;
    state.league = league;
    const running = activeLeague(league), rows = Array.isArray(league.rows) ? league.rows : [];
    text('dl-league-state', leagueStatus(league.status || 'stopped') + (running && league.data_status && league.data_status !== 'fresh' ? ' · ' + dataStatus(league.data_status) : ''));
    text('dl-league-badge', leagueStatus(league.status || 'stopped'));
    text('dl-league-message', league.message || (running ? 'Сравнение работает на независимых виртуальных счетах.' : 'Лига не запущена. Для нового сравнения нажмите «Начать новую Paper-лигу».'));
    text('dl-league-issues', issueText(league.issues));
    text('dl-league-model', league.cost_model ? costSummary(league.cost_model) : 'Модель издержек будет зафиксирована при старте.');
    if (running) $('dl-league-config').open = false;
    cards('dl-league-stats', [
      ['Стратегий', rows.length || (league.modes || []).length], ['Рынки', (league.symbols || []).join(', ') || '—'],
      ['Начало', league.started_ms ? stamp(league.started_ms) : '—'], ['Последний цикл', league.updated_ms ? stamp(league.updated_ms) : '—', 'Время проверки, а не возраст котировки'],
      ['Данные', dataStatus(league.data_status), 'Свежесть котировок и закрытой истории проверяется отдельно']
    ]);
    table('dl-league-rows', 11, rows.map(row => [
      html('<button class="dl-link" data-league-mode="' + escape(row.mode) + '">' + escape(strategyName(row.mode)) + '</button>'),
      escape(format(row.equity)), html('<span class="' + (numeric(row.net_pnl) >= 0 ? 'positive' : 'negative') + '">' + escape(signed(row.net_pnl)) + '</span>'),
      escape(signed(row.return_pct) + '%'), escape(format(row.max_drawdown_pct) + '%'), escape(format(row.trades, 0)),
      escape(format(row.open_positions, 0)), escape(format(row.fees)), escape(format(row.funding)), escape(format(row.skipped, 0)), escape(leagueStatus(row.status))
    ]), 'Результаты появятся после запуска виртуальных счетов.');
    syncControls();
  }

  function costSummary(model) {
    return 'Модель каждого счёта: комиссия на сторону ' + format(numeric(model.fee_rate) * 100, 4) + '%; проскальзывание '
      + format(numeric(model.slippage_bps) / 100, 4) + '% (' + format(model.slippage_bps, 2) + ' bps); спред '
      + format(numeric(model.spread_bps) / 100, 4) + '%; неблагоприятный перенос в час '
      + format(numeric(model.funding_hourly) * 100, 4) + '%; лимит капитала ' + format(model.capital_limit) + ' USDT.';
  }

  async function loadLeague() {
    const epoch = state.mutationEpoch;
    const result = await call('league-read', 'league_state');
    if (validLeague(result) && epoch === state.mutationEpoch) { state.needsLeagueReload = false; applyLeague(result); }
    if (!state.catalogLoaded) await loadCatalog();
    syncControls();
    schedulePoll();
  }

  function leagueSpec() {
    const modes = Array.from($('dl-league-modes').selectedOptions).map(option => option.value);
    const symbols = Array.from($('dl-league-symbols').selectedOptions).map(option => option.value);
    if (!modes.length || modes.length > 6 || modes.some(mode => !state.catalog.some(item => item.id === mode))) throw new Error('Выберите от одной до шести доступных стратегий.');
    if (!symbols.length || symbols.length > 4 || symbols.some(symbol => !state.snapshot?.market?.catalog?.some(item => item.symbol === symbol && item.available === true))) throw new Error('Выберите от одного до четырёх рынков с подтверждёнными публичными данными.');
    const raw = $('dl-league-balance').value.trim(), balance = numeric(raw);
    if (!raw || !Number.isFinite(balance) || balance < .5 || balance > 1000) throw new Error('Начальный виртуальный баланс: от 0,5 до 1000.');
    const interval = $('dl-league-interval').value;
    if (!['1m', '5m'].includes(interval)) throw new Error('Выберите рабочие свечи 1м или 5м.');
    return {modes, symbols, initial_balance: raw, interval};
  }

  async function startLeague() {
    if (state.busy.has('league-mutate') || activeLeague(state.league) || state.needsLeagueReload
      || ['unavailable', 'closed'].includes(state.league?.status) || (state.league?.status === 'failed' && state.league?.issues?.length > 0)) return;
    let spec;
    try { spec = leagueSpec(); } catch (error) { text('dl-feedback', error.message); return; }
    state.mutationEpoch++;
    const result = await call('league-mutate', 'league_start', spec);
    if (!validLeague(result) || !result.run_id) {
      state.needsLeagueReload = true;
      text('dl-feedback', 'Запуск не подтверждён. Нажмите «Обновить состояние» перед повтором.');
    } else {
      state.needsLeagueReload = false;
      state.leagueDetail = null;
      state.selectedMode = '';
      applyLeague(result);
      $('dl-league-curve').innerHTML = '<p class="dl-empty">Новый запуск. Загрузите подробности после прогрева.</p>';
      for (const [id, count] of [['dl-league-positions', 6], ['dl-league-trades', 7], ['dl-league-skips', 2]]) table(id, count, []);
      text('dl-league-detail-note', 'Параметры и издержки зафиксированы для нового виртуального запуска.');
    }
    syncControls();
    schedulePoll();
  }

  async function stopLeague() {
    if (!activeLeague(state.league) || state.busy.has('league-mutate')) return;
    state.mutationEpoch++;
    const result = await call('league-mutate', 'league_stop');
    if (validLeague(result)) applyLeague(result);
    else {
      state.needsLeagueReload = true;
      text('dl-feedback', 'Остановка не подтверждена. Обновите состояние лиги.');
    }
    syncControls();
    schedulePoll();
  }

  async function leagueDetails(mode = null, archiveId = null) {
    const id = archiveId || state.league?.run_id;
    if (!id) return;
    const epoch = state.mutationEpoch;
    const result = await call('league-detail', 'league_detail', id);
    if (!result || result.run?.id !== id || epoch !== state.mutationEpoch) return;
    state.leagueDetail = result;
    const strategies = Array.isArray(result.strategies) ? result.strategies : [];
    const previous = mode || state.selectedMode;
    state.selectedMode = strategies.some(item => item.mode === previous) ? previous : strategies[0]?.mode || '';
    $('dl-league-selected').innerHTML = strategies.map(item => '<option value="' + escape(item.mode) + '">' + escape(strategyName(item.mode)) + '</option>').join('');
    $('dl-league-selected').value = state.selectedMode;
    const runs = Array.isArray(result.runs) ? result.runs : [];
    $('dl-league-history').innerHTML = runs.map(run => '<option value="' + escape(run.id) + '">' + escape(stamp(run.started_ms))
      + ' · ' + escape(leagueStatus(run.status)) + '</option>').join('');
    $('dl-league-history').value = runs.some(run => run.id === id) ? id : runs[0]?.id || '';
    renderLeagueDetails();
    syncControls();
  }

  function equitySvg(points) {
    const clean = (Array.isArray(points) ? points : []).filter(point => Number.isFinite(numeric(point.equity)));
    if (!clean.length) return '<p class="dl-empty">Точек капитала пока нет.</p>';
    const step = Math.max(1, Math.ceil(clean.length / 500)), selected = clean.filter((_, index) => index % step === 0 || index === clean.length - 1);
    const values = selected.map(point => numeric(point.equity)), low = Math.min(...values), high = Math.max(...values), span = high - low || Math.max(1, Math.abs(high) * .01);
    const path = values.map((value, index) => (index ? 'L' : 'M') + (35 + index / Math.max(1, values.length - 1) * 810).toFixed(2) + ',' + (220 - (value - low) / span * 170).toFixed(2)).join(' ');
    return '<svg viewBox="0 0 900 260" role="img" aria-label="Капитал отдельного виртуального счёта"><path class="dl-chart-grid" d="M35 50H845M35 135H845M35 220H845"/>'
      + '<path class="dl-equity-line" d="' + path + '"/><text x="38" y="27">' + escape(format(high)) + '</text><text x="38" y="245">'
      + escape(format(low)) + '</text><text x="610" y="245">' + clean.length + ' измерений · отдельный Paper-счёт</text></svg>';
  }

  function renderLeagueDetails() {
    const detail = state.leagueDetail, row = detail?.strategies?.find(item => item.mode === state.selectedMode);
    if (!row) return;
    $('dl-league-curve').innerHTML = equitySvg(row.equity_curve);
    const run = detail.run || {};
    const source = run.source === 'Hyperliquid public / modeled spread' ? 'Публичные цены Hyperliquid, модельный спред' : plain(run.source);
    text('dl-league-detail-note', strategyName(row.mode) + ' · запуск ' + stamp(run.started_ms) + ' · ' + leagueStatus(run.status)
      + '. Источник: ' + source + '. Спред и исполнение моделируются. '
      + (run.cost_model ? costSummary(run.cost_model) + ' ' : '')
      + (run.id !== state.league?.run_id ? 'Показан архивный запуск. ' : '') + issueText(detail.issues));
    const positions = Array.isArray(row.positions) ? row.positions : Object.entries(row.positions || {}).map(([symbol, position]) => ({symbol, ...position}));
    table('dl-league-positions', 6, positions.map(position => [escape(position.symbol), escape(String(position.side || '').toUpperCase()),
      escape(format(position.entry, 8)), escape(format(position.quantity, 8)), escape(format(position.stop, 8)), escape(format(position.target, 8))]));
    table('dl-league-skips', 2, Object.entries(row.skip_reasons || {}).map(([reason, count]) => [escape(reasonName(reason)), escape(format(count, 0))]));
    table('dl-league-trades', 7, (Array.isArray(row.trades) ? row.trades : []).slice(-200).reverse().map(trade => [
      escape(stamp(trade.closed_ms ?? trade.timestamp_ms ?? trade.time_ms)), escape(trade.symbol), escape(String(trade.side || '').toUpperCase()),
      escape(format(trade.entry, 8)), escape(format(trade.exit, 8)), escape(signed(trade.net_pnl)), escape(reasonName(trade.reason))
    ]));
  }

  function schedulePoll() {
    clearTimeout(state.timer);
    if (!state.visible || state.tab !== 'league') return;
    state.timer = setTimeout(loadLeague, 2000);
  }

  function close() {
    state.visible = false;
    $('decision-league-modal').hidden = true;
    clearTimeout(state.timer);
    state.timer = null;
  }

  function open(tab = 'decisions', refresh = true) {
    state.visible = true;
    state.tab = tab === 'league' ? 'league' : 'decisions';
    $('decision-league-modal').hidden = false;
    document.querySelectorAll('[data-dl-tab]').forEach(node => {
      const selected = node.dataset.dlTab === state.tab;
      node.classList.toggle('active', selected);
      node.setAttribute('aria-selected', String(selected));
    });
    document.querySelectorAll('[data-dl-panel]').forEach(node => { node.hidden = node.dataset.dlPanel !== state.tab; });
    clearTimeout(state.timer);
    if (refresh) {
      if (state.tab === 'decisions') loadList();
      else loadLeague();
    } else schedulePoll();
  }

  function render(snapshot) {
    state.snapshot = snapshot;
    renderMarkets(snapshot);
    if (snapshot.league && !state.busy.has('league-mutate')) applyLeague(snapshot.league);
    syncControls();
  }

  function bind({api, onSymbol}) {
    if (state.bound || !$('decision-league-modal')) return;
    state.bound = true;
    state.api = api;
    state.onSymbol = onSymbol;
    $('nav-decisions').onclick = () => open();
    $('dl-close').onclick = close;
    document.querySelectorAll('[data-dl-tab]').forEach(node => { node.onclick = () => open(node.dataset.dlTab); });
    document.addEventListener('keydown', event => { if (event.key === 'Escape' && state.visible) close(); });
    $('dl-refresh').onclick = () => loadList(true);
    $('dl-prev').onclick = () => { if (state.offset >= 100 && !state.busy.has('list')) { state.offset -= 100; loadList(); } };
    $('dl-next').onclick = () => { if (state.offset + 100 < state.total && !state.busy.has('list')) { state.offset += 100; loadList(); } };
    $('dl-decisions').onclick = event => { const button = event.target.closest('[data-decision-open]'); if (button) showDecision(button.dataset.decisionOpen); };
    $('dl-card-refresh').onclick = () => { if (state.selectedCard) showDecision(state.selectedCard); };
    $('dl-load-chart').onclick = loadChart;
    $('dl-show-market').onclick = () => { if (state.card?.symbol) { state.onSymbol?.(state.card.symbol); close(); } };
    $('dl-league-start').onclick = startLeague;
    $('dl-league-stop').onclick = stopLeague;
    $('dl-league-refresh').onclick = loadLeague;
    $('dl-league-details').onclick = () => leagueDetails();
    $('dl-league-history').onchange = syncControls;
    $('dl-league-open-history').onclick = () => $('dl-league-history').value ? leagueDetails(null, $('dl-league-history').value) : undefined;
    $('dl-league-selected').onchange = () => { state.selectedMode = $('dl-league-selected').value; renderLeagueDetails(); };
    $('dl-league-rows').onclick = event => { const button = event.target.closest('[data-league-mode]'); if (button) leagueDetails(button.dataset.leagueMode); };
    loadCatalog();
    syncControls();
  }

  window.DecisionLeague = {bind, render, open, showDecision};
})();

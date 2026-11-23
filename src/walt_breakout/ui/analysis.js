'use strict';
(() => {
  const $=id=>document.getElementById(id);
  const labels={history_warming:'Прогрев свечей',stale_history:'История устарела',history_gap:'В истории есть пропуски',
    missing_closed_candle:'Пропуск закрытой свечи',feed_disconnected:'Нет потока данных',fresh_quote_required:'Стакан проверяется перед входом',
    external_positions_guard:'Профиль наблюдения',already_open:'Позиция уже открыта',position_limit:'Достигнут лимит позиций',
    daily_entry_limit:'Дневной лимит входов',cooldown:'Пауза после сделки',kill_switch:'Аварийная остановка',
    daily_loss_limit:'Дневной лимит убытка',max_drawdown:'Лимит просадки',consecutive_losses:'Серия убытков',
    advanced_history_not_ready:'Недостаточно истории для Pro',advanced_trend:'Направления трендов не совпали',
    advanced_momentum:'Импульс вне диапазона RSI',advanced_chop:'Движение слишком шумное',advanced_quality:'Оценка условий ниже порога',
    insufficient_history:'Недостаточно закрытых свечей',invalid_market_data:'Данные не прошли проверку',
    network_unavailable:'Источник временно недоступен',market_data_unavailable:'Нет проверенных данных',
    history_source_mismatch:'Источник не прошёл проверку',invalid_history:'История не прошла проверку',
    candle_backlog_overflow:'Очередь свечей переполнена',breakout_not_confirmed:'Нет подтверждённого пробоя',
    low_volume:'Недостаточный объём',weak_body:'Слабое тело пробойной свечи',trend_mismatch:'Тренд не подтвердил направление',
    awaiting_two_closes:'Ожидаем два закрытия за уровнем',atr_outside_range:'Волатильность вне диапазона',
    breakout_volume:'Недостаточный объём пробойной свечи',confirmation_volume:'Недостаточный объём подтверждения',
    breakout_body:'Слабое тело пробойной свечи',candle_direction:'Свечи не подтверждают направление',trend_alignment:'Тренд не подтвердил пробой',
    baseline_not_confirmed:'Точный сигнал стратегии ещё не подтверждён',
    awaiting_pullback_reclaim:'Ожидаем подтверждённый возврат после отката',
    awaiting_range_reversal:'Ожидаем разворот у границы диапазона',
    awaiting_regime_setup:'Ожидаем сигнал для текущего режима рынка',
    range_became_directional:'Диапазон сменился направленным движением',
    range_reversal_momentum:'Импульс не подтвердил разворот',unknown_strategy:'Стратегия не поддерживается'};
  const strategyNames={breakout:'Подтверждённый пробой',trend_pullback:'Откат по тренду',range_reversal:'Возврат от границы',adaptive:'Адаптивный выбор'};
  const strategyName=id=>id?(window.StrategyPicker?.getName(id)||strategyNames[id]||id):null;
  const regimeNames={range:'Диапазон',trend:'Тренд',transition:'Переходный режим',warming:'Прогрев'};
  const statuses={warming:'Прогрев',watching:'Наблюдение',near_breakout:'Уровень рядом',confirmed:'Сигнал подтверждён',
    blocked:'Ожидание фильтров',position_open:'Позиция открыта'};
  const num=v=>v===null||v===undefined?NaN:Number(v);
  const fmt=(v,d=2)=>Number.isFinite(num(v))?num(v).toLocaleString('ru-RU',{maximumFractionDigits:d}):'—';
  const pct=v=>Number.isFinite(num(v))?fmt(v,Math.abs(num(v))>0&&Math.abs(num(v))<.01?4:2)+'%':'—';
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const direction=v=>v==='long'?'LONG':v==='short'?'SHORT':'—';
  const trend=v=>({up:'↑ Вверх',down:'↓ Вниз',flat:'Боковой'}[v]||'—');
  const reason=v=>labels[v]||'Условие ещё не выполнено';
  const state={snapshot:null,symbol:'BTC',interval:'1m',api:null,onSelect:null,onTab:null,advanced:{}};
  const set=(id,value)=>{if($(id))$(id).textContent=value;};
  const modal=(id,show)=>{$(id).hidden=!show;if(show)$(id).querySelector('input,select,button')?.focus();};
  const frame=row=>({...row,...(row?.timeframes?.[state.interval]||{})});
  function blockers(row,m){
    const shared=row?.availability_blockers||row?.data_blockers||(row?.blockers||[]).filter(x=>!x.startsWith('advanced_'));
    return [...new Set([...shared,...(m?.setup_blockers||row?.setup_blockers||[])])];
  }
  function metrics(row){
    const m=frame(row||{}),reasons=blockers(row,m);
    const mode=m.strategy_mode||state.snapshot?.trading_settings?.active_strategy_mode||state.snapshot?.trading_settings?.strategy_mode||'breakout';
    const actual=m.strategy||(mode==='adaptive'?null:mode),isBreakout=actual==='breakout';
    const quote=({fresh:'Свежий',stale:'Устарел',on_candidate:'Запрос перед входом',missing:'Нет данных'}[row?.quote_status]||'—');
    const values=[['Выбранная стратегия',strategyName(mode)||'—'],['Текущий сценарий',strategyName(actual)||'Ожидание сигнала'],
      ['Режим рынка',regimeNames[m.market_regime]||'—'],['Оценка условий',fmt(m.score,0)+' / 100'],['Направление',direction(m.side)],
      ['Поддержка',fmt(m.support,7)],['Сопротивление',fmt(m.resistance,7)],
      ['До уровня, %',pct(m.distance_pct)],['ATR, %',pct(m.atr_pct)],['Объём к среднему',fmt(m.relative_volume)+' ×'],
      ['Тренд EMA',trend(m.ema_trend)],['RSI (Cutler)',fmt(m.rsi,1)],['Эффективность движения',pct(num(m.efficiency)*100)],
      [isBreakout?'Закрытия за уровнем':'Сигнал стратегии',isBreakout?fmt(m.confirmation_closes,0)+' / 2':m.signal_confirmed?'Подтверждён':'Ожидание'],['Стакан',quote]];
    if(m.signal_confirmed){values.push(['Уровень сигнала',fmt(m.decision_level,7)],['Stop-loss сигнала',fmt(m.decision_stop,7)],['Take-profit сигнала',fmt(m.decision_target,7)]);}
    $('analysis-metrics').innerHTML=values.map(([name,value])=>`<div><span>${esc(name)}</span><strong>${esc(value)}</strong></div>`).join('');
    set('analysis-detail-title',state.symbol+' · '+state.interval+' · разбор условий');
    const cfg=state.advanced;
    const filters=actual==='range_reversal'?'Для диапазона применяются отдельные ограничения направленности и импульса.':actual==='trend_pullback'?
      'Проверяются предшествующий тренд, откат и подтверждение возврата.':isBreakout?
      'Проверяются два закрытия за уровнем, объём и согласованность тренда.':'Подходящий сценарий определяется по режиму рынка.';
    set('analysis-rules',(strategyName(mode)||'Стратегия')+'. '+(window.StrategyPicker?.catalog().find(item=>item.id===actual)?.description||filters)+(cfg.enabled?' Дополнительный фильтр Pro: оценка условий ≥ '+cfg.min_score+'.':' Дополнительные фильтры Pro отключены.'));
    const messages=!state.snapshot?.bot?.running?['Сканер остановлен. Нажмите «Запустить».']:
      !row?['Для этого инструмента нет подтверждённого источника анализа.']:
      [...reasons.map(reason),...(m.signal_confirmed&&Array.isArray(m.decision_explanation)?m.decision_explanation:[]),...(!m.signal_confirmed?['Подтверждённый сигнал выбранной стратегии ещё не получен.']:[]),
        'Перед входом дополнительно проверяются размер, издержки и лимиты риска.'];
    $('analysis-blockers').innerHTML=messages.map(message=>'<li>'+esc(message)+'</li>').join('');
  }
  function render(snapshot,symbol=state.symbol){
    state.snapshot=snapshot;state.symbol=symbol;
    const bot=snapshot.bot||{},a=bot.analysis||bot.health?.analysis||{};
    const age=Date.now()-num(a.updated_ms),fresh=!!bot.running&&age>=-3000&&age<4000;
    $('analysis-pulse').classList.toggle('live',fresh);
    set('analysis-cycle',bot.running?'Цикл 1с · история '+(a.analyzed_count||0)+' / '+(a.universe_count||bot.health?.universe_count||'—'):
      'Сканер остановлен');
    set('analysis-update',a.updated_ms?new Date(a.updated_ms).toLocaleTimeString('ru-RU',{timeZone:'Europe/Moscow'}):'');
    $('analysis-panel').classList.toggle('analysis-paused',!fresh);
    const selected=a.symbols?.[symbol],m=frame(selected||{});
    set('analysis-selected-symbol',symbol+' · '+state.interval);set('analysis-selected-score',fmt(m.score,0));
    set('analysis-selected-trend',trend(m.ema_trend));set('analysis-selected-rsi',fmt(m.rsi,1));
    set('analysis-selected-volume',Number.isFinite(num(m.relative_volume))?fmt(m.relative_volume)+'×':'—');
    set('analysis-selected-atr',pct(m.atr_pct));
    set('analysis-selected-state',!bot.running?'Нажмите «Запустить»':!selected?'Нет источника':statuses[selected.status]||'Проверка условий');
    const rows=Object.values(a.symbols||{}).map(row=>({row,m:frame(row)})).sort((x,y)=>
      Number(!!y.m.ready)-Number(!!x.m.ready)||(num(y.m.score)||0)-(num(x.m.score)||0)||x.row.symbol.localeCompare(y.row.symbol));
    $('analysis-body').innerHTML=rows.length?rows.map(({row,m})=>{
      const checks=blockers(row,m),primary=checks.find(x=>x!=='fresh_quote_required');
      const status=!fresh?(bot.running?'Данные задерживаются':'Пауза'):primary?reason(primary):statuses[m.status||row.status]||'Наблюдение';
      return `<tr class="${row.symbol===symbol?'analysis-row-selected':''}"><td><button class="analysis-symbol" data-analysis-symbol="${esc(row.symbol)}">${esc(row.symbol)}</button></td>
        <td><span class="analysis-score"><progress max="100" value="${Math.max(0,Math.min(100,num(m.score)||0))}" aria-label="Оценка условий"></progress><b>${fmt(m.score,0)}</b></span></td>
        <td class="${m.side==='long'?'positive':m.side==='short'?'negative':''}">${direction(m.side)}</td>
        <td title="По последней закрытой свече; отрицательное значение — цена за уровнем">${pct(m.distance_pct)}</td><td>${fmt(m.rsi,1)}</td><td>${fmt(m.relative_volume)}</td><td title="${esc(checks.map(reason).join(' · '))}">${esc(status)}</td></tr>`;
    }).join(''):'<tr><td colspan="7"><div class="analysis-empty">Запустите Pro-профиль. Сначала загрузится история; готовые рынки начнут анализироваться раз в секунду.</div></td></tr>';
    if(!$('analysis-modal').hidden)metrics(selected);
  }
  function walletValues(){return {provider:$('wallet-provider').value,base_url:$('wallet-base-url').value.trim(),
    docs_url:$('wallet-docs-url').value.trim(),api_key:$('wallet-key').value,api_secret:$('wallet-secret').value,
    remember_secrets:$('wallet-remember').checked};}
  function applyWallet(s){
    $('wallet-provider').value=s.provider||'walt';$('wallet-base-url').value=s.base_url||'';$('wallet-docs-url').value=s.docs_url||'';
    $('wallet-key').value='';$('wallet-secret').value='';
    const where=s.secret_storage==='dpapi'?'на этом компьютере':'в текущем сеансе';
    $('wallet-key').placeholder=s.api_key_saved?'Ключ сохранён '+where:'Не требуется для paper';
    $('wallet-secret').placeholder=s.api_secret_saved?'Секрет сохранён '+where:'Не требуется для paper';
    $('wallet-remember').checked=!!s.remember_secrets;$('wallet-remember').disabled=!s.secret_storage_supported;
    set('wallet-storage-note',s.secret_storage_supported?'Windows DPAPI. Ключи не возвращаются в интерфейс.':'Только память текущего сеанса; на диск ключи не записываются.');
    set('wallet-status',s.message||'Реальные операции отключены.');
  }
  async function walletAction(save){
    const button=$(save?'wallet-save':'wallet-validate');button.disabled=true;
    try{const r=await state.api(save?'save_wallet_settings':'validate_wallet_settings',walletValues());
      if(r.ok&&save)applyWallet(r.settings);set('wallet-status',r.message);$('wallet-status').classList.toggle('error',!r.ok);
    }catch(e){set('wallet-status','Не удалось выполнить локальную проверку. Ключи не отправлялись.');}
    finally{button.disabled=false;}
  }
  function bind(options){
    Object.assign(state,options);
    $('analysis-timeframe').onchange=()=>{state.interval=$('analysis-timeframe').value;if(state.snapshot)render(state.snapshot);};
    $('analysis-nav-open').onclick=()=>{window.BreakoutHeatmap?.hide();state.onTab('analysis');};
    $('analysis-detail-open').onclick=()=>{metrics((state.snapshot?.bot?.analysis||state.snapshot?.bot?.health?.analysis)?.symbols?.[state.symbol]);modal('analysis-modal',true);};
    $('analysis-detail-close').onclick=()=>modal('analysis-modal',false);
    $('analysis-body').onclick=e=>{const button=e.target.closest('[data-analysis-symbol]');if(button)state.onSelect(button.dataset.analysisSymbol);};
    $('library-open').onclick=()=>modal('library-modal',true);$('library-close').onclick=()=>modal('library-modal',false);
    document.querySelectorAll('[data-book]').forEach(button=>button.onclick=()=>state.api('open_reference',button.dataset.book));
    $('wallet-open').onclick=async()=>{modal('wallet-modal',true);try{applyWallet(await state.api('wallet_settings'));}catch(e){set('wallet-status','Не удалось прочитать настройки.');}};
    $('wallet-close').onclick=()=>{modal('wallet-modal',false);$('wallet-key').value='';$('wallet-secret').value='';};
    $('wallet-validate').onclick=()=>walletAction(false);$('wallet-save').onclick=()=>walletAction(true);
    document.addEventListener('keydown',e=>{if(e.key==='Escape'){for(const id of ['analysis-modal','library-modal','wallet-modal'])modal(id,false);$('wallet-key').value='';$('wallet-secret').value='';}});
  }
  window.BreakoutAnalysis={bind,render,configure:data=>{state.advanced=data.actual_config?.advanced||{};if(data.wallet)applyWallet(data.wallet);}};
})();

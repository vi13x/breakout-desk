'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const state = {symbol:'BTC', interval:'5m', chart:null, series:null, volume:null,
    emaFast:null, emaSlow:null, bars:[], loading:false, generation:0, after:0,
    snapshot:null, settings:{profile:'guarded'}, priceLines:[], markers:null,
    refreshBusy:false, currentTab:'trade-positions', seenDemo:null, historyRows:[],
    catalog:[], catalogBySymbol:new Map(), watchKey:''};
  const names = {BTC:'Bitcoin',ETH:'Ethereum',SOL:'Solana',HYPE:'Hyperliquid'};
  const widths = {'1m':60,'5m':300,'15m':900,'1h':3600,'4h':14400,'1d':86400};
  const reasons = {external_account_not_reconciled:'Профиль наблюдения',
    wide_spread:'Высокий спред',stale_signal:'Сигнал устарел',price_moved:'Цена изменилась',
    below_minimum_under_risk_limit:'Размер ниже минимума',insufficient_net_reward_risk:'Издержки выше потенциала',
    feed_not_ready:'Ожидание свежих данных',already_open:'Позиция уже открыта',position_limit:'Лимит позиций',
    daily_loss_limit:'Дневной лимит убытка',max_drawdown:'Лимит просадки',cooldown:'Пауза после сделки',
    stop_loss:'Stop-loss',take_profit:'Take-profit',bar_stop_loss:'Stop-loss по свече',
    bar_take_profit:'Take-profit по свече',time_exit:'Лимит удержания',kill_switch:'Аварийная остановка',
    daily_entry_limit:'Лимит входов за день',consecutive_losses:'Серия убытков',replay_end:'Конец демо'};
  Object.assign(reasons,{symbol_history_not_ready:'История ещё прогревается',
    fresh_quote_unavailable:'Нет свежего стакана',missing_closed_candle:'Пропуск закрытой свечи',
    history_gap:'В истории есть пропуски',stale_history:'История устарела',
    insufficient_history:'Недостаточно закрытых свечей',history_source_mismatch:'Источник не прошёл проверку',
    invalid_history:'История не прошла проверку',candle_backlog_overflow:'Очередь свечей переполнена',
    network_unavailable:'Источник временно недоступен',invalid_market_data:'Данные не прошли проверку',
    market_data_unavailable:'Нет проверенных рыночных данных'});
  Object.assign(reasons,{advanced_history_not_ready:'Недостаточно истории для Pro',advanced_trend:'Тренды не совпали',
    advanced_momentum:'Импульс вне диапазона',advanced_chop:'Шумное движение',advanced_quality:'Низкая оценка условий'});
  Object.assign(reasons,{automatic_entries_paused:'Автовходы выключены: только анализ'});
  const n = value => value===null || value===undefined || value==='' ? NaN : Number(value);
  const fmt = (value,d=2) => Number.isFinite(n(value)) ? n(value).toLocaleString('ru-RU',
    {minimumFractionDigits:d,maximumFractionDigits:d}) : '—';
  const precision = value => {const v=Math.abs(n(value));return !Number.isFinite(v)||v>=100?2:v>=1?3:v>=.01?5:7;};
  const price = value => fmt(value,precision(value));
  const displayName = row => names[row.symbol] || row.name || row.symbol;
  const mark = sym => ({BTC:'₿',ETH:'Ξ',SOL:'≋',HYPE:'H'}[sym] || sym.replace(/^1000/,'').slice(0,2));
  const signed = (value,d=2) => Number.isFinite(n(value)) ? (n(value)>0?'+':'')+fmt(value,d) : '—';
  const escape = text => String(text??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const text = (id,value) => {if($(id)) $(id).textContent=value;};
  const stamp = ms => Number.isFinite(n(ms)) ? new Date(n(ms)).toLocaleTimeString('ru-RU',
    {hour:'2-digit',minute:'2-digit',second:'2-digit',timeZone:'Europe/Moscow'}) : '—';
  const color = (el,value) => {if(el){el.classList.toggle('positive',n(value)>=0);el.classList.toggle('negative',n(value)<0);}};
  function toast(message,ok=true) {
    const node=document.createElement('div');node.className='toast '+(ok?'success':'error');
    node.textContent=message;($('toast-container')||document.body).append(node);
    setTimeout(()=>node.remove(),5000);
  }
  async function api(method,...args) {
    if(window.BreakoutTransport)return window.BreakoutTransport.call(method,...args);
    if(!window.pywebview?.api?.[method]) throw new Error('Запустите приложение через ярлык Breakout Desk');
    return window.pywebview.api[method](...args);
  }
  function chartStatus(title,detail,canRetry=true) {
    $('chart-state').hidden=false;text('chart-state-title',title);text('chart-state-detail',detail);
    $('retry-chart').hidden=!canRetry;
  }
  function ema(bars,period) {
    let last=bars[0]?.close;const k=2/(period+1);
    return bars.map((b,i)=>{last=i?b.close*k+last*(1-k):b.close;return {time:b.time,value:last};});
  }
  function createChart() {
    if(!window.LightweightCharts){chartStatus('Не удалось открыть график','Отсутствует локальная библиотека TradingView.',false);return;}
    const L=window.LightweightCharts;
    state.chart=L.createChart($('chart'),{
      autoSize:true,layout:{background:{type:'solid',color:'#15191d'},textColor:'#969da5',
        fontFamily:'Segoe UI, sans-serif',fontSize:11,attributionLogo:true},
      grid:{vertLines:{color:'#252b31'},horzLines:{color:'#252b31'}},
      crosshair:{mode:0,vertLine:{color:'#59687a',labelBackgroundColor:'#293849'},
        horzLine:{color:'#59687a',labelBackgroundColor:'#293849'}},
      rightPriceScale:{borderColor:'#263241',scaleMargins:{top:.12,bottom:.24}},
      timeScale:{borderColor:'#263241',timeVisible:true,secondsVisible:false,rightOffset:5,
        tickMarkFormatter:(t,type)=>type<=2?new Date(t*1000).toLocaleDateString('ru-RU',
          {day:'2-digit',month:'short',timeZone:'Europe/Moscow'}):new Date(t*1000).toLocaleTimeString('ru-RU',
          {hour:'2-digit',minute:'2-digit',timeZone:'Europe/Moscow'})},
      localization:{locale:'ru-RU',timeFormatter:t=>new Date(t*1000).toLocaleString('ru-RU',{timeZone:'Europe/Moscow'})},
      handleScroll:{mouseWheel:true,pressedMouseMove:true,horzTouchDrag:true,vertTouchDrag:false},
      handleScale:{axisPressedMouseMove:true,mouseWheel:true,pinch:true},
    });
    state.series=state.chart.addSeries(L.CandlestickSeries,{upColor:'#30c89b',downColor:'#ef6b78',
      borderVisible:false,wickUpColor:'#30c89b',wickDownColor:'#ef6b78',priceLineColor:'#527768'});
    state.volume=state.chart.addSeries(L.HistogramSeries,{priceFormat:{type:'volume'},priceScaleId:'volume',
      priceLineVisible:false,lastValueVisible:false});
    state.volume.priceScale().applyOptions({scaleMargins:{top:.83,bottom:0},visible:false});
    state.emaFast=state.chart.addSeries(L.LineSeries,{color:'#6d95ff',lineWidth:1,
      priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});
    state.emaSlow=state.chart.addSeries(L.LineSeries,{color:'#e8b66a',lineWidth:1,
      priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});
    state.markers=L.createSeriesMarkers(state.series,[]);
    state.chart.subscribeCrosshairMove(param=>{
      const bar=param.seriesData?.get(state.series);
      const vol=param.seriesData?.get(state.volume);
      updateOHLC(bar||state.bars.at(-1),vol?.value);
    });
  }
  function updateOHLC(bar,vol) {
    for(const key of ['open','high','low','close']) text('ohlc-'+key,price(bar?.[key]));
    text('ohlc-volume',fmt(vol??bar?.volume,2));
    if(bar&&state.series) color($('ohlc-close'),bar.close-bar.open);
  }
  function applyBars(bars,replaceAll) {
    if(!state.chart||!bars.length)return;
    if(replaceAll) {
      state.bars=bars;
      const digits=precision(bars.at(-1).close);
      state.series.applyOptions({priceFormat:{type:'price',precision:digits,minMove:10**-digits}});
      state.series.setData(bars.map(({time,open,high,low,close})=>({time,open,high,low,close})));
      state.volume.setData(bars.map(b=>({time:b.time,value:b.volume,color:b.close>=b.open?'#30c89b45':'#ef6b7845'})));
      state.chart.timeScale().setVisibleLogicalRange({from:Math.max(0,bars.length-95),to:bars.length+4});
    } else {
      for(const b of bars) {
        const last=state.bars.at(-1);
        if(!last||b.time>last.time) state.bars.push(b);
        else if(b.time===last.time) state.bars[state.bars.length-1]=b;
        else continue;
        state.series.update({time:b.time,open:b.open,high:b.high,low:b.low,close:b.close});
        state.volume.update({time:b.time,value:b.volume,color:b.close>=b.open?'#30c89b45':'#ef6b7845'});
      }
      if(state.bars.length>1200)state.bars=state.bars.slice(-1000);
    }
    state.emaFast.setData(ema(state.bars,9));state.emaSlow.setData(ema(state.bars,21));
    updateOHLC(state.bars.at(-1));$('chart-state').hidden=true;updateLines();
  }
  async function loadHistory(full=true) {
    if(state.refreshBusy&&!full)return;
    const gen=full?++state.generation:state.generation;
    const sym=state.symbol, interval=state.interval;
    const instrument=state.catalogBySymbol.get(sym);
    if(instrument?.available===false){
      state.loading=false;state.refreshBusy=false;
      chartStatus('Нет подтверждённого источника',
        'Контракт '+sym+' есть в Walt. Для него пока не сопоставлен проверенный публичный источник свечей.',false);
      return;
    }
    if(full){state.loading=true;chartStatus('Загружаем историю '+sym,'Свечи '+interval+' · Hyperliquid',false);}
    state.refreshBusy=true;
    try{
      const result=await api('get_history',sym,interval,full?400:4);
      if(gen!==state.generation||sym!==state.symbol||interval!==state.interval)return;
      if(!result.ok)throw new Error(result.error);
      applyBars(result.data,full);
    }catch(error){
      if(gen!==state.generation)return;
      if(full)chartStatus('История недоступна',error.message||'Проверьте соединение и повторите попытку.');
      else text('footer-status','Обновление свечей задерживается · котировки могут устареть');
    }finally{if(gen===state.generation){state.loading=false;state.refreshBusy=false;}}
  }
  function selectSymbol(symbol) {
    const row=state.catalogBySymbol.get(symbol);
    if(!row)return;state.symbol=symbol;state.bars=[];
    if(state.series){state.series.setData([]);state.volume.setData([]);state.emaFast.setData([]);state.emaSlow.setData([]);state.markers.setMarkers([]);}
    updateOHLC();
    document.querySelectorAll('[data-symbol]').forEach(b=>b.classList.toggle('active',b.dataset.symbol===symbol));
    text('market-symbol',symbol+' / USD');text('market-name',displayName(row));text('market-asset',mark(symbol));
    $('market-name').title=row.name;
    $('market-asset').className='asset-mark market-asset '+symbol.toLowerCase();
    text('chart-legend-symbol',symbol+' / USD');
    if(state.snapshot)renderMarket(state.snapshot.market);loadHistory();
    if(state.snapshot)window.BreakoutAnalysis?.render(state.snapshot,state.symbol);
    window.ExchangeDesk?.selectSymbol(symbol);
  }
  function renderWatchlist(market,force=false){
    const catalog=market.catalog||state.catalog;
    if(catalog.length!==state.catalog.length || !state.catalog.length){
      state.catalog=catalog;state.catalogBySymbol=new Map(catalog.map(row=>[row.symbol,row]));
    }
    const query=$('market-search').value.trim().toUpperCase(),category=$('market-category').value;
    const groups={forex:['fx'],commodities:['metals','energy'],indices:['indices','rates']};
    const selectedTypes=groups[category]||[category];
    const sort=$('market-sort').value;
    const rows=state.catalog.filter(row=>window.ResearchWorkbench?.isVisible(row.symbol)!==false&&(category==='all'||selectedTypes.includes(row.type))&&
      (!query||(row.symbol+' '+displayName(row)+' '+row.name).toUpperCase().includes(query)));
    rows.sort((a,b)=>{
      if(sort!=='name'){
        const key=sort==='change'?'change24h':'volume24h';
        const av=n(market.tickers?.[a.symbol]?.[key]),bv=n(market.tickers?.[b.symbol]?.[key]);
        if(Number.isFinite(av)!==Number.isFinite(bv))return Number.isFinite(av)?-1:1;
        if(Number.isFinite(av)&&av!==bv)return bv-av;
      }
      return a.symbol.localeCompare(b.symbol);
    });
    const key=rows.map(r=>r.symbol).join('|');
    text('market-count',rows.length===state.catalog.length?rows.length+' активов':rows.length+' / '+state.catalog.length);
    $('market-count').title=(market.available_count??'—')+' с проверенным источником котировок';
    text('catalog-coverage',state.catalog.length+' инструментов Walt · '+(market.available_count??'—')+
      ' с данными Hyperliquid. Счёт исполнения — отдельное подключение Walt.');
    if(force||key!==state.watchKey){
      state.watchKey=key;
      $('watchlist-items').innerHTML=rows.length?rows.map(row=>{
        const sym=escape(row.symbol);
        return `<button class="watch-item${row.symbol===state.symbol?' active':''}" data-symbol="${sym}" title="${escape(row.available?row.name+' · '+row.provider_symbol:row.name+' · '+row.reason)}">
          <span class="asset-mark ${sym.toLowerCase()}">${escape(mark(row.symbol))}</span>
          <span class="watch-meta"><strong class="watch-symbol">${sym}<span>USD</span></strong><small>${escape(row.available?displayName(row):'Нет источника')}</small></span>
          <span class="watch-quote"><span class="watch-price" data-price></span><span class="watch-change" data-change></span></span></button>`;
      }).join(''):'<div class="watchlist-placeholder"><strong>Ничего не найдено</strong><span>Измените поиск или категорию.</span></div>';
    }
    for(const button of $('watchlist-items').querySelectorAll('[data-symbol]')){
      const t=market.tickers?.[button.dataset.symbol]||{};
      button.querySelector('[data-price]').textContent=price(t.price);
      const change=button.querySelector('[data-change]');
      change.textContent=Number.isFinite(n(t.change24h))?signed(t.change24h)+'%':'—';color(change,t.change24h);
    }
  }
  function updateLines() {
    if(!state.series)return;
    for(const line of state.priceLines)state.series.removePriceLine(line);state.priceLines=[];
    const real=$('execution-mode').value==='walt';
    const positions=state.snapshot?.bot?.account?.positions||{};
    const live=(state.snapshot?.live?.account?.positions||[]).find(row=>row.contract_base_asset===state.symbol);
    const p=real?(live?{entry:live.avg_entry_price,stop:live.auto_close?.stop_loss?.trigger_price_quote,target:live.auto_close?.take_profit?.trigger_price_quote}:null):positions[state.symbol];
    if(p){for(const [key,label,col] of [['entry','Вход','#7b93af'],['stop','SL','#ef6b78'],['target','TP','#30c89b']]){
      if(Number.isFinite(n(p[key])))state.priceLines.push(state.series.createPriceLine({price:n(p[key]),color:col,
        lineWidth:1,lineStyle:2,axisLabelVisible:true,title:(real?'Walt ':'Paper ')+label}));
    }}
    if(state.markers&&state.bars.length){
      const starts=new Set(state.bars.map(b=>b.time));
      const markers=(state.snapshot?.history||[]).filter(e=>e.type==='paper_close'&&e.symbol===state.symbol)
        .map(e=>({time:Math.floor(n(e.opened_ms)/1000/widths[state.interval])*widths[state.interval],
          position:e.side==='long'?'belowBar':'aboveBar',color:e.side==='long'?'#30c89b':'#ef6b78',
          shape:e.side==='long'?'arrowUp':'arrowDown',text:e.side.toUpperCase()}))
        .filter(m=>starts.has(m.time)).sort((a,b)=>a.time-b.time);
      const unique=markers.filter((m,i)=>!i||m.time!==markers[i-1].time);state.markers.setMarkers(unique);
    }
  }
  function renderMarket(market={}) {
    const live=market.connection_status==='live'&&!market.stale;
    const status=live?'Поток подключён':market.connection_status==='reconnecting'?'Переподключение':
      market.stale?'Данные задерживаются':'Подключение к рынку';
    text('connection-status',status);text('feed-status',status);
    text('feed-last-update',stamp(market.last_update));
    $('connection-dot')?.classList.toggle('live',live);$('footer-dot')?.classList.toggle('live',live);
    text('footer-status',live?'Hyperliquid · котировки в реальном времени':'Ожидаем свежие котировки Hyperliquid');
    renderWatchlist(market);
    const t=market.tickers?.[state.symbol]||{};
    text('market-price',price(t.price));text('market-change',Number.isFinite(n(t.change24h))?signed(t.change24h)+'% за 24 ч':'—');
    color($('market-change'),t.change24h);
    text('stat-volume',Number.isFinite(n(t.volume24h))?'$'+fmt(t.volume24h,0):'—');
    text('stat-funding',Number.isFinite(n(t.funding_pct))?signed(t.funding_pct,4)+'%':'—');
    text('stat-spread',Number.isFinite(n(t.spread_bps))?fmt(t.spread_bps,2)+' bps':'—');
    text('stat-bid',price(t.bid));text('stat-ask',price(t.ask));
  }
  function empty(body,columns,message) {
    $(body).innerHTML=`<tr class="empty-row"><td colspan="${columns}"><div class="empty-state"><svg class="empty-icon"><use href="#i-empty"/></svg><strong>${escape(message)}</strong></div></td></tr>`;
  }
  function renderTables(snapshot) {
    const positions=snapshot.bot?.account?.positions||{}, rows=Object.entries(positions);
    if(!rows.length)empty('positions-body',7,'Открытых виртуальных позиций пока нет');
    else $('positions-body').innerHTML=rows.map(([s,p])=>{
      const mid=n(snapshot.market?.tickers?.[s]?.price);
      const pnl=(mid-n(p.entry))*n(p.quantity)*(p.side==='long'?1:-1);
      return `<tr><td><b>${escape(s)}</b> / USD</td><td><span class="side ${p.side==='long'?'positive':'negative'}">${escape(p.side.toUpperCase())}</span></td><td>${escape(p.quantity)}</td><td>${fmt(p.entry,3)}</td><td>${fmt(p.stop,3)}</td><td>${fmt(p.target,3)}</td><td class="${pnl>=0?'positive':'negative'}">${signed(pnl,4)}</td></tr>`;
    }).join('');
    const closes=(snapshot.history||[]).filter(e=>e.type==='paper_close');
    if(!closes.length)empty('history-body',7,'Закрытые сделки появятся после торговли в paper-режиме');
    else $('history-body').innerHTML=closes.slice(0,40).map(e=>`<tr><td>${stamp(e.closed_ms)}</td><td>${escape(e.symbol)}</td><td>${escape(e.side.toUpperCase())}</td><td>${fmt(e.entry,3)}</td><td>${fmt(e.exit,3)}</td><td>${escape(reasons[e.reason]||e.reason)} ${e.decision_id?`<button class="analysis-text-button" data-decision-id="${escape(e.decision_id)}">Разбор</button>`:''}</td><td class="${n(e.net_pnl)>=0?'positive':'negative'}">${signed(e.net_pnl,4)}</td></tr>`).join('');
    const signals=(snapshot.history||[]).filter(e=>e.type==='signal');
    if(!signals.length)empty('signals-body',6,'Подтверждённых сигналов пока нет · стратегия ждёт закрытия свечей');
    else $('signals-body').innerHTML=signals.slice(0,40).map(e=>{
      const s=e.signal||{},base=[s.symbol,s.interval,s.end_ms,s.side].join(':'),key=e.signal_key||(s.strategy&&s.strategy!=='breakout'?base+':'+s.strategy+':auto':base);
      const skipped=(snapshot.history||[]).find(x=>x.type==='entry_skipped'&&x.signal===key);
      return `<tr><td>${stamp(s.end_ms)}</td><td>${escape(s.symbol)}</td><td>${escape(String(s.side).toUpperCase())}</td><td>${escape(s.interval)}</td><td>${fmt(s.reference,3)}</td><td>${escape(skipped?(reasons[skipped.reason]||skipped.reason):'Сигнал проверен')} ${e.decision_id?`<button class="analysis-text-button" data-decision-id="${escape(e.decision_id)}">Разбор</button>`:''}</td></tr>`;
    }).join('');
    text('positions-count',String(rows.length)+' / '+String(snapshot.trading_settings?.active_max_positions||1));
    text('positions-tab-count',String(rows.length));
  }
  function tab(name){
    state.currentTab=name;
    document.querySelectorAll('[data-tab]').forEach(b=>{b.classList.toggle('active',b.dataset.tab===name);b.setAttribute('aria-selected',String(b.dataset.tab===name));});
    for(const t of ['trade-positions','orders','positions','history','signals','journal','analysis','walt']) $(t+'-panel').hidden=t!==name;
  }
  function render(snapshot) {
    state.snapshot=snapshot;renderMarket(snapshot.market);renderTables(snapshot);updateLines();
    window.BreakoutHeatmap?.render(snapshot.market,{selectedSymbol:state.symbol});
    window.BreakoutAnalysis?.render(snapshot,state.symbol);
    window.BreakoutDesk?.render(snapshot,state.symbol);
    const b=snapshot.bot||{}, a=b.account||{},h=b.health||{};
    const equity=h.equity??a.equity??a.cash;
    text('account-equity',fmt(equity));text('account-pnl',signed(n(equity)-5)+' USDT');
    color($('account-pnl'),n(equity)-5);text('account-free',fmt(n(a.cash)-n(a.reserved_margin||0))+' USDT');
    text('bot-status',b.status||'Остановлен');text('bot-status-detail',b.error||
      (b.running?(h.external_entry_block?'Сигналы записываются, входы заблокированы профилем':
        h.universe_count>4?'Прогрето '+(h.warmup_complete||0)+' / '+h.universe_count+' рынков'+
          (h.warmup_failed?' · ожидают повторной проверки: '+h.warmup_failed:'')+
          (h.warmup_remaining?(h.warmup_complete?' · готовые рынки сканируются':' · ожидаем историю'):' · сканирование активно'):
        h.entries_ready?'Проверка сигналов и риска активна':'Ожидаем подтверждение свежих данных'):'Рынок доступен независимо от запуска бота'));
    const auto=snapshot.autobot||{},real=$('execution-mode').value==='walt';
    const analysisOnly=snapshot.exchange?.analysis_only===true||h.automatic_entries_paused===true;
    const paperPaused=h.entries_paused===true;
    const entryBlocked=real&&!!snapshot.live?.automatic&&!!snapshot.live?.entry_blocker;
    document.querySelector('.bot-state').classList.toggle('entry-blocked',entryBlocked);
    $('start-bot').disabled=real?(!!snapshot.live?.automatic||auto.status==='starting'):!!b.running&&!analysisOnly&&!paperPaused;
    $('stop-bot').disabled=!snapshot.live?.enabled&&!snapshot.live?.automatic&&!b.running&&auto.status!=='starting';
    $('start-bot').innerHTML='<svg><use href="#i-play"/></svg>'+(real?'Запустить автобота':'Запустить paper');
    $('start-bot').title=real?'Запустить автоматические реальные сделки Walt':'Запустить paper · Ctrl+Enter';
    $('execution-mode').disabled=!!snapshot.live?.automatic||auto.status==='starting';
    $('quick-start').disabled=$('start-bot').disabled;$('quick-stop').disabled=$('stop-bot').disabled;$('quick-start').textContent='Автостарт Walt';
    document.querySelectorAll('.mode-badge').forEach(node=>{node.textContent=real?'Walt · реальные':'Paper';node.classList.toggle('real-mode',real);});
    if(real){const liveAccount=snapshot.live?.account||{};
      text('account-equity',fmt(liveAccount.available));text('account-free',fmt(liveAccount.available));
      text('account-pnl','—');text('positions-count',String(liveAccount.positions?.length||0)+' / '+String(snapshot.trading_settings?.active_max_positions||snapshot.live?.max_positions||1));
      document.querySelector('.account-card h2').textContent='Доступно в Walt';
      document.querySelector('.account-unit').textContent=liveAccount.currency||'—';
      $('account-pnl').classList.remove('positive','negative');
      text('bot-status',auto.status==='starting'?'Запускаем автобота':entryBlocked?'Сканер работает · входы заблокированы':snapshot.live?.automatic?'Автобот включён':b.running?'Сканер работает · входы выключены':'Автобот выключен');
      if(entryBlocked)text('bot-status-detail',snapshot.live.entry_blocker);
    }else{document.querySelector('.account-card h2').textContent='Виртуальный счёт';document.querySelector('.account-unit').textContent='USDT SIM';if(b.running&&analysisOnly)text('bot-status','Только анализ');}
    $('profile-select').disabled=real||!!b.running;if(real){$('profile-select').value='pro';text('profile-description','Автоматическая стратегия задаётся в разделе «Стратегии и риск». Pro сканирует подтверждённые источники данных; Paper-профиль выбирается в режиме Paper.');}$('run-demo').disabled=!!b.running;
    const telegram=b.telegram||{};
    text('tg-status',telegram.message||'Подключение не настроено');
    $('telegram-dot')?.classList.toggle('live',!!telegram.ready);
    $('telegram-dot')?.classList.toggle('pending',!!telegram.verified&&!telegram.ready);
    $('telegram-header').title=telegram.message||'Настроить Telegram';
    if(telegram.chat_id&&!$('tg-chat-id').value)$('tg-chat-id').value=telegram.chat_id;
    for(const id of ['tg-check','tg-find-chat','tg-send-test'])$(id).disabled=!!telegram.busy;
    text('risk-status',real&&snapshot.live?.entry_blocker?'Новые входы заблокированы':h.risk_gate?(reasons[h.risk_gate]||h.risk_gate):'Лимиты действуют');
    $('risk-status').title=real?snapshot.live?.entry_blocker||'':'';
    for(const e of snapshot.events||[]){
      $('event-log').querySelector('.empty-state')?.remove();
      state.after=Math.max(state.after,e.id||0);
      const el=document.createElement('div');el.className='event-row';
      const event=e.event||{},detail=event.reason?(reasons[event.reason]||event.reason):event.symbol||'';
      const at=document.createElement('time');at.textContent=stamp(n(e.time)*1000);
      const message=document.createElement('span');message.textContent=(e.message||e.type)+(detail?' · '+detail:'');
      el.append(at,message);$('event-log').prepend(el);
    }
    while($('event-log').children.length>200)$('event-log').lastChild.remove();
    if(b.demo&&b.demo!==state.seenDemo&&b.demo.ledger!==state.seenDemo){
      state.seenDemo=b.demo.ledger;toast(`Офлайн-тест завершён: ${b.demo.virtual_opens} вход, ${b.demo.virtual_closes} выход. Реальных заявок: 0.`);
    }
    window.ExchangeDesk?.render(snapshot,state.symbol);
    window.StrategyPicker?.render(snapshot);
    window.ResearchWorkbench?.render(snapshot);
    window.DecisionLeague?.render(snapshot);
    window.ProductUI?.render(snapshot);
  }
  async function poll(){
    const started=performance.now();
    try{render(await api('get_state',state.after));}catch(e){text('footer-status','Связь с приложением прервана');}
    finally{setTimeout(poll,Math.max(50,1000-(performance.now()-started)));}
  }
  function settings(){return {profile:$('profile-select').value,token:$('tg-token').value,
    chat_id:$('tg-chat-id').value.trim(),telegram_enabled:$('tg-enabled').checked,
    remember_token:$('tg-remember').checked};}
  function modal(id,show){$(id).hidden=!show;if(show)$(id).querySelector('input,button,select')?.focus();}
  async function action(button,method,args=[]){
    button.disabled=true;
    try{const r=await api(method,...args);toast(r.message||'Готово',r.ok!==false);return r;}
    catch(e){toast(e.message||'Действие не выполнено',false);return {ok:false};}
    finally{button.disabled=false;}
  }
  function bind(){
    window.BreakoutHeatmap?.bind();
    window.BreakoutAnalysis?.bind({api,onSelect:selectSymbol,onTab:tab});
    window.BreakoutDesk?.bind({api,onTab:tab});
    window.StrategyPicker?.bind({api});
    window.DecisionLeague?.bind({api,onSymbol:selectSymbol});
    window.ResearchWorkbench?.bind({api,onSymbol:selectSymbol,
      refreshWatchlist:()=>renderWatchlist(state.snapshot?.market||{},true),
      getContext:()=>({selected_symbol:state.symbol,interval:state.interval,
        chart:{show_ema:$('toggle-ema').getAttribute('aria-pressed')==='true',
          show_volume:$('toggle-volume').getAttribute('aria-pressed')==='true',
          focus:document.querySelector('.workspace').classList.contains('chart-focused'),
          table_expanded:document.querySelector('.terminal').classList.contains('data-expanded')},
        filters:{category:$('market-category').value,sort:$('market-sort').value,
          search:$('market-search').value,favorites_only:$('watch-favorites-only').checked}}),
      applyWorkspace:workspace=>{
        const filters=workspace.filters||{},chart=workspace.chart||{};
        $('market-category').value=filters.category||'all';$('market-sort').value=filters.sort||'volume';
        $('market-search').value=filters.search||'';$('watch-favorites-only').checked=!!filters.favorites_only;
        for(const [id,key] of [['toggle-ema','show_ema'],['toggle-volume','show_volume']]){
          if(typeof chart[key]==='boolean'&&($(id).getAttribute('aria-pressed')==='true')!==chart[key])$(id).click();
        }
        if(typeof chart.focus==='boolean'&&document.querySelector('.workspace').classList.contains('chart-focused')!==chart.focus)$('chart-focus').click();
        if(typeof chart.table_expanded==='boolean'&&document.querySelector('.terminal').classList.contains('data-expanded')!==chart.table_expanded)$('data-panel-toggle').click();
        const intervalChanged=Object.hasOwn(widths,workspace.interval)&&workspace.interval!==state.interval;
        if(intervalChanged){state.interval=workspace.interval;document.querySelectorAll('[data-timeframe]').forEach(button=>button.classList.toggle('active',button.dataset.timeframe===state.interval));text('chart-legend-timeframe',state.interval);}
        if(workspace.selected_symbol!==state.symbol&&state.catalogBySymbol.has(workspace.selected_symbol))selectSymbol(workspace.selected_symbol);
        else if(intervalChanged)loadHistory();
        renderWatchlist(state.snapshot?.market||{},true);
      }});
    window.addEventListener('marketselect',e=>{if(e.detail?.symbol)selectSymbol(e.detail.symbol);});
    $('watchlist-items').onclick=e=>{const b=e.target.closest('[data-symbol]');if(b)selectSymbol(b.dataset.symbol);};
    for(const id of ['history-body','signals-body'])$(id).onclick=event=>{const button=event.target.closest('[data-decision-id]');if(button)window.DecisionLeague?.showDecision(button.dataset.decisionId);};
    for(const id of ['market-search','market-category','market-sort'])$(id).addEventListener(id==='market-search'?'input':'change',()=>renderWatchlist(state.snapshot?.market||{},true));
    document.querySelectorAll('[data-timeframe]').forEach(b=>b.addEventListener('click',()=>{
      state.interval=b.dataset.timeframe;document.querySelectorAll('[data-timeframe]').forEach(x=>x.classList.toggle('active',x===b));
      text('chart-legend-timeframe',state.interval);loadHistory();}));
    document.querySelectorAll('[data-tab]').forEach(b=>b.addEventListener('click',()=>tab(b.dataset.tab)));
    for(const id of ['refresh-chart','retry-chart'])$(id).onclick=()=>loadHistory();
    $('fit-chart').onclick=()=>state.chart?.timeScale().fitContent();
    $('toggle-ema').onclick=()=>{const on=$('toggle-ema').getAttribute('aria-pressed')!=='true';
      $('toggle-ema').setAttribute('aria-pressed',on);$('toggle-ema').classList.toggle('active',on);
      state.emaFast.applyOptions({visible:on});state.emaSlow.applyOptions({visible:on});};
    $('toggle-volume').onclick=()=>{const on=$('toggle-volume').getAttribute('aria-pressed')!=='true';
      $('toggle-volume').setAttribute('aria-pressed',on);$('toggle-volume').classList.toggle('active',on);state.volume.applyOptions({visible:on});};
    $('start-bot').onclick=async()=>{if($('execution-mode').value==='walt'){await action($('start-bot'),'start_autobot');return;}const s=settings();const profile=state.snapshot?.bot?.running?state.snapshot.bot.profile:s.profile;await action($('start-bot'),'start_bot',[profile,s.telegram_enabled,s.token,s.chat_id]);};
    $('start-bot').title='Запустить paper-стратегию · Ctrl+Enter';
    $('quick-start').onclick=()=>{if($('quick-start').disabled)return;if(window.ProductUI?.quickStart)window.ProductUI.quickStart();else if(!$('start-bot').disabled)$('start-bot').click();};$('quick-stop').onclick=()=>{if(!$('stop-bot').disabled)$('stop-bot').click();};
    const controls=open=>{$('bot-controls').hidden=!open;$('controls-toggle').setAttribute('aria-expanded',String(open));};
    $('controls-toggle').onclick=()=>controls($('bot-controls').hidden);$('controls-close').onclick=()=>controls(false);
    $('chart-focus').onclick=()=>{const focused=!document.querySelector('.workspace').classList.contains('chart-focused');document.querySelector('.workspace').classList.toggle('chart-focused',focused);$('chart-focus').setAttribute('aria-pressed',String(focused));$('chart-focus').textContent=focused?'Обычный вид':'Во весь экран';window.dispatchEvent(new Event('resize'));};
    $('data-panel-toggle').onclick=()=>{const expanded=!document.querySelector('.terminal').classList.contains('data-expanded');document.querySelector('.terminal').classList.toggle('data-expanded',expanded);$('data-panel-toggle').setAttribute('aria-expanded',String(expanded));$('data-panel-toggle').textContent=expanded?'Свернуть':'Развернуть';window.dispatchEvent(new Event('resize'));};
    $('stop-bot').onclick=()=>action($('stop-bot'),$('execution-mode').value==='walt'?'stop_autobot':'stop_bot');
    $('execution-mode').onchange=()=>{if(state.snapshot)render(state.snapshot);};
    $('pause-entries').onclick=()=>action($('pause-entries'),'pause_entries',[true]);
    $('run-demo').onclick=()=>{tab('journal');action($('run-demo'),'run_demo');};
    for(const id of ['settings-open','telegram-header','nav-settings'])$(id).onclick=()=>modal('settings-modal',true);
    $('settings-close').onclick=()=>modal('settings-modal',false);
    $('nav-strategy').onclick=()=>document.getElementById('policy-open').click();$('strategy-close').onclick=()=>modal('strategy-modal',false);
    $('nav-journal').onclick=()=>tab('journal');$('nav-terminal').onclick=()=>tab('positions');
    $('tg-check').onclick=()=>action($('tg-check'),'telegram_check',[$('tg-token').value,$('tg-chat-id').value]);
    $('tg-find-chat').onclick=()=>action($('tg-find-chat'),'telegram_find_chat',[$('tg-token').value]);
    $('tg-send-test').onclick=()=>action($('tg-send-test'),'telegram_send_test',[$('tg-token').value,$('tg-chat-id').value]);
    $('settings-save').onclick=async()=>{const s=settings();const r=await action($('settings-save'),'save_settings',[s]);
      if(r.ok){state.settings={...s,token:undefined};$('tg-token').value='';$('tg-token').placeholder=
        r.token_persisted?'Токен сохранён на этом компьютере':'Токен доступен в текущем сеансе';}};
    $('profile-select').onchange=async()=>{const selected=$('profile-select').value;text('profile-description',selected==='pro'?
      'Полный сканер: проверка раз в секунду. Стратегия и риски задаются отдельно; входы по закрытым свечам.':$('profile-select').value==='guarded'?
      'Наблюдение: сигналы сохраняются, новые входы заблокированы.':$('profile-select').value==='catalog'?
      'Виртуальные 5 USDT. Сканирование всех рынков с проверенными данными; прогрев может занять несколько минут.':
      'Виртуальные 5 USDT. BTC, ETH, SOL и HYPE. Реальные средства не используются.');
      try{const c=await api('profile_config',selected);if(c.ok&&$('profile-select').value===selected)window.BreakoutAnalysis?.configure(c);}catch(e){}
    };
    document.addEventListener('keydown',e=>{
      if(e.key==='Escape'){modal('settings-modal',false);modal('strategy-modal',false);controls(false);}
      if(e.ctrlKey&&e.key==='Enter'&&$('execution-mode').value==='paper'&&!e.repeat&&!$('start-bot').disabled&&
        !document.querySelector('.modal-backdrop:not([hidden])')){e.preventDefault();$('start-bot').click();}
    });
    document.querySelectorAll('a[href^="https://www.tradingview.com"]').forEach(a=>a.onclick=e=>{e.preventDefault();api('tradingview');});
    window.ExchangeDesk?.bind({api,onTab:tab,onSymbol:selectSymbol});
    window.ProductUI?.bind({api,onRefresh:async()=>{try{render(await api('get_state',state.after));}catch(_){}}});
    const legacyStart=$('start-bot').onclick;
    if(window.ProductUI)$('start-bot').onclick=()=>$('execution-mode').value==='walt'?window.ProductUI.startAutobot():legacyStart();
  }
  async function boot(){
    if(state.booted)return;state.booted=true;
    createChart();bind();
    try{
      const data=await api('bootstrap');state.settings=data.settings;
      const cfg=data.actual_config||{},risk=cfg.risk||{},strategy=cfg.strategy||{};
      text('risk-trade',fmt(n(risk.per_trade_pct)*100,1)+'%');
      text('risk-day',fmt(n(risk.daily_loss_pct)*100,1)+'%');
      text('risk-leverage',String(risk.leverage??'—')+'×');text('risk-positions',String(risk.max_positions??'—'));
      text('strategy-lookback',String(strategy.lookback??'—')+' свечей');
      text('strategy-atr','ATR ('+String(strategy.atr_period??'—')+')');
      text('strategy-volume',String(strategy.volume_multiplier??'—')+'×');
      text('strategy-stop',String(strategy.stop_atr??'—')+' ATR');
      text('strategy-target',String(strategy.reward_risk??'—')+' R');
      document.querySelectorAll('[data-timeframe]').forEach(b=>b.classList.toggle('active',b.dataset.timeframe===state.interval));
      text('chart-legend-timeframe',state.interval);
      $('profile-select').value=data.settings.profile||'guarded';$('profile-select').onchange();
      $('tg-chat-id').value=data.settings.chat_id||'';$('tg-remember').checked=!!data.settings.remember_token;
      $('tg-enabled').checked=!!data.settings.telegram_enabled;
      if(!data.settings.secret_storage){$('tg-remember').disabled=true;$('tg-remember').checked=false;
        text('token-storage-note','Токен доступен только в текущем сеансе приложения.');}
      $('tg-token').placeholder=data.settings.token_saved?'Токен сохранён · введите новый для замены':'Токен из @BotFather';
      window.BreakoutAnalysis?.configure(data);
      render(data.state);poll();loadHistory();tab('trade-positions');
      setInterval(()=>{if(!state.loading)loadHistory(!state.bars.length);},6000);
    }catch(e){chartStatus('Не удалось подключить терминал',e.message);}
  }
  setInterval(()=>text('clock',new Date().toLocaleTimeString('ru-RU',{timeZone:'Europe/Moscow'})+' МСК'),1000);
  window.addEventListener('pywebviewready',boot,{once:true});
  if(window.BreakoutTransport)window.BreakoutTransport.ready.then(boot).catch(error=>chartStatus('Не удалось открыть защищённый сеанс',error.message));
  if(window.pywebview?.api)boot();
  window.addEventListener('error',()=>text('footer-status','Ошибка интерфейса · обновите приложение'));
})();

'use strict';
(() => {
  const $=id=>document.getElementById(id), all=selector=>Array.from(document.querySelectorAll(selector));
  const names={low:'Низкий',medium:'Средний',high:'Высокий'};
  const state={token:null,expires:0,snapshot:null,policy:null,received:0,tab:'overview',symbol:'BTC',side:'long',interval:'5m',
    busy:false,stopping:false,authBusy:false,readBusy:false,ws:null,wsLive:false,review:null,generation:0,chart:null,series:null,
    historyGeneration:0,historyAt:0,settingsRevision:null,settingsProfile:null,settingsRisk:null,protectionSymbol:null};
  const fields=[['per_trade_pct','Автосделка, %',100,.05,2],['manual_per_trade_pct','Ручной расчёт, %',100,.05,3],
    ['total_risk_pct','Общий риск, %',100,.1,5],['daily_loss_pct','Потери за день, %',100,.1,10],
    ['max_drawdown_pct','Просадка, %',100,.5,25],['max_notional_pct','Общий номинал, %',100,1,95],
    ['max_positions','Открытых позиций',1,1,10,true],['reserve_quote','Резерв, USDT',1,0,1000],
    ['max_entries_per_day','Входов за день',1,1,100,true],['cooldown_seconds','Пауза, минут',1/60,0,1440],
    ['max_hold_minutes','Удержание, минут',1,1,1440,true]];
  const n=value=>value===null||value===undefined||value===''||typeof value==='boolean'?NaN:Number(String(value).replace(',','.'));
  const finite=value=>Number.isFinite(n(value));
  const fmt=(value,digits=2)=>finite(value)?n(value).toLocaleString('ru-RU',{maximumFractionDigits:digits}):'—';
  const price=value=>fmt(value,n(value)>100?2:n(value)>1?3:6);
  const esc=value=>String(value??'').slice(0,1500).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const text=(id,value)=>{if($(id))$(id).textContent=String(value??'');};
  const show=(id,yes)=>{if($(id))$(id).hidden=!yes;};
  const message=value=>{text('global-message',String(value||'').slice(0,500));show('global-message',!!value);};
  const errorText=error=>typeof error?.message==='string'?error.message.slice(0,400):'Не получен ответ. Обновите состояние перед следующим действием.';
  const policyEditable=()=>!!state.policy&&!state.busy&&state.policy.editable!==false&&!state.snapshot?.bot?.running&&!state.snapshot?.live?.enabled;
  const fresh=()=>!!state.snapshot&&Date.now()-state.received<=5000;
  const connected=()=>state.snapshot?.live?.connection?.connected===true;
  const accountAge=()=>{const stamp=n(state.snapshot?.live?.account?.updated_ms);return Number.isFinite(stamp)?Date.now()-stamp:Infinity;};
  const canTrade=()=>!!state.token&&!!state.policy&&fresh()&&connected()&&state.snapshot?.live?.connection?.trading_scope===true&&state.snapshot?.live?.enabled===true&&!state.snapshot?.live?.uncertain&&accountAge()>=-3000&&accountAge()<=5000;
  const canStartBot=()=>!!state.token&&!!state.policy&&fresh()&&connected()&&state.snapshot?.live?.connection?.trading_scope===true&&!state.snapshot?.live?.uncertain&&accountAge()>=-3000&&accountAge()<=5000;
  const nonce=()=>{const bytes=new Uint8Array(24);window.crypto.getRandomValues(bytes);return Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('');};

  async function responseJSON(response){
    if(!(response.headers.get('content-type')||'').toLowerCase().includes('application/json'))throw new Error('Сервер пульта недоступен. Проверьте локальный запуск.');
    let value;try{value=await response.json();}catch(_){throw new Error('Сервер вернул неполный ответ. Не повторяйте заявку без проверки.');}
    if(!response.ok||value?.ok===false)throw new Error(typeof value?.message==='string'?value.message:'Запрос отклонён исполнителем.');
    return value;
  }
  function clearSession(reason){
    state.token=null;state.expires=0;state.snapshot=null;state.policy=null;state.wsLive=false;state.generation++;
    if(state.ws){state.ws.onclose=null;state.ws.close();state.ws=null;}
    state.review=null;show('review-sheet',false);show('settings-sheet',false);show('protection-sheet',false);
    show('authenticated-content',false);show('auth-panel',true);text('auth-title','Откройте из Telegram');
    text('auth-description',reason||'Запустите Mini App кнопкой в своём Telegram-боте. Обычная ссылка в браузере не подтверждает владельца.');
    text('balance-value','—');text('connection-label','Нет подтверждённого доступа');$('emergency-stop').disabled=true;
  }
  async function rpc(method,...args){
    if(!state.token||Date.now()>=state.expires){clearSession('Сеанс истёк. Откройте приложение заново из Telegram.');throw new Error('Сеанс Telegram истёк.');}
    if(!/^[a-z][a-z0-9_]{0,63}$/.test(method))throw new Error('Недопустимая команда.');
    const token=state.token;
    const response=await fetch('/mini/v1/rpc/'+method,{method:'POST',cache:'no-store',credentials:'omit',
      headers:{'Content-Type':'application/json','Authorization':'Bearer '+token,'X-Breakout-Request':nonce()},body:JSON.stringify({args})});
    if(response.status===401||response.status===403){clearSession('Доступ отклонён. Откройте пульт из Telegram как владелец.');throw new Error('Требуется подтверждённый доступ владельца.');}
    const value=await responseJSON(response);if(token!==state.token)throw new Error('Сеанс изменился. Обновите состояние.');return value;
  }
  function policyFrom(value){
    const policy=value?.trading_settings||value;
    if(!policy||policy.policy_valid===false||!Number.isSafeInteger(policy.revision)||!Object.hasOwn(names,policy.profile_id)||!policy.risk||!Array.isArray(policy.profiles))return false;
    if(state.policy&&policy.revision<state.policy.revision)return false;
    if(state.review?.type==='bot'&&state.review.preview.policy_revision!==policy.revision)invalidateReview();
    state.policy=policy;return true;
  }
  function ingest(value){
    const snapshot=value?.result?.live?value.result:value;
    if(!snapshot||typeof snapshot!=='object'||!snapshot.live||!snapshot.market)return;
    state.snapshot=snapshot;state.received=Date.now();
    if(snapshot.trading_settings?.policy_valid===false){state.policy=null;if(state.review?.type==='bot')invalidateReview();}
    else policyFrom(snapshot.trading_settings);render();
  }
  async function refresh(){
    if(!state.token||state.readBusy)return;state.readBusy=true;
    try{ingest(await rpc('get_state'));}catch(error){message(errorText(error));}finally{state.readBusy=false;renderFreshness();}
  }
  function openEvents(){
    if(typeof WebSocket!=='function')return;
    try{
      const ws=new WebSocket((window.location.protocol==='https:'?'wss://':'ws://')+window.location.host+'/mini/v1/events');state.ws=ws;
      ws.onopen=()=>{if(state.token&&state.ws===ws)ws.send(JSON.stringify({token:state.token}));};
      ws.onmessage=event=>{if(state.ws!==ws)return;try{const data=JSON.parse(event.data);if(data.type==='state'){state.wsLive=true;ingest(data.data);}}catch(_){message('Поток данных вернул неполный снимок.');}};
      ws.onerror=()=>{state.wsLive=false;};ws.onclose=()=>{state.wsLive=false;state.ws=null;renderFreshness();};
    }catch(_){state.wsLive=false;}
  }
  function theme(){
    const tg=window.Telegram?.WebApp;document.body.dataset.theme=tg?.colorScheme==='dark'?'dark':'light';
    const dark=tg?.colorScheme==='dark';try{tg?.setHeaderColor(dark?'#152020':'#f6f5f1');tg?.setBackgroundColor(dark?'#152020':'#f6f5f1');}catch(_){}
    if(state.chart)state.chart.applyOptions({layout:{background:{type:'solid',color:dark?'#1d2928':'#ffffff'},textColor:dark?'#9aa9a2':'#738080'},grid:{vertLines:{color:dark?'#34433e':'#edf0ea'},horzLines:{color:dark?'#34433e':'#edf0ea'}}});
  }
  async function boot(){
    if(state.authBusy||state.token)return;theme();const tg=window.Telegram?.WebApp;const init=tg?.initData;
    if(typeof init!=='string'||!init.trim()){clearSession();show('auth-retry',false);return;}
    if(!window.crypto?.getRandomValues){clearSession('Для пульта требуется защищённый браузер Telegram.');return;}
    state.authBusy=true;show('auth-retry',false);text('auth-description','Проверяем доступ владельца через Telegram.');
    try{
      const response=await fetch('/mini/v1/session',{method:'POST',cache:'no-store',credentials:'omit',headers:{'Content-Type':'application/json'},body:JSON.stringify({init_data:init})});
      const result=(await responseJSON(response))?.result,expiry=result?.expires_at_ms??result?.expires_ms;
      if(typeof result?.token!=='string'||!result.token||result.token.length>4096||!Number.isSafeInteger(expiry)||expiry<=Date.now())throw new Error('Не получен действующий сеанс владельца.');
      state.token=result.token;state.expires=expiry;show('auth-panel',false);show('authenticated-content',true);message('');
      try{tg.ready();tg.expand();}catch(_){}
      await refresh();openEvents();
    }catch(error){clearSession(errorText(error));show('auth-retry',true);}finally{state.authBusy=false;}
  }
  function renderFreshness(){
    if(!state.token)return;
    const stale=!fresh(),age=state.received?Math.max(0,Math.floor((Date.now()-state.received)/1000)):null;
    text('connection-label',stale?'Данные требуют обновления':state.wsLive?'Поток подключён':'Состояние обновляется');
    text('data-age',age===null?'Нет снимка':age===0?'Сейчас':age+' с назад');
    $('connection-dot').classList.toggle('live',!stale);$('connection-dot').classList.toggle('stale',stale);
    $('trade-preview').disabled=state.busy||!canTrade();$('bot-start').disabled=state.busy||!canStartBot()||state.snapshot?.live?.automatic===true;
    $('emergency-stop').disabled=state.stopping;$('bot-stop').disabled=state.stopping;
    renderReview();
  }
  function rows(){
    const market=state.snapshot?.market||{},tickers=market.tickers||{};
    const catalog=Array.isArray(market.catalog)?market.catalog:Object.keys(tickers).map(symbol=>({symbol}));
    return catalog.slice(0,2000).filter(row=>typeof row?.symbol==='string'&&/^[A-Za-z0-9_.:-]{1,64}$/.test(row.symbol)).map(row=>({...row,...tickers[row.symbol],symbol:row.symbol}));
  }
  function marketRow(row){
    const change=finite(row.change24h)?(n(row.change24h)>0?'+':'')+fmt(row.change24h)+'%':'Нет данных';
    const age=n(row.updated_ms),stale=!finite(age)||Date.now()-age>5000||Date.now()-age< -3000;
    return '<button class="market-row" data-market="'+esc(row.symbol)+'"><span class="asset-identity"><span class="asset-icon">'+esc(row.symbol.slice(0,3))+'</span><span><strong>'+esc(row.symbol)+'</strong><small>'+esc(row.name||row.display_name||'Perpetual · USD')+'</small></span></span><span class="market-value"><strong>'+esc(price(row.price))+'</strong><small class="'+(stale?'muted':n(row.change24h)<0?'negative':'positive')+'">'+esc(stale?'Цена устарела':change)+'</small></span></button>';
  }
  function renderMarkets(){
    const data=rows(),query=$('market-search').value.trim().toLowerCase();text('market-count',data.length+' инструментов');
    const filtered=data.filter(row=>(row.symbol+' '+(row.name||'')).toLowerCase().includes(query));
    $('market-list').innerHTML=filtered.length?filtered.map(marketRow).join(''):'<p class="empty">'+(data.length?'Ничего не найдено. Измените запрос.':'Рынки ещё не получены от исполнителя.')+'</p>';
    const favorites=['BTC','ETH','SOL','HYPE'].map(symbol=>data.find(row=>row.symbol===symbol)).filter(Boolean);
    $('overview-markets').innerHTML=(favorites.length?favorites:data.slice(0,4)).map(marketRow).join('')||'<p class="empty">Ожидаем публичные котировки.</p>';
    const selected=data.find(row=>row.symbol===state.symbol);text('trade-price',price(selected?.price));text('chart-symbol',state.symbol+' / USD');
  }
  function positions(){
    const normalized=state.snapshot?.exchange?.positions?.walt;
    if(Array.isArray(normalized))return normalized.slice(0,100);
    const raw=state.snapshot?.live?.account?.positions;
    return Array.isArray(raw)?raw.slice(0,100).map(p=>({symbol:p.contract_base_asset,side:p.side,entry:p.avg_entry_price,quantity:p.value_base,margin:p.margin_quote,stop:p.auto_close?.stop_loss?.trigger_price_quote,target:p.auto_close?.take_profit?.trigger_price_quote})):[];
  }
  function renderPositions(){
    const accountKnown=connected()&&finite(state.snapshot?.live?.account?.updated_ms),data=positions();text('position-count',accountKnown?data.length:'—');
    $('positions').innerHTML=data.length?data.map(p=>{
      const estimate=finite(p.pnl_estimate)&&finite(p.quote_age_ms)&&n(p.quote_age_ms)>=-3000&&n(p.quote_age_ms)<=5000?p.pnl_estimate:null;
      return '<article class="position-card"><div class="position-header"><strong>'+esc(p.symbol)+'</strong><span class="side-tag '+(p.side==='short'?'short':'')+'">'+esc(String(p.side||'').toUpperCase())+' · 1×</span></div><div class="position-stats"><div><span>Маржа</span><strong>'+esc(fmt(p.margin,4))+' USDT</strong></div><div><span>Цена входа</span><strong>'+esc(price(p.entry))+'</strong></div><div><span>PnL, оценка</span><strong>'+esc(fmt(estimate,4))+'</strong></div></div><div class="position-actions"><button data-protect="'+esc(p.symbol)+'">Изменить SL / TP</button><button data-close="'+esc(p.symbol)+'">Закрыть позицию</button></div></article>';
    }).join(''):'<p class="empty">'+(accountKnown?'Открытых позиций нет.':'Открытые позиции ещё не подтверждены Walt.')+'</p>';
  }
  function renderPolicy(){
    const policy=state.policy,risk=policy?.risk||{};
    for(const button of all('[data-risk]')){
      const row=policy?.profiles?.find(p=>p.id===button.dataset.risk);button.classList.toggle('active',policy?.profile_id===button.dataset.risk);button.setAttribute('aria-pressed',String(policy?.profile_id===button.dataset.risk));button.disabled=!policyEditable();
      const small=button.querySelector('small');if(small)small.textContent=row?fmt(n(row.risk.per_trade_pct)*100)+'% / сделку':'Не получен';
    }
    text('bot-capital',fmt(risk.capital_limit)+' USDT');text('bot-slots',fmt(risk.max_positions,0));text('bot-total-risk',fmt(n(risk.total_risk_pct)*100)+'%');
    text('active-strategy',policy?.strategy_mode==='auto_adaptive'?'Адаптивный отбор':policy?.strategy_mode||'Не получен');
    const locked=!policyEditable()||state.settingsRevision!==policy?.revision;
    for(const id of ['capital-save','profile-save','profile-reset','profile-reset-confirm'])$(id).disabled=locked;
  }
  function render(){
    const live=state.snapshot?.live||{},account=live.account||{},run=live.automatic===true;
    text('balance-value',connected()?fmt(account.available,4):'—');text('balance-currency',typeof account.currency==='string'?account.currency.slice(0,12):'USDT');
    text('wallet-badge',connected()?'Подключён':'Не подключён');show('connection-help',!connected());
    const age=accountAge(),freshAccount=age>=-3000&&age<=5000;
    text('account-status',!connected()?'Подключение выполняется на компьютере':freshAccount?'Счёт агента · данные актуальны':'Снимок счёта требует обновления');
    text('overview-bot-state',run?'Торгует':'Остановлен');text('bot-status-tag',run?'Торгует автоматически':state.snapshot?.autobot?.status==='starting'?'Подключение':'Остановлен');
    text('bot-blocker',state.snapshot?.trading_settings?.policy_error||live.entry_blocker||live.message||(run?'Алгоритм ищет подтверждённые условия. Без сигнала новые сделки не открываются.':'Запуск потребует проверки счёта и отдельного одобрения политики.'));
    text('settings-connection',connected()?live.connection?.trading_scope?'Торговое разрешение':'Только чтение':'Нужно подключение с компьютера');
    text('settings-freshness',finite(account.updated_ms)?Math.max(0,Math.floor(age/1000))+' с назад':'Нет снимка');
    $('bot-pause').disabled=state.busy||!run;$('risk-settings-open').disabled=!state.policy;
    renderMarkets();renderPositions();renderPolicy();renderFreshness();
  }
  function selectTab(tab){
    if(!['overview','markets','trade','bot'].includes(tab))return;state.tab=tab;
    for(const node of all('[data-tab]')){const active=node.dataset.tab===tab;node.classList.toggle('active',active);if(active)node.setAttribute('aria-current','page');else node.removeAttribute('aria-current');}
    for(const view of ['overview','markets','trade','bot'])show('view-'+view,tab===view);
    if(tab==='trade'&&state.token){if(!state.chart)createChart();if(Date.now()-state.historyAt>5000)loadHistory();}
  }
  function createChart(){
    const L=window.LightweightCharts;if(!L){text('chart-status','Локальная библиотека графика недоступна.');return;}
    state.chart=L.createChart($('chart'),{autoSize:true,layout:{background:{type:'solid',color:'#ffffff'},textColor:'#738080',fontFamily:'system-ui, sans-serif',fontSize:10,attributionLogo:true},grid:{vertLines:{color:'#edf0ea'},horzLines:{color:'#edf0ea'}},timeScale:{timeVisible:true,secondsVisible:false,borderVisible:false},rightPriceScale:{borderVisible:false},handleScroll:{vertTouchDrag:false,horzTouchDrag:true},handleScale:{pinch:true,mouseWheel:true},localization:{locale:'ru-RU'}});
    state.series=state.chart.addSeries(L.CandlestickSeries,{upColor:'#638b6d',downColor:'#bf7768',wickUpColor:'#638b6d',wickDownColor:'#bf7768',borderVisible:false});theme();
  }
  async function loadHistory(){
    if(!state.token)return;const generation=++state.historyGeneration,symbol=state.symbol,interval=state.interval;text('chart-status','Загружаем реальные свечи…');show('chart-status',true);
    try{
      const response=await rpc('get_history',symbol,interval,250);if(generation!==state.historyGeneration||symbol!==state.symbol||interval!==state.interval)return;
      const seen=new Set(),bars=(Array.isArray(response.data)?response.data:[]).slice(-500).filter(row=>{
        const values=['time','open','high','low','close'].map(key=>n(row?.[key]));const [time,open,high,low,close]=values;
        if(!values.every(Number.isFinite)||time<=0||time>Date.now()/1000+60||seen.has(time)||Math.min(open,high,low,close)<=0||high<Math.max(open,close)||low>Math.min(open,close))return false;seen.add(time);return true;
      }).map(row=>({time:n(row.time),open:n(row.open),high:n(row.high),low:n(row.low),close:n(row.close)})).sort((a,b)=>a.time-b.time);
      if(!bars.length)throw new Error('Для этого инструмента свечи пока недоступны.');
      if(!state.chart)createChart();if(state.series){state.series.setData(bars);state.chart.timeScale().fitContent();show('chart-status',false);}state.historyAt=Date.now();
    }catch(error){if(generation===state.historyGeneration)text('chart-status',errorText(error));}
  }
  function numberInput(id,{optional=false}={}){
    const value=$(id).value.trim().replace(',','.');if(optional&&!value)return '';
    if(!/^(?:[0-9]{1,20}(?:\.[0-9]{1,18})?|\.[0-9]{1,18})$/.test(value)||!finite(value)||n(value)<=0)throw new Error('Укажите положительное число без экспоненты.');return value;
  }
  async function invalidateReview(){
    const previous=state.review;state.review=null;const generation=++state.generation;show('review-sheet',false);$('review-ack').checked=false;
    if(previous?.type==='trade'&&!previous.consumed&&previous.preview?.id){try{await rpc('exchange_cancel',previous.preview.id);}catch(_){message('Предпросмотр закрыт. Проверьте состояние перед новой заявкой.');}}
    return generation;
  }
  function renderReview(){
    const review=state.review,p=review?.preview;
    const valid=p&&!review.consumed&&p.expires_ms>Date.now()&&fresh()&&(review.type!=='bot'||p.policy_revision===state.policy?.revision);
    $('review-confirm').disabled=state.busy||!valid||!$('review-ack').checked;
    text('review-expiry',p&&!review.consumed?(valid?'Подтверждение доступно ещё '+Math.max(0,Math.ceil((p.expires_ms-Date.now())/1000))+' с.':'Предпросмотр устарел. Запросите новый.'):'Повторное подтверждение этого запроса недоступно.');
  }
  function showReview(type,preview){
    state.review={type,preview:{...preview,expires_ms:Math.min(preview.expires_ms,Date.now()+30000)},consumed:false};$('review-ack').checked=false;
    text('review-status','');text('review-title',type==='bot'?'Запуск автобота':preview.kind==='close'?'Закрыть позицию':preview.kind==='protect'||preview.kind==='protection'?'Изменить защиту':'Проверка заявки');
    text('review-ack-text',type==='bot'?'Одобряю самостоятельные сделки на этом счёте в пределах указанной политики риска.':'Подтверждаю эту операцию с реальными средствами Walt.');
    text('review-confirm',type==='bot'?'Одобрить и запустить':'Подтвердить операцию');
    const pairs=[];let note='Рыночное исполнение может отличаться. Новая заявка появится только после подтверждения.';
    if(type==='bot'){
      const policy=preview.policy||{},risk=policy.risk||policy;
      pairs.push(['Профиль',names[policy.profile_id]||'Текущий'],['Риск сделки',fmt(n(risk.per_trade_pct)*100)+'%'],['Общий риск',fmt(n(risk.total_risk_pct)*100)+'%'],['Капитал',fmt(risk.capital_limit)+' USDT'],['Максимум позиций',fmt(risk.max_positions,0)]);
      note='Алгоритм сможет открывать и закрывать допустимые позиции. Доходность не гарантирована; отдельные сигналы могут быть отклонены.';
    }else{
      pairs.push(['Инструмент',preview.symbol],['Направление',String(preview.side||'—').toUpperCase()]);
      for(const [key,label] of [['amount','Маржа, USDT'],['reference','Цена-референс'],['stop','Цена SL'],['target','Цена TP'],['estimated_risk','Риск с издержками']])if(preview[key]!==undefined&&preview[key]!==null)pairs.push([label,fmt(preview[key],8)]);
      if(preview.manual_limits_override===true){pairs.push(['Размер','Выбран вручную']);note='Лимиты автобота не применяются. Размер выбран вами; ограничения баланса и Walt проверены исполнителем.';}
      else if(preview.risk_budget!==undefined&&preview.risk_budget!==null)pairs.push(['Бюджет риска',fmt(preview.risk_budget,8)]);
      if(preview.protection?.mode==='margin_roi_percent'){
        const protection=preview.protection;
        for(const [key,label] of [['stop_pct','SL, % маржи'],['target_pct','TP, % маржи'],['estimated_net_pnl_at_stop','SL после издержек, оценка'],['estimated_net_pnl_at_target','TP после издержек, оценка']])if(protection[key]!==null&&protection[key]!==undefined)pairs.push([label,fmt(protection[key],8)]);
      }
    }
    $('review-fields').innerHTML=pairs.map(([label,value])=>'<div><span>'+esc(label)+'</span><strong>'+esc(value)+'</strong></div>').join('');text('review-note',note);show('review-sheet',true);renderReview();$('review-close').focus();
  }
  async function prepareTrade(values){
    if(state.busy)return;if(!canTrade()){message('Требуется свежее состояние Walt и ручное торговое разрешение с компьютера.');return;}
    state.busy=true;renderFreshness();const generation=await invalidateReview();text('trade-status','Проверяем заявку у исполнителя…');
    try{
      if(generation!==state.generation)return;
      const response=await rpc('exchange_preview',values),p=response?.preview;
      if(generation!==state.generation){if(p?.id)try{await rpc('exchange_cancel',p.id);}catch(_){}return;}
      if(!p||typeof p.id!=='string'||!p.id||p.id.length>128||p.mode!=='walt'||p.symbol!==values.symbol||(p.kind==='protection'?'protect':p.kind)!==values.action||(values.side&&p.side!==values.side)||!finite(p.expires_ms)||p.expires_ms<=Date.now()){
        if(typeof p?.id==='string'&&p.id&&p.id.length<=128)try{await rpc('exchange_cancel',p.id);}catch(_){}
        throw new Error('Исполнитель не вернул действующий предпросмотр.');
      }
      showReview('trade',p);text('trade-status','Параметры готовы к отдельному подтверждению.');
    }catch(error){message(errorText(error));text('trade-status',errorText(error));}finally{state.busy=false;renderFreshness();}
  }
  async function confirmReview(){
    const review=state.review;if(state.busy||!review||review.consumed||!$('review-ack').checked||review.preview.expires_ms<=Date.now()||!fresh()||(review.type==='bot'&&review.preview.policy_revision!==state.policy?.revision))return;
    review.consumed=true;state.busy=true;renderReview();text('review-status','Отправляем запрос. Не повторяйте операцию.');
    try{const result=await rpc(review.type==='bot'?'start_autobot':'exchange_confirm',review.preview.id);text('review-status',result.message||result.result?.message||'Запрос принят. Итог проверьте в свежем состоянии счёта.');await refresh();}
    catch(error){text('review-status','Результат не подтверждён. '+errorText(error)+' Проверьте счёт; запрос автоматически не повторяется.');}
    finally{state.busy=false;$('review-ack').checked=false;renderFreshness();}
  }
  async function stop(){
    if(!state.token||state.stopping)return;state.stopping=true;state.generation++;state.review=null;show('review-sheet',false);renderFreshness();
    try{const result=await rpc('stop_autobot');message(result.message||'Остановка запрошена. Открытые позиции сохраняют свои защитные правила.');await refresh();}catch(error){message(errorText(error));}finally{state.stopping=false;renderFreshness();}
  }
  async function policyAction(method,...args){
    if(!policyEditable())throw new Error('Сначала остановите алгоритм и реальные операции на компьютере.');
    state.busy=true;renderPolicy();
    try{const response=await rpc(method,...args);if(!policyFrom(response.result))throw new Error('Профиль сохранён без полного ответа. Обновите состояние перед следующим изменением.');message(response.message||'Настройки сохранены. Торговля не запущена.');await refresh();}
    finally{state.busy=false;renderPolicy();}
  }
  async function openSettings(){
    if(!state.token){message('Откройте пульт из Telegram.');return;}
    try{const response=await rpc('risk_profiles');if(!policyFrom(response.result))throw new Error('Профили риска недоступны. Исправьте настройки на компьютере.');
      const policy=state.policy;state.settingsRevision=policy.revision;state.settingsProfile=policy.profile_id;state.settingsRisk={...policy.risk};
      text('settings-profile-title','Профиль «'+names[policy.profile_id]+'»');$('capital-input').value=policy.risk.capital_limit;
      $('profile-editor').innerHTML=fields.map(([key,label,scale])=>'<label class="field">'+esc(label)+'<input id="risk-'+key+'" type="text" inputmode="decimal" autocomplete="off" value="'+esc(Number((n(policy.risk[key])*scale).toFixed(12)))+'"></label>').join('');
      show('reset-confirmation',false);text('settings-status','Редактирование не запускает торговлю.');show('settings-sheet',true);renderPolicy();$('settings-close').focus();
    }catch(error){message(errorText(error));}
  }
  function currentEditor(){
    if(state.settingsRevision!==state.policy?.revision||state.settingsProfile!==state.policy?.profile_id)throw new Error('Профиль изменился. Закройте и откройте настройки заново.');
    const risk={};for(const [key,label,scale,min,max,integer] of fields){const value=n($('risk-'+key)?.value);if(!Number.isFinite(value)||value<min||value>max||(integer&&!Number.isInteger(value)))throw new Error(label+': допустимо от '+min+' до '+max+'.');
      const raw=Number((value/scale).toFixed(12));if(key==='cooldown_seconds'&&!Number.isInteger(raw))throw new Error('Пауза должна задавать целые секунды.');if(raw!==n(state.settingsRisk[key]))risk[key]=integer||key==='cooldown_seconds'?raw:String(raw);}
    return {risk};
  }
  async function startBot(){
    if(state.busy||!canStartBot())return;state.busy=true;renderFreshness();const generation=await invalidateReview();
    try{if(generation!==state.generation)return;const response=await rpc('autobot_preview'),p=response?.preview,risk=p?.policy?.risk;
      if(!p||typeof p.id!=='string'||!p.id||p.id.length>128||!finite(p.expires_ms)||p.expires_ms<=Date.now()||p.policy_revision!==state.policy?.revision||!Object.hasOwn(names,p.policy?.profile_id)||!risk||['per_trade_pct','total_risk_pct','capital_limit','max_positions'].some(key=>!finite(risk[key])||n(risk[key])<=0))throw new Error('Нет действующего предпросмотра политики. Обновите состояние.');showReview('bot',p);
    }catch(error){message(errorText(error));}finally{state.busy=false;renderFreshness();}
  }
  function bind(){
    for(const button of all('[data-tab]'))button.onclick=()=>selectTab(button.dataset.tab);
    for(const button of all('[data-go]'))button.onclick=()=>selectTab(button.dataset.go);
    for(const id of ['market-list','overview-markets'])$(id).onclick=event=>{const button=event.target.closest('[data-market]');if(!button)return;const symbol=button.dataset.market;if(!rows().some(row=>row.symbol===symbol))return;invalidateReview();state.symbol=symbol;state.historyAt=0;$('trade-stop').value='';$('trade-target').value='';text('trade-market',symbol);selectTab('trade');renderMarkets();};
    $('market-search').oninput=renderMarkets;$('trade-market').onclick=()=>selectTab('markets');
    for(const button of all('[data-interval]'))button.onclick=()=>{state.interval=button.dataset.interval;for(const node of all('[data-interval]'))node.classList.toggle('active',node===button);loadHistory();};
    for(const side of ['long','short'])$('side-'+side).onclick=()=>{if(state.busy)return;invalidateReview();state.side=side;for(const value of ['long','short']){$('side-'+value).classList.toggle('active',side===value);$('side-'+value).setAttribute('aria-pressed',String(side===value));}text('trade-preview','Проверить '+side.toUpperCase());};
    for(const id of ['trade-amount','trade-stop','trade-target'])$(id).oninput=()=>{invalidateReview();text('manual-amount-note',$('trade-amount').value.trim()?'Сумма задана вручную. Лимиты автобота не применяются; баланс и условия Walt проверяются в предпросмотре.':'Пустая сумма — расчёт по выбранному профилю риска.');};
    $('trade-form').onsubmit=event=>{event.preventDefault();try{prepareTrade({mode:'walt',action:'open',symbol:state.symbol,side:state.side,amount:numberInput('trade-amount',{optional:true}),protection_mode:'margin_roi_percent',stop_pct:numberInput('trade-stop'),target_pct:numberInput('trade-target')});}catch(error){text('trade-status',errorText(error));}};
    $('positions').onclick=event=>{const close=event.target.closest('[data-close]'),protect=event.target.closest('[data-protect]');if(close)prepareTrade({mode:'walt',action:'close',symbol:close.dataset.close});else if(protect){state.protectionSymbol=protect.dataset.protect;text('protection-symbol',state.protectionSymbol+' · проценты от маржи');$('protection-stop').value='';$('protection-target').value='';show('protection-sheet',true);}};
    $('protection-form').onsubmit=event=>{event.preventDefault();try{const values={mode:'walt',action:'protect',symbol:state.protectionSymbol,protection_mode:'margin_roi_percent'};for(const leg of ['stop','target']){const value=numberInput('protection-'+leg,{optional:true});if(value)values[leg+'_pct']=value;}if(!values.stop_pct&&!values.target_pct)throw new Error('Укажите хотя бы один новый уровень.');show('protection-sheet',false);prepareTrade(values);}catch(error){text('protection-status',errorText(error));}};
    $('protection-close').onclick=()=>show('protection-sheet',false);$('review-close').onclick=invalidateReview;$('review-ack').onchange=renderReview;$('review-confirm').onclick=confirmReview;
    $('emergency-stop').onclick=stop;$('bot-stop').onclick=stop;$('bot-start').onclick=startBot;
    $('bot-pause').onclick=async()=>{if(state.busy)return;state.busy=true;render();try{const result=await rpc('pause_entries',true);message(result.message||'Пауза новых входов запрошена.');await refresh();}catch(error){message(errorText(error));}finally{state.busy=false;render();}};
    $('account-refresh').onclick=async()=>{if(!state.token)return;try{await rpc('refresh_walt_account');await refresh();}catch(error){message(errorText(error));}};
    for(const button of all('[data-risk]'))button.onclick=async()=>{try{await policyAction('select_risk_profile',button.dataset.risk,state.policy.revision);}catch(error){message(errorText(error));}};
    $('settings-open').onclick=openSettings;$('risk-settings-open').onclick=openSettings;$('settings-close').onclick=()=>show('settings-sheet',false);
    $('capital-form').onsubmit=async event=>{event.preventDefault();try{currentEditor();const capital=numberInput('capital-input');await policyAction('save_risk_profile',state.settingsProfile,{risk:{capital_limit:capital}},state.settingsRevision);show('settings-sheet',false);}catch(error){text('settings-status',errorText(error));}};
    $('profile-save').onclick=async()=>{try{await policyAction('save_risk_profile',state.settingsProfile,currentEditor(),state.settingsRevision);show('settings-sheet',false);}catch(error){text('settings-status',errorText(error));}};
    $('profile-reset').onclick=()=>show('reset-confirmation',true);$('profile-reset-confirm').onclick=async()=>{try{currentEditor();await policyAction('reset_risk_profile',state.settingsProfile,state.settingsRevision);show('settings-sheet',false);}catch(error){text('settings-status',errorText(error));}};
    $('auth-retry').onclick=boot;
    window.Telegram?.WebApp?.onEvent?.('themeChanged',theme);
    document.addEventListener('visibilitychange',()=>{if(!document.hidden&&state.token)refresh();});
    document.addEventListener('keydown',event=>{if(event.key==='Escape'){invalidateReview();show('settings-sheet',false);show('protection-sheet',false);}});
    setInterval(()=>{if(state.token&&Date.now()>=state.expires)clearSession('Сеанс истёк. Откройте приложение заново из Telegram.');renderFreshness();},1000);
    setInterval(()=>{if(state.token&&!document.hidden&&(!state.wsLive||!fresh()))refresh();},3000);
    setInterval(()=>{if(state.token&&!document.hidden&&state.tab==='trade'&&!state.busy)loadHistory();},15000);
  }
  bind();boot();
  window.BreakoutMini=Object.freeze({refresh});
})();

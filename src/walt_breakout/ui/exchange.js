'use strict';
(()=>{
 const $=id=>document.getElementById(id);
 const number=v=>v===null||v===undefined||v===''?NaN:Number(String(v).replace(',','.'));
 const finite=v=>Number.isFinite(number(v));
 const fmt=(v,d=4)=>finite(v)?number(v).toLocaleString('ru-RU',{maximumFractionDigits:d}):'—';
 const signed=v=>finite(v)?(number(v)>0?'+':'')+fmt(v):'—';
 const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const set=(id,v)=>{if($(id))$(id).textContent=v;if(id==='exchange-ticket-status')state.ticketMessageUntil=Date.now()+8000;};
 const state={api:null,onTab:null,onSymbol:null,snapshot:null,symbol:'BTC',side:'long',mode:'walt',review:null,previewBusy:false,sending:false,generation:0,protection:null,ordersBusy:false,orders:{},ordersMessage:{},ticketMessageUntil:0,actionBusy:new Set(),accountFeedback:null};
 const strategies={breakout:'Пробой',trend_pullback:'Откат по тренду',range_reversal:'Возврат от границы',adaptive:'Адаптивный выбор'};
 const kindName=kind=>({open:'Открытие позиции',close:'Закрытие позиции',protect:'Изменение SL / TP'}[kind]||'Операция');
 const currentMode=()=>$('exchange-mode').value;
 const normalizeKind=kind=>kind==='protection'?'protect':kind;
 const manualAmountSet=()=>currentMode()==='walt'&&!!$('exchange-amount').value.trim();
 function updateTicketRisk(){
  const snapshot=state.snapshot||{},risk=snapshot.trading_settings?.active_risk||snapshot.trading_settings?.risk||snapshot.live?.risk_policy||{};
  set('exchange-risk-summary',manualAmountSet()?'Сумма задана вручную · лимиты автобота не применяются':fmt(number(risk.manual_per_trade_pct??'.005')*100,2)+'% · общий '+fmt(number(risk.total_risk_pct??'.01')*100,2)+'%');
 }
 function ticketMessage(){
  const snapshot=state.snapshot||{},live=snapshot.live||{},bot=snapshot.bot||{};
  return currentMode()==='walt'?live.uncertain?'Предыдущая операция не сверена. Проверьте позиции и заявки Walt.':!live.connection?.connected?'Подключите Walt в карточке счёта, затем разрешите ручную торговлю.':!live.connection?.trading_scope?'Подключите Walt с торговым разрешением.':!live.enabled?'Нажмите «Разрешить ручную торговлю» в карточке счёта.':manualAmountSet()?'Сумма задана вручную. Предпросмотр проверит баланс и условия Walt.':live.entry_blocker||'Задайте SL и TP. Предпросмотр проверит размер и издержки.':!bot.running?'Нажмите «Запустить данные Paper». Это не включает автовходы.':'Укажите защитные уровни. Предпросмотр не открывает позицию.';
 }

 function publicPrice(symbol=state.symbol,maxAge=15000){
  const market=state.snapshot?.market||{},ticker=market.tickers?.[symbol]||{},last=number(ticker.updated_ms??market.last_update),age=Date.now()-last;
  if(market.connection_status!=='live'||market.stale||!Number.isFinite(last)||age< -3000||age>maxAge)return null;
  const row=(market.catalog||[]).find(r=>r.symbol===symbol);
  if(row?.available===false)return null;
  const price=number(ticker.price);
  return Number.isFinite(price)&&price>0?price:null;
 }
 function activateNav(id){
  for(const node of document.querySelectorAll('.rail-nav .rail-button')){
   const active=node.id===id;node.classList.toggle('active',active);
   if(active)node.setAttribute('aria-current','page');else node.removeAttribute('aria-current');
  }
 }
 function openAccount(){
  $('exchange-account-modal').hidden=false;
  if(state.snapshot)renderAccount(state.snapshot);
 }
 async function call(button,method,args=[],status='exchange-ticket-status'){
  if(state.actionBusy.has(method))return null;
  state.actionBusy.add(method);if(button)button.disabled=true;
  const account=status==='exchange-account-message',key=accountStateKey(state.snapshot||{});
  if(account){state.accountFeedback={key,message:method==='exchange_connect'?'Подключаем Walt. Проверяем соединение и открываем авторизацию…':method==='exchange_funding'?'Открываем Walt для пополнения…':'Обновляем состояние счёта Walt…'};set(status,state.accountFeedback.message);}
  try{
   const result=await state.api(method,...args);
   const message=result?.message||result?.result?.message||(result?.ok?'Готово. Состояние счёта обновится после сверки.':'Действие не выполнено.');
   if(account)state.accountFeedback={key,message};
   set(status,message);if(status==='exchange-account-message')set('exchange-ticket-status',message);
   return result;
  }catch(e){const message=account&&typeof e?.message==='string'?e.message.slice(0,500):'Не удалось получить ответ. Проверьте соединение и состояние счёта.';if(account)state.accountFeedback={key,message};set(status,message);return null;}
  finally{state.actionBusy.delete(method);if(button)button.disabled=false;if(account&&state.snapshot)renderAccount(state.snapshot);}
 }
 function updateReview(){
  const p=state.review,expired=!!p&&(!finite(p.expires_ms)||Date.now()>=number(p.expires_ms));
  const changed=!!p&&p.mode!==currentMode();
  $('exchange-review-confirm').disabled=state.previewBusy||state.sending||!p||expired||changed||!$('exchange-review-ack').checked;
  $('exchange-review-ack').disabled=state.previewBusy||state.sending||!p||expired||changed;
  for(const id of ['exchange-review-cancel','exchange-review-close'])$(id).disabled=state.sending;
  $('exchange-review-expiry').textContent=p?'Действует ещё '+Math.max(0,Math.ceil((number(p.expires_ms)-Date.now())/1000))+' с':'Предпросмотр не активен';
  if(expired)set('exchange-review-status','Предпросмотр истёк. Для отправки заново проверьте заявку.');
  else if(changed)set('exchange-review-status','Режим счёта изменён. Нужен новый предпросмотр.');
 }
 async function cancelReview(){
  if(state.sending){set('exchange-review-status','Запрос уже отправляется. Дождитесь ответа и сверки счёта.');return;}
  const previous=state.review;state.review=null;state.generation++;
  $('exchange-review-modal').hidden=true;$('exchange-review-ack').checked=false;updateReview();
  if(previous?.id){try{await state.api('exchange_cancel',previous.id);}catch(e){set('exchange-ticket-status','Предпросмотр закрыт. Его срок ограничен; операция не отправлялась.');}}
 }
 function reviewMarkup(p){
  const money=p.mode==='walt'?(state.snapshot?.live?.account?.currency||'USDT'):'USDT SIM';
  const manualOverride=p.mode==='walt'&&p.kind==='open'&&p.manual_limits_override===true;
  const fields=[['Инструмент',p.symbol],['Направление',String(p.side||'—').toUpperCase()],['Рынок',p.kind==='open'?'Perpetual · 1×':'Perpetual']];
  if(p.amount!==null&&p.amount!==undefined)fields.push(['Сумма маржи',fmt(p.amount)+' '+money]);
  if(p.quantity!==undefined||p.estimated_base!==undefined)fields.push(['Количество',fmt(p.quantity??p.estimated_base,8)]);
  if(p.reference!==undefined)fields.push(['Цена-референс',fmt(p.reference,8)]);
  if(p.kind!=='close')fields.push(['Стоп-лосс',fmt(p.stop,8)],['Тейк-профит',fmt(p.target,8)]);
  if(p.protection?.mode==='margin_roi_percent'){
   const r=p.protection,currency=r.quote_currency||money;
   fields.push(['Проценты от маржи','До комиссий и funding'],['SL, % маржи',fmt(r.stop_pct)],['TP, % маржи',fmt(r.target_pct)]);
   fields.push(['Убыток SL до издержек',fmt(r.stop_gross_pnl,8)+' '+currency],['Прибыль TP до издержек',fmt(r.target_gross_pnl,8)+' '+currency]);
   fields.push(['Результат SL после издержек, оценка',fmt(r.estimated_net_pnl_at_stop,8)+' '+currency],['Результат TP после издержек, оценка',fmt(r.estimated_net_pnl_at_target,8)+' '+currency]);
   if(r.estimated)fields.push(['Расчёт','По оценке входа. Фактическое исполнение может отличаться.']);
  }
  if(p.estimated_risk!==undefined)fields.push(['Риск с издержками',fmt(p.estimated_risk,8)+' '+money]);
  if(manualOverride)fields.push(['Ручная сумма','Лимиты автобота не применяются; размер выбран владельцем.']);
  else if(p.risk_budget!==undefined)fields.push(['Бюджет риска',fmt(p.risk_budget,8)+' '+money]);
  if(p.estimated_exit!==undefined)fields.push(['Выход, оценка',fmt(p.estimated_exit,8)]);
  if(p.estimated_pnl!==undefined)fields.push(['Результат, оценка',fmt(p.estimated_pnl,8)+' '+money]);
  if(p.fee_rate!==undefined)fields.push(['Комиссия taker',fmt(number(p.fee_rate)*100,4)+'%']);
  if(p.funding_hourly!==undefined)fields.push(['Funding в час',fmt(number(p.funding_hourly)*100,5)+'%']);
  const warnings=(Array.isArray(p.warnings)?p.warnings:[]).map(w=>typeof w==='string'?w:w.description||w.message||w.code||'Дополнительная проверка счёта');
  if(manualOverride&&Array.isArray(p.risk_warnings))for(const warning of p.risk_warnings.slice(0,16).filter(w=>typeof w==='string').map(w=>w.slice(0,500)))if(!warnings.includes(warning))warnings.push(warning);
  return '<div class="exchange-review-summary"><strong>'+esc(p.symbol)+' <span class="'+(p.side==='short'?'negative':'positive')+'">'+esc(String(p.side||'').toUpperCase())+'</span></strong><span>'+esc(p.mode==='walt'?'Реальные средства Walt':'Виртуальные средства Paper')+'</span></div><dl class="exchange-review-grid">'+fields.map(([label,value])=>'<div><dt>'+esc(label)+'</dt><dd>'+esc(value)+'</dd></div>').join('')+'</dl>'+(warnings.length?'<div class="exchange-warnings"><strong>Проверки и предупреждения</strong><ul>'+warnings.map(w=>'<li>'+esc(w)+'</li>').join('')+'</ul></div>':'');
 }
 async function preview(values){
  if(state.previewBusy||state.sending)return;
  state.previewBusy=true;
  await cancelReview();
  const generation=++state.generation,request={...values};
  $('exchange-review-modal').hidden=false;$('exchange-review-content').innerHTML='';
  $('exchange-review-ack').checked=false;set('exchange-review-title',kindName(request.action));
  set('exchange-review-mode',request.mode==='walt'?'Walt · реальные средства':'Paper · виртуальные средства');
  set('exchange-review-status','Проверяем цену, размер, защиту и ограничения счёта…');updateReview();
  try{
   const response=await state.api('exchange_preview',request),p=response?.preview;
   if(generation!==state.generation){if(p?.id)await state.api('exchange_cancel',p.id);return;}
   if(!response?.ok){set('exchange-review-status',response?.message||'Не удалось подготовить операцию.');return;}
   if(!p||typeof p.id!=='string'||!p.id||p.mode!==request.mode||normalizeKind(p.kind)!==request.action||p.symbol!==request.symbol||!finite(p.expires_ms)||number(p.expires_ms)<=Date.now()){
    if(p?.id)await state.api('exchange_cancel',p.id);
    set('exchange-review-status','Не получен актуальный предпросмотр выбранной операции. Заявка не отправлена.');return;
   }
   state.review={...p,kind:normalizeKind(p.kind)};
   $('exchange-review-content').innerHTML=reviewMarkup(state.review);
   set('exchange-review-ack-label',request.mode==='walt'?'Подтверждаю эту операцию с реальными средствами Walt.':'Подтверждаю эту операцию в виртуальном Paper-счёте.');
   set('exchange-review-confirm',request.action==='close'?'Закрыть в '+(request.mode==='walt'?'Walt':'Paper'):request.action==='protect'?'Изменить защиту':request.mode==='walt'?'Отправить в Walt':'Открыть Paper');
   set('exchange-review-status','Параметры проверены. Операция будет отправлена только отдельным нажатием.');
  }catch(e){if(generation===state.generation)set('exchange-review-status','Предпросмотр не получен. Проверьте соединение; операция не отправлялась.');}
  finally{state.previewBusy=false;updateReview();}
 }
 async function confirm(){
  updateReview();if($('exchange-review-confirm').disabled||!state.review)return;
  const p=state.review;state.review=null;state.sending=true;$('exchange-review-ack').checked=false;updateReview();
  set('exchange-review-status','Отправляем операцию и ожидаем сверку результата…');
  try{
   const response=await state.api('exchange_confirm',p.id);
   set('exchange-review-status',response?.message||response?.result?.message||(response?.ok?'Запрос принят. Проверьте результат в позициях и заявках.':'Операция не завершена. Для новой попытки нужен новый предпросмотр.'));
   state.onTab?.('trade-positions');
  }catch(e){set('exchange-review-status','Результат запроса неизвестен. Проверьте позиции, заявки и журнал. Не повторяйте операцию вслепую.');}
  finally{state.sending=false;updateReview();}
 }
 function positiveInput(id,label,optional=false){
  const raw=$(id).value.trim();if(optional&&!raw)return '';
  const value=number(raw);if(!raw||!Number.isFinite(value)||value<=0)throw new Error(label+': укажите положительное число.');
  return value.toString();
 }
 async function previewTicket(){
  try{
   const values={mode:currentMode(),action:'open',symbol:state.symbol,side:state.side,amount:positiveInput('exchange-amount','Сумма',true),...protectionValues(false)};
   if(values.protection_mode!=='margin_roi_percent'){
    const stop=number(values.stop),target=number(values.target),reference=publicPrice();
    if(!(state.side==='long'?stop<target:target<stop))throw new Error('SL и TP должны соответствовать выбранному направлению.');
    if(reference!==null&&!(state.side==='long'?stop<reference&&reference<target:target<reference&&reference<stop))throw new Error('Защитные уровни находятся с неверной стороны текущей публичной цены.');
   }
   await preview(values);
  }catch(e){set('exchange-ticket-status',e.message||'Проверьте параметры заявки.');}
 }
 function updateProtectionMode(editing=false,clear=true){
  const selector=$(editing?'exchange-protection-mode-select':'exchange-protection-mode');
  const percent=selector?.value==='margin_roi_percent',prefix=editing?'exchange-protection-':'exchange-';
  for(const [leg,label] of [['stop','Стоп-лосс'],['target','Тейк-профит']]){
   const input=$(prefix+leg);if(clear&&input)input.value='';
   set(prefix+leg+'-label',label+(percent?', % маржи':', цена'));
   if(input){input.placeholder=percent?(leg==='stop'?'Потеря маржи, %':'Прибыль к марже, %'):'Цена '+(leg==='stop'?'SL':'TP');}
  }
  if(clear)cancelReview();
  if(!editing)set('exchange-ticket-status',percent?'Проценты от внесённой маржи до издержек. Цены и чистая оценка будут в предпросмотре.':'Укажите цены SL и TP.');
 }
 function protectionValues(editing=false){
  const prefix=editing?'exchange-protection-':'exchange-',percent=$(editing?'exchange-protection-mode-select':'exchange-protection-mode')?.value==='margin_roi_percent';
  if(!percent)return{stop:positiveInput(prefix+'stop','Стоп-лосс',editing),target:positiveInput(prefix+'target','Тейк-профит',editing)};
  const result={protection_mode:'margin_roi_percent'};
  for(const [leg,label] of [['stop','Стоп-лосс'],['target','Тейк-профит']]){
   let value=$(prefix+leg).value.trim().replace(',','.');
   if(editing&&!value)continue;
   if(leg==='stop'&&value.startsWith('-'))value=value.slice(1);
   if(!/^(?:[0-9]{1,10}(?:\.[0-9]{1,18})?|\.[0-9]{1,18})$/.test(value)||!Number.isFinite(Number(value))||Number(value)<=0)throw new Error(label+': укажите положительный процент от маржи.');
   result[leg+'_pct']=value;
  }
  return result;
 }
 function setSide(side){
  if(state.sending||!['long','short'].includes(side))return;
  if(state.side!==side){cancelReview();state.side=side;$('exchange-stop').value='';$('exchange-target').value='';}
  for(const value of ['long','short']){$('exchange-'+value).classList.toggle('active',side===value);$('exchange-'+value).setAttribute('aria-pressed',String(side===value));}
  $('exchange-preview').classList.toggle('short',side==='short');set('exchange-preview','Проверить '+side.toUpperCase());
 }
 function applyPreset(value){
  if($('exchange-protection-mode')?.value==='margin_roi_percent'){
   const parts=String(value).split(':');if(parts.length!==2)return;
   cancelReview();$('exchange-stop').value=parts[0];$('exchange-target').value=parts[1];
   set('exchange-ticket-status','Проценты от маржи до издержек. Цены рассчитает Walt при предпросмотре.');return;
  }
  const reference=publicPrice();if(reference===null){set('exchange-ticket-status','Нет свежей публичной цены для шаблона. Укажите SL и TP вручную.');return;}
  const values=String(value).split(':').map(number);if(values.length!==2||values.some(v=>!Number.isFinite(v)||v<=0||v>=100))return;
  cancelReview();const sign=state.side==='long'?1:-1;
  const stop=reference*(1-sign*values[0]/100),target=reference*(1+sign*values[1]/100);
  $('exchange-stop').value=Number(stop.toPrecision(10)).toString();$('exchange-target').value=Number(target.toPrecision(10)).toString();
  set('exchange-ticket-status','Шаблон заполнен по публичной цене. Проверьте уровни перед предпросмотром.');
 }
 function selectSymbol(symbol){
  if(!symbol||symbol===state.symbol)return;
  cancelReview();state.symbol=symbol;$('exchange-stop').value='';$('exchange-target').value='';
  set('exchange-ticket-symbol',symbol);set('exchange-ticket-status','Инструмент изменён. Укажите SL и TP новой позиции.');
  const workspace=document.querySelector('.workspace');if(workspace?.classList.contains('catalog-open')){workspace.classList.remove('catalog-open');$('exchange-catalog-toggle').setAttribute('aria-expanded','false');}
  if(state.snapshot)render(state.snapshot,symbol);
 }
 function normalizedPositions(snapshot){
  const normalized=snapshot.exchange?.positions?.[currentMode()];
  if(Array.isArray(normalized))return normalized.map(p=>({symbol:p.symbol,side:p.side,quantity:p.quantity,entry:p.entry,margin:p.margin,stop:p.stop,target:p.target,leverage:p.leverage,funding:p.funding_paid,liquidation:p.liquidation_price,backendPnl:true,pnlEstimate:p.pnl_estimate,pnlSource:p.pnl_source,quoteAge:p.quote_age_ms}));
  if(currentMode()==='paper')return Object.entries(snapshot.bot?.account?.positions||{}).map(([symbol,p])=>({symbol,side:p.side,quantity:p.quantity,entry:p.entry,stop:p.stop,target:p.target,leverage:1,funding:null,liquidation:null}));
  return (snapshot.live?.account?.positions||[]).map(p=>({symbol:p.contract_base_asset,side:p.side,quantity:p.value_base,entry:p.avg_entry_price,margin:p.margin_quote,stop:p.auto_close?.stop_loss?.trigger_price_quote,target:p.auto_close?.take_profit?.trigger_price_quote,leverage:p.leverage,funding:p.funding_paid_quote,liquidation:p.liquidation_price}));
 }
 function renderPositions(snapshot){
  const real=currentMode()==='walt',rows=normalizedPositions(snapshot),enabled=real?!!snapshot.live?.enabled:!!snapshot.bot?.running;
  set('exchange-position-source',real?'Walt · отдельный счёт агента':'Paper · виртуальный счёт');set('exchange-position-count',rows.length);
  $('exchange-positions').innerHTML=rows.length?rows.map(p=>{
   const mark=publicPrice(p.symbol,5000),pnl=p.backendPnl?number(p.pnlEstimate):mark===null?NaN:(mark-number(p.entry))*number(p.quantity)*(p.side==='short'?-1:1);
   const source=p.backendPnl?p.pnlSource:(mark===null?null:'Hyperliquid');
   return '<tr><td><button class="exchange-symbol-button" data-exchange-symbol="'+esc(p.symbol)+'">'+esc(p.symbol)+'</button><small class="exchange-position-source">'+(real?'Walt':'Paper')+'</small></td><td><span class="'+(p.side==='short'?'negative':'positive')+'">'+esc(String(p.side).toUpperCase())+'</span><small class="exchange-position-source">'+esc(p.leverage??'—')+'×</small></td><td>'+esc(fmt(p.quantity,8))+(finite(p.margin)?'<small class="exchange-position-source">Маржа '+esc(fmt(p.margin))+'</small>':'')+'</td><td>'+esc(fmt(p.entry,8))+'</td><td class="'+(Number.isFinite(pnl)?pnl>=0?'positive':'negative':'')+'" title="Оценка по свежей публичной цене Hyperliquid. Комиссии и funding не вычтены.">'+esc(signed(pnl))+'<small class="exchange-position-source">'+esc(source||'Нет свежей цены')+'</small></td><td>'+esc(fmt(p.stop,8))+'<small class="exchange-position-source">TP '+esc(fmt(p.target,8))+'</small></td><td>'+esc(fmt(p.funding,6))+'<small class="exchange-position-source">Ликв. '+esc(fmt(p.liquidation,8))+'</small></td><td><div class="exchange-row-actions"><button data-exchange-protect="'+esc(p.symbol)+'" '+(!enabled?'disabled':'')+'>SL / TP</button><button data-exchange-close="'+esc(p.symbol)+'" '+(!enabled?'disabled':'')+'>Закрыть</button></div></td></tr>';
  }).join(''):'<tr><td colspan="8"><div class="exchange-table-empty">'+(real?'Открытых позиций Walt нет или счёт ещё не подключён.':'Открытых Paper-позиций нет.')+'</div></td></tr>';
 }
 async function reviewPosition(action,symbol){
  const position=normalizedPositions(state.snapshot||{}).find(p=>p.symbol===symbol);if(!position)return;
  if(action==='close'){await preview({mode:currentMode(),action:'close',symbol});return;}
  state.protection={mode:currentMode(),symbol};$('exchange-protection-modal').hidden=false;
  set('exchange-protection-symbol',symbol+' · '+String(position.side||'').toUpperCase()+' · '+(currentMode()==='walt'?'Walt':'Paper'));
  if($('exchange-protection-mode-select'))$('exchange-protection-mode-select').value='price';
  updateProtectionMode(true,false);
  $('exchange-protection-stop').value=finite(position.stop)?position.stop:'';$('exchange-protection-target').value=finite(position.target)?position.target:'';
  set('exchange-protection-status','Новые защитные уровни будут проверены перед подтверждением.');
 }
 async function previewProtection(){
  try{
   const p=state.protection;if(!p||p.mode!==currentMode())throw new Error('Режим счёта изменён. Выберите позицию заново.');
   const values={mode:p.mode,action:'protect',symbol:p.symbol,...protectionValues(true)};
   if(!values.stop&&!values.target&&!values.stop_pct&&!values.target_pct)throw new Error('Укажите хотя бы один защитный уровень.');
   $('exchange-protection-modal').hidden=true;await preview(values);
  }catch(e){set('exchange-protection-status',e.message||'Проверьте защитные уровни.');}
 }
 function renderOrders(){
  const cached=state.orders[state.symbol]||state.snapshot?.exchange?.orders?.[state.symbol],rows=Array.isArray(cached?.rows)?cached.rows:[];
  set('exchange-orders-title',state.ordersMessage[state.symbol]||(currentMode()==='walt'?'Walt · ':'Paper · ')+state.symbol+' · рыночные заявки');
  $('exchange-orders-refresh').disabled=state.ordersBusy||currentMode()!=='walt';
  if(currentMode()==='paper'){$('exchange-orders').innerHTML='<tr><td colspan="7">Paper исполняет рыночные заявки в симуляторе. Открытия и закрытия доступны во вкладке «История».</td></tr>';return;}
  const statuses={pending:'В ожидании',processing:'В обработке',partially_filled:'Частично исполнена',filled:'Исполнена',failed:'Ошибка',canceled:'Отменена',cancelled:'Отменена'};
  $('exchange-orders').innerHTML=rows.length?rows.map(r=>'<tr><td>'+esc(r.id??r.order_id??'—')+'</td><td>'+esc(state.symbol)+'</td><td>'+esc(String(r.side||'—').toUpperCase())+'</td><td>'+esc(r.type==='market'?'Рыночная':r.type||'—')+'</td><td data-order-status="'+esc(r.status||'')+'">'+esc(statuses[r.status]||r.status||'—')+'</td><td>'+esc(fmt(r.price??r.price_quote,8))+'</td><td>'+esc(r.amount??r.amount_quote??r.value_base??'—')+'</td></tr>').join(''):'<tr><td colspan="7">'+(cached?'Заявок по выбранному контракту нет.':'Нажмите «Обновить заявки». Данные читаются для выбранного контракта Walt.')+'</td></tr>';
 }
 async function refreshOrders(){
  if(state.ordersBusy||currentMode()!=='walt')return;
  const symbol=state.symbol;state.ordersBusy=true;renderOrders();
  try{const response=await state.api('exchange_orders',symbol);if(response?.ok){state.orders[symbol]={rows:Array.isArray(response.orders)?response.orders:[],updated_ms:Date.now()};delete state.ordersMessage[symbol];}else state.ordersMessage[symbol]=response?.message||'Не удалось прочитать заявки.';}
  catch(e){state.ordersMessage[symbol]='Ответ Walt не получен. Повторите чтение позже.';}
  finally{state.ordersBusy=false;renderOrders();}
 }
 function accountStateKey(snapshot){const connection=snapshot.live?.connection||{};return JSON.stringify([connection.status,connection.connected,connection.trading_scope,connection.message||snapshot.live?.message]);}
 function renderAccount(snapshot){
  const real=currentMode()==='walt',live=snapshot.live||{},connection=live.connection||{},account=live.account||{},paper=snapshot.bot?.account||{};
  const connected=!!connection.connected,trade=!!connection.trading_scope;
  set('exchange-account-label',real?'Счёт агента Walt':'Виртуальный счёт');
  set('exchange-account-state',real?connected?trade?'Подключён':'Только чтение':connection.status==='connecting'?'Авторизация':'Не подключён':'Paper');
  set('exchange-account-available',fmt(real?account.available:paper.equity??paper.cash,2));set('exchange-account-currency',real?account.currency||'USDT':'USDT SIM');
  set('exchange-quote-currency',real?account.currency||'USDT':'USDT SIM');
  set('exchange-account-detail',real?'Отдельный счёт агента. Пополнение и вывод выполняются внутри Walt.':'Виртуальные средства. Реальные кошельки и переводы не используются.');
  $('exchange-connect').hidden=!real;$('exchange-funding').hidden=!real;
  $('exchange-connect').disabled=state.actionBusy.has('exchange_connect')||connection.status==='connecting'||connected&&trade;
  set('exchange-connect',connected&&!trade?'Торговое подключение':'Подключить Walt');
  $('exchange-enable').disabled=state.actionBusy.has('exchange_enable')||(real?(!connected||!trade||!!live.enabled||!!live.uncertain):!!snapshot.bot?.running&&!snapshot.bot?.health?.entries_paused);
  set('exchange-enable',real?live.enabled?'Ручная торговля разрешена':'Разрешить ручную торговлю':snapshot.bot?.health?.entries_paused?'Разрешить ручные сделки Paper':snapshot.bot?.running?'Данные Paper подключены':'Запустить данные Paper');
  const updated=number(account.updated_ms),age=Date.now()-updated;
  set('exchange-account-connection',connected?trade?'Подключён с торговым разрешением':'Подключён только для чтения':'Не подключён');
  set('exchange-account-permission',live.automatic?'Автобот включён':live.enabled?'Ручные операции разрешены':'Операции выключены');
  set('exchange-account-modal-balance',fmt(account.available,2)+' '+(account.currency||'USDT'));
  set('exchange-account-freshness',Number.isFinite(updated)&&updated>0?Math.max(0,age/1000).toLocaleString('ru-RU',{maximumFractionDigits:1})+' с назад'+(age>5000?' · обновление задерживается':''):'Нет снимка счёта');
  if(state.accountFeedback&&state.accountFeedback.key!==accountStateKey(snapshot))state.accountFeedback=null;
  set('exchange-account-message',state.accountFeedback?.message||connection.message||live.message||'Подключение и пополнение не запускают автобота.');
  $('exchange-account-connect').disabled=$('exchange-connect').disabled;
  $('exchange-account-refresh').disabled=!connected||state.actionBusy.has('live_action');
 }
 function render(snapshot,symbol){
  state.snapshot=snapshot;
  if(symbol&&symbol!==state.symbol)selectSymbol(symbol);
  const main=$('execution-mode');
  if(main.value!==currentMode()){state.mode=main.value;$('exchange-mode').value=main.value;cancelReview();}
  const real=currentMode()==='walt',live=snapshot.live||{},bot=snapshot.bot||{};
  $('exchange-mode').disabled=main.disabled||state.sending;
  set('exchange-ticket-symbol',state.symbol);updateTicketRisk();
  const ready=real?!!live.enabled&&!live.uncertain:!!bot.running&&!bot.health?.entries_paused;
  $('exchange-preview').disabled=state.previewBusy||state.sending||!ready;
  $('exchange-preview').title=ready?'Подготовить заявку без исполнения':real?'Подключите Walt и разрешите ручную торговлю':'Запустите данные Paper';
  if(Date.now()>=state.ticketMessageUntil){
   $('exchange-ticket-status').textContent=ticketMessage();
  }
  const reference=publicPrice();set('exchange-public-reference',reference===null?'Нет свежей цены':fmt(reference,8));
  for(const button of document.querySelectorAll('[data-exchange-preset]'))button.disabled=(reference===null&&$('exchange-protection-mode')?.value!=='margin_roi_percent')||state.sending;
  const analysisOnly=snapshot.exchange?.analysis_only===true||bot.health?.automatic_entries_paused===true;
  set('exchange-bot-state',live.automatic?'Торгует автоматически':snapshot.autobot?.status==='starting'?'Подключение':bot.running?analysisOnly?'Только анализ':real?'Сканер работает':'Paper торгует':'Остановлен');
  const mode=snapshot.trading_settings?.active_strategy_mode||snapshot.trading_settings?.strategy_mode||'breakout';
  set('exchange-bot-strategy',(window.StrategyPicker?.getName(mode)||strategies[mode]||mode)+' · анализ 1с · до '+(snapshot.trading_settings?.active_max_positions||1)+' позиций');
  const entriesPaused=bot.health?.entries_paused===true;
  $('exchange-bot-start').disabled=real?!!live.automatic||snapshot.autobot?.status==='starting':!!bot.running&&!analysisOnly&&!entriesPaused;
  set('exchange-bot-start',real?'Walt: авто':'Paper: авто');
  $('exchange-bot-stop').disabled=!live.enabled&&!live.automatic&&!bot.running&&snapshot.autobot?.status!=='starting';
  $('exchange-bot-pause').disabled=!live.automatic&&!bot.running;
  $('exchange-analysis-start').disabled=state.actionBusy.has('start_analysis')||snapshot.autobot?.status==='starting'||!!bot.running&&analysisOnly&&!entriesPaused&&!live.automatic;
  renderAccount(snapshot);renderPositions(snapshot);renderOrders();updateReview();
 }
 function bind(options){
  Object.assign(state,options);state.mode=$('execution-mode').value;$('exchange-mode').value=state.mode;
  if($('exchange-protection-mode'))$('exchange-protection-mode').onchange=()=>updateProtectionMode(false);
  if($('exchange-protection-mode-select'))$('exchange-protection-mode-select').onchange=()=>updateProtectionMode(true);
  updateProtectionMode(false,false);
  $('exchange-order-form').onsubmit=e=>{e.preventDefault();previewTicket();};
  $('exchange-long').onclick=()=>setSide('long');$('exchange-short').onclick=()=>setSide('short');
  for(const button of document.querySelectorAll('[data-exchange-preset]'))button.onclick=()=>applyPreset(button.dataset.exchangePreset);
  for(const id of ['exchange-amount','exchange-stop','exchange-target'])$(id).oninput=()=>{cancelReview();if(id==='exchange-amount'){updateTicketRisk();$('exchange-ticket-status').textContent=ticketMessage();}};
  $('exchange-mode').onchange=()=>{if($('execution-mode').disabled||state.sending){$('exchange-mode').value=$('execution-mode').value;return;}cancelReview();state.protection=null;$('exchange-protection-modal').hidden=true;state.mode=currentMode();$('execution-mode').value=state.mode;$('execution-mode').onchange?.();if(state.snapshot)render(state.snapshot,state.symbol);};
  for(const id of ['exchange-review-cancel','exchange-review-close'])$(id).onclick=cancelReview;
  $('exchange-review-ack').onchange=updateReview;$('exchange-review-confirm').onclick=confirm;
  for(const id of ['exchange-connect','exchange-account-connect'])$(id).onclick=()=>call($(id),'exchange_connect',[],'exchange-account-message');
  for(const id of ['exchange-funding','exchange-account-funding'])$(id).onclick=()=>call($(id),'exchange_funding',[],'exchange-account-message');
  $('exchange-enable').onclick=()=>call($('exchange-enable'),'exchange_enable',[currentMode()]);
  $('exchange-account-refresh').onclick=()=>call($('exchange-account-refresh'),'live_action',['refresh'],'exchange-account-message');
  $('exchange-account-details').onclick=openAccount;$('exchange-account-close').onclick=()=>{$('exchange-account-modal').hidden=true;};
  $('exchange-account-advanced').onclick=()=>{$('exchange-account-modal').hidden=true;$('wallet-modal').hidden=false;};
  $('exchange-bot-start').onclick=()=>{$('start-bot').click();};$('exchange-bot-stop').onclick=()=>{$('stop-bot').click();};$('exchange-bot-pause').onclick=()=>{$('pause-entries').click();};
  $('exchange-analysis-start').onclick=()=>call($('exchange-analysis-start'),'start_analysis');
  $('exchange-bot-settings').onclick=()=>{$('bot-controls').hidden=false;$('controls-toggle').setAttribute('aria-expanded','true');activateNav('nav-bot');};
  $('exchange-positions').onclick=e=>{const button=e.target.closest('button');if(!button)return;if(button.dataset.exchangeSymbol){state.onSymbol?.(button.dataset.exchangeSymbol);return;}if(button.dataset.exchangeClose)reviewPosition('close',button.dataset.exchangeClose);if(button.dataset.exchangeProtect)reviewPosition('protect',button.dataset.exchangeProtect);};
  for(const id of ['exchange-protection-close','exchange-protection-cancel'])$(id).onclick=()=>{$('exchange-protection-modal').hidden=true;state.protection=null;};
  $('exchange-protection-form').onsubmit=e=>{e.preventDefault();previewProtection();};$('exchange-orders-refresh').onclick=refreshOrders;
  $('exchange-catalog-toggle').onclick=()=>{const workspace=document.querySelector('.workspace');const open=!workspace.classList.contains('catalog-open');workspace.classList.toggle('catalog-open',open);$('exchange-catalog-toggle').setAttribute('aria-expanded',String(open));};
  $('nav-terminal').onclick=()=>{window.BreakoutHeatmap?.hide();activateNav('nav-terminal');$('bot-controls').hidden=true;$('controls-toggle').setAttribute('aria-expanded','false');const workspace=document.querySelector('.workspace');workspace?.classList.remove('chart-focused');$('chart-focus').setAttribute('aria-pressed','false');set('chart-focus','Во весь экран');state.onTab?.('trade-positions');};
  $('nav-heatmap').onclick=()=>activateNav(window.BreakoutHeatmap?.isOpen?.()?'nav-heatmap':'nav-terminal');
  $('open-heatmap').onclick=()=>activateNav('nav-heatmap');$('heatmap-close').onclick=()=>activateNav('nav-terminal');
  $('nav-journal').onclick=()=>{window.BreakoutHeatmap?.hide();activateNav('nav-journal');state.onTab?.('journal');};
  $('nav-bot').onclick=()=>{window.BreakoutHeatmap?.hide();activateNav('nav-bot');$('bot-controls').hidden=false;$('controls-toggle').setAttribute('aria-expanded','true');state.onTab?.('analysis');};
  $('nav-account').onclick=()=>{activateNav('nav-account');openAccount();};
  document.addEventListener('keydown',e=>{if(e.key==='Escape'){if(!$('exchange-review-modal').hidden)cancelReview();$('exchange-protection-modal').hidden=true;$('exchange-account-modal').hidden=true;document.querySelector('.workspace')?.classList.remove('catalog-open');}});
  setSide('long');
 }
 window.ExchangeDesk={bind,render,selectSymbol,openAccount,reviewPosition};
})();

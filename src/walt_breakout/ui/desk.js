'use strict';
(()=>{
 const $=id=>document.getElementById(id),esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const state={api:null,onTab:null,snapshot:null,key:'',limitDirty:false,policyDirty:false,policyMessageUntil:0,ideasKey:'',review:null,reviewBusy:false};
 const fmt=v=>v===null||v===undefined?'—':Number.isFinite(Number(v))?Number(v).toLocaleString('ru-RU',{maximumFractionDigits:7}):'—';
 const set=(id,v)=>{if($(id))$(id).textContent=v;};
 function renderPositionProcessing(live,real){
   const node=$('position-processing-status');if(!node)return;
   node.classList.remove('delayed');node.title='';
   if(!real){node.textContent='Paper: секундный цикл анализа и риска.';return;}
   const processing=live.position_processing||{},sync=live.account_sync||{},account=live.account||{};
   const number=v=>v!==null&&v!==undefined&&Number.isFinite(Number(v))?Number(v):null;
   const checked=number(processing.checked_count??processing.checked_positions),total=number(processing.total_count??processing.total_positions);
   const completed=number(processing.completed_ms),lastSync=number(sync.last_success_ms??account.updated_ms);
   const reportedAge=number(processing.snapshot_age_ms),age=lastSync&&lastSync>0?Math.max(0,Date.now()-lastSync):reportedAge;
   const duration=age===null?'':age>=3600000?(age/3600000).toLocaleString('ru-RU',{maximumFractionDigits:1})+' ч':age>=60000?(age/60000).toLocaleString('ru-RU',{maximumFractionDigits:1})+' мин':(age/1000).toLocaleString('ru-RU',{maximumFractionDigits:1})+' с';
   const ageText=age===null?'ещё нет снимка Walt':'последние данные счёта '+duration+' назад';
   const stale=processing.stale===true||(age!==null&&age>5000),backoff=(number(sync.backoff_seconds)||0)>0;
   const cycleLate=processing.running===true&&completed!==null&&completed>0&&Date.now()-completed>2000;
   const status=!live.connection?.connected?'ожидаем подключение Walt':processing.running!==true?'остановлена':!completed?'ожидаем первый цикл':'раз в секунду';
   const count=completed&&checked!==null&&total!==null?' · '+Math.max(0,Math.floor(checked))+'/'+Math.max(0,Math.floor(total)):'';
   const delay=stale?' · снимок устарел':backoff?' · обновление Walt задержано':cycleLate?' · цикл задержан':'';
   const recovery=sync.recovery_status||live.connection?.rpc_health?.recovery?.status;
   node.textContent=stale?'Связь со счётом Walt: данные устарели · '+ageText+'. Новые входы на паузе. '+(recovery==='reconnecting'?'Переподключаем сеанс.':''):'Проверка позиций: '+status+count+' · '+ageText+delay;
   node.classList.toggle('delayed',stale||backoff||cycleLate);
   const elapsed=number(processing.elapsed_ms),serverElapsed=number(sync.last_duration_ms);
   node.title=[
     'Локальный цикл проверяет последний согласованный снимок; возраст данных Walt указан отдельно.',
     elapsed===null?'':'Последняя проверка: '+elapsed.toLocaleString('ru-RU',{maximumFractionDigits:2})+' мс.',
     serverElapsed===null?'':'Последнее обновление Walt: '+serverElapsed.toLocaleString('ru-RU',{maximumFractionDigits:0})+' мс.',
     sync.last_error_class?'Причина последнего сбоя: '+sync.last_error_class+(sync.last_error_code?' / '+sync.last_error_code:'')+'.':'',
     sync.last_attempt_ms?'Последняя попытка чтения счёта: '+new Date(sync.last_attempt_ms).toLocaleTimeString('ru-RU')+'.':'',
     'Задержанных циклов: '+(number(processing.overruns)||0)+'. Пропущенных тактов: '+(number(processing.skipped_ticks)||0)+'.'
   ].filter(Boolean).join('\n');
 }
 async function action(button,method,...args){button.disabled=true;try{const r=await state.api(method,...args);set('walt-operation-status',r.message||r.result?.message||(r.ok?'Готово':'Действие не выполнено'));if(r.ok&&r.result?.issues)set('walt-operation-status',r.result.ok?'Счёт готов':r.result.issues.map(x=>x.description||x.code).join(' · '));return r;}catch(e){set('walt-operation-status','Не удалось завершить запрос. Проверьте состояние счёта.');}finally{button.disabled=false;}}

 const strategyNames={breakout:'Подтверждённый пробой',trend_pullback:'Откат по тренду',range_reversal:'Возврат от границы',adaptive:'Адаптивный выбор'};
 const allStrategyNames=()=>({...strategyNames,...(window.StrategyPicker?.names()||{})});
 const strategyName=id=>allStrategyNames()[id]||id||'Стратегия';
 const strategyDescriptions={
  breakout:'Два закрытия за уровнем, объём, тренд и проверка издержек. Для направленного выхода из диапазона.',
  trend_pullback:'Подтверждённый тренд на 5м, откат и возврат цены по направлению движения. Алгоритм ждёт закрытия свечи.',
  range_reversal:'Подтверждённый диапазон и разворот у его границы. Во время выраженного тренда такие автоматические входы ограничены.',
  adaptive:'В диапазоне: возврат от границы, затем пробой. В тренде: пробой, затем откат. В переходном режиме: пробой. Без подтверждённого сценария — ожидание.'
 };
 const riskFields=[
  ['per_trade_pct','risk-per-trade-pct',.005,100,.05,2],
  ['manual_per_trade_pct','risk-manual-per-trade-pct',.005,100,.05,3],
  ['total_risk_pct','risk-total-risk-pct',.01,100,.1,5],
  ['daily_loss_pct','risk-daily-loss-pct',.02,100,.1,10],
  ['max_drawdown_pct','risk-max-drawdown-pct',.05,100,.5,25],
  ['max_notional_pct','risk-max-notional-pct',.4,100,1,95],
  ['capital_limit','risk-capital-limit',5,1,.5,1000],
  ['reserve_quote','risk-reserve-quote',.5,1,0,1000],
  ['max_entries_per_day','risk-max-entries-per-day',3,1,1,100,true],
  ['cooldown_seconds','risk-cooldown-minutes',1800,1/60,0,1440,true],
  ['max_hold_minutes','risk-max-hold-minutes',60,1,1,1440,true],
  ['min_net_reward_risk','risk-min-net-reward-risk',1.2,1,1,5],
  ['max_consecutive_losses','risk-max-consecutive-losses',2,1,1,10,true]
 ];
 function policyDescription(){const mode=$('policy-strategy').value;set('policy-strategy-description',window.StrategyPicker?.catalog().find(item=>item.id===mode)?.description||strategyDescriptions[mode]||'');}
 function renderPolicy(preferences,live){
  const editable=preferences.editable===true,risk=preferences.risk||{};
  if(!editable)state.policyDirty=false;
  for(const [,id] of riskFields)$(id).disabled=!editable;
  $('policy-strategy').disabled=!editable;$('policy-max-positions').disabled=!editable;$('policy-save').disabled=!editable;
  if(!state.policyDirty){
   $('policy-strategy').value=preferences.strategy_mode||'breakout';
   $('policy-max-positions').value=preferences.max_positions||1;
   for(const [key,id,fallback,scale] of riskFields){const value=Number(risk[key]??fallback);$(id).value=Number((value*scale).toFixed(8));}
   policyDescription();
  }
  if(!editable)set('policy-status','Для изменения настроек сначала остановите алгоритм. Открытые позиции сохраняются.');
  else if(Date.now()>state.policyMessageUntil)set('policy-status','Сохраните настройки, затем отдельно запустите выбранный режим.');
  const active=preferences.active_risk||live.risk||risk;
  set('risk-trade',fmt(Number(active.per_trade_pct??live.per_trade_pct??.005)*100)+'%');
  set('risk-day',fmt(Number(active.daily_loss_pct??.02)*100)+'%');
  const mode=preferences.active_strategy_mode||live.strategy_mode||preferences.strategy_mode||'breakout';
  set('autobot-policy',strategyName(mode)+' · анализ 1с · риск '+fmt(Number(active.per_trade_pct??.005)*100)+'% · до '+(preferences.active_max_positions||live.max_positions||preferences.max_positions||1)+' позиций');
 }
 function policyValues(){
  if(!Object.prototype.hasOwnProperty.call(allStrategyNames(),$('policy-strategy').value))throw new Error('Выберите доступную стратегию.');
  const maximum=Number($('policy-max-positions').value);
  if(!Number.isInteger(maximum)||maximum<1||maximum>10)throw new Error('Число позиций — целое от 1 до 10.');
  const risk={};
  for(const [key,id,,scale,min,max,integer] of riskFields){
   const shown=Number($(id).value);
   if($(id).value.trim()===''||!Number.isFinite(shown)||shown<min||shown>max||(integer&&!Number.isInteger(shown)))throw new Error('Проверьте поле «'+$(id).closest('label').querySelector('span').textContent+'».');
   const value=shown/scale;risk[key]=integer?Math.round(value):Number(value.toFixed(8)).toString();
  }
  if(Number(risk.per_trade_pct)>Number(risk.total_risk_pct)||Number(risk.manual_per_trade_pct)>Number(risk.total_risk_pct))throw new Error('Риск одного входа не может быть выше общего риска портфеля.');
  if(Number(risk.daily_loss_pct)>Number(risk.max_drawdown_pct))throw new Error('Дневной убыток не может быть выше максимальной просадки.');
  if(Number(risk.reserve_quote)>=Number(risk.capital_limit))throw new Error('Свободный резерв должен быть меньше выделенного капитала.');
  return {strategy_mode:$('policy-strategy').value,max_positions:maximum,risk};
 }
 function previewWarnings(warnings){return (Array.isArray(warnings)?warnings:[]).map(w=>typeof w==='string'?w:w.description||w.message||w.code||'Дополнительная проверка Walt').map(esc).join('<br>');}
 const manualStrategyName=idea=>idea.manual_only===true&&idea.strategy==='breakout'?'Ранний пробой (ручная идея)':strategyName(idea.strategy);
 function previewContent(idea,preview,mode){
  const p={...idea,...preview};
  const items=[['Режим',mode==='walt'?'Walt · реальные средства':'Paper · виртуальные средства'],['Стратегия',manualStrategyName(p)],['Референс',fmt(p.reference)],['Stop-loss',fmt(p.stop)],['Take-profit',fmt(p.target)],['Маржа, USDT',fmt(p.amount??p.margin??p.margin_quote)],['Расчётный риск, USDT',fmt(p.estimated_risk??p.risk_amount)],['Бюджет риска, USDT',fmt(p.risk_budget)],['Количество',fmt(p.estimated_base??p.quantity)],['Комиссия',p.fee_rate===undefined?'—':fmt(Number(p.fee_rate)*100)+'%'],['Проскальзывание',p.slippage===undefined?'—':fmt(Number(p.slippage)*100)+'%']];
  return `<div class="manual-review-instrument"><strong>${esc(p.symbol)} <span class="${p.side==='short'?'negative':'positive'}">${esc(String(p.side||'').toUpperCase())}</span></strong><span>Ручное решение · без автозапуска</span></div><dl class="manual-review-grid">${items.map(([label,value])=>`<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join('')}</dl><div class="manual-review-reasons"><strong>Почему идея рискованнее</strong><ul>${(Array.isArray(idea.explanation)?idea.explanation:['Полное подтверждение автоматической стратегии отсутствует.']).map(x=>`<li>${esc(x)}</li>`).join('')}</ul></div>${p.warnings?.length?`<div class="manual-review-warnings">${previewWarnings(p.warnings)}</div>`:''}`;
 }
 function updateReview(){
  if(!$('manual-review-modal')||$('manual-review-modal').hidden)return;
  const r=state.review,expired=!!r?.id&&(!Number.isFinite(Number(r.expires_ms))||Date.now()>=Number(r.expires_ms));
  $('manual-review-confirm').disabled=state.reviewBusy||!r?.id||expired||!$('manual-review-ack').checked||r.mode!==$('execution-mode').value;
  const sending=state.reviewBusy&&!!r?.id;
  $('manual-review-cancel').disabled=sending;$('manual-review-close').disabled=sending;$('manual-review-ack').disabled=state.reviewBusy||!r?.id||expired;
  const reason=r?.blocker?'Подтверждение недоступно: '+r.blocker:expired?'Предпросмотр истёк. Нужен новый расчёт.':state.reviewBusy?'Дождитесь успешного расчёта размера и риска.':!r?.id?'Для подтверждения нужен действующий рассчитанный предпросмотр.':'';
  $('manual-review-ack').title=reason;$('manual-review-confirm').title=reason;
  $('manual-review-ack').setAttribute('aria-describedby','manual-review-status');
  if(expired)set('manual-review-status','Предпросмотр истёк. Закройте окно и заново рассмотрите актуальную идею.');
 }
 function reviewUnavailable(reason,mode){
  const message=String(reason||'Идея не прошла проверку ограничений.').trim();
  if(state.review)state.review.blocker=message;
  set('manual-review-mode',(mode==='walt'?'Walt':'Paper')+' · заявка не подготовлена');
  set('manual-review-ack-text','Подтверждение недоступно: нет действующего расчёта размера и риска.');
  set('manual-review-status','Заявка не подготовлена. '+message+(/[.!?]$/.test(message)?' ':'. ')+'Галочка станет доступна только после успешного расчёта размера и риска. Проверьте параметры и ограничения в торговой форме или дождитесь новой идеи.');
 }
 async function closeReview(){
  if(state.reviewBusy&&state.review?.id){set('manual-review-status','Операция отправляется. Дождитесь результата и сверки счёта.');return;}
  const r=state.review;state.review=null;$('manual-review-modal').hidden=true;$('manual-review-ack').checked=false;
  if(r?.id){try{await state.api('manual_idea_cancel',r.id);}catch(e){/* A missing cancellation API cannot execute an operation. */}}
 }
 async function reviewIdea(id){
  if(state.reviewBusy)return;
  const idea=(state.snapshot?.manual_ideas||[]).find(x=>String(x.id)===String(id));
  if(!idea||idea.manual_only!==true||!Number.isFinite(Number(idea.expires_ms))||Date.now()>=Number(idea.expires_ms))return;
  await closeReview();
  if(state.reviewBusy)return;
  const mode=$('execution-mode').value;state.reviewBusy=true;state.review={idea_id:idea.id,mode};
  $('manual-review-modal').hidden=false;$('manual-review-ack').checked=false;$('manual-review-confirm').disabled=true;
  set('manual-review-title',idea.symbol+' · ручная идея');set('manual-review-mode',mode==='walt'?'Walt · проверяем параметры реальной заявки.':'Paper · проверяем параметры виртуальной позиции.');
  set('manual-review-ack-text',mode==='walt'?'Я сам выбираю открыть эту реальную позицию в Walt.':'Я сам выбираю открыть эту виртуальную позицию.');
  set('manual-review-status','Проверяем ограничения и рассчитываем размер…');$('manual-review-content').innerHTML=previewContent(idea,{},mode);updateReview();
  try{
   const result=await state.api('manual_idea_preview',idea.id,mode);
   if($('manual-review-modal').hidden){const p=result.preview||result.result?.preview||result.result;if(result.ok&&p?.id){try{await state.api('manual_idea_cancel',p.id);}catch(e){}}return;}
   if(result.ok!==true){reviewUnavailable(result.message,mode);return;}
   const preview=result.preview||result.result?.preview||result.result;
   if(!preview?.id||preview.manual_only!==true||preview.mode!==mode||!Number.isFinite(Number(preview.expires_ms))){reviewUnavailable('Не получен действующий предпросмотр выбранного режима.',mode);return;}
   state.review={id:preview.id,mode,expires_ms:preview.expires_ms};$('manual-review-content').innerHTML=previewContent(idea,preview,mode);
   set('manual-review-mode',mode==='walt'?'Walt · после подтверждения будет отправлена реальная заявка.':'Paper · после подтверждения будет открыта виртуальная позиция.');
   set('manual-review-status','Размер проверен. Предпросмотр действует до '+new Date(Number(preview.expires_ms)).toLocaleTimeString('ru-RU')+'.');
   $('manual-review-confirm').textContent=mode==='walt'?'Открыть в Walt вручную':'Открыть paper вручную';
  }catch(e){reviewUnavailable('Предпросмотр недоступен. Проверьте подключение и ограничения счёта.',mode);}
  finally{state.reviewBusy=false;updateReview();}
 }
 function renderIdeas(snapshot){
  const now=Date.now(),ideas=(snapshot.manual_ideas||[]).filter(x=>x.manual_only===true&&Number.isFinite(Number(x.expires_ms))&&Number(x.expires_ms)>now).slice(0,3);
  set('manual-ideas-count',ideas.length);
  const key=ideas.map(x=>x.id+':'+x.expires_ms).join('|');
  if(key!==state.ideasKey||!$('manual-ideas-list').hasChildNodes()){
   state.ideasKey=key;
   $('manual-ideas-list').innerHTML=ideas.length?ideas.map(x=>`<article class="manual-idea"><div class="manual-idea-title"><strong>${esc(x.symbol)} <span class="${x.side==='short'?'negative':'positive'}">${esc(String(x.side||'').toUpperCase())}</span></strong><span>${Math.max(0,Math.min(100,Math.round(Number(x.quality)||0)))}/100</span></div><p>${esc(manualStrategyName(x))}</p><div class="manual-idea-footer"><span data-idea-countdown="${esc(x.id)}"></span><button class="manual-idea-button" data-review-idea="${esc(x.id)}">Рассмотреть</button></div></article>`).join(''):'<p class="manual-ideas-empty">Актуальных рискованных идей нет. Они появятся после прогрева истории.</p>';
  }
  for(const item of ideas){const el=$('manual-ideas-list').querySelector('[data-idea-countdown="'+String(item.id).replace(/["\\]/g,'')+'"]');if(el)el.textContent=Math.max(0,Math.ceil((Number(item.expires_ms)-now)/1000))+' с';}
  updateReview();
 }
 function render(snapshot,symbol){
   state.snapshot=snapshot;const tag=document.querySelector('.data-panel-tag');if(tag)tag.textContent=!$('walt-panel').hidden?'СЧЁТ WALT':$('execution-mode').value==='walt'?'СКАНЕР / PAPER':'ВИРТУАЛЬНЫЙ СЧЁТ';const live=snapshot.live||{},c=live.connection||{},a=live.account||{};
   const auto=snapshot.autobot||{},remote=snapshot.remote||{},preferences=snapshot.trading_settings||{};
   const maximum=preferences.active_max_positions||live.max_positions||preferences.max_positions||1;
   const editable=preferences.editable===true;
   renderPositionProcessing(live,$('execution-mode').value==='walt');
   if(!editable)state.limitDirty=false;if(!state.limitDirty&&document.activeElement!==$('max-open-positions'))$('max-open-positions').value=preferences.max_positions||maximum;
   $('max-open-positions').disabled=!editable;$('save-position-limit').disabled=!editable;
   set('position-settings-status',editable?'От 1 до 10. Общий риск и минимумы могут ограничить входы.':'Сначала нажмите «Стоп», чтобы изменить лимит позиций.');
   set('risk-positions',maximum);
   set('autobot-reason',$('execution-mode').value==='paper'?'Виртуальные средства. Сделки и SL/TP исполняются в симуляторе с выбранными лимитами риска.':auto.status==='starting'?auto.message:live.entry_blocker|| (live.automatic?live.message:auto.status==='error'?auto.message:
     c.connected?'Walt подключён. Нажмите «Запустить автобота».':'При первом запуске откроется авторизация Walt; следующие запуски — одной кнопкой.'));
   set('remote-status',remote.message||'Пульт выключен');
   $('remote-enable').disabled=!!remote.running;$('remote-disable').disabled=!remote.enabled;
    const tray=snapshot.tray_autostart||{};
    if($('tray-autostart')){
      $('tray-autostart').checked=!!tray.enabled;
      $('tray-autostart').disabled=tray.supported!==true;
      if(tray.supported!==true&&$('tray-autostart-note'))$('tray-autostart-note').textContent='Доступно только в Windows.';
    }
   set('walt-status',c.connected?'Подключён':c.status==='connecting'?'Ожидаем авторизацию':c.status==='error'?'Ошибка подключения':'Не подключён');
   set('walt-scope',c.connected?(c.trading_scope?'Торговое разрешение':'Только чтение'):'');set('walt-message',c.message||'Walt не подключён');
   set('walt-enabled',live.automatic?'Автоторговля включена':live.enabled?'Ручные операции разрешены':'Операции выключены');set('walt-connection-line',c.connected?(c.trading_scope?'Walt · торговое разрешение':'Walt · только чтение'):'Walt не подключён');
   set('walt-available',fmt(a.available)+(a.currency?' '+a.currency:''));
   for(const id of ['walt-connect-read','walt-connect-trade'])$(id).disabled=c.connected||c.status==='connecting';
   $('walt-disconnect').disabled=!c.connected&&c.status!=='connecting';$('walt-enable').disabled=!c.connected||!c.trading_scope||live.enabled||live.uncertain;
   $('walt-setup').disabled=!c.connected||!c.trading_scope;
   for(const id of ['walt-preview-open','walt-preview-protect'])$(id).disabled=!live.enabled||live.uncertain;
   if(!$('wallet-modal').hidden&&document.activeElement?.id!=='walt-symbol'&&!$('walt-symbol').value)$('walt-symbol').value=symbol;
   renderPolicy(preferences,live);renderIdeas(snapshot);
   const rows=a.positions||[];
   $('walt-positions').innerHTML=rows.length?rows.map(p=>`<tr><td>${esc(p.contract_base_asset)}</td><td>${esc(String(p.side).toUpperCase())} ${esc(p.leverage)}×</td><td>${fmt(p.value_base)}</td><td>${fmt(p.avg_entry_price)}</td><td>${fmt(p.liquidation_price)}</td><td>${fmt(p.margin_quote)}</td><td>${fmt(p.auto_close?.stop_loss?.trigger_price_quote)} / ${fmt(p.auto_close?.take_profit?.trigger_price_quote)}</td><td><button class="analysis-text-button" data-live-close="${esc(p.contract_base_asset)}" ${!live.enabled?'disabled':''}>Закрыть…</button></td></tr>`).join(''):`<tr><td colspan="8"><div class="analysis-empty">${c.connected?'Открытых позиций Walt нет':'Подключите Walt для просмотра реального счёта'}</div></td></tr>`;
   const pending=(live.pending||[]).filter(p=>p.manual_only!==true&&p.manual_ticket!==true),key=pending.map(p=>p.id).join('|');
   if(key!==state.key){state.key=key;$('walt-pending').innerHTML=pending.map(p=>{
     const description=[p.kind==='open'?'Открытие':p.kind==='close'?'Закрытие':'Изменение защиты',p.symbol,p.side?.toUpperCase()].filter(Boolean).join(' · ');
     const lines=[p.amount?'Маржа: '+p.amount+' · плечо 1×':'',p.reference?'Референс Walt: '+p.reference:'',p.stop?'Stop-loss: '+p.stop:'',p.target?'Take-profit: '+p.target:'',p.estimated_risk?'Оценка риска: '+p.estimated_risk:'',p.funding_hourly?'Funding в час: '+p.funding_hourly:'',...(Array.isArray(p.warnings)?p.warnings.map(x=>typeof x==='string'?x:JSON.stringify(x)):[])].filter(Boolean).join('\n');
     return `<article class="walt-preview"><h3>${esc(description)}</h3><pre>${esc(lines)}</pre><p class="desk-hint">Предпросмотр действует до ${new Date(p.expires_ms).toLocaleTimeString('ru-RU')}. Подтверждение отправит реальную операцию.</p><label class="checkbox-row"><input type="checkbox" data-live-ack="${esc(p.id)}"><span>Подтверждаю эту реальную операцию</span></label><div class="desk-button-row"><button class="button button-primary" data-live-confirm="${esc(p.id)}" disabled>Подтвердить операцию</button><button class="button button-secondary" data-live-cancel="${esc(p.id)}">Отменить</button></div></article>`;
   }).join('');}
 }
 function bind(options){Object.assign(state,options);
   $('policy-open').onclick=()=>{$('policy-modal').hidden=false;renderPolicy(state.snapshot?.trading_settings||{},state.snapshot?.live||{});};
   for(const id of ['policy-close','policy-cancel'])$(id).onclick=()=>{$('policy-modal').hidden=true;};
   for(const [,id] of riskFields)$(id).oninput=()=>{state.policyDirty=true;};
   $('policy-max-positions').oninput=()=>{state.policyDirty=true;};
   $('policy-strategy').onchange=()=>{state.policyDirty=true;policyDescription();};
   $('policy-save').onclick=async()=>{const button=$('policy-save');button.disabled=true;try{const values=policyValues();const r=await state.api('save_policy',values);state.policyMessageUntil=Date.now()+5000;set('policy-status',r.message||'Настройки не сохранены.');if(r.ok&&state.snapshot){state.policyDirty=false;state.snapshot.trading_settings=r.trading_settings||r.settings||state.snapshot.trading_settings;render(state.snapshot);set('policy-status',r.message||'Настройки сохранены. Запуск выполняется отдельно.');}}catch(e){state.policyMessageUntil=Date.now()+5000;set('policy-status',e.message||'Не удалось сохранить настройки.');}finally{button.disabled=state.snapshot?.trading_settings?.editable!==true;}};
   $('manual-ideas-list').onclick=e=>{const b=e.target.closest('[data-review-idea]');if(b)reviewIdea(b.dataset.reviewIdea);};
   for(const id of ['manual-review-close','manual-review-cancel'])$(id).onclick=()=>closeReview();
   $('manual-review-ack').onchange=updateReview;
   $('manual-review-confirm').onclick=async()=>{updateReview();if($('manual-review-confirm').disabled||!state.review?.id)return;const previewId=state.review.id;state.reviewBusy=true;updateReview();try{const r=await state.api('manual_idea_confirm',previewId);set('manual-review-status',r.message||r.result?.message||(r.ok?'Ручная заявка отправлена; ожидаем сверку результата.':'Операция не выполнена. Для новой попытки заново рассмотрите идею.'));}catch(e){set('manual-review-status','Результат запроса неясен. Проверьте журнал и позиции; повторно не нажимайте открытие.');}finally{state.review=null;$('manual-review-ack').checked=false;state.reviewBusy=false;updateReview();}};
   document.addEventListener('keydown',e=>{if(e.key==='Escape'){if(!$('manual-review-modal').hidden)closeReview();$('policy-modal').hidden=true;}});
$('max-open-positions').oninput=()=>{state.limitDirty=true;};
   $('save-position-limit').onclick=async()=>{const button=$('save-position-limit');button.disabled=true;try{const r=await state.api('save_trading_settings',$('max-open-positions').value);set('position-settings-status',r.message);if(r.ok&&state.snapshot){state.limitDirty=false;state.snapshot.trading_settings=r.trading_settings;render(state.snapshot);set('position-settings-status',r.message);}}catch(e){set('position-settings-status','Не удалось сохранить лимит позиций.');}finally{button.disabled=state.snapshot?.trading_settings?.editable!==true;}};
   $('remote-enable').onclick=async()=>{const id=document.getElementById('tg-chat-id').value;const r=await state.api('telegram_control',true,id);set('remote-status',r.message);};
   $('remote-disable').onclick=async()=>{const r=await state.api('telegram_control',false);set('remote-status',r.message);};
   if($('tray-autostart'))$('tray-autostart').onchange=async()=>{
     const r=await state.api('set_tray_autostart',$('tray-autostart').checked);
     set('remote-status',r.message);
     if(r.ok!==true)$('tray-autostart').checked=! $('tray-autostart').checked;
   };
   $('walt-connect-read').onclick=()=>action($('walt-connect-read'),'connect_walt',false);
   $('walt-connect-trade').onclick=()=>action($('walt-connect-trade'),'connect_walt',true);
   $('walt-disconnect').onclick=()=>action($('walt-disconnect'),'disconnect_walt');
   $('walt-refresh').onclick=()=>action($('walt-refresh'),'live_action','refresh');
   $('walt-account-open').onclick=()=>{$('wallet-modal').hidden=false;};
   $('walt-setup').onclick=()=>action($('walt-setup'),'live_action','setup');
   $('walt-enable').onclick=()=>action($('walt-enable'),'live_action','enable',{acknowledgement:$('walt-ack').value});
   $('walt-disable').onclick=()=>action($('walt-disable'),'live_action','disable');
   const values=()=>({symbol:$('walt-symbol').value.trim().toUpperCase(),side:$('walt-side').value,stop:$('walt-stop').value,target:$('walt-target').value});
   $('walt-preview-open').onclick=()=>action($('walt-preview-open'),'live_action','open',values());
   $('walt-preview-protect').onclick=()=>action($('walt-preview-protect'),'live_action','protect',values());
   $('walt-positions').onclick=e=>{const b=e.target.closest('[data-live-close]');if(b){$('wallet-modal').hidden=false;action(b,'live_action','close',{symbol:b.dataset.liveClose});}};
   $('walt-pending').onchange=e=>{if(e.target.dataset.liveAck)$('walt-pending').querySelector('[data-live-confirm="'+e.target.dataset.liveAck+'"]').disabled=!e.target.checked;};
   $('walt-pending').onclick=e=>{const b=e.target.closest('button');if(!b)return;if(b.dataset.liveConfirm)action(b,'live_action','confirm',{id:b.dataset.liveConfirm});if(b.dataset.liveCancel)action(b,'live_action','cancel',{id:b.dataset.liveCancel});};
 }
 window.BreakoutDesk={bind,render};
})();

'use strict';
const assert=require('node:assert/strict');
const {test}=require('node:test');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const ui=path.join(__dirname,'../src/walt_breakout/ui');
const html=fs.readFileSync(path.join(ui,'index.html'),'utf8');
const source=fs.readFileSync(path.join(ui,'decision_league.js'),'utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));

class Element{
 constructor(attributes=''){
  this.value=(attributes.match(/\bvalue="([^"]*)"/)||[])[1]||'';this.hidden=/\bhidden\b/.test(attributes);this.disabled=/\bdisabled\b/.test(attributes);
  this.innerHTML='';this.textContent='';this.dataset={};this.attributes={};this.selectedOptions=[];
  const values=new Set();this.classList={toggle:(key,on)=>on?values.add(key):values.delete(key),contains:key=>values.has(key)};
 }
 setAttribute(key,value){this.attributes[key]=String(value);}
 click(){return this.disabled?undefined:this.onclick?.();}
}
const at=1_800_000_000_000;
const idle=()=>({status:'stopped',run_id:null,rows:[],modes:[],symbols:[],message:'Остановлена'});
const running=(status='running')=>({status,run_id:'run-1',started_ms:at,updated_ms:at+2000,symbols:['BTC'],modes:['breakout'],rows:[{mode:'breakout',equity:'5.02',cash:'4.99',return_pct:'.4',net_pnl:'.02',fees:'.001',funding:'.00001',max_drawdown_pct:'.2',trades:2,wins:1,open_positions:1,skipped:4,status:'running'}]});
const card=(id='card-1')=>({id,source:'paper',profile:'pro',symbol:'BTC',side:'long',strategy:'breakout',status:'closed',created_ms:at,updated_ms:at+60_000,
 levels:{reference:'100',entry:'100.1',stop:'99',target:'103',exit:'102'},risk:{estimated_risk:'.02',risk_budget:'.025',margin:'1',quantity:'.01',per_trade_pct:'.005',total_risk_pct:'.01',max_positions:1},
 costs:{entry_fee:'.001',exit_fee:'.001',funding:'.0001',total:'.0021'},pnl:{realized:'.0169',gross:'.019',basis:'paper_ledger'},
 conditions:[{name:'Объём',value:'1.8',threshold:'1.5',passed:true,note:'Закрытая свеча'},{name:'Тренд',value:'up',threshold:'up',passed:null,note:'Не записано'}],
 timeline:[{timestamp_ms:at,stage:'signal',status:'signal',title:'Сигнал получен',detail:'Пробой подтверждён'},{timestamp_ms:at+60_000,stage:'closed',status:'closed',title:'Paper закрыта',detail:'Take-profit'}],
 context:{captured_ms:at,parameters:{mode:'breakout',lookback:20,volume_multiplier:'1.5'},quote:{bid:'100',ask:'100.01',timestamp_ms:at},config_fingerprint:'recorded-configuration'},issues:[]});
const detail=(id='run-1')=>({run:{id,status:'stopped',started_ms:at,updated_ms:at+10_000,source:'Hyperliquid public / modeled spread'},strategies:[{mode:'breakout',positions:[{symbol:'BTC',side:'long',entry:'100',quantity:'.01',stop:'99',target:'103'}],trades:[{symbol:'ETH',side:'short',closed_ms:at+1000,entry:'100',exit:'99',net_pnl:'.009',reason:'take_profit'}],equity_curve:[{time_ms:at,equity:'5'},{time_ms:at+1000,equity:'5.02'}],skip_reasons:{low_volume:3}}],runs:[{id:'run-1',status:'stopped',started_ms:at},{id:'run-old',status:'interrupted',started_ms:at-100_000}],issues:[]});
const target=(selector,dataset)=>({closest:query=>query===selector?{dataset}:null});

async function fixture({response,snapshotLeague}={}){
 const nodes={};for(const match of html.matchAll(/<([a-z][\w-]*)\b[^>]*\bid="([^"]+)"[^>]*>/gi))nodes[match[2]]=new Element(match[0]);
 const tabs=['decisions','league'].map(name=>{const node=new Element();node.dataset.dlTab=name;return node;});
 const panels=tabs.map(tab=>{const node=new Element();node.dataset.dlPanel=tab.dataset.dlTab;return node;});
 const busy=[...html.matchAll(/<[^>]+\bid="([^"]+)"[^>]*\bdata-dl-busy="([^"]+)"[^>]*>/g)].map(match=>{const node=nodes[match[1]];node.dataset.dlBusy=match[2];return node;});
 const listeners={};const document={getElementById:id=>{assert(nodes[id],'missing DOM ID '+id);return nodes[id]},querySelectorAll:selector=>selector==='[data-dl-tab]'?tabs:selector==='[data-dl-panel]'?panels:selector==='[data-dl-busy]'?busy:[],addEventListener:(event,handler)=>{(listeners[event]??=[]).push(handler)}};
 const calls=[],symbols=[],timers=new Map();let serial=0,serverLeague=snapshotLeague||idle();
 const api=async(method,...args)=>{
  calls.push([method,...args]);if(response){const custom=await response(method,args);if(custom!==undefined)return custom;}
  if(method==='get_strategies')return {ok:true,items:[{id:'breakout',name:'Пробой'},{id:'ema_crossover',name:'Пересечение EMA'}]};
  if(method==='decision_list')return {ok:true,result:{items:[card()],total:1,issues:[]}};
  if(method==='decision_detail')return {ok:true,result:card(args[0])};
  if(method==='decision_chart')return {ok:true,result:{symbol:'BTC',interval:'1m',candles:[{time:at/1000,open:'100',high:'102',low:'99',close:'101'},{time:at/1000+60,open:'101',high:'103',low:'100',close:'102'}],levels:{stop:'99',target:'103'},markers:[{time:at/1000,price:'100',label:'Вход',kind:'entry'}],issues:[]}};
  if(method==='league_start'){serverLeague=running();return {ok:true,result:serverLeague};}
  if(method==='league_stop'){serverLeague={...serverLeague,status:'stopped',updated_ms:at+3000};return {ok:true,result:serverLeague};}
  if(method==='league_state')return {ok:true,result:serverLeague};
  if(method==='league_detail')return {ok:true,result:detail(args[0])};
  return {ok:true,result:{}};
 };
 const context={window:{},document,console,Date,setTimeout:handler=>{timers.set(++serial,handler);return serial},clearTimeout:id=>timers.delete(id)};
 vm.createContext(context);vm.runInContext(source,context);
 const module=context.window.DecisionLeague;module.bind({api,onSymbol:symbol=>symbols.push(symbol)});await tick();
 nodes['dl-league-modes'].selectedOptions=[{value:'breakout'}];nodes['dl-league-symbols'].selectedOptions=[{value:'BTC'}];nodes['dl-league-interval'].value='1m';
 const snapshot={market:{catalog:[{symbol:'BTC',available:true},{symbol:'ETH',available:true},{symbol:'UNSUPPORTED',available:false}]},league:snapshotLeague||idle()};module.render(snapshot);
 return {nodes,tabs,panels,listeners,calls,symbols,timers,module,snapshot,count:method=>calls.filter(call=>call[0]===method).length};
}

test('binding and ordinary state rendering never start a league, scanner or real operations',async()=>{
 const f=await fixture();assert.deepEqual(f.calls.map(call=>call[0]),['get_strategies']);assert.equal(f.nodes['decision-league-modal'].hidden,true);assert.equal(f.nodes['dl-league-start'].disabled,false);
 f.module.render(f.snapshot);assert.equal(f.calls.length,1);assert(!f.nodes['dl-league-symbols'].innerHTML.includes('UNSUPPORTED'));
});

test('opening decisions performs only a readonly list request with explicit filters and pagination',async()=>{
 const f=await fixture();f.nodes['dl-source'].value='paper';f.nodes['dl-symbol'].value='eth';f.module.open();await tick();const call=f.calls.find(call=>call[0]==='decision_list');assert.equal(call[1].source,'paper');assert.equal(call[1].symbol,'ETH');assert.equal(call[2],100);assert.equal(call[3],0);assert.match(f.nodes['dl-decisions'].innerHTML,/BTC/);assert.equal(f.nodes['dl-next'].disabled,true);assert.equal(f.count('decision_detail'),0);
});

test('an external decision link opens its captured conditions without changing market or loading candles',async()=>{
 const f=await fixture();await f.module.showDecision('card-external');assert.equal(f.nodes['decision-league-modal'].hidden,false);assert.equal(f.nodes['dl-card-content'].hidden,false);assert.match(f.nodes['dl-conditions'].innerHTML,/1\.8/);assert.match(f.nodes['dl-conditions'].innerHTML,/Не записано/);assert.match(f.nodes['dl-context-values'].innerHTML,/recorded-configuration/);assert.equal(f.count('decision_chart'),0);assert.deepEqual(f.symbols,[]);assert.equal(f.count('decision_list'),0);
});

test('unknown Walt execution and missing realized PnL are not rendered as fills or zero profit',async()=>{
 const f=await fixture({response:(method,args)=>method==='decision_detail'?{ok:true,result:{...card(args[0]),source:'walt',status:'uncertain',pnl:{realized:null,basis:'unavailable'},timeline:[{timestamp_ms:at,stage:'submitted',status:'uncertain',title:'Требуется сверка',detail:'Ответ не получен'}]}}:undefined});
 await f.module.showDecision('walt-1');assert.equal(f.nodes['dl-card-state'].textContent,'Требует сверки');assert.match(f.nodes['dl-card-stats'].innerHTML,/Подтверждённый результат<\/span><strong>—/);assert(!f.nodes['dl-timeline'].innerHTML.includes('Исполнена'));assert.equal(f.count('league_start'),0);
});

test('chart is an explicit readonly request and uses actual OHLC, recorded levels and bounded markers',async()=>{
 const f=await fixture();await f.module.showDecision('card-1');await f.nodes['dl-load-chart'].onclick();assert.equal(f.count('decision_chart'),1);assert.match(f.nodes['dl-decision-chart'].innerHTML,/<svg/);assert.match(f.nodes['dl-decision-chart'].innerHTML,/dl-candle-up/);assert.match(f.nodes['dl-decision-chart'].innerHTML,/SL 99/);assert.match(f.nodes['dl-decision-chart'].innerHTML,/TP 103/);assert.match(f.nodes['dl-decision-chart'].innerHTML,/Вход/);assert.equal(f.count('get_history'),0);assert.deepEqual(f.symbols,[]);
 f.nodes['dl-show-market'].click();assert.deepEqual(f.symbols,['BTC']);assert.equal(f.nodes['decision-league-modal'].hidden,true);
});

test('invalid chart candles and marker kinds do not create invented prices',async()=>{
 const f=await fixture({response:method=>method==='decision_chart'?{ok:true,result:{symbol:'BTC',interval:'1m',candles:[{time:at/1000,open:'100',high:'99',low:'101',close:'102'}],levels:{stop:'not-a-price'},markers:[{time:at/1000,price:'100',kind:'execute'}],issues:['history_unavailable']}}:undefined});await f.module.showDecision('card-1');await f.nodes['dl-load-chart'].onclick();assert.match(f.nodes['dl-decision-chart'].innerHTML,/Нет проверенных свечей/);assert(!f.nodes['dl-decision-chart'].innerHTML.includes('<svg'));assert.match(f.nodes['dl-chart-note'].textContent,/История свечей недоступна/);
});

test('a late card response cannot replace another selected card',async()=>{
 let release;const f=await fixture({response:(method,args)=>method==='decision_detail'&&args[0]==='old'?new Promise(resolve=>{release=resolve}):undefined});const pending=f.module.showDecision('old');await tick();await f.module.showDecision('new');release({ok:true,result:{...card('old'),symbol:'OLD'}});await pending;assert.equal(f.nodes['dl-card-title'].textContent,'BTC LONG');assert(!f.nodes['dl-card-title'].textContent.includes('OLD'));
});

test('card strings are escaped and context only displays whitelisted fields',async()=>{
 const attack='<img src=x onerror=evil()>';const f=await fixture({response:(method,args)=>method==='decision_detail'?{ok:true,result:{...card(args[0]),symbol:attack,conditions:[{name:attack,value:'<script>evil</script>',passed:false}],timeline:[{title:attack,detail:'<script>evil</script>',timestamp_ms:at}],context:{captured_ms:at,parameters:{lookback:20,access_token:'secret-marker'},access_token:'secret-marker'}}}:undefined});await f.module.showDecision('unsafe');assert.equal(f.nodes['dl-card-title'].textContent,attack+' LONG');assert.match(f.nodes['dl-conditions'].innerHTML,/&lt;script/);assert(!f.nodes['dl-timeline'].innerHTML.includes('<img'));assert(!f.nodes['dl-context-values'].innerHTML.includes('secret-marker'));
});

test('opening the league reads state but only an explicit start creates independent virtual accounts',async()=>{
 const f=await fixture();f.module.open('league');await tick();assert.equal(f.count('league_state'),1);assert.equal(f.count('league_start'),0);assert.equal(f.timers.size,1);
 await f.nodes['dl-league-start'].onclick();const call=f.calls.find(call=>call[0]==='league_start');assert.deepEqual(Array.from(call[1].symbols),['BTC']);assert.deepEqual(Array.from(call[1].modes),['breakout']);assert.equal(call[1].initial_balance,'5');assert.equal(call[1].interval,'1m');assert.equal(f.nodes['dl-league-start'].disabled,true);assert.equal(f.nodes['dl-league-stop'].disabled,false);assert.equal(f.nodes['dl-league-modes'].disabled,true);assert.match(f.nodes['dl-league-rows'].innerHTML,/5,02/);
 assert(f.calls.every(call=>['get_strategies','league_state','league_start'].includes(call[0])));
});

test('unsupported markets, too many strategies and blank balance are rejected before creating a league',async()=>{
 const f=await fixture();f.nodes['dl-league-symbols'].selectedOptions=[{value:'UNSUPPORTED'}];await f.nodes['dl-league-start'].onclick();assert.equal(f.count('league_start'),0);assert.match(f.nodes['dl-feedback'].textContent,/подтверждёнными/);
 f.nodes['dl-league-symbols'].selectedOptions=[{value:'BTC'}];f.nodes['dl-league-modes'].selectedOptions=Array.from({length:7},()=>({value:'breakout'}));await f.nodes['dl-league-start'].onclick();assert.equal(f.count('league_start'),0);assert.match(f.nodes['dl-feedback'].textContent,/шести/);
 f.nodes['dl-league-modes'].selectedOptions=[{value:'breakout'}];f.nodes['dl-league-balance'].value='';await f.nodes['dl-league-start'].onclick();assert.equal(f.count('league_start'),0);assert.match(f.nodes['dl-feedback'].textContent,/баланс/);
});

test('slow or ambiguous league start cannot be retried until readonly state is refreshed',async()=>{
 let release;const f=await fixture({response:method=>method==='league_start'?new Promise(resolve=>{release=resolve}):undefined});const pending=f.nodes['dl-league-start'].onclick();await tick();await f.nodes['dl-league-start'].onclick();assert.equal(f.count('league_start'),1);release({ok:false,message:'Ответ потерян'});await pending;assert.equal(f.nodes['dl-league-start'].disabled,true);assert.match(f.nodes['dl-feedback'].textContent,/Обновить состояние/);
 await f.nodes['dl-league-start'].onclick();assert.equal(f.count('league_start'),1);await f.nodes['dl-league-refresh'].onclick();assert.equal(f.nodes['dl-league-start'].disabled,false);assert.equal(f.count('league_start'),1);
});

test('malformed successful mutation results do not grant permission for another start',async()=>{
 const f=await fixture({response:method=>method==='league_start'?{ok:true,result:{}}:undefined});await f.nodes['dl-league-start'].onclick();assert.equal(f.nodes['dl-league-start'].disabled,true);assert.match(f.nodes['dl-feedback'].textContent,/Запуск не подтверждён/);
});

test('league stop is explicit, preserves displayed open position counts and never stops the real autobot',async()=>{
 const f=await fixture({snapshotLeague:running()});await f.nodes['dl-league-stop'].onclick();assert.equal(f.count('league_stop'),1);assert.equal(f.nodes['dl-league-stop'].disabled,true);assert.equal(f.nodes['dl-league-start'].disabled,false);assert.match(f.nodes['dl-league-rows'].innerHTML,/>1<\/td>/);assert.equal(f.count('stop_autobot'),0);assert.equal(f.count('stop_bot'),0);assert.equal(f.count('exchange_confirm'),0);
});

test('details render independent balances and can read an archived run without resuming it',async()=>{
 const f=await fixture({snapshotLeague:running('stopped')});await f.nodes['dl-league-details'].onclick();assert.match(f.nodes['dl-league-positions'].innerHTML,/BTC/);assert.match(f.nodes['dl-league-trades'].innerHTML,/ETH/);assert.match(f.nodes['dl-league-curve'].innerHTML,/dl-equity-line/);assert.match(f.nodes['dl-league-skips'].innerHTML,/Недостаточный объём/);
 f.nodes['dl-league-history'].value='run-old';await f.nodes['dl-league-open-history'].onclick();assert.equal(f.calls.filter(call=>call[0]==='league_detail').at(-1)[1],'run-old');assert.match(f.nodes['dl-league-detail-note'].textContent,/архивный запуск/);assert.equal(f.count('league_start'),0);
});

test('old snapshots cannot replace newer league progress and settings remain locked',async()=>{
 const f=await fixture({snapshotLeague:running()});f.module.render({...f.snapshot,league:{...running('stopped'),updated_ms:at}});assert.equal(f.nodes['dl-league-state'].textContent,'Работает');assert.equal(f.nodes['dl-league-start'].disabled,true);
});

test('heartbeat is distinct from quote freshness and model costs display their real units',async()=>{
 const f=await fixture({snapshotLeague:{...running(),data_status:'waiting_quotes',cost_model:{fee_rate:'.0009',slippage_bps:'100',spread_bps:'1',funding_hourly:'.0001',capital_limit:'5'}}});assert.match(f.nodes['dl-league-state'].textContent,/Ожидаем свежие котировки/);assert.match(f.nodes['dl-league-stats'].innerHTML,/Время проверки, а не возраст котировки/);assert.match(f.nodes['dl-league-model'].textContent,/комиссия на сторону 0,09%/);assert.match(f.nodes['dl-league-model'].textContent,/проскальзывание 1% \(100 bps\)/);assert.match(f.nodes['dl-league-model'].textContent,/лимит капитала 5 USDT/);
 f.module.render({...f.snapshot,league:{...running(),updated_ms:at+3000,data_status:'waiting_history'}});assert.match(f.nodes['dl-league-state'].textContent,/Ожидаем закрытые свечи/);assert.match(html,/PnL закрытых/);assert.match(html,/Доходность капитала/);assert.match(html,/будущие издержки их выхода ещё не списаны/);
});

test('closing and Escape cancel readonly polling without stopping the league',async()=>{
 const f=await fixture({snapshotLeague:running()});f.module.open('league');await tick();assert.equal(f.timers.size,1);f.nodes['dl-close'].click();assert.equal(f.timers.size,0);assert.equal(f.count('league_stop'),0);
 f.module.open('league');await tick();for(const handler of f.listeners.keydown)handler({key:'Escape'});assert.equal(f.nodes['decision-league-modal'].hidden,true);assert.equal(f.timers.size,0);assert.equal(f.count('league_stop'),0);
});

test('a running league restored from state does not trigger another start',async()=>{
 const f=await fixture({snapshotLeague:running('interrupted')});assert.equal(f.nodes['dl-league-start'].disabled,false);assert.equal(f.count('league_start'),0);assert.equal(f.nodes['dl-league-state'].textContent,'Прервана');
});

test('unavailable and closed services show a clear readonly state and preserve Paper closed labels',async()=>{
 for(const [status,label] of [['unavailable','Раздел недоступен'],['closed','Приложение закрывается']]){
  const f=await fixture({snapshotLeague:{status,rows:[],issues:['Хранилище временно недоступно']}});assert.equal(f.nodes['dl-league-state'].textContent,label);assert.equal(f.nodes['dl-league-start'].disabled,true);assert.equal(f.nodes['dl-league-symbols'].disabled,true);assert.match(f.nodes['dl-league-issues'].textContent,/Хранилище/);await f.nodes['dl-league-start'].onclick();assert.equal(f.count('league_start'),0);
  await f.module.showDecision('card-1');assert.equal(f.nodes['dl-card-state'].textContent,'Paper закрыта');
 }
});

test('actual backend context issues are translated and confirmed operations remain distinct from fills',async()=>{
 const f=await fixture({response:(method,args)=>method==='decision_detail'?{ok:true,result:{...card(args[0]),source:'walt',status:'confirmed',execution:{kind:'protection'},issues:['decision_context_not_recorded','operation_history_not_full_lifecycle','walt_realized_pnl_unavailable'],pnl:{realized:null,basis:'unavailable'}}}:undefined});await f.module.showDecision('walt-confirmed');assert.equal(f.nodes['dl-card-state'].textContent,'Операция подтверждена');assert.match(f.nodes['dl-card-meta'].textContent,/Изменение SL\/TP/);assert.match(f.nodes['dl-card-issues'].textContent,/Снимок решения не сохранён/);assert.match(f.nodes['dl-card-issues'].textContent,/Фактическое исполнение/);assert(!f.nodes['dl-card-issues'].textContent.includes('operation_history_not_full_lifecycle'));
});

test('API errors remain visible and no operation is automatically repeated',async()=>{
 const f=await fixture({response:method=>method==='decision_list'?{ok:false,message:'Журнал временно недоступен'}:undefined});f.module.open();await tick();assert.equal(f.nodes['dl-feedback'].textContent,'Журнал временно недоступен');assert.equal(f.count('decision_list'),1);assert.equal(f.count('league_start'),0);
});

test('module references existing unique IDs, uses local assets and contains no emoji presentation',()=>{
 const ids=[...html.matchAll(/\bid="([^"]+)"/g)].map(match=>match[1]);assert.equal(ids.length,new Set(ids).size);
 for(const match of source.matchAll(/\$\('([^']+)'\)/g))assert(ids.includes(match[1]),match[1]);
 assert.match(html,/<script src="decision_league\.js"><\/script>/);assert.match(html,/<link rel="stylesheet" href="decision_league\.css">/);assert(!/\p{Emoji_Presentation}/u.test(source));assert(!/\p{Emoji_Presentation}/u.test(html));
});

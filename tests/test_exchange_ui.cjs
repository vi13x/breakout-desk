'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const ui=path.join(__dirname,'../src/walt_breakout/ui');
const html=fs.readFileSync(path.join(ui,'index.html'),'utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));

class Element{
 constructor(id,attributes=''){
  this.id=id;this.value=(attributes.match(/\bvalue="([^"]*)"/)||[])[1]||'';
  this.hidden=/\bhidden\b/.test(attributes);this.disabled=/\bdisabled\b/.test(attributes);this.checked=false;
  this.innerHTML='';this.textContent='';this.dataset={};this.attributes={};this.children=[];
  this.classes=new Set(((attributes.match(/\bclass="([^"]*)"/)||[])[1]||'').split(/\s+/));
  this.classList={contains:v=>this.classes.has(v),add:v=>this.classes.add(v),remove:v=>this.classes.delete(v),toggle:(v,on)=>{if(on??!this.classes.has(v))this.classes.add(v);else this.classes.delete(v);}};
 }
 setAttribute(k,v){this.attributes[k]=String(v);}
 removeAttribute(k){delete this.attributes[k];}
 addEventListener(event,handler){this['on'+event]=handler;}
 querySelectorAll(){return [];}
 querySelector(){return null;}
 append(...items){this.children.push(...items);}
 remove(){}
 click(){if(!this.disabled)this.onclick?.();}
}

function fixture({mode='paper',response,lifetime=30000}={}){
 const nodes={};for(const m of html.matchAll(/<([a-z][\w-]*)\b[^>]*\bid="([^"]+)"[^>]*>/gi))nodes[m[2]]=new Element(m[2],m[0]);
 const workspace=new Element('workspace','class="workspace"');
 const presets=[...html.matchAll(/data-exchange-preset="([^"]+)"/g)].map((m,i)=>{const e=new Element('preset'+i);e.dataset.exchangePreset=m[1];return e;});
 const nav=['nav-terminal','nav-heatmap','nav-bot','nav-account','nav-strategy','nav-journal'].map(id=>nodes[id]);
 const listeners={};const document={getElementById:id=>{assert(nodes[id],'missing DOM ID '+id);return nodes[id]},querySelector:selector=>selector==='.workspace'?workspace:null,querySelectorAll:selector=>selector==='[data-exchange-preset]'?presets:selector==='.rail-nav .rail-button'?nav:[],addEventListener:(event,handler)=>{(listeners[event]??=[]).push(handler);}};
 let now=1_700_000_000_000;class Clock extends Date{static now(){return now;}}
 const snapshot={bot:{running:true,profile:'pro',account:{cash:'5',equity:'5',positions:{BTC:{side:'long',quantity:'.01',entry:'99',stop:'98',target:'104'}}}},trading_settings:{active_max_positions:2,active_strategy_mode:'adaptive',active_risk:{manual_per_trade_pct:'.005',total_risk_pct:'.01'}},live:{enabled:mode==='walt',automatic:false,connection:{connected:true,trading_scope:true},account:{available:'2',currency:'USDT',updated_ms:now,positions:[{contract_base_asset:'BTC',side:'long',value_base:'.01',avg_entry_price:'99',leverage:1,funding_paid_quote:'.001',liquidation_price:'10',auto_close:{stop_loss:{trigger_price_quote:'98'},take_profit:{trigger_price_quote:'104'}}}]}},market:{connection_status:'live',stale:false,last_update:now,catalog:[{symbol:'BTC',available:true},{symbol:'ETH',available:true}],tickers:{BTC:{price:'100'},ETH:{price:'200'}}},exchange:{orders:{}}};
 nodes['execution-mode'].value=mode;nodes['start-bot'].disabled=false;nodes['stop-bot'].disabled=false;
 const calls=[],tabs=[],symbols=[],legacy=[];
 const api=async(method,...args)=>{
  calls.push([method,...args]);if(response){const custom=await response(method,args);if(custom!==undefined)return custom;}
  if(method==='exchange_preview'){const values=args[0];return {ok:true,preview:{id:'owner-click-handle',mode:values.mode,kind:values.action,symbol:values.symbol,side:'long',reference:'100',stop:values.stop||'98',target:values.target||'104',amount:'1',quantity:'.01',estimated_risk:'.02',risk_budget:'.025',expires_ms:now+lifetime,warnings:['Расчёт с издержками']}};}
  if(method==='exchange_orders')return {ok:true,symbol:args[0],orders:[{id:'order-1',side:'long',type:'market',status:'filled',price:'100',amount:'1'}]};
  return {ok:true,message:'Результат имитации'};
 };
 const context={window:{BreakoutHeatmap:{hide(){legacy.push('hideHeatmap')}}},document,console,Date:Clock};vm.createContext(context);
 vm.runInContext(fs.readFileSync(path.join(ui,'exchange.js'),'utf8'),context);
 for(const id of ['start-bot','stop-bot','pause-entries','controls-toggle'])nodes[id].onclick=()=>legacy.push(id);
 context.window.ExchangeDesk.bind({api,onTab:value=>tabs.push(value),onSymbol:value=>symbols.push(value)});
 const render=()=>context.window.ExchangeDesk.render(snapshot,'BTC');
 nodes['execution-mode'].onchange=render;render();
 const submit=async()=>{nodes['exchange-order-form'].onsubmit({preventDefault(){}});await tick();};
 const values=(stop='98',target='104',amount='')=>{nodes['exchange-stop'].value=stop;nodes['exchange-target'].value=target;nodes['exchange-amount'].value=amount;};
 const ack=()=>{nodes['exchange-review-ack'].checked=true;nodes['exchange-review-ack'].onchange();};
 return {nodes,workspace,presets,snapshot,calls,tabs,symbols,legacy,context,document,api,render,submit,values,ack,advance:ms=>{now+=ms;},count:method=>calls.filter(c=>c[0]===method).length};
}

test('manual ticket renders without API calls; preview does not execute, explicit checked confirm executes once',async()=>{
 const f=fixture();assert.equal(f.calls.length,0);f.values('98','104','1.00');await f.submit();
 assert.equal(f.count('exchange_preview'),1);assert.equal(f.count('exchange_confirm'),0);assert.equal(f.nodes['exchange-review-confirm'].disabled,true);
 assert.equal(f.calls[0][1].amount,'1');assert.equal(f.calls[0][1].mode,'paper');
 await f.nodes['exchange-review-confirm'].onclick();assert.equal(f.count('exchange_confirm'),0);
 f.ack();await f.nodes['exchange-review-confirm'].onclick();assert.equal(f.count('exchange_confirm'),1);
 await f.nodes['exchange-review-confirm'].onclick();assert.equal(f.count('exchange_confirm'),1);assert.equal(f.nodes['exchange-review-ack'].checked,false);
 assert.equal(f.tabs.at(-1),'trade-positions');
});

test('rapid repeated submit creates only one preview request',async()=>{
 let release;const f=fixture({response:method=>method==='exchange_preview'?new Promise(resolve=>{release=resolve;}):undefined});f.values();
 await Promise.all([f.submit(),f.submit()]);assert.equal(f.count('exchange_preview'),1);
 release({ok:false,message:'Имитация отказа'});await tick();assert.equal(f.count('exchange_confirm'),0);
});

test('expired and wrong-mode previews cannot confirm or replace the captured operation',async()=>{
 const f=fixture({lifetime:300});f.values();await f.submit();f.ack();f.advance(301);f.render();await f.nodes['exchange-review-confirm'].onclick();
 assert.equal(f.count('exchange_confirm'),0);assert.match(f.nodes['exchange-review-status'].textContent,/истёк/);
 const mismatch=fixture({response:(method,args)=>method==='exchange_preview'?{ok:true,preview:{id:'wrong-mode',mode:'walt',kind:'open',symbol:args[0].symbol,expires_ms:Date.now()+100000000000}}:undefined});
 mismatch.values();await mismatch.submit();mismatch.ack();assert.equal(mismatch.nodes['exchange-review-confirm'].disabled,true);assert.equal(mismatch.count('exchange_cancel'),1);
});

test('closing while a preview request is pending discards its later response and cancels its handle',async()=>{
 let release;const f=fixture({response:method=>method==='exchange_preview'?new Promise(resolve=>{release=resolve;}):undefined});f.values();await f.submit();
 await f.nodes['exchange-review-close'].onclick();release({ok:true,preview:{id:'late-handle',mode:'paper',kind:'open',symbol:'BTC',expires_ms:1_700_000_020_000}});await tick();
 assert.equal(f.nodes['exchange-review-modal'].hidden,true);assert.equal(f.count('exchange_cancel'),1);assert.equal(f.count('exchange_confirm'),0);assert.equal(f.nodes['exchange-review-confirm'].disabled,true);
});

test('mode, instrument, and edited parameters invalidate a preview and preserve manual-only confirmation',async()=>{
 const f=fixture();f.values();await f.submit();f.ack();f.nodes['exchange-mode'].value='walt';f.nodes['exchange-mode'].onchange();await tick();
 assert.equal(f.nodes['exchange-review-modal'].hidden,true);assert.equal(f.count('exchange_cancel'),1);assert.equal(f.nodes['execution-mode'].value,'walt');
 f.context.window.ExchangeDesk.selectSymbol('ETH');assert.equal(f.nodes['exchange-stop'].value,'');assert.equal(f.nodes['exchange-target'].value,'');
 const edited=fixture();edited.values();await edited.submit();edited.nodes['exchange-amount'].value='1';edited.nodes['exchange-amount'].oninput();await tick();
 assert.equal(edited.count('exchange_cancel'),1);assert.equal(edited.count('exchange_confirm'),0);
});

test('ambiguous confirmation consumes the local handle and cannot be retried by another click',async()=>{
 const f=fixture({response:method=>{if(method==='exchange_confirm')throw new Error('simulated timeout');}});f.values();await f.submit();f.ack();await f.nodes['exchange-review-confirm'].onclick();
 f.ack();await f.nodes['exchange-review-confirm'].onclick();assert.equal(f.count('exchange_confirm'),1);assert.match(f.nodes['exchange-review-status'].textContent,/Проверьте позиции/);
});

test('invalid prices and margin fail locally; default amount remains optional',async()=>{
 const f=fixture();for(const [stop,target,amount] of [['0','104',''],['101','104',''],['98','90',''],['98','104','-1'],['NaN','104','']]){f.values(stop,target,amount);await f.submit();}
 assert.equal(f.count('exchange_preview'),0);f.values();await f.submit();assert.equal(f.calls.find(c=>c[0]==='exchange_preview')[1].amount,'');
});

test('price presets respect direction and refuse stale public prices',()=>{
 const f=fixture();f.presets[1].onclick();assert.equal(Number(f.nodes['exchange-stop'].value),99);assert.equal(Number(f.nodes['exchange-target'].value),102.5);
 f.nodes['exchange-short'].onclick();assert.equal(f.nodes['exchange-stop'].value,'');f.presets[1].onclick();assert.equal(Number(f.nodes['exchange-stop'].value),101);assert.equal(Number(f.nodes['exchange-target'].value),97.5);
 f.snapshot.market.stale=true;f.render();assert.equal(f.presets[0].disabled,true);f.nodes['exchange-stop'].value='';f.presets[0].onclick();assert.equal(f.nodes['exchange-stop'].value,'');assert.match(f.nodes['exchange-ticket-status'].textContent,/Нет свежей/);
});

test('position close and protection use explicit previews, and PnL is only a labelled public estimate',async()=>{
 const f=fixture({mode:'walt'});assert.match(f.nodes['exchange-positions'].innerHTML,/Hyperliquid/);assert.match(f.nodes['exchange-positions'].innerHTML,/Walt/);assert.match(f.nodes['exchange-positions'].innerHTML,/Ликв\. 10/);
 await f.context.window.ExchangeDesk.reviewPosition('close','BTC');assert.equal(f.calls.find(c=>c[0]==='exchange_preview')[1].action,'close');assert.equal(f.count('exchange_confirm'),0);
 await f.nodes['exchange-review-cancel'].onclick();await f.context.window.ExchangeDesk.reviewPosition('protect','BTC');
 assert.equal(f.nodes['exchange-protection-modal'].hidden,false);assert.equal(f.nodes['exchange-protection-stop'].value,'98');
 f.nodes['exchange-protection-target'].value='105';f.nodes['exchange-protection-form'].onsubmit({preventDefault(){}});await tick();
 assert.equal(f.calls.filter(c=>c[0]==='exchange_preview').at(-1)[1].action,'protect');assert.equal(f.count('exchange_confirm'),0);
 f.snapshot.market.stale=true;f.render();assert.match(f.nodes['exchange-positions'].innerHTML,/Нет свежей цены/);
});

test('normalized backend positions are authoritative; stale backend PnL never becomes a fresh local estimate',()=>{
 const f=fixture({mode:'walt'});f.snapshot.exchange.positions={walt:[{symbol:'ETH',side:'short',quantity:'.2',entry:'200',margin:'1.25',stop:'205',target:'190',leverage:1,funding_paid:'.001',liquidation_price:'300',pnl_estimate:null,pnl_source:null}]};f.render();
 const content=f.nodes['exchange-positions'].innerHTML;assert.match(content,/ETH/);assert.match(content,/SHORT/);assert.match(content,/Маржа 1,25/);assert.match(content,/Нет свежей цены/);assert(!content.includes('data-exchange-symbol="BTC"'));
 f.snapshot.exchange.positions.walt[0].pnl_estimate='.125';f.snapshot.exchange.positions.walt[0].pnl_source='Hyperliquid';f.render();assert.match(f.nodes['exchange-positions'].innerHTML,/0,125/);
});

test('protecting one leg preserves the other and per-market stale quotes disable presets despite another fresh market',async()=>{
 const f=fixture();await f.context.window.ExchangeDesk.reviewPosition('protect','BTC');f.nodes['exchange-protection-stop'].value='97';f.nodes['exchange-protection-target'].value='';f.nodes['exchange-protection-form'].onsubmit({preventDefault(){}});await tick();
 const values=f.calls.find(c=>c[0]==='exchange_preview')[1];assert.equal(values.action,'protect');assert.equal(values.stop,'97');assert.equal(values.target,'');
 f.snapshot.market.tickers.BTC.updated_ms=1_699_999_980_000;f.render();assert.equal(f.presets[0].disabled,true);assert.equal(f.nodes['exchange-public-reference'].textContent,'Нет свежей цены');
});

test('Paper scan-only can promote to automatic entries on the existing runtime profile; running auto cannot start twice',async()=>{
 const f=fixture(),misc={};f.nodes['market-category'].value='all';f.nodes['market-sort'].value='volume';f.nodes['profile-select'].value='guarded';
 f.context.window.addEventListener=()=>{};f.context.window.BreakoutHeatmap.bind=()=>{};f.context.window.BreakoutHeatmap.render=()=>{};
 f.context.setInterval=()=>0;f.context.setTimeout=()=>0;f.context.performance={now:()=>0};
 f.document.querySelector=selector=>selector==='.workspace'?f.workspace:(misc[selector]??=new Element(selector));f.document.createElement=tag=>new Element(tag);f.document.getElementById=id=>f.nodes[id]||null;
 const source=fs.readFileSync(path.join(ui,'app.js'),'utf8').replace('  async function boot(){','  window.__appProbe={render,bind,state};\n  async function boot(){');
 vm.runInContext(source,f.context);f.context.window.pywebview={api:new Proxy({},{get:(_,method)=>(...args)=>f.api(method,...args)})};
 const probe=f.context.window.__appProbe;probe.bind();f.snapshot.bot.health={automatic_entries_paused:true};f.snapshot.exchange.analysis_only=true;probe.render(f.snapshot);
 assert.equal(f.nodes['start-bot'].disabled,false);assert.equal(f.nodes['quick-start'].disabled,false);assert.equal(f.nodes['exchange-bot-start'].disabled,false);assert.equal(f.nodes['exchange-bot-state'].textContent,'Только анализ');
 await f.nodes['start-bot'].onclick();assert.equal(f.calls.find(c=>c[0]==='start_bot')[1],'pro');
 f.snapshot.exchange.analysis_only=false;f.snapshot.bot.health.automatic_entries_paused=false;probe.render(f.snapshot);
 assert.equal(f.nodes['start-bot'].disabled,true);assert.equal(f.nodes['exchange-bot-start'].disabled,true);assert.equal(f.nodes['exchange-analysis-start'].disabled,false);
 f.snapshot.bot.health.entries_paused=true;probe.render(f.snapshot);assert.equal(f.nodes['start-bot'].disabled,false);assert.equal(f.nodes['exchange-enable'].disabled,false);assert.equal(f.nodes['exchange-preview'].disabled,true);
});

test('global Stop remains available for armed manual Walt without a scanner in both selected modes',async()=>{
 for(const mode of ['walt','paper']){
  const f=fixture({mode}),misc={};f.snapshot.bot.running=false;f.snapshot.live.enabled=true;f.snapshot.live.automatic=false;
  f.nodes['market-category'].value='all';f.nodes['market-sort'].value='volume';f.context.window.addEventListener=()=>{};
  f.context.window.BreakoutHeatmap.bind=()=>{};f.context.window.BreakoutHeatmap.render=()=>{};
  f.context.setInterval=()=>0;f.context.setTimeout=()=>0;f.context.performance={now:()=>0};
  f.document.querySelector=selector=>selector==='.workspace'?f.workspace:(misc[selector]??=new Element(selector));f.document.createElement=tag=>new Element(tag);f.document.getElementById=id=>f.nodes[id]||null;
  const source=fs.readFileSync(path.join(ui,'app.js'),'utf8').replace('  async function boot(){','  window.__appProbe={render,bind,state};\n  async function boot(){');
  vm.runInContext(source,f.context);f.context.window.pywebview={api:new Proxy({},{get:(_,method)=>(...args)=>f.api(method,...args)})};
  const probe=f.context.window.__appProbe;probe.bind();probe.render(f.snapshot);
  for(const id of ['stop-bot','quick-stop','exchange-bot-stop'])assert.equal(f.nodes[id].disabled,false,mode+' must allow '+id);
  f.nodes['quick-stop'].onclick();await tick();assert.equal(f.count(mode==='walt'?'stop_autobot':'stop_bot'),1);assert.equal(f.count('exchange_confirm'),0);
  f.snapshot.live.enabled=false;probe.render(f.snapshot);
  for(const id of ['stop-bot','quick-stop','exchange-bot-stop'])assert.equal(f.nodes[id].disabled,true,mode+' stopped '+id);
 }
});

test('signal review buttons open the exact read-only decision card and match non-breakout rejection keys',()=>{
 const f=fixture(),misc={},reviewed=[],bindings=[];
 f.nodes['market-category'].value='all';f.nodes['market-sort'].value='volume';
 f.context.window.addEventListener=()=>{};f.context.window.BreakoutHeatmap.bind=()=>{};f.context.window.BreakoutHeatmap.render=()=>{};
 f.context.window.DecisionLeague={bind:options=>bindings.push(options),render:()=>{},showDecision:id=>reviewed.push(id)};
 f.context.setInterval=()=>0;f.context.setTimeout=()=>0;f.context.performance={now:()=>0};
 f.document.querySelector=selector=>selector==='.workspace'?f.workspace:(misc[selector]??=new Element(selector));f.document.createElement=tag=>new Element(tag);f.document.getElementById=id=>f.nodes[id]||null;
 const app=fs.readFileSync(path.join(ui,'app.js'),'utf8').replace('  async function boot(){','  window.__appProbe={render,bind,state};\n  async function boot(){');
 vm.runInContext(app,f.context);
 const signal={symbol:'BTC',interval:'1m',end_ms:1_700_000_000_000,side:'long',strategy:'ema_crossover',reference:'100'};
 f.snapshot.history=[{type:'signal',signal,decision_id:'dc-paper-pro-exact'},{type:'entry_skipped',signal:'BTC:1m:1700000000000:long:ema_crossover:auto',reason:'position_limit'}];
 f.context.window.__appProbe.bind();f.context.window.__appProbe.render(f.snapshot);
 assert.equal(bindings.length,1);assert.match(f.nodes['signals-body'].innerHTML,/Лимит позиций/);assert.match(f.nodes['signals-body'].innerHTML,/data-decision-id="dc-paper-pro-exact"/);
 f.nodes['signals-body'].onclick({target:{closest:selector=>selector==='[data-decision-id]'?{dataset:{decisionId:'dc-paper-pro-exact'}}:null}});
 assert.deepEqual(reviewed,['dc-paper-pro-exact']);assert.equal(f.calls.length,0);
});

test('account connection, funding, manual permission, and analysis do not start the autobot',async()=>{
 const f=fixture({mode:'walt'});await f.nodes['exchange-connect'].onclick();await f.nodes['exchange-funding'].onclick();await f.nodes['exchange-enable'].onclick();await f.nodes['exchange-analysis-start'].onclick();
 assert.equal(f.count('exchange_connect'),1);assert.equal(f.count('exchange_funding'),1);assert.equal(f.count('exchange_enable'),1);assert.equal(f.calls.find(c=>c[0]==='exchange_enable')[1],'walt');assert.equal(f.count('start_analysis'),1);
 assert.equal(f.count('start_autobot'),0);assert.deepEqual(f.legacy,[]);f.nodes['exchange-bot-start'].onclick();assert.deepEqual(f.legacy,['start-bot']);
});

test('account modal shows pending Walt connection through polling and keeps one request in flight',async()=>{
 let release;const f=fixture({mode:'walt',response:method=>method==='exchange_connect'?new Promise(resolve=>{release=resolve;}):undefined});f.snapshot.live.connection={connected:false,trading_scope:false,status:'disconnected'};f.render();f.nodes['exchange-account-details'].onclick();
 const pending=f.nodes['exchange-account-connect'].onclick();await tick();assert.match(f.nodes['exchange-account-message'].textContent,/Подключаем Walt/);assert.equal(f.nodes['exchange-account-connect'].disabled,true);
 f.render();assert.match(f.nodes['exchange-account-message'].textContent,/Подключаем Walt/);await f.nodes['exchange-account-connect'].onclick();assert.equal(f.count('exchange_connect'),1);
 release({ok:true,message:'Завершите авторизацию Walt в браузере.'});await pending;f.render();assert.match(f.nodes['exchange-account-message'].textContent,/авторизацию Walt/);assert.equal(f.count('start_autobot'),0);
});

test('account callback failure persists through unchanged polls and is replaced by newer Walt state',async()=>{
 const f=fixture({mode:'walt',response:method=>method==='exchange_connect'?{ok:false,message:'Walt не подключён (LocalProtocolError)'}:undefined});f.snapshot.live.connection={connected:false,trading_scope:false,status:'disconnected'};f.render();await f.nodes['exchange-account-connect'].onclick();f.render();
 assert.match(f.nodes['exchange-account-message'].textContent,/LocalProtocolError/);f.snapshot.live.connection={connected:false,trading_scope:false,status:'error',message:'Walt endpoint_timeout: текущая ошибка'};f.render();
 assert.equal(f.nodes['exchange-account-message'].textContent,'Walt endpoint_timeout: текущая ошибка');assert.equal(f.count('exchange_connect'),1);assert.equal(f.count('exchange_confirm'),0);
});

test('account transport error keeps its safe diagnostic detail and is never automatically retried',async()=>{
 const f=fixture({mode:'walt',response:method=>{if(method==='exchange_connect')throw new Error('Сеанс API недоступен (HTTP 403)');}});await f.nodes['exchange-account-connect'].onclick();f.render();
 assert.match(f.nodes['exchange-account-message'].textContent,/HTTP 403/);assert.equal(f.count('exchange_connect'),1);assert.equal(f.count('exchange_preview'),0);assert.equal(f.count('start_autobot'),0);
});

test('orders are read only on explicit refresh for the captured market and render status without fake cancellation',async()=>{
 const f=fixture({mode:'walt'});assert.equal(f.count('exchange_orders'),0);await f.nodes['exchange-orders-refresh'].onclick();assert.equal(f.count('exchange_orders'),1);assert.equal(f.calls.find(c=>c[0]==='exchange_orders')[1],'BTC');assert.match(f.nodes['exchange-orders'].innerHTML,/order-1/);assert.match(f.nodes['exchange-orders'].innerHTML,/filled/);assert(!f.nodes['exchange-orders'].innerHTML.includes('<button'));
});

test('navigation opens account, bot, and selected positions without trading, with visible labels',()=>{
 const f=fixture();f.nodes['nav-account'].onclick();assert.equal(f.nodes['exchange-account-modal'].hidden,false);f.nodes['exchange-account-close'].onclick();
 f.nodes['nav-bot'].onclick();assert.equal(f.nodes['bot-controls'].hidden,false);assert.equal(f.tabs.at(-1),'analysis');f.nodes['nav-terminal'].onclick();assert.equal(f.tabs.at(-1),'trade-positions');assert.equal(f.calls.length,0);
 for(const text of ['Торговля','Рынки','Автобот','Счёт','Журнал','Telegram'])assert(html.includes('<span>'+text+'</span>'));
});

test('server warnings are escaped, all referenced IDs exist, and product UI has no emoji presentation characters',async()=>{
 const f=fixture({response:(method,args)=>method==='exchange_preview'?{ok:true,preview:{id:'escaped',kind:'open',mode:args[0].mode,symbol:'BTC',expires_ms:1_700_000_030_000,warnings:['<img src=x onerror=alert(1)>']}}:undefined});f.values();await f.submit();
 assert(!f.nodes['exchange-review-content'].innerHTML.includes('<img'));assert(f.nodes['exchange-review-content'].innerHTML.includes('&lt;img'));
 const ids=[...html.matchAll(/\bid="([^"]+)"/g)].map(m=>m[1]);assert.equal(ids.length,new Set(ids).size);
 for(const name of ['exchange.js','app.js','desk.js']){const source=fs.readFileSync(path.join(ui,name),'utf8');for(const m of source.matchAll(/\$\('([^']+)'\)/g))assert(ids.includes(m[1]),name+' missing '+m[1]);assert(!/\p{Emoji_Presentation}/u.test(source));}
 assert(!/\p{Emoji_Presentation}/u.test(html));assert.match(html,/id="exchange-review-confirm"[^>]*disabled/);
});

test('compact and desktop layout preserve a chart, persistent order ticket, focus, and accessible catalog',()=>{
 const css=fs.readFileSync(path.join(ui,'exchange.css'),'utf8');
 assert.match(css,/grid-template-columns:174px minmax\(0,1fr\)272px/);assert.match(css,/@media\(max-width:1279px\)/);assert.match(css,/grid-template-columns:minmax\(0,1fr\)252px/);
 assert.match(css,/\.workspace\.catalog-open>\.watchlist\{display:flex;position:absolute/);assert.match(css,/\.workspace\.chart-focused>\.exchange-sidebar\{display:none\}/);
 const desktop=1460-92-20-18-174-272-2,compact=1106-82-20-9-252-2;assert(desktop>=850);assert(compact>=700);
 assert.match(css,/\.exchange-sidebar\{[^}]*overflow-y:auto/);assert.match(html,/id="exchange-catalog-toggle"/);
});

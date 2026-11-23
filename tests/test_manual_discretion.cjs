'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const ui=path.join(__dirname,'../src/walt_breakout/ui');
const html=fs.readFileSync(path.join(ui,'index.html'),'utf8');
const source=fs.readFileSync(path.join(ui,'exchange.js'),'utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const copy=value=>JSON.parse(JSON.stringify(value));

class Element{
 constructor(){this.value='';this.hidden=false;this.checked=false;this.disabled=false;this.textContent='';this.innerHTML='';this.dataset={};this.attributes={};const values=new Set();this.classList={add:key=>values.add(key),remove:key=>values.delete(key),contains:key=>values.has(key),toggle:(key,on)=>{if(on??!values.has(key))values.add(key);else values.delete(key);}};}
 setAttribute(key,value){this.attributes[key]=String(value);}
 removeAttribute(key){delete this.attributes[key];}
 click(){if(!this.disabled)this.onclick?.();}
}

function fixture(options={}){
 const {mode='walt',response,automatic=false}=options;
 const flag=Object.hasOwn(options,'flag')?options.flag:true;
 const nodes=Object.fromEntries([...html.matchAll(/id="([^"]+)"/g)].map(match=>[match[1],new Element()]));
 const document={getElementById:id=>nodes[id]||null,querySelectorAll:()=>[],querySelector:()=>new Element(),addEventListener(){}};
 const now=1_800_000_000_000;class Clock extends Date{static now(){return now;}}
 nodes['execution-mode'].value=mode;nodes['exchange-protection-mode'].value='margin_roi_percent';
 const snapshot={bot:{running:true,account:{cash:'5',positions:{}}},live:{enabled:true,automatic,entry_blocker:'Общий риск открытых позиций достиг лимита',connection:{connected:true,trading_scope:true},account:{available:'2',currency:'USDT',updated_ms:now,positions:[]}},market:{connection_status:'live',stale:false,last_update:now,catalog:[{symbol:'BTC',available:true}],tickers:{BTC:{price:'100',updated_ms:now}}},trading_settings:{active_max_positions:1,active_strategy_mode:'auto_adaptive',active_risk:{manual_per_trade_pct:'.02',per_trade_pct:'.02',total_risk_pct:'.04'}},exchange:{orders:{}}};
 const calls=[];
 const api=async(method,...args)=>{
  calls.push([method,...copy(args)]);if(response){const custom=await response(method,args);if(custom!==undefined)return custom;}
  if(method==='exchange_preview'){
   const input=args[0],preview={id:'manual-discretion-preview',mode:input.mode,kind:input.action,symbol:input.symbol,side:input.side,amount:input.amount||'.1',quantity:'.0195',reference:'100',stop:'50',target:'101',estimated_risk:'.975',risk_budget:'.1',expires_ms:now+30000,warnings:[],risk_warnings:['Ручная сумма может превышать бюджет автобота. <check>']};
   if(flag!==undefined)preview.manual_limits_override=flag;
   return {ok:true,preview};
  }
  return {ok:true};
 };
 const context={window:{},document,Date:Clock,console};vm.createContext(context);vm.runInContext(source,context);
 const desk=context.window.ExchangeDesk;desk.bind({api});const render=()=>desk.render(snapshot,'BTC');render();
 const amount=async value=>{nodes['exchange-amount'].value=value;nodes['exchange-amount'].oninput();await tick();};
 const submit=async()=>{nodes['exchange-stop'].value='50';nodes['exchange-target'].value='1';nodes['exchange-order-form'].onsubmit({preventDefault(){}});await tick();};
 return {nodes,snapshot,calls,desk,render,amount,submit,count:method=>calls.filter(call=>call[0]===method).length};
}

test('explicit Walt amount is sent unchanged without automatic limits and still requires separate confirmation',async()=>{
 const f=fixture();await f.amount('1.95');await f.submit();
 const input=f.calls.find(call=>call[0]==='exchange_preview')[1];
 assert.deepEqual(input,{mode:'walt',action:'open',symbol:'BTC',side:'long',amount:'1.95',protection_mode:'margin_roi_percent',stop_pct:'50',target_pct:'1'});
 assert.equal(f.count('exchange_confirm'),0);assert.equal(f.nodes['exchange-review-confirm'].disabled,true);
 f.nodes['exchange-review-ack'].checked=true;f.nodes['exchange-review-ack'].onchange();await f.nodes['exchange-review-confirm'].onclick();
 assert.deepEqual(f.calls.find(call=>call[0]==='exchange_confirm'),['exchange_confirm','manual-discretion-preview']);
});

test('manual caption updates immediately and no algorithm blocker is presented for explicit amount',async()=>{
 const f=fixture();await f.amount('1.95');assert.match(f.nodes['exchange-risk-summary'].textContent,/Сумма задана вручную.*лимиты автобота не применяются/);
 assert.match(f.nodes['exchange-ticket-status'].textContent,/баланс и условия Walt/);assert(!f.nodes['exchange-ticket-status'].textContent.includes('достиг лимита'));
 assert.equal(f.count('exchange_preview'),0);assert.equal(f.count('save_policy'),0);
});

test('blank automatic sizing retains existing risk caption and algorithm blocker',async()=>{
 const f=fixture({flag:false});await f.amount('');assert.match(f.nodes['exchange-risk-summary'].textContent,/2%.*общий 4%/);
 assert.equal(f.nodes['exchange-ticket-status'].textContent,'Общий риск открытых позиций достиг лимита');await f.submit();
 assert.equal(f.calls.find(call=>call[0]==='exchange_preview')[1].amount,'');assert(!f.nodes['exchange-review-content'].innerHTML.includes('Лимиты автобота не применяются'));
 assert.match(f.nodes['exchange-review-content'].innerHTML,/Бюджет риска/);
});

test('clearing manual amount restores automatic caption without saving or altering policy',async()=>{
 const f=fixture();const policy=copy(f.snapshot.trading_settings);await f.amount('1.95');await f.amount('  ');
 assert.match(f.nodes['exchange-risk-summary'].textContent,/2%.*общий 4%/);assert.deepEqual(f.snapshot.trading_settings,policy);
 assert.equal(f.calls.length,0);
});

test('Paper explicit sizing keeps its prior risk caption and does not claim Walt discretion',async()=>{
 const f=fixture({mode:'paper',flag:false});await f.amount('1.95');assert.match(f.nodes['exchange-risk-summary'].textContent,/2%.*общий 4%/);await f.submit();
 assert.equal(f.calls.find(call=>call[0]==='exchange_preview')[1].mode,'paper');assert(!f.nodes['exchange-review-content'].innerHTML.includes('Лимиты автобота не применяются'));
});

test('backend explicit true is authoritative in review and suppresses an inapplicable algorithm budget',async()=>{
 const f=fixture({flag:true});await f.amount('1.95');await f.submit();const markup=f.nodes['exchange-review-content'].innerHTML;
 assert.match(markup,/Ручная сумма/);assert.match(markup,/Лимиты автобота не применяются/);assert(!markup.includes('Бюджет риска'));
 assert.match(markup,/Риск с издержками/);assert.match(markup,/Ручная сумма может превышать бюджет автобота/);assert(markup.includes('&lt;check&gt;'));assert(!markup.includes('<check>'));
});

for(const flag of [false,undefined,'true']){
 test('review does not infer a manual override from entered amount when backend flag is '+String(flag),async()=>{
  const f=fixture({flag});await f.amount('1.95');await f.submit();const markup=f.nodes['exchange-review-content'].innerHTML;
  assert(!markup.includes('Лимиты автобота не применяются'));assert(!markup.includes('может превышать бюджет автобота'));assert.match(markup,/Бюджет риска/);
 });
}

test('changing mode invalidates a manual preview and changes only the manual caption',async()=>{
 const f=fixture();await f.amount('1.95');await f.submit();f.nodes['exchange-mode'].value='paper';f.nodes['exchange-mode'].onchange();await tick();
 assert.equal(f.count('exchange_cancel'),1);assert.match(f.nodes['exchange-risk-summary'].textContent,/2%.*общий 4%/);
 f.nodes['exchange-review-ack'].checked=true;await f.nodes['exchange-review-confirm'].onclick();assert.equal(f.count('exchange_confirm'),0);
});

test('concurrent automatic mode remains active and unchanged while preparing a discretionary manual ticket',async()=>{
 const f=fixture({automatic:true});const original=copy(f.snapshot);await f.amount('1.95');await f.submit();f.render();
 assert.equal(f.nodes['exchange-bot-state'].textContent,'Торгует автоматически');assert.deepEqual(f.snapshot,original);
 for(const method of ['start_autobot','stop_autobot','pause_entries','save_policy','save_risk_profile'])assert.equal(f.count(method),0,method);
 assert.equal(f.count('exchange_preview'),1);assert.equal(f.count('exchange_confirm'),0);
});

test('manual amount does not hide disconnected, ungranted, or uncertain account requirements',async()=>{
 for(const [patch,expected] of [[{connection:{connected:false,trading_scope:false}},/Подключите Walt/],[{connection:{connected:true,trading_scope:false}},/торговым разрешением/],[{uncertain:true},/не сверена/]]){
  const f=fixture();Object.assign(f.snapshot.live,patch);await f.amount('1.95');assert.match(f.nodes['exchange-ticket-status'].textContent,expected);assert.equal(f.count('exchange_preview'),0);
 }
});

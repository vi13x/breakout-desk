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

class Element {
 constructor(id,markup=''){
  this.id=id;this.value=(markup.match(/\bvalue="([^"]*)"/)||[])[1]||'';this.hidden=/\bhidden\b/.test(markup);this.disabled=false;this.checked=false;this.dataset={};this.textContent='';this.innerHTML='';this.attributes={};
  const values=new Set();this.classList={add:key=>values.add(key),remove:key=>values.delete(key),contains:key=>values.has(key),toggle:(key,on)=>{if(on??!values.has(key))values.add(key);else values.delete(key);}};
 }
 setAttribute(key,value){this.attributes[key]=String(value);}
 removeAttribute(key){delete this.attributes[key];}
 click(){if(!this.disabled)this.onclick?.();}
}

function fixture({publicPrice='100',response}={}){
 const nodes={};for(const match of html.matchAll(/<([a-z][\w-]*)\b[^>]*\bid="([^"]+)"[^>]*>/gi))nodes[match[2]]=new Element(match[2],match[0]);
 const workspace=new Element('workspace');
 const presets=[...html.matchAll(/data-exchange-preset="([^"]+)"/g)].map((match,index)=>{const button=new Element('preset-'+index);button.dataset.exchangePreset=match[1];return button;});
 const document={getElementById:id=>nodes[id]||null,querySelector:selector=>selector==='.workspace'?workspace:null,querySelectorAll:selector=>selector==='[data-exchange-preset]'?presets:[],addEventListener(){}};
 let now=1_800_000_000_000;class Clock extends Date{static now(){return now;}}
 nodes['execution-mode'].value='walt';nodes['exchange-protection-mode'].value='margin_roi_percent';nodes['exchange-protection-mode-select'].value='margin_roi_percent';
 const snapshot={bot:{running:false,account:{cash:'5',positions:{}}},live:{enabled:true,automatic:false,connection:{connected:true,trading_scope:true},account:{available:'2',currency:'USDT',updated_ms:now,positions:[{contract_base_asset:'BTC',side:'long',value_base:'.01',avg_entry_price:'99',margin_quote:'1',leverage:1,auto_close:{stop_loss:{trigger_price_quote:'98'},take_profit:{trigger_price_quote:'104'}}}]}},market:{connection_status:publicPrice===null?'disconnected':'live',stale:publicPrice===null,last_update:now,catalog:[{symbol:'BTC',available:true}],tickers:{BTC:{price:publicPrice,updated_ms:now}}},trading_settings:{active_max_positions:1,active_risk:{manual_per_trade_pct:'.005',total_risk_pct:'.01'}},exchange:{orders:{}}};
 const calls=[];
 const api=async(method,...args)=>{
  calls.push([method,...copy(args)]);if(response){const custom=await response(method,args);if(custom!==undefined)return custom;}
  if(method==='exchange_preview'){
   const input=args[0];return {ok:true,preview:{id:'roi-preview-handle',mode:input.mode,kind:input.action,symbol:input.symbol,side:input.side||'long',reference:'100.1',stop:'99.12345',target:'102.98765',amount:'1',quantity:'.01',expires_ms:now+60_000,protection:input.protection_mode==='margin_roi_percent'?{mode:'margin_roi_percent',stop_pct:input.stop_pct,target_pct:input.target_pct,stop_gross_pnl:'-.01',target_gross_pnl:'.025',estimated_net_pnl_at_stop:'-.012',estimated_net_pnl_at_target:'.023',quote_currency:'USDT',estimated:true}:undefined}};
  }
  return {ok:true,message:'Имитация'};
 };
 const context={window:{},document,Date:Clock,console};vm.createContext(context);vm.runInContext(source,context);
 const desk=context.window.ExchangeDesk;desk.bind({api});const render=()=>desk.render(snapshot,'BTC');render();
 const submit=async()=>{nodes['exchange-order-form'].onsubmit({preventDefault(){}});await tick();};
 const protect=async()=>{nodes['exchange-protection-form'].onsubmit({preventDefault(){}});await tick();};
 return {nodes,presets,snapshot,calls,desk,render,submit,protect,count:method=>calls.filter(call=>call[0]===method).length};
}

for(const side of ['long','short']){
 test('percentage '+side+' sends margin fractions as declared percentages and no calculated prices',async()=>{
  const f=fixture({publicPrice:null});if(side==='short')f.nodes['exchange-short'].onclick();
  f.nodes['exchange-stop'].value='-1,25';f.nodes['exchange-target'].value='3.50';f.nodes['exchange-amount'].value='';await f.submit();
  const input=f.calls.find(call=>call[0]==='exchange_preview')[1];
  assert.deepEqual(input,{mode:'walt',action:'open',symbol:'BTC',side,amount:'',protection_mode:'margin_roi_percent',stop_pct:'1.25',target_pct:'3.50'});
  assert(!('stop' in input));assert(!('target' in input));assert.equal(f.count('exchange_confirm'),0);
 });
}

test('native percentage strings preserve small decimal precision for backend-only math',async()=>{
 const f=fixture();f.nodes['exchange-stop'].value='.000000000000000001';f.nodes['exchange-target'].value='1.234567890123456789';await f.submit();
 const input=f.calls.find(call=>call[0]==='exchange_preview')[1];assert.equal(input.stop_pct,'.000000000000000001');assert.equal(input.target_pct,'1.234567890123456789');
});

test('percent presets work without fresh public price and preserve the same ROI for SHORT',async()=>{
 const f=fixture({publicPrice:null});assert(f.presets.every(button=>!button.disabled));
 f.nodes['exchange-short'].onclick();f.presets[1].onclick();await tick();
 assert.equal(f.nodes['exchange-stop'].value,'1');assert.equal(f.nodes['exchange-target'].value,'2.5');
 await f.submit();const input=f.calls.find(call=>call[0]==='exchange_preview')[1];assert.equal(input.side,'short');assert.equal(input.stop_pct,'1');assert.equal(input.target_pct,'2.5');
});

test('price mode remains available and sends absolute prices without percentage metadata',async()=>{
 const f=fixture();f.nodes['exchange-protection-mode'].value='price';f.nodes['exchange-protection-mode'].onchange();await tick();
 f.nodes['exchange-stop'].value='98';f.nodes['exchange-target'].value='104';f.nodes['exchange-amount'].value='1';await f.submit();
 const input=f.calls.find(call=>call[0]==='exchange_preview')[1];assert.equal(input.stop,'98');assert.equal(input.target,'104');assert(!('stop_pct' in input));assert(!('protection_mode' in input));
 assert.match(f.nodes['exchange-stop-label'].textContent,/цена/);
});

test('percentage and price selector changes clear obsolete values and invalidate prepared preview',async()=>{
 const f=fixture();f.nodes['exchange-stop'].value='1';f.nodes['exchange-target'].value='2.5';await f.submit();
 f.nodes['exchange-protection-mode'].value='price';f.nodes['exchange-protection-mode'].onchange();await tick();
 assert.equal(f.nodes['exchange-stop'].value,'');assert.equal(f.nodes['exchange-target'].value,'');assert.equal(f.count('exchange_cancel'),1);
 f.nodes['exchange-review-ack'].checked=true;await f.nodes['exchange-review-confirm'].onclick();assert.equal(f.count('exchange_confirm'),0);
});

for(const field of ['stop','target']){
 test('percentage protection can change only '+field+' while omitting the other leg',async()=>{
  const f=fixture();await f.desk.reviewPosition('protect','BTC');
  f.nodes['exchange-protection-mode-select'].value='margin_roi_percent';f.nodes['exchange-protection-mode-select'].onchange();await tick();
  f.nodes['exchange-protection-'+field].value='2';await f.protect();
  const input=f.calls.find(call=>call[0]==='exchange_preview')[1];
  assert.equal(input.action,'protect');assert.equal(input.protection_mode,'margin_roi_percent');assert.equal(input[field+'_pct'],'2');
  assert(!((field==='stop'?'target':'stop')+'_pct' in input));assert(!('stop' in input));assert(!('target' in input));assert.equal(f.count('exchange_confirm'),0);
 });
}

test('existing price protection preserves a blank unchanged leg in preview DTO',async()=>{
 const f=fixture();await f.desk.reviewPosition('protect','BTC');assert.equal(f.nodes['exchange-protection-mode-select'].value,'price');
 f.nodes['exchange-protection-stop'].value='98.5';f.nodes['exchange-protection-target'].value='';await f.protect();
 const input=f.calls.find(call=>call[0]==='exchange_preview')[1];assert.deepEqual(input,{mode:'walt',action:'protect',symbol:'BTC',stop:'98.5',target:''});
});

test('empty protection change produces no preview and leaves an actionable error',async()=>{
 const f=fixture();await f.desk.reviewPosition('protect','BTC');f.nodes['exchange-protection-mode-select'].value='margin_roi_percent';f.nodes['exchange-protection-mode-select'].onchange();await tick();await f.protect();
 assert.equal(f.count('exchange_preview'),0);assert.match(f.nodes['exchange-protection-status'].textContent,/хотя бы один/);
});

test('review uses backend gross and net estimates with cost labels instead of frontend estimates',async()=>{
 const f=fixture();f.nodes['exchange-stop'].value='1';f.nodes['exchange-target'].value='2.5';await f.submit();const markup=f.nodes['exchange-review-content'].innerHTML;
 assert.match(markup,/До комиссий и funding/);assert.match(markup,/Убыток SL до издержек/);assert.match(markup,/после издержек, оценка/);assert.match(markup,/-0,012/);assert.match(markup,/0,023/);assert.match(markup,/Фактическое исполнение может отличаться/);
 assert.equal(f.count('exchange_confirm'),0);assert.equal(f.nodes['exchange-review-ack'].checked,false);
});

for(const bad of ['0','NaN','Infinity','1e-3','-2']){
 test('invalid target percentage '+bad+' does not create a request',async()=>{
  const f=fixture();f.nodes['exchange-stop'].value='1';f.nodes['exchange-target'].value=bad;await f.submit();assert.equal(f.count('exchange_preview'),0);assert.match(f.nodes['exchange-ticket-status'].textContent,/положительный процент/);
 });
}

test('real markup defaults both selectors to margin ROI and retains explicit price choices',()=>{
 for(const id of ['exchange-protection-mode','exchange-protection-mode-select']){
  const selector=html.match(new RegExp('<select id="'+id+'"[^>]*>([\\s\\S]*?)<\\/select>'))[1];
  assert.match(selector,/<option value="margin_roi_percent" selected>/);assert.match(selector,/<option value="price">/);
 }
});

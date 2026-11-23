'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const ui=path.join(__dirname,'../src/walt_breakout/ui');
const source=fs.readFileSync(path.join(ui,'product_ui.js'),'utf8');
const html=fs.readFileSync(path.join(ui,'index.html'),'utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const copy=value=>JSON.parse(JSON.stringify(value));

class Node {
 constructor(){this.textContent='';this.innerHTML='';this.value='';this.checked=false;this.disabled=false;this.hidden=false;this.attributes={};const values=new Set();this.classList={toggle:(name,yes)=>{if(yes)values.add(name);else values.delete(name);},contains:name=>values.has(name)};}
 setAttribute(name,value){this.attributes[name]=value;}
 replaceChildren(...children){this.children=children;}
}

function policy(revision=0,selected='low'){
 const profiles=['low','medium','high'].map((id,index)=>{
  const risk={per_trade_pct:['.005','.01','.02'][index],manual_per_trade_pct:['.005','.01','.02'][index],total_risk_pct:['.01','.02','.04'][index],daily_loss_pct:['.02','.04','.08'][index],max_drawdown_pct:['.05','.1','.2'][index],max_positions:[1,2,4][index],max_notional_pct:['.25','.4','.6'][index],capital_limit:'5',reserve_quote:'.5',max_entries_per_day:3,cooldown_seconds:1800,max_hold_minutes:60};
  return {id,name:id,risk,defaults:{...risk},customized:false};
 });
 return {profile_id:selected,revision,strategy_mode:'auto_adaptive',risk:{...profiles.find(row=>row.id===selected).risk},profiles,profile_customized:false};
}

function fixture({connected=true,trading=true,available='2',editable=true,response,transport=false,resumeAvailable=true,role='executor'}={}){
 const ids=[...html.matchAll(/id="([^"]+)"/g)].map(match=>match[1]);
 const nodes=Object.fromEntries(ids.map(id=>[id,new Node()]));
 for(const id of ['product-profile-modal','product-onboarding-modal','product-start-modal','product-operator-modal','product-pairing-details','product-transfer-review'])nodes[id].hidden=true;
 let now=1_800_000_000_000;class Clock extends Date{static now(){return now;}}
 let server=policy();let executor={auto_resume:false,role,resume_available:resumeAvailable,status:'stopped',revision:0};
 const wallet={connected,trading_scope:trading,available,currency:'USDT',account_ready:connected,running:false,secure_storage:{persistent_available:true}};
 const snapshot=()=>({trading_settings:{...copy(server),editable},bot:{running:!editable},live:{enabled:!editable,automatic:false,connection:{connected,trading_scope:trading},account:{available,currency:'USDT'}}});
 const calls=[];
 const api=async(method,...args)=>{
  calls.push([method,...copy(args)]);
  if(response){const custom=await response(method,args);if(custom!==undefined)return custom;}
  if(method==='risk_profiles')return {ok:true,result:copy(server)};
  if(method==='executor_settings')return {ok:true,result:copy(executor)};
  if(method==='onboarding_state')return {ok:true,result:{...wallet}};
  if(method==='select_risk_profile'){server=policy(server.revision+1,args[0]);return {ok:true,result:copy(server)};}
  if(method==='save_risk_profile'){
   server.revision++;const row=server.profiles.find(row=>row.id===args[0]);Object.assign(row.risk,args[1].risk);row.customized=true;
   if(server.profile_id===row.id)server.risk={...row.risk};return {ok:true,result:copy(server)};
  }
  if(method==='reset_risk_profile'){server=policy(server.revision+1,server.profile_id);return {ok:true,result:copy(server)};}
  if(method==='recover_risk_defaults'){server=policy(100);return {ok:true,result:copy(server)};}
  if(method==='save_executor_settings'){executor={...executor,...args[0],revision:executor.revision+1};return {ok:true,result:{...executor}};}
  if(method==='autobot_preview')return {ok:true,preview:{id:'preview-test-123456789',expires_ms:now+60_000,policy_revision:server.revision,policy:copy(server),account_binding:{currency:'USDT'},auto_resume:executor.auto_resume}};
  if(method==='start_autobot')return {ok:true,message:'Одобрено'};
  if(method==='paired_controllers')return {ok:true,result:[{id:'a'.repeat(32),label:'Свой ноутбук'},{id:'b'.repeat(32),label:'Запасной пульт'}]};
  if(method==='create_controller_pairing')return {ok:true,result:{origin:'https://executor.example.invalid:8765',fingerprint:'c'.repeat(64),code:'one-use-code-12345678901234567890',expires_ms:now+300000}};
  if(method==='prepare_executor_transfer')return {ok:true,preview:{id:'d'.repeat(32),message:'Этот исполнитель будет отключён.'}};
  if(method==='complete_executor_transfer'){executor={...executor,role:'retired',auto_resume:false};return {ok:true,message:'Исполнитель отключён'};}
  if(method==='recover_walt_operations')return {ok:true,result:{outcomes:[{outcome:'confirmed'},{outcome:'still_unknown'}]}};
  return {ok:true,message:'Выполнено'};
 };
 const context={window:transport?{BreakoutTransport:{call:api}}:{},document:{getElementById:id=>nodes[id]||null,createElement:()=>new Node(),activeElement:null},Date:Clock,console};
 vm.createContext(context);vm.runInContext(source,context);
 const product=context.window.ProductUI;product.bind(transport?{}:{api});product.render(snapshot());
 return {nodes,calls,product,ready:tick,count:name=>calls.filter(call=>call[0]===name).length,snapshot,advance:ms=>{now+=ms;},setPolicy:value=>{server=copy(value);}};
}

for(const [name,options] of [['disconnected',{connected:false,available:null}],['read only',{trading:false}],['armed',{editable:false}],['ready',{}]]){
 test('render is read only for '+name,async()=>{
  const f=fixture(options);await f.ready();for(let index=0;index<5;index++)f.product.render(f.snapshot());
  assert.equal(f.count('start_autobot'),0);assert.equal(f.count('autobot_preview'),0);assert.equal(f.count('save_executor_settings'),0);
  assert.equal(f.calls.filter(call=>/^(save_|select_|reset_|recover_)/.test(call[0])).length,0);
  assert.equal(f.nodes['product-risk-low'].disabled,options.editable===false);
  if(options.available===null)assert(!f.nodes['product-balance'].textContent.includes('5'));
 });
}

test('select profile submits exact ID and observed CAS revision without a start',async()=>{
 const f=fixture();await f.ready();await f.nodes['product-risk-high'].onclick();
 assert.deepEqual(f.calls.find(call=>call[0]==='select_risk_profile'),['select_risk_profile','high',0]);
 assert.equal(f.nodes['product-risk-high'].attributes['aria-pressed'],'true');assert.equal(f.count('start_autobot'),0);
});

test('profile editor converts percent and minutes to native fractions and seconds',async()=>{
 const f=fixture();await f.ready();f.nodes['product-profile-edit'].onclick();
 assert.equal(f.nodes['product-field-per_trade_pct'].value,'0.5');assert.equal(f.nodes['product-field-cooldown_seconds'].value,'30');
 f.nodes['product-field-per_trade_pct'].value='0,75';f.nodes['product-field-cooldown_seconds'].value='15';
 await f.nodes['product-profile-save'].onclick();const call=f.calls.find(call=>call[0]==='save_risk_profile');
 assert.equal(call[1],'low');assert.equal(call[2].risk.per_trade_pct,'0.0075');assert.equal(call[2].risk.cooldown_seconds,900);assert.equal(call[3],0);
 assert.equal(f.nodes['product-profile-modal'].hidden,true);assert.equal(f.count('start_autobot'),0);
});

test('invalid cross field risk stays in editor without writing',async()=>{
 const f=fixture();await f.ready();f.nodes['product-profile-edit'].onclick();f.nodes['product-field-per_trade_pct'].value='2';
 await f.nodes['product-profile-save'].onclick();assert.equal(f.count('save_risk_profile'),0);assert.match(f.nodes['product-editor-status'].textContent,/общий риск/);
});

test('profile reset has a separate confirmation and keeps captured identity and revision',async()=>{
 const f=fixture();await f.ready();f.nodes['product-profile-edit'].onclick();f.nodes['product-profile-reset'].onclick();
 assert.equal(f.count('reset_risk_profile'),0);assert.equal(f.nodes['product-reset-check'].hidden,false);
 await f.nodes['product-reset-confirm'].onclick();assert.deepEqual(f.calls.find(call=>call[0]==='reset_risk_profile'),['reset_risk_profile','low',0]);
 assert.equal(f.count('start_autobot'),0);
});

test('slow save permits one write and does not retry an uncertain response',async()=>{
 let release;const f=fixture({response:method=>method==='save_risk_profile'?new Promise(resolve=>{release=resolve;}):undefined});await f.ready();f.nodes['product-profile-edit'].onclick();
 const pending=f.nodes['product-profile-save'].onclick();await tick();await f.nodes['product-profile-save'].onclick();assert.equal(f.count('save_risk_profile'),1);
 release({ok:false,message:'Обновите версию профиля'});await pending;assert.match(f.nodes['product-editor-status'].textContent,/версию/);assert.equal(f.count('save_risk_profile'),1);
});

test('changed policy disables stale editor and invalidates a pending launch preview',async()=>{
 const f=fixture();await f.ready();f.nodes['product-profile-edit'].onclick();f.setPolicy(policy(2));f.product.render(f.snapshot());
 assert.equal(f.nodes['product-profile-save'].disabled,true);await f.nodes['product-profile-save'].onclick();assert.equal(f.count('save_risk_profile'),0);
 await f.product.startAutobot();assert.equal(f.nodes['product-start-modal'].hidden,false);
 f.setPolicy(policy(3));f.product.render(f.snapshot());assert.equal(f.nodes['product-start-modal'].hidden,true);
 f.nodes['product-start-ack'].checked=true;await f.nodes['product-start-confirm'].onclick();assert.equal(f.count('start_autobot'),0);
});

test('first start requests preview, then requires explicit acknowledgement before one start call',async()=>{
 const f=fixture();await f.ready();await f.product.startAutobot();
 assert.equal(f.count('autobot_preview'),1);assert.equal(f.count('start_autobot'),0);assert.equal(f.nodes['product-start-confirm'].disabled,true);
 assert.match(f.nodes['product-start-policy'].textContent,/0,5%/);assert.match(f.nodes['product-start-policy'].textContent,/5 USDT/);
 f.nodes['product-start-ack'].checked=true;f.nodes['product-start-ack'].onchange();assert.equal(f.nodes['product-start-confirm'].disabled,false);
 await f.nodes['product-start-confirm'].onclick();await f.nodes['product-start-confirm'].onclick();
 assert.deepEqual(f.calls.find(call=>call[0]==='start_autobot'),['start_autobot','preview-test-123456789']);assert.equal(f.count('start_autobot'),1);
});

test('expired preview and cancellation cannot invoke start',async()=>{
 const f=fixture();await f.ready();await f.product.startAutobot();f.nodes['product-start-ack'].checked=true;f.advance(60_001);f.product.render(f.snapshot());
 await f.nodes['product-start-confirm'].onclick();assert.equal(f.count('start_autobot'),0);assert.match(f.nodes['product-start-expiry'].textContent,/устарел/);
 f.nodes['product-start-cancel'].onclick();assert.equal(f.nodes['product-start-modal'].hidden,true);
});

test('duplicate first clicks do not produce concurrent previews while read requests are pending',async()=>{
 let release;let delay=false;const f=fixture({response:method=>delay&&method==='risk_profiles'?new Promise(resolve=>{release=resolve;}):undefined});await f.ready();delay=true;
 const pending=f.product.startAutobot();await tick();await f.product.startAutobot();release({ok:true,result:policy()});await pending;
 assert.equal(f.count('autobot_preview'),1);assert.equal(f.count('start_autobot'),0);
});

test('disconnected start opens onboarding without authorizing or preparing an order',async()=>{
 const f=fixture({connected:false,available:null});await f.ready();await f.product.startAutobot();
 assert.equal(f.nodes['product-onboarding-modal'].hidden,false);assert.equal(f.count('exchange_connect'),0);assert.equal(f.count('autobot_preview'),0);assert.equal(f.count('start_autobot'),0);
 await f.nodes['product-connect'].onclick();assert.equal(f.count('exchange_connect'),1);assert.equal(f.count('start_autobot'),0);
});

test('corruption remains blocked until explicit recovery checkbox and fingerprint confirmation',async()=>{
 const fingerprint='f'.repeat(64);const f=fixture({response:method=>method==='risk_profiles'?{ok:true,result:{policy_valid:false,policy_error:'Настройки повреждены',recovery_fingerprint:fingerprint}}:undefined});await f.ready();
 assert.equal(f.nodes['product-risk-high'].disabled,true);assert.equal(f.nodes['product-recovery'].hidden,false);
 await f.nodes['product-recovery-confirm'].onclick();assert.equal(f.count('recover_risk_defaults'),0);
 f.nodes['product-recovery-ack'].checked=true;f.nodes['product-recovery-ack'].onchange();await f.nodes['product-recovery-confirm'].onclick();
 assert.deepEqual(f.calls.find(call=>call[0]==='recover_risk_defaults'),['recover_risk_defaults',fingerprint]);assert.equal(f.count('start_autobot'),0);
});

test('unavailable secure resume is off and cannot silently enable persistence',async()=>{
 const f=fixture({resumeAvailable:false});await f.ready();assert.equal(f.nodes['product-auto-resume'].checked,false);assert.equal(f.nodes['product-auto-resume'].disabled,true);
 await f.product.startAutobot();assert.equal(f.count('save_executor_settings'),0);assert.equal(f.count('start_autobot'),0);
});

test('capital remains dirty across render and requires explicit saving before a start preview',async()=>{
 const f=fixture();await f.ready();f.nodes['product-capital'].value='2';f.nodes['product-capital'].oninput();f.product.render(f.snapshot());assert.equal(f.nodes['product-capital'].value,'2');
 await f.product.startAutobot();assert.equal(f.count('autobot_preview'),0);assert.match(f.nodes['product-status'].textContent,/сохраните/);
 await f.nodes['product-capital-save'].onclick();const call=f.calls.find(call=>call[0]==='save_risk_profile');assert.deepEqual(call.slice(1),['low',{risk:{capital_limit:'2'}},0]);
});

test('module uses the new transport when no API callback is supplied and never renders raw HTML',async()=>{
 const f=fixture({transport:true});await f.ready();assert.equal(f.count('risk_profiles'),1);assert(!source.includes('innerHTML'));assert(!source.includes('pywebview'));
});

test('transport or HTML response failure never masquerades as corrupt risk settings',async()=>{
 const f=fixture({response:method=>{if(method==='risk_profiles')throw new Error('Сервер приложения недоступен. Закройте окно и запустите Breakout Desk заново.');}});await f.ready();
 assert.equal(f.nodes['product-recovery'].hidden,true);assert.equal(f.nodes['product-risk-high'].disabled,true);
 assert.match(f.nodes['product-status'].textContent,/Сервер приложения недоступен/);assert.equal(f.count('recover_risk_defaults'),0);
 await f.product.startAutobot();assert.equal(f.count('autobot_preview'),0);assert.equal(f.count('start_autobot'),0);
});

test('ordinary API errors without explicit policy_valid false do not offer factory recovery',async()=>{
 const f=fixture({response:method=>method==='risk_profiles'?{ok:false,message:'Метод сервера временно недоступен'}:undefined});await f.ready();
 assert.equal(f.nodes['product-recovery'].hidden,true);assert.match(f.nodes['product-status'].textContent,/сервера/);
 assert.equal(f.count('recover_risk_defaults'),0);
});

test('Walt connection progress is visible inside onboarding and repeated clicks cannot duplicate the request',async()=>{
 let release;const f=fixture({connected:false,available:null,response:method=>method==='exchange_connect'?new Promise(resolve=>{release=resolve;}):undefined});await f.ready();await f.nodes['product-onboarding-open'].onclick();
 const pending=f.nodes['product-connect'].onclick();await tick();
 assert.equal(f.nodes['product-onboarding-modal'].hidden,false);assert.match(f.nodes['product-onboarding-message'].textContent,/Подключаем Walt/);assert.equal(f.nodes['product-connect'].disabled,true);assert.equal(f.nodes['product-funding'].disabled,true);
 f.product.render(f.snapshot());assert.match(f.nodes['product-onboarding-message'].textContent,/Подключаем Walt/);await f.nodes['product-connect'].onclick();assert.equal(f.count('exchange_connect'),1);
 release({ok:true,message:'Завершите авторизацию Walt в браузере.'});await pending;assert.match(f.nodes['product-onboarding-message'].textContent,/авторизацию Walt/);assert.equal(f.count('start_autobot'),0);
});

test('Walt error stays inside onboarding across unchanged polls and yields to the current connection message',async()=>{
 const f=fixture({connected:false,available:null,response:method=>method==='exchange_connect'?{ok:false,message:'Подключение Walt отклонено: LocalProtocolError'}:undefined});await f.ready();await f.nodes['product-onboarding-open'].onclick();await f.nodes['product-connect'].onclick();
 assert.match(f.nodes['product-onboarding-message'].textContent,/LocalProtocolError/);f.product.render(f.snapshot());assert.match(f.nodes['product-onboarding-message'].textContent,/LocalProtocolError/);
 const current=f.snapshot();current.live.connection.status='error';current.live.connection.message='Walt: свежая ошибка endpoint_timeout';f.product.render(current);
 assert.equal(f.nodes['product-onboarding-message'].textContent,'Walt: свежая ошибка endpoint_timeout');assert.equal(f.count('exchange_connect'),1);assert.equal(f.count('start_autobot'),0);
});

test('transport rejection is displayed in the open Walt onboarding without retry or trading',async()=>{
 const f=fixture({connected:false,response:method=>{if(method==='exchange_connect')throw new Error('Сеанс API отклонён (HTTP 403)');}});await f.ready();await f.nodes['product-onboarding-open'].onclick();await f.nodes['product-connect'].onclick();
 assert.match(f.nodes['product-onboarding-message'].textContent,/HTTP 403/);assert.equal(f.nodes['product-onboarding-modal'].hidden,false);assert.equal(f.count('exchange_connect'),1);assert.equal(f.count('autobot_preview'),0);assert.equal(f.count('start_autobot'),0);
});

test('operator modal reads devices without pairing, retiring or sending any order',async()=>{
 const f=fixture();await f.ready();assert.equal(f.count('paired_controllers'),0);await f.nodes['product-operator-open'].onclick();
 for(let index=0;index<3;index++)f.product.render(f.snapshot());
 assert.equal(f.nodes['product-operator-modal'].hidden,false);assert.equal(f.count('paired_controllers'),1);
 for(const method of ['create_controller_pairing','revoke_controller','prepare_executor_transfer','complete_executor_transfer','exchange_preview','exchange_confirm','start_autobot'])assert.equal(f.count(method),0,method);
 assert.equal(f.nodes['product-pairing-create'].disabled,false);
});

test('one use pairing is explicit, shows verified HTTPS parameters and clears code on closing',async()=>{
 const f=fixture();await f.ready();await f.nodes['product-operator-open'].onclick();await f.nodes['product-pairing-create'].onclick();
 assert.equal(f.count('create_controller_pairing'),1);assert.equal(f.nodes['product-pairing-details'].hidden,false);
 assert.equal(f.nodes['product-pairing-origin'].value,'https://executor.example.invalid:8765');assert.equal(f.nodes['product-pairing-fingerprint'].value,'c'.repeat(64));assert.match(f.nodes['product-pairing-expiry'].textContent,/повторное использование невозможно/);
 f.nodes['product-operator-close'].onclick();assert.equal(f.nodes['product-pairing-code'].value,'');assert.equal(f.nodes['product-pairing-details'].hidden,true);
 assert.equal(f.count('complete_executor_transfer'),0);
});

test('pairing expires locally and invalid HTTPS details never show an unverified code',async()=>{
 let invalid=false;const f=fixture({response:method=>invalid&&method==='create_controller_pairing'?{ok:true,result:{origin:'http://executor.example.invalid',fingerprint:'c'.repeat(64),code:'secret-not-for-display',expires_ms:1_800_000_400_000}}:undefined});
 await f.ready();await f.nodes['product-operator-open'].onclick();await f.nodes['product-pairing-create'].onclick();f.advance(300001);f.product.render(f.snapshot());
 assert.equal(f.nodes['product-pairing-code'].value,'');assert.equal(f.nodes['product-pairing-details'].hidden,true);
 invalid=true;await f.nodes['product-pairing-create'].onclick();assert.equal(f.nodes['product-pairing-code'].value,'');assert.match(f.nodes['product-operator-status'].textContent,/проверенные параметры/);
 assert(!f.nodes['product-operator-status'].textContent.includes('secret-not-for-display'));
});

test('non HTTPS executor and remote local-only rejection are displayed as unavailable with no pairing attempt',async()=>{
 const f=fixture({response:method=>method==='paired_controllers'?{ok:false,message:'Действие доступно только на исполнителе'}:undefined});await f.ready();await f.nodes['product-operator-open'].onclick();
 assert.equal(f.nodes['product-pairing-create'].disabled,true);assert.match(f.nodes['product-operator-status'].textContent,/локальный интерфейс HTTPS/);
 await f.nodes['product-pairing-create'].onclick();assert.equal(f.count('create_controller_pairing'),0);assert.equal(f.nodes['product-recovery'].hidden,true);
});

test('controller role cannot mutate local device trust or retire an executor',async()=>{
 const f=fixture({role:'controller'});await f.ready();await f.nodes['product-operator-open'].onclick();
 assert.equal(f.nodes['product-operator-role'].textContent,'Пульт управления');assert.equal(f.nodes['product-pairing-create'].disabled,true);assert.equal(f.nodes['product-transfer-prepare'].disabled,true);
 await f.nodes['product-pairing-create'].onclick();await f.nodes['product-transfer-prepare'].onclick();
 assert.equal(f.count('create_controller_pairing'),0);assert.equal(f.count('prepare_executor_transfer'),0);
});

test('revoke is bound to explicitly selected device and acknowledgement is reset on selection change',async()=>{
 const f=fixture();await f.ready();await f.nodes['product-operator-open'].onclick();
 const select=f.nodes['product-controller-select'],ack=f.nodes['product-controller-revoke-ack'];
 select.value='a'.repeat(32);select.onchange();await f.nodes['product-controller-revoke'].onclick();assert.equal(f.count('revoke_controller'),0);
 ack.checked=true;ack.onchange();select.value='b'.repeat(32);select.onchange();assert.equal(ack.checked,false);
 ack.checked=true;ack.onchange();await f.nodes['product-controller-revoke'].onclick();
 assert.deepEqual(f.calls.find(call=>call[0]==='revoke_controller'),['revoke_controller','b'.repeat(32)]);assert.equal(f.count('stop_autobot'),0);assert.equal(ack.checked,false);
});

test('transfer first verifies, then requires acknowledgement and consumes preview on one explicit completion',async()=>{
 const f=fixture();await f.ready();await f.nodes['product-operator-open'].onclick();await f.nodes['product-transfer-prepare'].onclick();
 assert.equal(f.count('prepare_executor_transfer'),1);assert.equal(f.nodes['product-transfer-review'].hidden,false);assert.equal(f.nodes['product-transfer-confirm'].disabled,true);
 await f.nodes['product-transfer-confirm'].onclick();assert.equal(f.count('complete_executor_transfer'),0);
 f.nodes['product-transfer-ack'].checked=true;f.nodes['product-transfer-ack'].onchange();await f.nodes['product-transfer-confirm'].onclick();await f.nodes['product-transfer-confirm'].onclick();
 assert.deepEqual(f.calls.find(call=>call[0]==='complete_executor_transfer'),['complete_executor_transfer','d'.repeat(32)]);assert.equal(f.count('complete_executor_transfer'),1);
 assert.equal(f.nodes['product-transfer-review'].hidden,true);assert.equal(f.nodes['product-operator-role'].textContent,'Исполнитель отключён');assert.equal(f.count('start_autobot'),0);
});

test('expired, cancelled, or running transfer cannot complete',async()=>{
 const f=fixture();await f.ready();await f.nodes['product-operator-open'].onclick();await f.nodes['product-transfer-prepare'].onclick();f.nodes['product-transfer-ack'].checked=true;
 f.advance(90001);await f.nodes['product-transfer-confirm'].onclick();assert.equal(f.count('complete_executor_transfer'),0);
 f.nodes['product-transfer-cancel'].onclick();assert.equal(f.nodes['product-transfer-review'].hidden,true);
 const running=fixture({editable:false});await running.ready();await running.nodes['product-operator-open'].onclick();await running.nodes['product-transfer-prepare'].onclick();assert.equal(running.count('prepare_executor_transfer'),0);
});

test('uncertain retire response is not retried and requires a new explicit verification',async()=>{
 const f=fixture({response:method=>{if(method==='complete_executor_transfer')throw new Error('Связь потеряна; проверьте исполнителя');}});await f.ready();await f.nodes['product-operator-open'].onclick();await f.nodes['product-transfer-prepare'].onclick();
 f.nodes['product-transfer-ack'].checked=true;await f.nodes['product-transfer-confirm'].onclick();f.nodes['product-transfer-ack'].checked=true;await f.nodes['product-transfer-confirm'].onclick();
 assert.equal(f.count('complete_executor_transfer'),1);assert.equal(f.nodes['product-transfer-review'].hidden,true);assert.match(f.nodes['product-operator-status'].textContent,/Связь потеряна/);
});

test('explicit operation recovery shows only outcome counts and never creates an order',async()=>{
 const f=fixture({response:method=>method==='recover_walt_operations'?{ok:true,result:{outcomes:[{outcome:'confirmed',message:'secret-payload'},{outcome:'rejected'},{outcome:'still_unknown'}],raw_token:'secret-payload'}}:undefined});
 await f.ready();await f.nodes['product-operator-open'].onclick();assert.equal(f.count('recover_walt_operations'),0);await f.nodes['product-operator-recover'].onclick();
 assert.equal(f.count('recover_walt_operations'),1);assert.match(f.nodes['product-operator-status'].textContent,/подтверждено 1, отклонено 1, без подтверждения 1/);assert(!f.nodes['product-operator-status'].textContent.includes('secret-payload'));
 assert.equal(f.count('exchange_preview'),0);assert.equal(f.count('exchange_confirm'),0);assert.equal(f.count('start_autobot'),0);
});

test('pending pairing cannot be duplicated and a response after modal close exposes no code',async()=>{
 let release;const f=fixture({response:method=>method==='create_controller_pairing'?new Promise(resolve=>{release=resolve;}):undefined});await f.ready();await f.nodes['product-operator-open'].onclick();
 const pending=f.nodes['product-pairing-create'].onclick();await tick();await f.nodes['product-pairing-create'].onclick();assert.equal(f.count('create_controller_pairing'),1);
 f.nodes['product-operator-close'].onclick();release({ok:true,result:{origin:'https://executor.example.invalid',fingerprint:'a'.repeat(64),code:'never-display-this-pending-code',expires_ms:1_800_000_300_000}});await pending;
 assert.equal(f.nodes['product-pairing-code'].value,'');assert.equal(f.nodes['product-pairing-details'].hidden,true);
});

test('all product markup, ROI selectors and script order are present without emoji',()=>{
 for(const match of source.matchAll(/\$\('([^']+)'\)/g))assert(html.includes('id="'+match[1]+'"'),match[1]);
 for(const id of ['exchange-protection-mode','exchange-stop-label','exchange-target-label','exchange-protection-mode-select','exchange-protection-stop-label','exchange-protection-target-label'])assert(html.includes('id="'+id+'"'),id);
 const scripts=[...html.matchAll(/<script src="([^"]+)"/g)].map(match=>match[1]);assert.equal(scripts[0],'transport.js');assert(scripts.indexOf('product_ui.js')<scripts.indexOf('app.js'));
 assert(!/\p{Extended_Pictographic}/u.test(source));
});

'use strict';
const assert=require('node:assert/strict');
const test=require('node:test');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const ui=path.join(__dirname,'../src/walt_breakout/ui');
const source=fs.readFileSync(path.join(ui,'strategy_picker.js'),'utf8');
const html=fs.readFileSync(path.join(ui,'index.html'),'utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));

class Node {
 constructor(){this.textContent='';this.innerHTML='';this.value='';this.disabled=false;this.hidden=false;const entries=new Set();this.classList={toggle(name,yes){if(yes)entries.add(name);else entries.delete(name);},remove(name){entries.delete(name)},contains:name=>entries.has(name)};}
}

const items=[
 {id:'breakout',name:'Подтверждённый пробой',category:'breakout',description:'Два закрытия и объём.',entry_rules:['Два закрытия за уровнем','Объём выше среднего'],exit_rules:['SL и TP','Ограничение времени'],recommended_timeframe:'1m / 5m'},
 {id:'ema_cross',name:'Пересечение EMA',category:'trend',description:'Быстрая EMA пересекает медленную.',entry_rules:['Пересечение на закрытой свече'],exit_rules:['SL / TP'],recommended_timeframe:'5m'},
 {id:'range_reversal',name:'Возврат от границы',category:'range',description:'Подтверждённый диапазон.',entry_rules:['Отбой у границы'],exit_rules:['Противоположная граница']},
 {id:'adaptive',name:'Адаптивный выбор',category:'adaptive',description:'Выбор подходящего сценария.',entry_rules:['Оценка режима'],exit_rules:['Ограничение риска']},
];
const defaults={lookback:20,atr_period:14,ema_fast:9,ema_slow:21,volume_multiplier:'1.5',buffer_atr:'.1',stop_atr:'1.5',reward_risk:'2.5',min_atr_pct:'.001',max_atr_pct:'.05',min_body_fraction:'.5'};
const parameterResult=(mode='breakout',revision=0,parameters=defaults,editable=true)=>({ok:true,result:{mode,revision,parameters:{...parameters},defaults:{...defaults},editable,overridden:revision>0}});
async function openParameters(f){f.nodes['strategy-parameters-details'].open=true;f.nodes['strategy-parameters-details'].ontoggle();await tick();}

function fixture({editable=true,response}={}){
 const ids=[...html.matchAll(/id="([^"]+)"/g)].map(match=>match[1]);const nodes=Object.fromEntries(ids.map(id=>[id,new Node()]));
 nodes['execution-mode'].value='walt';nodes['policy-strategy'].value='breakout';
 let now=1_800_000_000_000;class Clock extends Date{static now(){return now;}}
 const calls=[],snapshot={trading_settings:{editable,strategy_mode:'breakout',active_strategy_mode:'breakout'},live:{strategy_mode:'breakout'},bot:{running:!editable}};
 const api=async(method,...args)=>{
  calls.push([method,...args]);if(response){const result=await response(method,args);if(result!==undefined)return result;}
  if(method==='get_strategies')return {ok:true,items:structuredClone(items)};
  if(method==='save_policy')return {ok:true,trading_settings:{...snapshot.trading_settings,strategy_mode:args[0].strategy_mode,active_strategy_mode:args[0].strategy_mode},message:'Сохранено'};
  return {ok:true,message:'Остановка запрошена'};
 };
 const context={window:{},document:{getElementById:id=>nodes[id]||null},Date:Clock,console};vm.createContext(context);vm.runInContext(source,context);
 const picker=context.window.StrategyPicker;
 picker.bind({api});picker.render(snapshot);
 return {nodes,calls,snapshot,picker,ready:tick,advance:ms=>{now+=ms;},count:method=>calls.filter(call=>call[0]===method).length};
}

test('catalogue is loaded read-only and many strategies populate both selectors with grouped rules',async()=>{
 const f=fixture();await f.ready();
 assert.equal(f.count('get_strategies'),1);assert.equal(f.count('save_policy'),0);assert.equal(f.count('start_autobot'),0);
 assert.equal(f.nodes['strategy-picker-count'].textContent,'4');assert.match(f.nodes['strategy-picker-select'].innerHTML,/ema_cross/);assert.match(f.nodes['policy-strategy'].innerHTML,/Пересечение EMA/);
 assert.equal(f.nodes['strategy-picker-select'].value,'breakout');assert.equal(f.nodes['strategy-picker-select'].disabled,false);
 assert.match(f.nodes['strategy-picker-rules'].innerHTML,/Два закрытия/);assert.match(f.nodes['strategy-picker-timeframe'].textContent,/1m/);
 assert.equal(f.picker.getName('ema_cross'),'Пересечение EMA');assert.equal(f.picker.names().adaptive,'Адаптивный выбор');
});

test('choosing a strategy is not a save or a launch and survives ordinary polling',async()=>{
 const f=fixture();await f.ready();f.nodes['strategy-picker-select'].value='ema_cross';f.nodes['strategy-picker-select'].onchange();
 assert.equal(f.count('save_policy'),0);assert.equal(f.count('start_bot'),0);assert.match(f.nodes['strategy-picker-description'].textContent,/Быстрая EMA/);
 f.picker.render(f.snapshot);assert.equal(f.nodes['strategy-picker-select'].value,'ema_cross');assert.match(f.nodes['strategy-picker-active'].textContent,/Подтверждённый пробой/);
 await f.nodes['strategy-picker-save'].onclick();assert.equal(f.count('save_policy'),1);
 assert.equal(f.calls.find(call=>call[0]==='save_policy')[1].strategy_mode,'ema_cross');assert.equal(f.count('start_autobot'),0);assert.match(f.nodes['strategy-picker-status'].textContent,/отдельно/);
});

test('running algorithm stays readonly and Stop is explicit without optimistic permission changes',async()=>{
 const f=fixture({editable:false});await f.ready();assert.equal(f.nodes['strategy-picker-select'].disabled,true);assert.equal(f.nodes['strategy-picker-save'].disabled,true);assert.equal(f.nodes['strategy-picker-stop'].hidden,false);
 f.nodes['strategy-picker-select'].value='adaptive';await f.nodes['strategy-picker-save'].onclick();assert.equal(f.count('save_policy'),0);
 await f.nodes['strategy-picker-stop'].onclick();assert.equal(f.count('stop_autobot'),1);assert.equal(f.nodes['strategy-picker-select'].disabled,true);
 f.snapshot.trading_settings.editable=true;f.picker.render(f.snapshot);assert.equal(f.nodes['strategy-picker-select'].disabled,false);assert.equal(f.nodes['strategy-picker-stop'].hidden,true);assert.equal(f.count('start_autobot'),0);
});

test('new running state clears an unsaved stale choice instead of later applying it',async()=>{
 const f=fixture();await f.ready();f.nodes['strategy-picker-select'].value='ema_cross';f.nodes['strategy-picker-select'].onchange();f.snapshot.trading_settings.editable=false;f.picker.render(f.snapshot);
 assert.equal(f.nodes['strategy-picker-select'].value,'breakout');assert.equal(f.count('save_policy'),0);assert.equal(f.nodes['strategy-picker-save'].disabled,true);
});

test('unknown modes and invalid catalogue rows cannot be saved',async()=>{
 const f=fixture();await f.ready();f.nodes['strategy-picker-select'].value='unknown';await f.nodes['strategy-picker-save'].onclick();assert.equal(f.count('save_policy'),0);assert.match(f.nodes['strategy-picker-status'].textContent,/доступную/);
 const invalid=fixture({response:method=>method==='get_strategies'?{ok:true,items:[{id:'../execute',name:'Unknown'}]}:undefined});await invalid.ready();assert.equal(invalid.nodes['strategy-picker-save'].disabled,true);assert.match(invalid.nodes['strategy-picker-status'].textContent,/некорректную/);
 const duplicate=fixture({response:method=>method==='get_strategies'?{ok:true,items:[items[0],items[0]]}:undefined});await duplicate.ready();assert.equal(duplicate.nodes['strategy-picker-select'].disabled,true);
});

test('failed catalogue request can be retried without trading actions',async()=>{
 let fail=true;const f=fixture({response:method=>method==='get_strategies'&&fail?{ok:false}:undefined});await f.ready();assert.equal(f.nodes['strategy-picker-select'].disabled,true);assert.match(f.nodes['strategy-picker-status'].textContent,/Не удалось/);
 fail=false;await f.nodes['strategy-picker-reload'].onclick();assert.equal(f.count('get_strategies'),2);assert.equal(f.nodes['strategy-picker-select'].disabled,false);assert.equal(f.count('save_policy'),0);
});

test('slow save rejects a second click and never retries an ambiguous result',async()=>{
 let release;const f=fixture({response:method=>method==='save_policy'?new Promise(resolve=>{release=resolve;}):undefined});await f.ready();f.nodes['strategy-picker-select'].value='adaptive';f.nodes['strategy-picker-select'].onchange();
 const pending=f.nodes['strategy-picker-save'].onclick();await tick();assert.equal(f.nodes['strategy-picker-select'].disabled,true);await f.nodes['strategy-picker-save'].onclick();assert.equal(f.count('save_policy'),1);
 release({ok:false,message:'Алгоритм уже запущен'});await pending;assert.match(f.nodes['strategy-picker-status'].textContent,/уже запущен/);assert.equal(f.count('save_policy'),1);assert.equal(f.count('start_autobot'),0);
});

test('Walt fixed Pro data source does not masquerade as the strategy selector',async()=>{
 const f=fixture();await f.ready();f.picker.render(f.snapshot);
 assert.equal(f.nodes['paper-profile-settings'].hidden,true);assert.equal(f.nodes['walt-source-profile'].hidden,false);assert.equal(f.nodes['strategy-picker-select'].disabled,false);
 f.nodes['execution-mode'].value='paper';f.picker.render(f.snapshot);assert.equal(f.nodes['paper-profile-settings'].hidden,false);assert.equal(f.nodes['walt-source-profile'].hidden,true);
});

test('catalogue labels and rules are safely displayed and public catalogue results are copied',async()=>{
 const attack={...items[0],name:'<img src=x onerror=alert(1)>',entry_rules:['<script>not executable</script>']};
 const f=fixture({response:method=>method==='get_strategies'?{ok:true,items:[attack]}:undefined});await f.ready();
 assert.match(f.nodes['strategy-picker-select'].innerHTML,/&lt;img/);assert(!f.nodes['strategy-picker-select'].innerHTML.includes('<img'));
 assert.match(f.nodes['strategy-picker-rules'].innerHTML,/&lt;script/);assert(!f.nodes['strategy-picker-rules'].innerHTML.includes('<script>'));
 const catalog=f.picker.catalog();catalog[0].entry_rules.push('mutation');assert.equal(f.picker.catalog()[0].entry_rules.length,1);
});

test('picker markup has all fixed DOM references and preserves existing profile IDs without emojis',()=>{
 const ids=[...source.matchAll(/\$\('([^']+)'\)/g)].map(match=>match[1]);for(const id of ids)assert(html.includes('id="'+id+'"'),id);
 assert(html.includes('id="profile-select"'));assert(html.includes('id="profile-description"'));assert(html.includes('Торговая стратегия'));
 assert(!/\p{Extended_Pictographic}/u.test(source));assert.match(html,/<script src="strategy_picker\.js"><\/script>/);
});

test('parameters load only on explicit expansion with native fractions displayed as percents',async()=>{
 const f=fixture({response:(method,args)=>method==='strategy_parameters'?parameterResult(args[0]):undefined});await f.ready();
 assert.equal(f.count('strategy_parameters'),0);await openParameters(f);
 assert.equal(f.count('strategy_parameters'),1);assert.equal(f.nodes['strategy-param-min-atr'].value,'0.1');assert.equal(f.nodes['strategy-param-body'].value,'50');
 assert.equal(f.nodes['strategy-parameters-save'].disabled,false);assert.equal(f.count('save_strategy_parameters'),0);assert.equal(f.count('start_autobot'),0);
});

test('parameter save sends mode, CAS revision and normalized decimals without changing the chosen strategy',async()=>{
 const f=fixture({response:(method,args)=>method==='strategy_parameters'?parameterResult(args[0],4):method==='save_strategy_parameters'?parameterResult(args[0],5,args[1]):undefined});await f.ready();await openParameters(f);
 f.nodes['strategy-param-min-atr'].value='0,25';f.nodes['strategy-param-min-atr'].oninput();
 f.nodes['strategy-param-lookback'].value='32';await f.nodes['strategy-parameters-save'].onclick();
 const call=f.calls.find(item=>item[0]==='save_strategy_parameters');assert.equal(call[1],'breakout');assert.equal(call[2].lookback,32);assert.equal(call[2].min_atr_pct,'0.0025');assert.equal(call[3],4);
 assert.match(f.nodes['strategy-parameters-revision'].textContent,/Версия 5/);assert.equal(f.count('save_policy'),0);assert.equal(f.count('start_autobot'),0);
});

test('invalid periods, empty fields and reversed ATR bounds stop a parameter write',async()=>{
 const f=fixture({response:(method,args)=>method==='strategy_parameters'?parameterResult(args[0]):undefined});await f.ready();await openParameters(f);
 f.nodes['strategy-param-ema-fast'].value='22';f.nodes['strategy-param-ema-fast'].oninput();await f.nodes['strategy-parameters-save'].onclick();assert.match(f.nodes['strategy-parameters-status'].textContent,/быстрой EMA/);
 f.nodes['strategy-param-ema-fast'].value='9';f.nodes['strategy-param-lookback'].value='';await f.nodes['strategy-parameters-save'].onclick();assert.match(f.nodes['strategy-parameters-status'].textContent,/Окно диапазона/);
 f.nodes['strategy-param-lookback'].value='20';f.nodes['strategy-param-min-atr'].value='8';f.nodes['strategy-param-max-atr'].value='5';await f.nodes['strategy-parameters-save'].onclick();assert.match(f.nodes['strategy-parameters-status'].textContent,/Минимальный ATR/);
 assert.equal(f.count('save_strategy_parameters'),0);
});

test('conflicted or ambiguous parameter writes require a fresh read before another write',async()=>{
 const f=fixture({response:(method,args)=>method==='strategy_parameters'?parameterResult(args[0],7):method==='save_strategy_parameters'?{ok:false,message:'Версия изменилась'}:undefined});await f.ready();await openParameters(f);
 await f.nodes['strategy-parameters-save'].onclick();assert.match(f.nodes['strategy-parameters-status'].textContent,/Обновите параметры/);assert.equal(f.nodes['strategy-parameters-save'].disabled,true);
 await f.nodes['strategy-parameters-save'].onclick();assert.equal(f.count('save_strategy_parameters'),1);
 await f.nodes['strategy-parameters-reload'].onclick();assert.equal(f.nodes['strategy-parameters-save'].disabled,false);assert.equal(f.count('strategy_parameters'),2);
});

test('reset has its own explicit action and revision and never starts trading',async()=>{
 const f=fixture({response:(method,args)=>method==='strategy_parameters'?parameterResult(args[0],3):method==='reset_strategy_parameters'?parameterResult(args[0],4):undefined});await f.ready();await openParameters(f);await f.nodes['strategy-parameters-reset'].onclick();
 assert.deepEqual(f.calls.find(item=>item[0]==='reset_strategy_parameters'),['reset_strategy_parameters','breakout',3]);assert.equal(f.count('save_policy'),0);assert.equal(f.count('start_autobot'),0);assert.match(f.nodes['strategy-parameters-status'].textContent,/восстановлены/);
});

test('running and server readonly settings cannot be overridden from the parameter form',async()=>{
 const f=fixture({editable:false,response:(method,args)=>method==='strategy_parameters'?parameterResult(args[0]):undefined});await f.ready();await openParameters(f);assert.equal(f.nodes['strategy-param-lookback'].disabled,true);await f.nodes['strategy-parameters-save'].onclick();assert.equal(f.count('save_strategy_parameters'),0);
 const g=fixture({response:(method,args)=>method==='strategy_parameters'?parameterResult(args[0],0,defaults,false):undefined});await g.ready();await openParameters(g);assert.equal(g.nodes['strategy-parameters-save'].disabled,true);await g.nodes['strategy-parameters-reset'].onclick();assert.equal(g.count('reset_strategy_parameters'),0);
});

test('late parameter responses cannot replace the newly selected mode',async()=>{
 let release;const f=fixture({response:(method,args)=>method==='strategy_parameters'?(args[0]==='breakout'?new Promise(resolve=>{release=resolve;}):parameterResult(args[0],2,{...defaults,lookback:40})):undefined});await f.ready();
 const pending=openParameters(f);await tick();f.nodes['strategy-picker-select'].value='ema_cross';f.nodes['strategy-picker-select'].onchange();await tick();
 release(parameterResult('breakout',1,{...defaults,lookback:12}));await pending;
 assert.equal(f.nodes['strategy-param-lookback'].value,'40');assert.match(f.nodes['strategy-parameters-mode'].textContent,/Пересечение EMA/);assert.equal(f.count('save_strategy_parameters'),0);
});

test('backend timeframe arrays are shown in the strategy rule card',async()=>{
 const f=fixture({response:method=>method==='get_strategies'?{ok:true,items:[{...items[0],recommended_timeframe:undefined,timeframes:['1m','5m']}]}:undefined});await f.ready();assert.match(f.nodes['strategy-picker-timeframe'].textContent,/1m \/ 5m/);
});

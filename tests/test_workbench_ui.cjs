'use strict';
const assert=require('node:assert/strict');
const {test}=require('node:test');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const ui=path.join(__dirname,'../src/walt_breakout/ui');
const html=fs.readFileSync(path.join(ui,'index.html'),'utf8');
const source=fs.readFileSync(path.join(ui,'workbench.js'),'utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));

class Element{
 constructor(attributes=''){
  this.value=(attributes.match(/\bvalue="([^"]*)"/)||[])[1]||'';
  this.hidden=/\bhidden\b/.test(attributes);this.disabled=/\bdisabled\b/.test(attributes);this.checked=/\bchecked\b/.test(attributes);
  this.innerHTML='';this.textContent='';this.dataset={};this.attributes={};this.selectedOptions=[];
  const classes=new Set();this.classList={toggle:(key,on)=>on?classes.add(key):classes.delete(key),contains:key=>classes.has(key)};
 }
 setAttribute(key,value){this.attributes[key]=String(value);}
 click(){return this.disabled?undefined:this.onclick?.();}
}
const workspace=(revision=0)=>({revision,active_id:'default',workspaces:[{id:'default',name:'Основное',selected_symbol:'BTC',interval:'5m',chart:{show_ema:true,show_volume:true,focus:false,table_expanded:false},filters:{category:'all',sort:'volume',search:'',favorites_only:false},favorites:['BTC'],watchlists:[{id:'majors',name:'Основные',symbols:['BTC','ETH']}]}]});
const eventTarget=(selector,dataset)=>({closest:query=>query===selector?{dataset}:null});
const trade={id:'paper-1',symbol:'BTC',side:'long',strategy:'breakout',closed_ms:1800000000000,entry:'100',exit:'102',net_pnl:'.02',review:{revision:2,notes:'Заметка',tags:['test'],status:'new'}};

async function fixture({response}={}){
 const nodes={};for(const match of html.matchAll(/<([a-z][\w-]*)\b[^>]*\bid="([^"]+)"[^>]*>/gi))nodes[match[2]]=new Element(match[0]);
 const tabs=['analytics','lab','risk','alerts','workspace','quality'].map(name=>{const node=new Element();node.dataset.wbTab=name;return node;});
 const panels=tabs.map(tab=>{const node=new Element();node.dataset.wbPanel=tab.dataset.wbTab;return node;});
 const listeners={};const document={getElementById:id=>{assert(nodes[id],'missing DOM ID '+id);return nodes[id]},querySelectorAll:selector=>selector==='[data-wb-tab]'?tabs:selector==='[data-wb-panel]'?panels:[],addEventListener:(event,fn)=>{(listeners[event]??=[]).push(fn);}};
 const calls=[],applied=[],selected=[],timers=new Map();let timerId=0,refreshed=0;
 const api=async(method,...args)=>{
  calls.push([method,...args]);if(response){const custom=await response(method,args);if(custom!==undefined)return custom;}
  if(method==='get_strategies')return {ok:true,items:[{id:'breakout',name:'Пробой'},{id:'ema_crossover',name:'Пересечение EMA'}]};
  if(method==='research_analytics')return {ok:true,result:{summary:{trades:1,net_pnl:'.02',win_rate_pct:'100'},trades:[structuredClone(trade)],equity_curve:[{equity:'5'},{equity:'5.02'}],execution:{statuses:{confirmed:2}}}};
  if(method==='alert_action')return {ok:true,result:{alerts:[],history:[]}};
  if(method==='workspace_action')return {ok:true,result:workspace(1)};
  if(method==='research_export'||method==='research_lab_export')return {ok:true,result:{file_id:'export.csv',path:'C:/local/exports/export.csv'}};
  if(method==='research_lab_start')return {ok:true,result:'job-1'};
  if(method==='research_lab_status')return {ok:true,result:{id:'job-1',status:'running',progress:.5}};
  return {ok:true,result:{}};
 };
 const context={window:{},document,console,Date,setTimeout:fn=>{timers.set(++timerId,fn);return timerId},clearTimeout:id=>timers.delete(id)};
 vm.createContext(context);vm.runInContext(source,context);
 Object.assign(nodes['wb-profile'],{value:'pro'});nodes['wb-lab-symbol'].value='BTC';nodes['wb-lab-mode'].value='compare';nodes['wb-lab-source'].value='demo';nodes['wb-lab-compare'].selectedOptions=[{value:'breakout'},{value:'ema_crossover'}];
 nodes['wb-side'].value='';nodes['wb-alert-symbol'].value='ETH';nodes['wb-alert-kind'].value='above';nodes['wb-alert-threshold'].value='2000';
 const workbench=context.window.ResearchWorkbench;
 await workbench.bind({api,getContext:()=>({selected_symbol:'BTC',interval:'5m',chart:{show_ema:true},filters:{category:'all',sort:'volume',search:'',favorites_only:nodes['watch-favorites-only'].checked}}),applyWorkspace:value=>applied.push(value),onSymbol:symbol=>selected.push(symbol),refreshWatchlist:()=>refreshed++});
 const snapshot={market:{catalog:[{symbol:'BTC',available:true},{symbol:'ETH',available:true}]},workbench:{workspaces:workspace(),alerts_enabled:0}};
 workbench.render(snapshot);
 return {nodes,tabs,panels,listeners,calls,applied,selected,timers,workbench,snapshot,count:method=>calls.filter(call=>call[0]===method).length,refreshed:()=>refreshed};
}

test('startup restores display only and does not launch research or trading',async()=>{
 const f=await fixture();assert.equal(f.applied.length,1);assert.deepEqual(f.calls.map(call=>call[0]),['get_strategies']);
 assert.match(f.nodes['wb-lab-mode'].innerHTML,/ema_crossover/);assert.equal(f.workbench.isVisible('SOL'),true);
 f.workbench.render(f.snapshot);assert.equal(f.applied.length,1);assert.equal(f.calls.length,1);
});

test('analytics opens on owner click and renders escaped trade data with note editing by CAS',async()=>{
 const f=await fixture();f.workbench.open();await tick();assert.equal(f.count('research_analytics'),1);assert.match(f.nodes['wb-trades'].innerHTML,/BTC/);
 f.nodes['wb-trades'].onclick({target:eventTarget('[data-review-trade]',{reviewTrade:'paper-1'})});assert.equal(f.nodes['wb-note'].value,'Заметка');
 f.nodes['wb-note'].value='Разбор сделки';f.nodes['wb-tags'].value='breakout, volume';await f.nodes['wb-note-save'].onclick();
 const note=f.calls.find(call=>call[0]==='research_note');assert.equal(note[1],'paper-1');assert.equal(note[2].notes,'Разбор сделки');assert.equal(note[3],2);
 assert(!f.calls.some(call=>/execute|prepare|start_autobot|start_bot/.test(call[0])));
});

test('untrusted notes and market labels are escaped in tables',async()=>{
 const f=await fixture({response:method=>method==='research_analytics'?{ok:true,result:{trades:[{...trade,symbol:'<img onerror=evil()>',review:{tags:['<script>evil</script>']}}]}}:undefined});
 f.workbench.open();await tick();assert.match(f.nodes['wb-trades'].innerHTML,/&lt;img/);assert.match(f.nodes['wb-trades'].innerHTML,/&lt;script/);assert(!f.nodes['wb-trades'].innerHTML.includes('<script>'));
});

test('CSV export and opening the resulting file are separate explicit actions',async()=>{
 const f=await fixture();await f.nodes['wb-export'].onclick();assert.equal(f.count('research_export'),1);assert.equal(f.count('research_open_export'),0);assert.equal(f.nodes['wb-open-export'].hidden,false);
 await f.nodes['wb-open-export'].onclick();assert.equal(f.calls.find(call=>call[0]==='research_open_export')[1],'export.csv');
});

test('lab comparison uses selected rules, model costs and a single explicit background job',async()=>{
 const f=await fixture();f.workbench.open('lab');assert.equal(f.count('research_lab_start'),0);
 await f.nodes['wb-lab-start'].onclick();const call=f.calls.find(item=>item[0]==='research_lab_start');assert.equal(call[1].mode,'compare');assert.deepEqual(Array.from(call[1].compare_modes),['breakout','ema_crossover']);assert.equal(call[1].source,'demo');assert.equal(call[2],null);
 assert.equal(f.count('research_lab_start'),1);assert.equal(f.nodes['wb-lab-progress'].value,50);assert.equal(f.timers.size,1);
 await f.nodes['wb-lab-cancel'].onclick();assert.equal(f.calls.find(item=>item[0]==='research_lab_cancel')[1],'job-1');
 f.nodes['workbench-close'].click();assert.equal(f.timers.size,0);assert.equal(f.nodes['workbench-modal'].hidden,true);
});

test('more than four compared strategies are rejected before starting research',async()=>{
 const f=await fixture();f.nodes['wb-lab-compare'].selectedOptions=Array.from({length:5},(_,index)=>({value:'mode'+index}));await f.nodes['wb-lab-start'].onclick();assert.equal(f.count('research_lab_start'),0);assert.match(f.nodes['wb-status'].textContent,/четырёх/);
});

test('slow research start is single flight and is not retried after an ambiguous error',async()=>{
 let release;const f=await fixture({response:method=>method==='research_lab_start'?new Promise(resolve=>{release=resolve}):undefined});
 const pending=f.nodes['wb-lab-start'].onclick();await tick();await f.nodes['wb-lab-start'].onclick();assert.equal(f.count('research_lab_start'),1);release({ok:false,message:'Проверьте состояние задания'});await pending;assert.equal(f.count('research_lab_status'),0);assert.match(f.nodes['wb-status'].textContent,/состояние задания/);
});

test('alerts opt into Telegram only by an explicit checkbox and never place orders',async()=>{
 const f=await fixture();await f.nodes['wb-alert-create'].onclick();let call=f.calls.find(item=>item[0]==='alert_action'&&item[1]==='create');assert.equal(call[2].spec.notify_telegram,false);assert.equal(call[2].spec.symbol,'ETH');
 f.nodes['wb-alert-telegram'].checked=true;await f.nodes['wb-alert-create'].onclick();call=f.calls.filter(item=>item[0]==='alert_action'&&item[1]==='create').at(-1);assert.equal(call[2].spec.notify_telegram,true);
 assert(f.calls.every(item=>['get_strategies','alert_action'].includes(item[0])));
});

test('watchlist and favorites filter visible markets without changing the execution universe',async()=>{
 const f=await fixture();f.nodes['watch-favorites-only'].checked=true;f.nodes['watch-favorites-only'].onchange();assert.equal(f.workbench.isVisible('BTC'),true);assert.equal(f.workbench.isVisible('ETH'),false);
 f.nodes['watch-favorites-only'].checked=false;f.nodes['workspace-watchlist'].value='majors';f.nodes['workspace-watchlist'].onchange();assert.equal(f.workbench.isVisible('ETH'),true);assert.equal(f.workbench.isVisible('SOL'),false);assert.equal(f.refreshed(),3);assert.equal(f.applied.length,1);assert.equal(f.calls.length,1);
});

test('workspace saves only layout and uses its current revision; old polls cannot revert it',async()=>{
 const f=await fixture();f.nodes['wb-workspace-name'].value='Мой терминал';await f.nodes['wb-workspace-save'].onclick();const call=f.calls.find(item=>item[0]==='workspace_action');assert.equal(call[1],'save');assert.equal(call[2].revision,0);assert.equal(call[2].patch.interval,'5m');assert.equal(call[2].patch.strategy_mode,undefined);assert.equal(call[2].patch.risk,undefined);
 f.workbench.render(f.snapshot);assert.match(f.nodes['wb-workspace-revision'].textContent,/1/);assert.equal(f.count('start_autobot'),0);
});

test('failed API calls remain visible and do not fall through to live operations',async()=>{
 const f=await fixture({response:method=>method==='research_quality'?{ok:false,message:'Нет свежих данных'}:undefined});f.workbench.open('quality');await tick();assert.equal(f.nodes['wb-status'].textContent,'Нет свежих данных');assert.equal(f.count('research_quality'),1);assert.equal(f.count('execute'),0);
});

test('escape closes the research panel and clears its polling timer',async()=>{
 const f=await fixture();f.workbench.open('lab');await f.nodes['wb-lab-start'].onclick();for(const handler of f.listeners.keydown)handler({key:'Escape'});assert.equal(f.nodes['workbench-modal'].hidden,true);assert.equal(f.timers.size,0);
});

test('all fixed element references exist, IDs are unique and local module is wired into the app',()=>{
 const ids=[...html.matchAll(/\bid="([^"]+)"/g)].map(match=>match[1]);assert.equal(new Set(ids).size,ids.length);
 for(const match of source.matchAll(/\$\('([^']+)'\)/g))assert(ids.includes(match[1]),match[1]);
 const app=fs.readFileSync(path.join(ui,'app.js'),'utf8');assert.match(app,/ResearchWorkbench\?\.bind/);assert.match(app,/ResearchWorkbench\?\.render/);assert.match(app,/StrategyPicker\?\.bind/);
 assert.match(html,/<script src="workbench\.js"><\/script>/);assert(!/\p{Extended_Pictographic}/u.test(source));
});

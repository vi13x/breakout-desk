'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const ui=path.join(__dirname,'../src/walt_breakout/ui');
const html=fs.readFileSync(path.join(ui,'index.html'),'utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));

// A small DOM boundary double: all production handlers/renderers run unchanged.
// No browser, pywebview bridge, credentials, network, or trading executor exists here.
class Element {
  constructor(id,tag='div',attributes='') {
    this.id=id;this.tagName=tag.toUpperCase();this.value=(attributes.match(/\bvalue="([^"]*)"/)||[])[1]||'';
    this.hidden=/\bhidden\b/.test(attributes);this.disabled=/\bdisabled\b/.test(attributes);this.checked=false;
    this.textContent='';this.innerHTML='';this.dataset={};this.attributes={};this.classes=new Set();
    this.classList={add:x=>this.classes.add(x),remove:x=>this.classes.delete(x),contains:x=>this.classes.has(x),toggle:(x,on)=>{if(on??!this.classes.has(x))this.classes.add(x);else this.classes.delete(x);}};
  }
  setAttribute(k,v){this.attributes[k]=String(v);}
  hasChildNodes(){return !!this.innerHTML;}
  closest(){return {querySelector:()=>({textContent:this.id})};}
  querySelector(){return null;}
  focus(){}
}
function fixture({response,editable=true,previewMode='paper',previewLifetime=30000}={}) {
  const nodes={};for(const m of html.matchAll(/<([a-z][\w-]*)\b[^>]*\bid="([^"]+)"[^>]*>/gi))nodes[m[2]]=new Element(m[2],m[1],m[0]);
  nodes['execution-mode'].value='paper';nodes['analysis-timeframe'].value='1m';
  const listeners={};const document={getElementById:id=>{assert(nodes[id],'missing DOM ID '+id);return nodes[id]},querySelector:()=>null,querySelectorAll:()=>[],activeElement:null,addEventListener:(event,handler)=>{(listeners[event]??=[]).push(handler);}};
  let now=1_700_000_000_000;
  class Clock extends Date {static now(){return now;}}
  const context={window:{},document,console,Date:Clock};vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(ui,'desk.js'),'utf8'),context);
  const risk={per_trade_pct:'0.005',manual_per_trade_pct:'0.005',total_risk_pct:'0.01',daily_loss_pct:'0.02',max_drawdown_pct:'0.05',max_notional_pct:'0.4',capital_limit:'5',reserve_quote:'0.5',max_entries_per_day:3,cooldown_seconds:1800,max_hold_minutes:60,min_net_reward_risk:'1.2',max_consecutive_losses:2};
  const snapshot={bot:{running:false},trading_settings:{editable,max_positions:1,strategy_mode:'breakout',risk},manual_ideas:[{id:'idea1',symbol:'BTC',side:'long',strategy:'breakout',quality:58,reference:'100',stop:'99',target:'102',expires_ms:now+60000,manual_only:true,explanation:['Одно закрытие; возможен ложный пробой.']}],live:{connection:{connected:false},account:{positions:[]}}};
  const calls=[];
  const api=async(method,...args)=>{
    calls.push([method,...args]);if(response){const custom=await response(method,args);if(custom!==undefined)return custom;}
    if(method==='manual_idea_preview')return {ok:true,preview:{id:'local-opaque-handle',symbol:'BTC',side:'long',reference:'100',stop:'99',target:'102',amount:'1',estimated_risk:'.01',risk_budget:'.025',expires_ms:now+previewLifetime,warnings:['Комиссия включена в расчёт'],mode:previewMode,manual_only:true}};
    if(method==='save_policy')return {ok:true,trading_settings:{...args[0],editable:true},message:'Сохранено'};
    return {ok:true,message:'Учебный результат'};
  };
  context.window.BreakoutDesk.bind({api,onTab(){}});
  const render=()=>context.window.BreakoutDesk.render(snapshot,'BTC');render();
  return {nodes,snapshot,calls,context,listeners,render,advance:ms=>{now+=ms;},review:async()=>{nodes['manual-ideas-list'].onclick({target:{closest:()=>({dataset:{reviewIdea:'idea1'}})}});await tick();},ack:()=>{nodes['manual-review-ack'].checked=true;nodes['manual-review-ack'].onchange();},count:method=>calls.filter(x=>x[0]===method).length};
}

test('review only prepares preview; confirmation needs owner checkbox and separate click, and is single use',async()=>{
  const f=fixture();await f.review();assert.equal(f.count('manual_idea_preview'),1);assert.equal(f.count('manual_idea_confirm'),0);
  assert.equal(f.nodes['manual-review-confirm'].disabled,true);await f.nodes['manual-review-confirm'].onclick();assert.equal(f.count('manual_idea_confirm'),0);
  f.ack();assert.equal(f.nodes['manual-review-confirm'].disabled,false);await f.nodes['manual-review-confirm'].onclick();
  assert.equal(f.count('manual_idea_confirm'),1);assert.equal(f.calls.find(x=>x[0]==='manual_idea_confirm')[1],'local-opaque-handle');
  await f.nodes['manual-review-confirm'].onclick();assert.equal(f.count('manual_idea_confirm'),1);assert.equal(f.nodes['manual-review-ack'].checked,false);
});

test('rapid double review does not create concurrent duplicate previews',async()=>{
  const f=fixture();await Promise.all([f.review(),f.review()]);assert.equal(f.count('manual_idea_preview'),1);
});

test('expired ideas and previews cannot confirm, and expiry does not replace a failed-preview blocker',async()=>{
  const f=fixture({previewLifetime:500});await f.review();f.ack();f.advance(501);f.render();
  assert.equal(f.nodes['manual-review-confirm'].disabled,true);assert.match(f.nodes['manual-review-status'].textContent,/истёк/);await f.nodes['manual-review-confirm'].onclick();assert.equal(f.count('manual_idea_confirm'),0);
  const old=fixture();old.advance(60001);await old.review();assert.equal(old.count('manual_idea_preview'),0);
  const rejected=fixture({response:method=>method==='manual_idea_preview'?{ok:false,message:'Размер ниже минимума Walt'}:undefined});await rejected.review();
  assert.match(rejected.nodes['manual-review-status'].textContent,/Размер ниже минимума Walt/);assert.match(rejected.nodes['manual-review-status'].textContent,/Галочка станет доступна/);assert.equal(rejected.nodes['manual-review-confirm'].disabled,true);
});

test('failed slippage check explains the disabled checkbox and cannot be bypassed by a checked value',async()=>{
  const reason='После проскальзывания защитные уровни не подходят';
  const f=fixture({response:method=>method==='manual_idea_preview'?{ok:false,message:reason}:undefined});
  f.nodes['execution-mode'].value='walt';f.snapshot.manual_ideas[0].symbol='CRV';f.snapshot.manual_ideas[0].side='short';
  await f.review();
  assert.equal(f.nodes['manual-review-ack'].disabled,true);assert.equal(f.nodes['manual-review-confirm'].disabled,true);
  assert.match(f.nodes['manual-review-mode'].textContent,/Walt · заявка не подготовлена/);
  assert.match(f.nodes['manual-review-status'].textContent,/Заявка не подготовлена/);
  assert(f.nodes['manual-review-status'].textContent.includes(reason));
  assert.match(f.nodes['manual-review-status'].textContent,/торговой форме/);
  assert.match(f.nodes['manual-review-ack-text'].textContent,/Подтверждение недоступно/);
  assert.match(f.nodes['manual-review-content'].innerHTML,/Ранний пробой \(ручная идея\)/);
  assert(!f.nodes['manual-review-content'].innerHTML.includes('Подтверждённый пробой'));
  assert.match(f.nodes['manual-ideas-list'].innerHTML,/Ранний пробой \(ручная идея\)/);
  assert(f.nodes['manual-review-ack'].title.includes(reason));assert.equal(f.nodes['manual-review-ack'].attributes['aria-describedby'],'manual-review-status');
  const failure=f.nodes['manual-review-status'].textContent;f.advance(61000);f.render();assert.equal(f.nodes['manual-review-status'].textContent,failure);
  f.ack();await f.nodes['manual-review-confirm'].onclick();assert.equal(f.count('manual_idea_confirm'),0);
});

test('checkbox is disabled while a preview is pending, then enabled only for an owner-approved valid preview',async()=>{
  let release;const waiting=new Promise(resolve=>{release=resolve;});
  const f=fixture({response:async method=>{if(method==='manual_idea_preview')await waiting;}});
  await f.review();assert.equal(f.nodes['manual-review-ack'].disabled,true);assert.match(f.nodes['manual-review-mode'].textContent,/проверяем параметры/);
  release();await tick();
  assert.equal(f.nodes['manual-review-ack'].disabled,false);assert.equal(f.nodes['manual-review-confirm'].disabled,true);
  assert.equal(f.nodes['manual-review-ack'].title,'');assert.match(f.nodes['manual-review-mode'].textContent,/после подтверждения/);
  f.ack();await f.nodes['manual-review-confirm'].onclick();assert.equal(f.count('manual_idea_confirm'),1);
});

test('cancel releases local preview; switching execution mode requires a fresh review',async()=>{
  const f=fixture();await f.review();f.ack();f.nodes['execution-mode'].value='walt';f.render();assert.equal(f.nodes['manual-review-confirm'].disabled,true);
  await f.nodes['manual-review-cancel'].onclick();assert.equal(f.nodes['manual-review-modal'].hidden,true);assert.equal(f.count('manual_idea_cancel'),1);assert.equal(f.count('manual_idea_confirm'),0);
});

test('mode mismatch from preview is rejected; manual ideas never appear in generic live confirmation list',async()=>{
  const f=fixture({previewMode:'walt'});await f.review();f.ack();assert.equal(f.nodes['manual-review-confirm'].disabled,true);
  f.snapshot.live.pending=[{id:'manual-venue-id',manual_only:true,symbol:'BTC',kind:'open',expires_ms:Date.now()+1000},{id:'regular-id',symbol:'ETH',kind:'protect',expires_ms:Date.now()+1000}];f.render();
  assert(!f.nodes['walt-pending'].innerHTML.includes('manual-venue-id'));assert(f.nodes['walt-pending'].innerHTML.includes('regular-id'));
});

test('ambiguous or failed confirmation cannot be retried with the same handle',async()=>{
  for(const outcome of ['rejected','network']){
    const f=fixture({response:method=>{if(method!=='manual_idea_confirm')return;if(outcome==='network')throw new Error('timeout');return {ok:false,message:'Ограничение риска'};}});
    await f.review();f.ack();await f.nodes['manual-review-confirm'].onclick();f.ack();await f.nodes['manual-review-confirm'].onclick();assert.equal(f.count('manual_idea_confirm'),1);
    if(outcome==='network')assert.match(f.nodes['manual-review-status'].textContent,/Проверьте журнал/);
  }
});

test('explicit save converts displayed percentages and minutes into native fractions and seconds',async()=>{
  const f=fixture();assert.equal(Number(f.nodes['risk-per-trade-pct'].value),.5);assert.equal(Number(f.nodes['risk-cooldown-minutes'].value),30);
  for(const node of Object.values(f.nodes))node.value=String(node.value);
  f.nodes['policy-strategy'].value='adaptive';f.nodes['policy-max-positions'].value='3';f.nodes['risk-per-trade-pct'].value='0.5';f.nodes['risk-manual-per-trade-pct'].value='0.75';f.nodes['risk-cooldown-minutes'].value='5';
  await f.nodes['policy-save'].onclick();const saved=f.calls.find(x=>x[0]==='save_policy')[1];
  assert.equal(saved.strategy_mode,'adaptive');assert.equal(saved.max_positions,3);assert.equal(saved.risk.per_trade_pct,'0.005');assert.equal(saved.risk.manual_per_trade_pct,'0.0075');assert.equal(saved.risk.cooldown_seconds,300);assert.equal(f.count('start_autobot'),0);assert.equal(f.count('manual_idea_confirm'),0);
});

test('invalid risk relationships are rejected before persistence and active settings remain read only',async()=>{
  const f=fixture();for(const node of Object.values(f.nodes))node.value=String(node.value);
  f.nodes['risk-per-trade-pct'].value='2';await f.nodes['policy-save'].onclick();assert.equal(f.count('save_policy'),0);assert.match(f.nodes['policy-status'].textContent,/общего риска/);
  f.nodes['risk-per-trade-pct'].value='0.5';f.nodes['risk-reserve-quote'].value='5';await f.nodes['policy-save'].onclick();assert.equal(f.count('save_policy'),0);assert.match(f.nodes['policy-status'].textContent,/резерв/i);
  f.snapshot.trading_settings.editable=false;f.render();assert.equal(f.nodes['policy-save'].disabled,true);assert.equal(f.nodes['policy-strategy'].disabled,true);assert.equal(f.nodes['risk-manual-per-trade-pct'].disabled,true);
});

test('new strategy diagnostics show regime and their own confirmation rather than breakout two-close count',()=>{
  const f=fixture();vm.runInContext(fs.readFileSync(path.join(ui,'analysis.js'),'utf8'),f.context);
  f.context.window.BreakoutAnalysis.bind({api:async()=>({}),onTab(){},onSelect(){}});
  for(const mode of ['trend_pullback','range_reversal','adaptive']){
    const frame={strategy_mode:mode,market_regime:'range',strategy:mode==='adaptive'?'range_reversal':mode,signal_confirmed:true,score:80,side:'long',setup_blockers:[],decision_explanation:['Подтверждение закрытой свечой']};
    f.snapshot.bot={running:true,analysis:{updated_ms:Date.now(),symbols:{BTC:{symbol:'BTC',timeframes:{'1m':frame}}}}};f.context.window.BreakoutAnalysis.render(f.snapshot,'BTC');f.nodes['analysis-detail-open'].onclick();
    assert(f.nodes['analysis-metrics'].innerHTML.includes('Режим рынка'));assert(!f.nodes['analysis-metrics'].innerHTML.includes('Закрытия за уровнем'));assert(!f.nodes['analysis-rules'].textContent.includes('два закрытия'));
  }
});

test('HTML has unique IDs and every fixed JS DOM reference exists',()=>{
  const ids=[...html.matchAll(/\bid="([^"]+)"/g)].map(m=>m[1]);assert.equal(new Set(ids).size,ids.length);
  for(const name of ['desk.js','app.js','analysis.js'])for(const ref of fs.readFileSync(path.join(ui,name),'utf8').matchAll(/\$\('([^']+)'\)/g))assert(ids.includes(ref[1]),name+' references '+ref[1]);
  assert.match(html,/<aside[^>]*id="bot-controls"[^>]*hidden/);assert.match(html,/id="manual-review-confirm"[^>]*disabled/);
});

// Static CSS budget check. It verifies room for the chart at supported window
// sizes, not actual browser rendering. Visual QA still requires a renderer.
function cssRules(text,width,height,out=[]) {
  text=text.replace(/\/\*[\s\S]*?\*\//g,'');let at=0;
  while(at<text.length){const open=text.indexOf('{',at);if(open<0)break;let depth=1,end=open+1;while(end<text.length&&depth){if(text[end]==='{')depth++;if(text[end]==='}')depth--;end++;}
    const head=text.slice(at,open).trim(),body=text.slice(open+1,end-1);at=end;
    if(head.startsWith('@media')){const wx=head.match(/max-width:\s*(\d+)px/),hx=head.match(/max-height:\s*(\d+)px/);if((!wx||width<=+wx[1])&&(!hx||height<=+hx[1]))cssRules(body,width,height,out);}
    else if(!head.startsWith('@'))for(const selector of head.split(',')){const declarations={};for(const d of body.split(';')){const colon=d.indexOf(':');if(colon>0)declarations[d.slice(0,colon).trim()]=d.slice(colon+1).trim();}out.push([selector.trim(),declarations]);}
  }return out;
}
test('chart gets a usable compact layout and focus removes both table and watchlist from its budget',()=>{
  const css=['styles.css','analysis.css','desk.css'].map(name=>fs.readFileSync(path.join(ui,name),'utf8')).join('\n');
  for(const [width,height] of [[1106,723],[1460,940]]){
    const rules=cssRules(css,width,height),style=selector=>Object.assign({},...rules.filter(r=>r[0]===selector).map(r=>r[1])),px=v=>parseFloat(v);
    const workspace=style('.workspace'),terminal=style('.terminal'),row=terminal['grid-template-rows'].match(/^(\d+)px minmax\((\d+)px,\s*1fr\) (\d+)px$/);
    assert(row,'expected a bounded chart row');const watch=px(workspace['grid-template-columns']),padding=px(workspace.padding),gap=px(workspace.gap),rail=px(style('.rail').width);
    const terminalHeight=height-px(style('.appbar').height)-px(style('.app-footer').height)-padding*2-2;
    const chartWidth=width-rail-padding*2-gap-watch-2,chartHeight=terminalHeight-Number(row[1])-Number(row[3])-px(style('.chart-toolbar').height)-25;
    assert(chartWidth>=750,'chart narrower than usable compact target: '+chartWidth);assert(chartHeight>=300,'chart shorter than usable compact target: '+chartHeight);
    assert.equal(style('.bot-sidebar').position,'absolute');assert.equal(style('.workspace.chart-focused>.watchlist').display,'none');assert.equal(style('.workspace.chart-focused .data-panel').display,'none');
    assert(px(style('.shell')['min-width'])<=width);assert(px(style('.shell')['min-height'])<=height);
  }
});

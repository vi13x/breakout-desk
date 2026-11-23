'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const {webcrypto}=require('node:crypto');
const folder=path.join(__dirname,'../network/web/miniapp');
const html=fs.readFileSync(path.join(folder,'index.html'),'utf8'),source=fs.readFileSync(path.join(folder,'app.js'),'utf8'),css=fs.readFileSync(path.join(folder,'styles.css'),'utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));const settle=async()=>{for(let i=0;i<5;i++)await tick();};const copy=value=>JSON.parse(JSON.stringify(value));
function policy(revision=0,profile_id='low'){
 const risk={capital_limit:'5',per_trade_pct:'.005',manual_per_trade_pct:'.005',total_risk_pct:'.01',daily_loss_pct:'.02',max_drawdown_pct:'.05',max_notional_pct:'.25',max_positions:1,reserve_quote:'.5',max_entries_per_day:3,cooldown_seconds:1800,max_hold_minutes:60};
 return {revision,profile_id,editable:true,strategy_mode:'auto_adaptive',risk,profiles:['low','medium','high'].map(id=>({id,risk:{...risk},defaults:{...risk}}))};
}
function fixture({telegram=true,initData='raw-test-init-data',connected=true,enabled=true,response,ws=true}={}){
 const nodes={},groups={},calls=[],sockets=[],intervals=[],charts=[];let now=1_800_000_000_000;class Clock extends Date{static now(){return now;}}
 class Element{
  constructor(markup=''){this.value=(markup.match(/\bvalue="([^"]*)"/)||[])[1]||'';this.hidden=/\bhidden\b/.test(markup);this.disabled=false;this.checked=false;this.dataset={};this.attributes={};this.textContent='';this._html='';this.small={textContent:''};const values=new Set();this.classList={toggle:(key,on)=>{if(on)values.add(key);else values.delete(key);},contains:key=>values.has(key)};}
  set innerHTML(value){this._html=value;for(const match of value.matchAll(/<input\b[^>]*id="([^"]+)"[^>]*>/g))nodes[match[1]]=new Element(match[0]);}
  get innerHTML(){return this._html;}
  setAttribute(key,value){this.attributes[key]=String(value);}removeAttribute(key){delete this.attributes[key];}querySelector(selector){return selector==='small'?this.small:null;}focus(){this.focused=true;}
 }
 for(const match of html.matchAll(/<[a-z][\w-]*\b[^>]*\bid="([^"]+)"[^>]*>/gi))nodes[match[1]]=new Element(match[0]);
 for(const name of ['tab','go','risk','interval'])groups['[data-'+name+']']=[...html.matchAll(new RegExp('<button[^>]*data-'+name+'="([^"]+)"[^>]*>','g'))].map(match=>{const element=new Element(match[0]);element.dataset[name]=match[1];return element;});
 let currentPolicy=policy();const snapshot={bot:{running:false},market:{connection_status:'live',last_update:now,catalog:[{symbol:'BTC',name:'Bitcoin',available:true},{symbol:'ETH',name:'Ethereum',available:true}],tickers:{BTC:{price:'65000',change24h:'.52',updated_ms:now},ETH:{price:'1800',change24h:'-1.2',updated_ms:now}}},live:{enabled,automatic:false,connection:{connected,trading_scope:connected},account:{available:connected?'2':null,currency:'USDT',updated_ms:now,positions:[]},message:'Ожидаем сигнал'},autobot:{status:'stopped'},trading_settings:currentPolicy};
 const reply=(value,{status=200,type='application/json'}={})=>({ok:status<400,status,headers:{get:()=>type},json:async()=>value});
 const fetch=async(url,options)=>{
  const body=JSON.parse(options.body);calls.push({url,options,body});const method=url.split('/').at(-1);
  if(response){const custom=await response(method,body,reply);if(custom!==undefined)return custom;}
  if(method==='session')return reply({ok:true,result:{token:'private-session-token',expires_at_ms:now+60000,owner_id:123}});
  if(method==='get_state'){snapshot.trading_settings=currentPolicy;return reply(copy(snapshot));}
  if(method==='risk_profiles')return reply({ok:true,result:copy(currentPolicy)});
  if(method==='get_history')return reply({ok:true,symbol:body.args[0],interval:body.args[1],data:[{time:now/1000-60,open:100,high:102,low:99,close:101},{time:now/1000,open:101,high:103,low:100,close:102}]});
  if(method==='exchange_preview'){const value=body.args[0];return reply({ok:true,preview:{id:'trade-handle-123',mode:'walt',kind:value.action,symbol:value.symbol,side:value.side||'long',amount:value.amount||'1',reference:'100',stop:'99',target:'103',expires_ms:now+30000,manual_limits_override:!!value.amount,protection:{mode:'margin_roi_percent',stop_pct:value.stop_pct,target_pct:value.target_pct,estimated_net_pnl_at_stop:'-.012',estimated_net_pnl_at_target:'.023'}}});}
  if(method==='autobot_preview')return reply({ok:true,preview:{id:'bot-handle-123',expires_ms:now+120000,policy_revision:currentPolicy.revision,policy:copy(currentPolicy)}});
  if(method==='select_risk_profile'){currentPolicy=policy(currentPolicy.revision+1,body.args[0]);return reply({ok:true,result:copy(currentPolicy)});}
  if(method==='save_risk_profile'){currentPolicy.revision++;Object.assign(currentPolicy.risk,body.args[1].risk);return reply({ok:true,result:copy(currentPolicy)});}
  if(method==='reset_risk_profile'){currentPolicy=policy(currentPolicy.revision+1,currentPolicy.profile_id);return reply({ok:true,result:copy(currentPolicy)});}
  return reply({ok:true,message:'Запрос принят'});
 };
 class Socket{constructor(url){this.url=url;sockets.push(this);}send(value){this.sent=value;}close(){this.closed=true;}state(value){this.onmessage?.({data:JSON.stringify({type:'state',data:value})});}}
 const Telegram=telegram?{WebApp:{initData,colorScheme:'light',ready(){},expand(){},onEvent(){},setHeaderColor(){},setBackgroundColor(){}}}:undefined;
 const chartLib={CandlestickSeries:{},createChart:()=>{const series={setData:value=>{series.data=value;}};const chart={series,addSeries:()=>series,timeScale:()=>({fitContent(){}}),applyOptions(){}};charts.push(chart);return chart;}};
 const context={window:{Telegram,crypto:webcrypto,location:{protocol:'https:',host:'mini.invalid'},LightweightCharts:chartLib},document:{body:{dataset:{}},hidden:false,getElementById:id=>nodes[id]||null,querySelectorAll:selector=>groups[selector]||[],addEventListener(){}},fetch,Date:Clock,Uint8Array,WebSocket:ws?Socket:undefined,setInterval:(callback,delay)=>intervals.push({callback,delay}),console};
 vm.createContext(context);vm.runInContext(source,context);
 const count=method=>calls.filter(call=>call.url.endsWith('/'+method)).length;
 const submit=async()=>{nodes['trade-stop'].value='1';nodes['trade-target'].value='2.5';nodes['trade-form'].onsubmit({preventDefault(){}});await settle();};
 return {nodes,groups,calls,sockets,intervals,charts,snapshot,count,reply,ready:settle,submit,advance:value=>{now+=value;},send:()=>sockets.at(-1)?.state(copy(snapshot)),context};
}

test('ordinary browser has no account, session request, demo balance or trade',async()=>{
 const f=fixture({telegram:false});await f.ready();assert.equal(f.calls.length,0);assert.equal(f.nodes['authenticated-content'].hidden,true);assert.match(f.nodes['auth-title'].textContent,/Telegram/);assert.equal(f.nodes['balance-value'].textContent,'—');
});
test('raw initData authenticates only through session, Bearer stays in memory and RPC body contains only args',async()=>{
 const f=fixture();await f.ready();assert.deepEqual(f.calls[0].body,{init_data:'raw-test-init-data'});assert.equal(f.count('get_state'),1);assert.equal(f.nodes['balance-value'].textContent,'2');
 const request=f.calls.find(call=>call.url.endsWith('/get_state'));assert.equal(request.options.headers.Authorization,'Bearer private-session-token');assert.deepEqual(request.body,{args:[]});assert.match(request.options.headers['X-Breakout-Request'],/^[a-f0-9]{48}$/);
 assert(!source.includes('localStorage'));assert(!source.includes('sessionStorage'));assert(!f.nodes['authenticated-content'].innerHTML.includes('private-session-token'));
});
test('invalid owner session fails closed without state requests or visible funds',async()=>{
 const f=fixture({response:(method,_body,reply)=>method==='session'?reply({ok:false,message:'Только владелец'},{status:403}):undefined});await f.ready();assert.equal(f.count('get_state'),0);assert.equal(f.nodes['authenticated-content'].hidden,true);assert.equal(f.nodes['balance-value'].textContent,'—');assert.match(f.nodes['auth-description'].textContent,/владелец/);
});
test('HTML instead of session reports a server error without parsing a fake account',async()=>{
 const f=fixture({response:(method,_body,reply)=>method==='session'?reply('<!doctype HTML>',{type:'text/html'}):undefined});await f.ready();assert.match(f.nodes['auth-description'].textContent,/Сервер пульта недоступен/);assert.equal(f.count('get_state'),0);
});
test('WebSocket sends authentication as first message and state renders without any write',async()=>{
 const f=fixture();await f.ready();const socket=f.sockets[0];assert(!socket.url.includes('token'));socket.onopen();assert.deepEqual(JSON.parse(socket.sent),{token:'private-session-token'});f.snapshot.live.account.available='2.25';f.send();
 assert.equal(f.nodes['balance-value'].textContent,'2,25');assert.equal(f.count('exchange_preview'),0);assert.equal(f.count('start_autobot'),0);assert.equal(f.count('save_risk_profile'),0);
});
test('missing wallet connection never substitutes the configured five USDT as real balance',async()=>{
 const f=fixture({connected:false});await f.ready();assert.equal(f.nodes['balance-value'].textContent,'—');assert.equal(f.nodes['connection-help'].hidden,false);assert.equal(f.nodes['trade-preview'].disabled,true);assert.equal(f.count('exchange_connect'),0);
});
test('market search includes the full supplied catalog and opening chart uses real history',async()=>{
 const f=fixture();await f.ready();for(let i=0;i<150;i++){const symbol='COIN'+i;f.snapshot.market.catalog.push({symbol,name:'Token '+i});f.snapshot.market.tickers[symbol]={price:i+1,updated_ms:1_800_000_000_000};}f.send();
 assert.equal(f.nodes['market-count'].textContent,'152 инструментов');f.nodes['market-search'].value='COIN149';f.nodes['market-search'].oninput();assert(f.nodes['market-list'].innerHTML.includes('COIN149'));assert(!f.nodes['market-list'].innerHTML.includes('COIN148'));
 f.groups['[data-tab]'].find(node=>node.dataset.tab==='trade').onclick();await f.ready();assert.equal(f.count('get_history'),1);assert.equal(f.charts[0].series.data.length,2);assert.equal(f.count('exchange_preview'),0);
});
test('trade preview preserves exact manual percentage DTO and requires checkbox and one confirm',async()=>{
 const f=fixture();await f.ready();f.nodes['trade-amount'].value='1.95';await f.submit();
 assert.deepEqual(f.calls.find(call=>call.url.endsWith('/exchange_preview')).body,{args:[{mode:'walt',action:'open',symbol:'BTC',side:'long',amount:'1.95',protection_mode:'margin_roi_percent',stop_pct:'1',target_pct:'2.5'}]});
 assert.equal(f.count('exchange_confirm'),0);assert.equal(f.nodes['review-confirm'].disabled,true);assert.match(f.nodes['review-note'].textContent,/Лимиты автобота не применяются/);
 f.nodes['review-ack'].checked=true;await f.nodes['review-confirm'].onclick();await f.nodes['review-confirm'].onclick();assert.equal(f.count('exchange_confirm'),1);
});
test('SHORT and blank amount preserve the owner request without frontend price calculations',async()=>{
 const f=fixture();await f.ready();f.nodes['side-short'].onclick();await f.submit();const dto=f.calls.find(call=>call.url.endsWith('/exchange_preview')).body.args[0];assert.equal(dto.side,'short');assert.equal(dto.amount,'');assert.equal(dto.stop_pct,'1');assert(!('stop' in dto));assert(!('target' in dto));
});
test('duplicate rapid submissions create one preview only',async()=>{
 let release;const f=fixture({response:(method,body,reply)=>method==='exchange_preview'?new Promise(resolve=>{release=()=>resolve(reply({ok:true,preview:{id:'once',mode:'walt',kind:'open',symbol:'BTC',side:'long',expires_ms:1_800_000_030_000}}));}):undefined});await f.ready();
 f.nodes['trade-stop'].value='1';f.nodes['trade-target'].value='2';f.nodes['trade-form'].onsubmit({preventDefault(){}});f.nodes['trade-form'].onsubmit({preventDefault(){}});await settle();assert.equal(f.count('exchange_preview'),1);release();await settle();
});
test('uncertain confirmation is consumed once and is never automatically retried',async()=>{
 const f=fixture({response:method=>{if(method==='exchange_confirm')throw new Error('Связь прервана');}});await f.ready();await f.submit();f.nodes['review-ack'].checked=true;await f.nodes['review-confirm'].onclick();f.nodes['review-ack'].checked=true;await f.nodes['review-confirm'].onclick();assert.equal(f.count('exchange_confirm'),1);assert.match(f.nodes['review-status'].textContent,/автоматически не повторяется/);
});
test('Stop remains usable while an operation preview is pending and late preview cannot revive it',async()=>{
 let release;const f=fixture({response:(method,_body,reply)=>method==='exchange_preview'?new Promise(resolve=>{release=()=>resolve(reply({ok:true,preview:{id:'late',mode:'walt',kind:'open',symbol:'BTC',side:'long',expires_ms:1_800_000_030_000}}));}):undefined});await f.ready();
 const pending=f.submit();await settle();assert.equal(f.nodes['emergency-stop'].disabled,false);await f.nodes['emergency-stop'].onclick();assert.equal(f.count('stop_autobot'),1);release();await pending;await settle();assert.equal(f.nodes['review-sheet'].hidden,true);assert.equal(f.count('exchange_confirm'),0);assert.equal(f.count('exchange_cancel'),1);
});
test('stale snapshots disable entry but preserve explicit Stop, and read polling never starts a bot',async()=>{
 const f=fixture({ws:false});await f.ready();f.advance(6000);f.intervals.find(item=>item.delay===1000).callback();assert.equal(f.nodes['trade-preview'].disabled,true);assert.equal(f.nodes['emergency-stop'].disabled,false);assert.match(f.nodes['connection-label'].textContent,/обновления/);
 f.intervals.find(item=>item.delay===3000).callback();await settle();assert.equal(f.count('get_state'),2);assert.equal(f.count('start_autobot'),0);
});
test('bot starts from unarmed account only after a complete policy preview and explicit approval',async()=>{
 const f=fixture({enabled:false});await f.ready();assert.equal(f.nodes['bot-start'].disabled,false);await f.nodes['bot-start'].onclick();assert.equal(f.count('autobot_preview'),1);assert.equal(f.count('start_autobot'),0);assert.match(f.nodes['review-fields'].innerHTML,/0,5%/);
 f.nodes['review-ack'].checked=true;await f.nodes['review-confirm'].onclick();assert.equal(f.count('start_autobot'),1);assert.deepEqual(f.calls.find(call=>call.url.endsWith('/start_autobot')).body,{args:['bot-handle-123']});
});
test('review expiry is at most thirty seconds even if backend bot preview has a longer lifetime',async()=>{
 const f=fixture({enabled:false});await f.ready();await f.nodes['bot-start'].onclick();f.advance(30001);f.send();f.nodes['review-ack'].checked=true;await f.nodes['review-confirm'].onclick();assert.equal(f.count('start_autobot'),0);
});
test('risk selection uses observed CAS revision and never starts or arms a bot',async()=>{
 const f=fixture({enabled:false});await f.ready();await f.groups['[data-risk]'].find(node=>node.dataset.risk==='high').onclick();assert.deepEqual(f.calls.find(call=>call.url.endsWith('/select_risk_profile')).body,{args:['high',0]});assert.equal(f.count('start_autobot'),0);assert.equal(f.count('exchange_enable'),0);
});
test('profile reset needs separate explicit action and keeps captured profile and CAS',async()=>{
 const f=fixture({enabled:false});await f.ready();await f.nodes['settings-open'].onclick();f.nodes['profile-reset'].onclick();assert.equal(f.count('reset_risk_profile'),0);assert.equal(f.nodes['reset-confirmation'].hidden,false);await f.nodes['profile-reset-confirm'].onclick();assert.deepEqual(f.calls.find(call=>call.url.endsWith('/reset_risk_profile')).body,{args:['low',0]});assert.equal(f.count('start_autobot'),0);
});
test('capital save touches allocated capital only without auto-start or hidden profile reset',async()=>{
 const f=fixture({enabled:false});await f.ready();await f.nodes['settings-open'].onclick();f.nodes['capital-input'].value='2';await f.nodes['capital-form'].onsubmit({preventDefault(){}});assert.deepEqual(f.calls.find(call=>call.url.endsWith('/save_risk_profile')).body,{args:['low',{risk:{capital_limit:'2'}},0]});assert.equal(f.count('start_autobot'),0);assert.equal(f.count('reset_risk_profile'),0);
});
test('position close has an explicit preview and protection preserves a blank unchanged leg',async()=>{
 const f=fixture();await f.ready();const target=(key,symbol)=>({closest:selector=>selector==='[data-'+key+']'?{dataset:{[key]:symbol}}:null});
 f.nodes.positions.onclick({target:target('close','BTC')});await settle();assert.deepEqual(f.calls.find(call=>call.url.endsWith('/exchange_preview')).body,{args:[{mode:'walt',action:'close',symbol:'BTC'}]});assert.equal(f.count('exchange_confirm'),0);
 await f.nodes['review-close'].onclick();f.nodes.positions.onclick({target:target('protect','BTC')});f.nodes['protection-stop'].value='2';f.nodes['protection-target'].value='';f.nodes['protection-form'].onsubmit({preventDefault(){}});await settle();
 assert.deepEqual(f.calls.filter(call=>call.url.endsWith('/exchange_preview')).at(-1).body,{args:[{mode:'walt',action:'protect',symbol:'BTC',protection_mode:'margin_roi_percent',stop_pct:'2'}]});assert.equal(f.count('exchange_confirm'),0);
});
test('wrong kind preview cannot be approved and backend rejection is not retried',async()=>{
 const f=fixture({response:(method,_body,reply)=>method==='exchange_preview'?reply({ok:true,preview:{id:'wrong-operation',mode:'walt',kind:'close',symbol:'BTC',side:'long',expires_ms:1_800_000_030_000}}):undefined});await f.ready();await f.submit();f.nodes['review-ack'].checked=true;await f.nodes['review-confirm'].onclick();assert.equal(f.count('exchange_confirm'),0);assert.equal(f.nodes['review-sheet'].hidden,true);assert.match(f.nodes['trade-status'].textContent,/действующий предпросмотр/);assert.equal(f.count('exchange_preview'),1);
});
test('new policy revision invalidates an open bot approval without starting',async()=>{
 const f=fixture({enabled:false});await f.ready();await f.nodes['bot-start'].onclick();f.snapshot.trading_settings=policy(1,'high');f.send();assert.equal(f.nodes['review-sheet'].hidden,true);f.nodes['review-ack'].checked=true;await f.nodes['review-confirm'].onclick();assert.equal(f.count('start_autobot'),0);
});
test('explicit corrupt policy discards old risk settings and blocks launches without remote recovery',async()=>{
 const f=fixture({enabled:false});await f.ready();f.snapshot.trading_settings={policy_valid:false,policy_error:'Исправьте настройки на компьютере'};f.send();assert.equal(f.nodes['bot-start'].disabled,true);assert(f.groups['[data-risk]'].every(button=>button.disabled));assert.match(f.nodes['bot-blocker'].textContent,/Исправьте настройки/);await f.nodes['bot-start'].onclick();assert.equal(f.count('autobot_preview'),0);assert.equal(f.count('recover_risk_defaults'),0);
});
test('profile editor sends changed risk fields only and preserves an unchanged reserve',async()=>{
 const f=fixture({enabled:false});await f.ready();await f.nodes['settings-open'].onclick();f.nodes['risk-per_trade_pct'].value='0.75';await f.nodes['profile-save'].onclick();assert.deepEqual(f.calls.find(call=>call.url.endsWith('/save_risk_profile')).body,{args:['low',{risk:{per_trade_pct:'0.0075'}},0]});
});
test('fresh stream does not make an old account snapshot tradable',async()=>{
 const f=fixture();await f.ready();f.advance(6000);f.send();assert.equal(f.nodes['trade-preview'].disabled,true);assert.equal(f.nodes['bot-start'].disabled,true);assert.equal(f.nodes['emergency-stop'].disabled,false);await f.submit();assert.equal(f.count('exchange_preview'),0);
});
test('RPC nonce is fresh per request and account refresh is explicit rather than a trade operation',async()=>{
 const f=fixture();await f.ready();await f.nodes['account-refresh'].onclick();const requests=f.calls.filter(call=>call.url.includes('/rpc/'));const nonces=requests.map(call=>call.options.headers['X-Breakout-Request']);assert.equal(new Set(nonces).size,nonces.length);assert.equal(f.count('refresh_walt_account'),1);assert.equal(f.count('exchange_preview'),0);assert.equal(f.count('exchange_enable'),0);
});
test('session expiry hides old funds and closes events without writing any trades',async()=>{
 const f=fixture();await f.ready();f.advance(60001);f.intervals.find(item=>item.delay===1000).callback();assert.equal(f.nodes['balance-value'].textContent,'—');assert.equal(f.nodes['authenticated-content'].hidden,true);assert.equal(f.sockets[0].closed,true);assert.equal(f.count('exchange_confirm'),0);
});
test('untrusted market names are escaped and no raw payload or tokens are rendered',async()=>{
 const f=fixture();await f.ready();f.snapshot.market.catalog[0].name='<img src=x onerror=steal()>token';f.send();assert(f.nodes['overview-markets'].innerHTML.includes('&lt;img'));assert(!f.nodes['overview-markets'].innerHTML.includes('<img'));assert(!source.includes('initDataUnsafe'));
});
test('markup is local except official Telegram SDK, includes licensed chart, accessible controls and no emoji',()=>{
 assert(html.includes('https://telegram.org/js/telegram-web-app.js'));assert(html.includes('lightweight-charts.standalone.production.js'));assert(fs.existsSync(path.join(folder,'TRADINGVIEW-LICENSE.txt')));assert(!/\p{Extended_Pictographic}/u.test(html+source));assert(css.includes('safe-area-inset-bottom'));assert(css.includes('focus-visible'));
 for(const match of source.matchAll(/\$\('([^']+)'\)/g))assert(html.includes('id="'+match[1]+'"'),match[1]);
});

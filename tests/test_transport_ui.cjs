'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {webcrypto}=require('node:crypto');
const source=fs.readFileSync(path.join(__dirname,'../src/walt_breakout/ui/transport.js'),'utf8');
const response=(value,{ok=true,type='application/json; charset=utf-8',invalid=false}={})=>({
 ok,headers:{get:name=>name.toLowerCase()==='content-type'?type:null},
 json:async()=>{if(invalid)throw new SyntaxError('Unexpected token <');return value;}
});
function fixture({protocol='http:',reply}={}){
 const calls=[],footer={textContent:''};let oldCalls=0;
 const fetch=async(...args)=>{
  calls.push(args);if(reply){const value=await reply(...args);if(value!==undefined)return value;}
  return response(args[0]==='/api/v1/session'?{ok:true,csrf:'session-test-csrf'}:{ok:true,result:{ready:true}});
 };
 const window={location:{protocol},crypto:webcrypto,pywebview:{api:{dangerous:()=>{oldCalls++;}}}};
 const context={window,fetch,Uint8Array,document:{getElementById:id=>id==='footer-status'?footer:null}};
 vm.createContext(context);vm.runInContext(source,context);
 return {transport:window.BreakoutTransport,calls,footer,oldCalls:()=>oldCalls};
}

test('session handshake is same origin, uncached and performs no command',async()=>{
 const f=fixture();await f.transport.ready;assert.equal(f.calls.length,1);
 assert.equal(f.calls[0][0],'/api/v1/session');assert.equal(f.calls[0][1].credentials,'same-origin');assert.equal(f.calls[0][1].cache,'no-store');
 assert(Object.isFrozen(f.transport));assert.equal(f.oldCalls(),0);
});

test('RPC sends only explicit args in JSON body with CSRF and fresh random nonce',async()=>{
 const f=fixture();await f.transport.ready;
 await f.transport.call('save_risk_profile','low',{risk:{capital_limit:'2'}},7);
 await f.transport.call('recover_walt_operations');await f.transport.call('get_state');
 const requests=f.calls.slice(1);assert.equal(requests.length,3);
 const nonces=requests.map(([,options])=>options.headers['X-Breakout-Request']);
 assert(nonces.every(value=>/^[a-f0-9]{48}$/.test(value)));assert.equal(new Set(nonces).size,3);
 for(const [,options] of requests){assert.equal(options.method,'POST');assert.equal(options.credentials,'same-origin');assert.equal(options.cache,'no-store');assert.equal(options.headers['Content-Type'],'application/json');assert.equal(options.headers['X-Breakout-CSRF'],'session-test-csrf');assert.deepEqual(Object.keys(JSON.parse(options.body)),['args']);}
 assert.equal(requests[0][0],'/api/v1/rpc/save_risk_profile');
 assert.deepEqual(JSON.parse(requests[0][1].body),{args:['low',{risk:{capital_limit:'2'}},7]});
 assert.deepEqual(JSON.parse(requests[1][1].body),{args:[]});assert.equal(f.oldCalls(),0);
});

test('commands await one shared handshake before any command fetch',async()=>{
 let release;const f=fixture({reply:url=>url==='/api/v1/session'?new Promise(resolve=>{release=resolve;}):undefined});
 const one=f.transport.call('get_state'),two=f.transport.call('risk_profiles');assert.equal(f.calls.length,1);
 release(response({ok:true,csrf:'one-session'}));await Promise.all([one,two]);assert.equal(f.calls.length,3);
 assert(f.calls.slice(1).every(([,options])=>options.headers['X-Breakout-CSRF']==='one-session'));
});

test('HTML session response reports restart instruction without parsing HTML or invoking Python callbacks',async()=>{
 let jsonCalls=0;const f=fixture({reply:()=>({ok:true,headers:{get:()=> 'text/html'},json:async()=>{jsonCalls++;throw new SyntaxError('<!DOCTYPE HTML');}})});
 await assert.rejects(f.transport.ready,/Сервер приложения недоступен.*заново/);
 await assert.rejects(f.transport.call('save_policy',{}),/Настройки риска не изменены/);
 assert.equal(jsonCalls,0);assert.equal(f.calls.length,1);assert.equal(f.oldCalls(),0);assert(!f.footer.textContent.includes('<'));
});

test('HTML returned for a write fails clearly and is not retried',async()=>{
 const f=fixture({reply:url=>url.includes('/rpc/')?response(null,{type:'text/html'}):undefined});await f.transport.ready;
 await assert.rejects(f.transport.call('start_autobot','approved-id'),/Сервер приложения недоступен/);
 assert.equal(f.calls.filter(([url])=>url.includes('/rpc/')).length,1);
});

test('invalid JSON response uses a controlled error and never leaks parser contents',async()=>{
 const f=fixture({reply:url=>url.includes('/rpc/')?response(null,{invalid:true}):undefined});await f.transport.ready;
 await assert.rejects(f.transport.call('get_state'),error=>error.message.includes('некорректный ответ')&&!error.message.includes('<'));
 assert.equal(f.calls.length,2);
});

test('JSON content type is checked without case sensitivity',async()=>{
 const f=fixture({reply:()=>response({ok:true,csrf:'case-csrf'},{type:'Application/JSON; Charset=UTF-8'})});
 await f.transport.ready;assert.equal((await f.transport.call('get_state')).ok,true);
});

test('HTTP rejected write is sent once with no retry or callback fallback',async()=>{
 const f=fixture({reply:url=>url.includes('/rpc/')?response({ok:false,message:'Предпросмотр использован'},{ok:false}):undefined});await f.transport.ready;
 await assert.rejects(f.transport.call('exchange_confirm','one-use'),/Предпросмотр использован/);
 assert.equal(f.calls.length,2);assert.equal(f.oldCalls(),0);
});

test('uncertain network write is never automatically repeated',async()=>{
 const f=fixture({reply:url=>{if(url.includes('/rpc/'))throw new Error('Соединение прервано');}});await f.transport.ready;
 await assert.rejects(f.transport.call('exchange_confirm','one-use'),/Соединение прервано/);assert.equal(f.calls.length,2);
});

test('failed authorization stays failed without another handshake or command',async()=>{
 const f=fixture({reply:()=>response({ok:false,message:'Сеанс истёк'},{ok:false})});
 await assert.rejects(f.transport.ready,/Сеанс истёк/);await assert.rejects(f.transport.call('get_state'),/Сеанс истёк/);await assert.rejects(f.transport.call('start_autobot','id'),/Сеанс истёк/);assert.equal(f.calls.length,1);
});

test('invalid methods are blocked before creating a command request',async()=>{
 const f=fixture();await f.transport.ready;
 for(const method of ['__class__','get_state/../save_policy','GetState','a'.repeat(65),'constructor?x=1'])await assert.rejects(f.transport.call(method),/Недопустимая команда/);
 assert.equal(f.calls.length,1);
});

test('file protocol never falls back to native object access or creates network requests',async()=>{
 const f=fixture({protocol:'file:'});await assert.rejects(f.transport.ready,/Запустите установленное приложение/);
 await assert.rejects(f.transport.call('get_state'),/Запустите установленное приложение/);assert.equal(f.calls.length,0);assert.equal(f.oldCalls(),0);
});

'use strict';
(()=>{
 const $=id=>document.getElementById(id);
 const esc=value=>String(value??'').replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
 const state={api:null,snapshot:null,items:[],loaded:false,loading:false,busy:false,dirty:false,messageUntil:0,bound:false,wasEditable:false};
 const tuning={mode:'',parameters:null,defaults:null,revision:null,overridden:false,serverEditable:false,loading:false,busy:false,dirty:false,serial:0,needsReload:false,message:'Загрузите параметры выбранной стратегии.'};
 const parameterFields=[
  {key:'lookback',id:'strategy-param-lookback',label:'Окно диапазона',min:5,max:100,integer:true,scale:1},
  {key:'atr_period',id:'strategy-param-atr',label:'Период ATR',min:2,max:100,integer:true,scale:1},
  {key:'ema_fast',id:'strategy-param-ema-fast',label:'Быстрая EMA',min:2,max:50,integer:true,scale:1},
  {key:'ema_slow',id:'strategy-param-ema-slow',label:'Медленная EMA',min:3,max:100,integer:true,scale:1},
  {key:'volume_multiplier',id:'strategy-param-volume',label:'Множитель объёма',min:.5,max:5,scale:1},
  {key:'buffer_atr',id:'strategy-param-buffer',label:'Буфер уровня в ATR',min:0,max:1,scale:1},
  {key:'stop_atr',id:'strategy-param-stop',label:'Стоп в ATR',min:.5,max:5,scale:1},
  {key:'reward_risk',id:'strategy-param-reward',label:'Целевое прибыль / риск',min:1,max:8,scale:1},
  {key:'min_atr_pct',id:'strategy-param-min-atr',label:'Минимальный ATR, % цены',min:.01,max:10,scale:100},
  {key:'max_atr_pct',id:'strategy-param-max-atr',label:'Максимальный ATR, % цены',min:.1,max:50,scale:100},
  {key:'min_body_fraction',id:'strategy-param-body',label:'Минимальная доля тела, %',min:0,max:100,scale:100}
 ];
 const groups={breakout:'Пробои',trend:'Тренд',range:'Диапазон',reversal:'Развороты',momentum:'Импульс',volatility:'Волатильность',adaptive:'Адаптивные режимы'};
 const plain=(value,max)=>typeof value==='string'&&value.length<=max&&!/[\u0000-\u001f\u007f]/.test(value);
 const itemFor=id=>state.items.find(item=>item.id===id);
 const rules=value=>Array.isArray(value)?value.filter(line=>plain(line,600)).slice(0,12):plain(value,3000)?[value]:[];
 const settings=()=>state.snapshot?.trading_settings||{};
 const editable=()=>settings().editable===true;
 const activeId=()=>settings().active_strategy_mode||state.snapshot?.live?.strategy_mode||settings().strategy_mode||'breakout';
 const name=id=>itemFor(id)?.name||id||'—';

 function tuningMessage(text){tuning.message=text;renderParameters();}

 function parameterPayload(values){
  if(!values||typeof values!=='object'||Array.isArray(values))throw new Error('Не получены параметры стратегии.');
  const output={};
  for(const field of parameterFields){
   const native=values[field.key],number=typeof native==='boolean'?NaN:Number(native),shown=number*field.scale;
   if(native===null||native===undefined||native===''||!Number.isFinite(number)||shown<field.min||shown>field.max||(field.integer&&!Number.isInteger(number)))throw new Error('Сервер вернул недопустимое поле «'+field.label+'».');
   output[field.key]=field.integer?number:String(native);
  }
  if(Number(output.ema_fast)>=Number(output.ema_slow)||Number(output.min_atr_pct)>=Number(output.max_atr_pct))throw new Error('Сервер вернул противоречивые периоды или границы ATR.');
  return output;
 }

 function acceptParameters(response,mode){
  const result=response?.result;
  if(response?.ok!==true||!result||result.mode!==mode||!Number.isInteger(result.revision)||result.revision<0)throw new Error(response?.message||'Не получена текущая версия параметров. Обновите их перед сохранением.');
  const values=parameterPayload(result.parameters),defaults=parameterPayload(result.defaults);
  tuning.mode=mode;tuning.parameters=values;tuning.defaults=defaults;tuning.revision=result.revision;
  tuning.overridden=result.overridden===true;tuning.serverEditable=result.editable===true;
  tuning.dirty=false;tuning.needsReload=false;
 }

 function invalidateParameters(){
  tuning.serial++;tuning.mode='';tuning.parameters=null;tuning.defaults=null;tuning.revision=null;
  tuning.overridden=false;tuning.serverEditable=false;tuning.loading=false;tuning.dirty=false;tuning.needsReload=false;
  tuning.message='Загрузите параметры выбранной стратегии.';
  renderParameters();
 }

 function renderParameters(){
  if(!$('strategy-parameters-details'))return;
  const mode=$('strategy-picker-select')?.value,loaded=tuning.mode===mode&&!!tuning.parameters;
  const locked=!editable()||!tuning.serverEditable||!loaded||state.busy||state.loading||tuning.loading||tuning.busy;
  for(const field of parameterFields){
   const input=$(field.id);if(!input)continue;
   input.disabled=locked;
   if(loaded&&!tuning.dirty&&!tuning.busy)input.value=String(Number((Number(tuning.parameters[field.key])*field.scale).toFixed(10)));
   else if(!loaded&&!tuning.busy)input.value='';
  }
  $('strategy-parameters-reload').disabled=state.busy||state.loading||tuning.loading||tuning.busy||!itemFor(mode);
  $('strategy-parameters-save').disabled=locked||tuning.needsReload;
  $('strategy-parameters-reset').disabled=locked||tuning.needsReload;
  $('strategy-parameters-mode').textContent='Параметры: '+name(mode);
  $('strategy-parameters-revision').textContent=loaded?'Версия '+tuning.revision+' · '+(tuning.overridden?'Свои значения':'Стандартные значения'):'Значения ещё не загружены';
  $('strategy-parameters-status').textContent=tuning.loading?'Загружаем текущую версию параметров…':!editable()?'Параметры доступны для просмотра. Для изменения нажмите «Остановить для настройки».':tuning.message;
  $('strategy-parameters-status').classList.toggle('is-error',tuning.needsReload);
  $('strategy-parameters-save').title=tuning.needsReload?'Сначала обновите текущую версию параметров':'';
 }

 async function loadParameters(){
  const mode=$('strategy-picker-select')?.value;
  if(!state.api||!itemFor(mode)||tuning.busy)return;
  const serial=++tuning.serial;tuning.loading=true;tuning.dirty=false;renderParameters();
  try{
   const result=await state.api('strategy_parameters',mode);
   if(serial!==tuning.serial||$('strategy-picker-select').value!==mode)return;
   acceptParameters(result,mode);
   tuning.message='Изменения сохраняются только этой стратегии. Они применятся при следующем запуске.';
  }catch(error){
   if(serial===tuning.serial){tuning.needsReload=true;tuning.serverEditable=false;tuning.message=error.message||'Не удалось загрузить параметры. Повторите обновление.';}
  }finally{if(serial===tuning.serial)tuning.loading=false;renderParameters();}
 }

 function parameterValues(){
  const result={};
  for(const field of parameterFields){
   const raw=String($(field.id).value).trim(),number=Number(raw.replace(',','.'));
   if(!raw||!Number.isFinite(number)||number<field.min||number>field.max||(field.integer&&!Number.isInteger(number)))throw new Error('Поле «'+field.label+'»: допустимо '+field.min+'–'+field.max+(field.integer?', целое число.':'.'));
   result[field.key]=field.integer?number:String(Number((number/field.scale).toFixed(12)));
  }
  if(result.ema_fast>=result.ema_slow)throw new Error('Период быстрой EMA должен быть меньше медленной.');
  if(Number(result.min_atr_pct)>=Number(result.max_atr_pct))throw new Error('Минимальный ATR должен быть меньше максимального.');
  return result;
 }

 async function writeParameters(reset=false){
  const mode=$('strategy-picker-select')?.value;
  if(!editable()||!tuning.serverEditable||tuning.loading||tuning.busy||state.busy||tuning.needsReload||tuning.mode!==mode||!Number.isInteger(tuning.revision))return;
  let values;
  try{values=reset?null:parameterValues();}catch(error){tuningMessage(error.message);return;}
  const revision=tuning.revision;tuning.busy=true;update();
  try{
   const result=await state.api(reset?'reset_strategy_parameters':'save_strategy_parameters',...(reset?[mode,revision]:[mode,values,revision]));
   acceptParameters(result,mode);
   tuning.message=reset?'Стандартные параметры восстановлены. Они применятся при следующем запуске.':'Параметры сохранены. Выбор стратегии, лимиты счёта и запуск не изменены.';
  }catch(error){
   tuning.needsReload=true;
   tuning.message=(error?.message||'Сохранение не подтверждено.')+' Обновите параметры перед повтором.';
  }finally{tuning.busy=false;update();}
 }

 function message(text,error=false){
  if(!$('strategy-picker-status'))return;
  $('strategy-picker-status').textContent=text;
  $('strategy-picker-status').classList.toggle('is-error',error);
  state.messageUntil=Date.now()+7000;
 }

 function validCatalog(items){
  if(!Array.isArray(items)||!items.length||items.length>64)throw new Error('Не получен каталог стратегий.');
  const ids=new Set();
  return items.map(item=>{
   if(!item||typeof item!=='object'||typeof item.id!=='string'||!/^[a-z][a-z0-9_]{0,63}$/.test(item.id)||ids.has(item.id)||!plain(item.name,120)||!item.name.trim())throw new Error('Каталог содержит некорректную стратегию.');
   ids.add(item.id);
   return {id:item.id,name:item.name,category:plain(item.category,60)?item.category:'other',description:plain(item.description,5000)?item.description:'Описание пока недоступно.',entry_rules:rules(item.entry_rules),exit_rules:rules(item.exit_rules),recommended_timeframe:plain(item.recommended_timeframe,100)?item.recommended_timeframe:rules(item.timeframes).join(' / ')};
  });
 }

 function options(items){
  const categories=[...new Set(items.map(item=>item.category))];
  return categories.map(category=>'<optgroup label="'+esc(groups[category]||category)+'">'+items.filter(item=>item.category===category).map(item=>'<option value="'+esc(item.id)+'">'+esc(item.name)+'</option>').join('')+'</optgroup>').join('');
 }

 function describe(){
  const item=itemFor($('strategy-picker-select')?.value);
  if(!item){
   $('strategy-picker-description').textContent=state.loaded?'Выберите стратегию из каталога.':'Каталог загружается.';
   $('strategy-picker-rules').innerHTML='';
   $('strategy-picker-timeframe').textContent='';
   return;
  }
  $('strategy-picker-description').textContent=item.description;
  const entry=item.entry_rules.length?'<strong>Вход</strong><ul>'+item.entry_rules.map(line=>'<li>'+esc(line)+'</li>').join('')+'</ul>':'';
  const exit=item.exit_rules.length?'<strong>Выход</strong><ul>'+item.exit_rules.map(line=>'<li>'+esc(line)+'</li>').join('')+'</ul>':'';
  $('strategy-picker-rules').innerHTML=entry+exit;
  $('strategy-picker-timeframe').textContent=item.recommended_timeframe?'Рабочий интервал: '+item.recommended_timeframe:'';
 }

 function update(){
  if(!$('strategy-picker-select'))return;
  const canEdit=editable(),active=activeId();
  $('strategy-picker-select').disabled=!canEdit||state.loading||state.busy||tuning.busy||!state.loaded;
  $('strategy-picker-save').disabled=!canEdit||state.loading||state.busy||tuning.busy||!itemFor($('strategy-picker-select').value);
  $('strategy-picker-stop').hidden=canEdit;
  $('strategy-picker-stop').disabled=state.busy;
  $('strategy-picker-reload').disabled=state.loading||state.busy;
  $('strategy-picker-active').textContent='Текущая: '+name(active);
  $('strategy-picker-count').textContent=state.loaded?String(state.items.length):'—';
  const real=$('execution-mode')?.value==='walt';
  if($('paper-profile-settings'))$('paper-profile-settings').hidden=real;
  if($('walt-source-profile'))$('walt-source-profile').hidden=!real;
  if(Date.now()>state.messageUntil){
   $('strategy-picker-status').classList.remove('is-error');
   $('strategy-picker-status').textContent=!state.loaded?'Загрузите каталог стратегий.':!canEdit?'Для изменения остановите алгоритм. Открытые позиции и их SL/TP сохраняются.':state.dirty?'Выбор ещё не сохранён. Нажмите «Сохранить стратегию».':'Сохранение выбирает правила анализа. Запуск торговли выполняется отдельно.';
  }
  describe();
  renderParameters();
 }

 async function loadCatalog(){
  if(state.loading||!state.api)return;
  state.loading=true;update();
  try{
   const result=await state.api('get_strategies');
   if(result?.ok!==true)throw new Error('Не удалось загрузить каталог стратегий. Повторите запрос.');
   const items=validCatalog(result.items),previous=$('strategy-picker-select').value;
   state.items=items;state.loaded=true;
   $('strategy-picker-select').innerHTML=options(items);
   $('strategy-picker-select').value=itemFor(previous)&&state.dirty?previous:itemFor(settings().strategy_mode)?settings().strategy_mode:itemFor(activeId())?activeId():'';
   const legacy=$('policy-strategy');
   if(legacy){const chosen=legacy.value;legacy.innerHTML=options(items);legacy.value=itemFor(chosen)?chosen:$('strategy-picker-select').value;}
   if(tuning.mode!==$('strategy-picker-select').value)invalidateParameters();
   if($('strategy-parameters-details')?.open)loadParameters();
   message('Каталог загружен. Доступно стратегий: '+items.length+'.');
  }catch(error){message(error.message||'Каталог стратегий недоступен.',true);}
  finally{state.loading=false;update();}
 }

 async function save(){
  if(state.busy||state.loading||tuning.busy||!editable())return;
  const selected=$('strategy-picker-select').value;
  if(!itemFor(selected)){message('Выберите доступную стратегию из каталога.',true);return;}
  state.busy=true;update();
  try{
   const result=await state.api('save_policy',{strategy_mode:selected});
   if(result?.ok!==true){message(result?.message||'Не удалось сохранить стратегию.',true);return;}
   state.dirty=false;
   if(result.trading_settings&&state.snapshot)state.snapshot={...state.snapshot,trading_settings:result.trading_settings};
   message('Стратегия «'+name(selected)+'» сохранена. Для торговли отдельно нажмите «Запустить».');
  }catch(error){message('Не удалось получить ответ о сохранении. Обновите состояние перед повтором.',true);}
  finally{state.busy=false;update();}
 }

 async function stop(){
  if(state.busy||editable())return;
  state.busy=true;update();
  try{
   const result=await state.api('stop_autobot');
   message(result?.message||(result?.ok?'Остановка запрошена. Дождитесь обновления состояния.':'Не удалось остановить алгоритм.'),result?.ok!==true);
  }catch(error){message('Не получен ответ об остановке. Проверьте состояние приложения.',true);}
  finally{state.busy=false;update();}
 }

 function render(snapshot){
  const previouslyEditable=state.wasEditable;
  state.snapshot=snapshot;
  if(!$('strategy-picker-select'))return;
  if(!editable()){state.dirty=false;tuning.dirty=false;tuning.serverEditable=false;}
  if(state.loaded&&!state.dirty&&!state.busy){
   const selected=settings().strategy_mode||activeId();
   $('strategy-picker-select').value=itemFor(selected)?selected:'';
  }
  update();
  if(tuning.mode&&tuning.mode!==$('strategy-picker-select').value)invalidateParameters();
  if(editable()&&!previouslyEditable&&$('strategy-parameters-details')?.open&&!tuning.loading&&!tuning.busy)loadParameters();
  state.wasEditable=editable();
 }

 function bind({api}){
  state.api=api;
  if(!$('strategy-picker-select')||state.bound)return;
  state.bound=true;
  $('strategy-picker-select').onchange=()=>{state.dirty=true;state.messageUntil=0;invalidateParameters();update();if($('strategy-parameters-details')?.open)loadParameters();};
  $('strategy-picker-save').onclick=save;
  $('strategy-picker-stop').onclick=stop;
  $('strategy-picker-reload').onclick=loadCatalog;
  if($('strategy-parameters-details')){
   $('strategy-parameters-details').ontoggle=()=>{if($('strategy-parameters-details').open)loadParameters();};
   $('strategy-parameters-reload').onclick=loadParameters;
   $('strategy-parameters-save').onclick=()=>writeParameters(false);
   $('strategy-parameters-reset').onclick=()=>writeParameters(true);
   for(const field of parameterFields)$(field.id).oninput=()=>{tuning.dirty=true;tuning.message='Есть несохранённые изменения параметров.';renderParameters();};
  }
  loadCatalog();
 }

 window.StrategyPicker={bind,render,loadCatalog,getName:name,names:()=>Object.fromEntries(state.items.map(item=>[item.id,item.name])),catalog:()=>state.items.map(item=>({...item,entry_rules:[...item.entry_rules],exit_rules:[...item.exit_rules]}))};
})();

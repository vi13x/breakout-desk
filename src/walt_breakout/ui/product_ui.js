'use strict';

(() => {
  const $ = id => document.getElementById(id);
  const ids = ['low', 'medium', 'high'];
  const names = {low:'Низкий', medium:'Средний', high:'Высокий'};
  const state = {api:null, onRefresh:null, snapshot:null, policy:null, executor:null, onboarding:null,
    policyError:null, connectionError:null, busy:false, starting:false, loading:false, bound:false, editor:null, preview:null,
    resumeChoice:null, capitalDirty:false, serial:0,accountOperation:null,accountFeedback:null,
    operator:{open:false,busy:false,devices:[],selected:'',pairingAvailable:false,executorVerified:false,
      pairing:null,transfer:null,serial:0,message:'Обновите состояние исполнителя.'}};
  const fields = [
    ['per_trade_pct','На автоматическую сделку, %',100,.05,2],
    ['manual_per_trade_pct','На ручную сделку, %',100,.05,3],
    ['total_risk_pct','Общий риск позиций, %',100,.1,5],
    ['daily_loss_pct','Дневной лимит потерь, %',100,.1,10],
    ['max_drawdown_pct','Максимальная просадка, %',100,.5,25],
    ['max_notional_pct','Общий номинал позиций, %',100,1,95],
    ['max_positions','Открытых позиций одновременно',1,1,10,true],
    ['reserve_quote','Свободный резерв, USDT',1,0,1000],
    ['max_entries_per_day','Новых входов в сутки',1,1,100,true],
    ['cooldown_seconds','Пауза после сделки, мин',1/60,0,1440],
    ['max_hold_minutes','Лимит удержания, мин',1,1,1440,true]
  ];
  const numeric = value => value === null || value === undefined || value === '' || typeof value === 'boolean' ? NaN : Number(String(value).replace(',', '.'));
  const fmt = (value, digits=2) => Number.isFinite(numeric(value)) ? numeric(value).toLocaleString('ru-RU',{maximumFractionDigits:digits}) : '—';
  const text = (id, value) => {if ($(id)) $(id).textContent = String(value ?? '');};
  const visible = (id, yes) => {if ($(id)) $(id).hidden = !yes;};
  const errorMessage = error => typeof error?.message === 'string' ? error.message.slice(0,500) : 'Запрос не завершён. Обновите состояние перед повторным действием.';
  const status = message => text('product-status',message);
  const canEdit = () => !!state.policy && !state.policyError && !state.connectionError && !state.busy && !state.starting &&
    state.snapshot?.trading_settings?.editable !== false && !state.snapshot?.bot?.running &&
    !state.snapshot?.live?.enabled && !state.onboarding?.running;
  const activeProfile = () => state.policy?.profile_id;
  const profile = id => state.policy?.profiles?.find(item => item.id === id);
  const revisionValid = revision => Number.isSafeInteger(revision) && revision >= 0;
  const accountKey = wallet => JSON.stringify([wallet?.connection_status,wallet?.connected,wallet?.trading_scope,wallet?.message]);

  async function call(method, ...args) {
    const api = state.api || window.BreakoutTransport?.call;
    if (typeof api !== 'function') throw new Error('Соединение с приложением ещё не готово.');
    return api(method, ...args);
  }

  function acceptPolicy(value) {
    if (!value || !ids.includes(value.profile_id) || !revisionValid(value.revision) ||
      !Array.isArray(value.profiles) || value.profiles.length !== 3 ||
      ids.some(id => !value.profiles.some(item => item.id === id && item.risk && item.defaults)) || !value.risk)
      throw new Error('Не получена проверенная версия профилей риска.');
    if (state.policy && value.revision < state.policy.revision) return;
    if (state.preview && state.preview.policy_revision !== value.revision) closePreview();
    state.policy = value; state.policyError = null;state.connectionError = null;
  }

  function policyFailure(response) {
    state.policy = null;
    state.policyError = {message:response?.policy_error || response?.message || 'Профили риска недоступны. Торговля заблокирована.',
      fingerprint:response?.recovery_fingerprint || response?.policy_fingerprint || response?.fingerprint};
    state.connectionError = null;
    closePreview();
  }

  function connectionFailure(error) {
    state.connectionError = errorMessage(error);
    closePreview();
  }

  async function refresh() {
    if (state.loading) return;
    state.loading = true;
    const serial = ++state.serial;
    try {
      const responses = await Promise.allSettled([call('risk_profiles'),call('executor_settings'),call('onboarding_state')]);
      if (serial !== state.serial) return;
      const [risk, executor, onboarding] = responses;
      if (risk.status === 'fulfilled' && risk.value?.ok && risk.value.result?.policy_valid === false)
        policyFailure(risk.value.result);
      else if (risk.status === 'fulfilled' && risk.value?.ok) {
        try {acceptPolicy(risk.value.result);} catch(error) {connectionFailure(error);}
      } else connectionFailure(risk.status === 'fulfilled' ?
        new Error(risk.value?.message || 'Сервер приложения недоступен. Настройки риска не изменены.') : risk.reason);
      if (executor.status === 'fulfilled' && executor.value?.ok) {
        state.executor = executor.value.result;
        if (state.resumeChoice === null) state.resumeChoice = state.executor.resume_available === true &&
          (state.executor.revision === 0 || state.executor.auto_resume === true);
      }
      if (onboarding.status === 'fulfilled' && onboarding.value?.ok) state.onboarding = onboarding.value.result;
    } catch (error) {status(errorMessage(error));}
    finally {state.loading = false; renderAll();}
  }

  function renderAll() {
    const wallet = state.onboarding || {}, current = profile(activeProfile());
    text('product-wallet',wallet.connected ? 'Walt подключён' : 'Подключите Walt');
    text('product-balance',wallet.connected && Number.isFinite(numeric(wallet.available)) ?
      fmt(wallet.available,4)+' '+(typeof wallet.currency === 'string' ? wallet.currency.slice(0,12) : 'USDT') : 'Баланс ещё не получен');
    text('product-strategy',state.policy?.strategy_mode === 'auto_adaptive' ? 'Адаптивный отбор сценария' : 'Выбрана отдельная стратегия');
    for (const id of ids) {
      const button = $('product-risk-'+id), row = profile(id);
      if (button) {
        button.disabled = !canEdit();
        button.setAttribute('aria-pressed',String(id === activeProfile()));
        button.classList.toggle('active',id === activeProfile());
      }
      text('product-risk-'+id+'-value',row ? fmt(numeric(row.risk.per_trade_pct)*100)+'% / сделку' : 'Параметры не получены');
    }
    text('product-customized',current?.customized ? 'Профиль изменён' : 'Стандартный профиль');
    if ($('product-capital') && !state.capitalDirty && document.activeElement !== $('product-capital') && !state.busy)
      $('product-capital').value = state.policy?.risk?.capital_limit ?? '';
    for (const id of ['product-capital-save','product-profile-edit']) if ($(id)) $(id).disabled = !canEdit();
    if ($('product-capital')) $('product-capital').disabled = !canEdit();
    text('product-onboarding-connection',wallet.connected ? wallet.trading_scope ? 'Подключён с торговым разрешением' : 'Подключён для чтения' : 'Не подключён');
    text('product-onboarding-balance',Number.isFinite(numeric(wallet.available)) ? fmt(wallet.available,4)+' '+(wallet.currency || 'USDT') : 'Неизвестен до получения ответа Walt');
    text('product-onboarding-account',wallet.account_ready ? 'Счёт агента проверен' : 'Счёт ещё требует проверки в Walt');
    if(state.accountFeedback && !state.accountOperation && state.accountFeedback.key!==accountKey(wallet))state.accountFeedback=null;
    text('product-onboarding-message',state.accountFeedback?.message || wallet.message ||
      (wallet.connected?'Подключение Walt получено. Состояние счёта проверяется отдельно.':'Нажмите «Подключить Walt». Авторизация откроется в браузере.'));
    for(const id of ['product-connect','product-funding','product-account-refresh','product-account-recover'])if($(id))$(id).disabled=state.busy||state.starting||
      (id==='product-connect' && wallet.connection_status==='connecting');
    text('product-connect',state.accountOperation==='exchange_connect'||wallet.connection_status==='connecting'?'Подключаем Walt…':'Подключить Walt');
    const storage = wallet.secure_storage;
    text('product-storage',typeof storage === 'string' ? storage.slice(0,180) : storage?.persistent_available ? 'Защищённое хранение доступно' : 'Постоянное хранение не подтверждено');
    if ($('product-auto-resume')) {
      $('product-auto-resume').checked = state.resumeChoice === true;
      $('product-auto-resume').disabled = state.busy || state.executor?.resume_available !== true;
    }
    text('product-resume-note',state.executor?.resume_available === true ?
      'Возобновление действует после отдельного одобрения первого запуска и проверки счёта.' :
      'Автовозобновление сейчас недоступно. Ручной запуск остаётся отдельным действием.');
    const fingerprint = state.policyError?.fingerprint;
    visible('product-recovery',!!state.policyError);
    text('product-recovery-error',state.policyError?.message || '');
    if ($('product-recovery-confirm')) $('product-recovery-confirm').disabled = state.busy ||
      !/^[a-f0-9]{64}$/.test(fingerprint || '') || !$('product-recovery-ack')?.checked;
    if (state.policyError) status(state.policyError.message);
    else if (state.connectionError) status(state.connectionError);
    renderEditor(); renderPreview(); renderOperator();
  }

  function render(snapshot) {
    state.snapshot = snapshot;
    const policy = snapshot?.trading_settings;
    if (policy?.policy_valid === false) policyFailure(policy);
    else if (policy?.profiles) {try {acceptPolicy(policy);} catch (error) {connectionFailure(error);}}
    const live = snapshot?.live;
    if (live && !state.loading) state.onboarding = {...state.onboarding,
      connected:live.connection?.connected === true,trading_scope:live.connection?.trading_scope === true,
      available:live.account?.available,currency:live.account?.currency,running:!!snapshot.bot?.running,
      connection_status:live.connection?.status,message:live.connection?.message||live.message};
    renderAll();
  }

  async function mutation(method, args, {editor=false}={}) {
    if (state.busy) return false;
    state.busy = true; renderAll();
    try {
      const response = await call(method,...args);
      if (!response?.ok) throw new Error(response?.message || 'Настройки не сохранены. Обновите их перед повтором.');
      acceptPolicy(response.result);
      if (editor) {state.editor = null;visible('product-profile-modal',false);}
      status(response.message || 'Параметры сохранены. Торговля не запущена.');
      state.onRefresh?.();
      return true;
    } catch (error) {status(errorMessage(error));if(editor)text('product-editor-status',errorMessage(error));return false;}
    finally {state.busy = false; renderAll();}
  }

  async function selectProfile(id) {
    if (!canEdit() || !ids.includes(id)) return;
    await mutation('select_risk_profile',[id,state.policy.revision]);
  }

  async function saveCapital() {
    if (!canEdit()) return;
    const value = numeric($('product-capital')?.value);
    if (!Number.isFinite(value) || value < .5 || value > 1000) {status('Выделенный капитал: от 0,5 до 1000 USDT.');return;}
    if (await mutation('save_risk_profile',[activeProfile(),{risk:{capital_limit:String(value)}},state.policy.revision])) {
      state.capitalDirty = false;renderAll();
    }
  }

  function openEditor() {
    const selected = profile(activeProfile());
    if (!selected) return;
    state.editor = {id:selected.id,revision:state.policy.revision,originalRisk:{...selected.risk}};
    text('product-editor-title','Профиль «'+names[selected.id]+'»');
    text('product-editor-budget','Выделенный капитал '+fmt(state.policy.risk.capital_limit)+' USDT сохраняется при переключении и сбросе профиля.');
    for (const [key,,scale] of fields) if ($('product-field-'+key)) $('product-field-'+key).value =
      String(Number((numeric(selected.risk[key])*scale).toFixed(12)));
    text('product-editor-status','Изменение профиля не запускает торговлю.');
    visible('product-reset-check',false);visible('product-profile-modal',true);renderEditor();
  }

  function renderEditor() {
    const editor = state.editor;
    const locked = !editor || !canEdit() || state.policy.revision !== editor.revision;
    for (const [key] of fields) if ($('product-field-'+key)) $('product-field-'+key).disabled = locked;
    for (const id of ['product-profile-save','product-profile-reset','product-reset-confirm']) if ($(id)) $(id).disabled = locked;
    if (editor && state.policy?.revision !== editor.revision)
      text('product-editor-status','Профиль изменился в другом окне. Закройте и откройте редактор заново.');
  }

  function readEditor() {
    const risk = {};
    for (const [key,label,scale,min,max,integer] of fields) {
      const value = numeric($('product-field-'+key)?.value);
      if (!Number.isFinite(value) || value < min || value > max || (integer && !Number.isInteger(value)))
        throw new Error(label+': допустимо от '+min+' до '+max+'.');
      const native = Number((value/scale).toFixed(12));
      if (key === 'cooldown_seconds' && !Number.isInteger(native)) throw new Error('Пауза должна задавать целое число секунд.');
      risk[key] = integer || key === 'cooldown_seconds' ? native : String(native);
    }
    if (Math.max(Number(risk.per_trade_pct),Number(risk.manual_per_trade_pct)) > Number(risk.total_risk_pct))
      throw new Error('Риск одной сделки не должен превышать общий риск.');
    if (Number(risk.daily_loss_pct) > Number(risk.max_drawdown_pct)) throw new Error('Дневной лимит превышает лимит просадки.');
    if (Number(risk.reserve_quote) >= numeric(state.policy.risk.capital_limit)) throw new Error('Резерв должен быть меньше выделенного капитала.');
    return {risk:Object.fromEntries(Object.entries(risk).filter(([key,value]) =>
      numeric(value) !== numeric(state.editor.originalRisk[key])))};
  }

  async function saveEditor() {
    if (!state.editor || !canEdit() || state.editor.revision !== state.policy.revision) return;
    try {await mutation('save_risk_profile',[state.editor.id,readEditor(),state.editor.revision],{editor:true});}
    catch(error) {text('product-editor-status',errorMessage(error));}
  }

  function closePreview() {
    state.preview = null;visible('product-start-modal',false);
    if ($('product-start-ack')) $('product-start-ack').checked = false;
  }

  function renderPreview() {
    const preview = state.preview;
    if (!preview) {if ($('product-start-confirm')) $('product-start-confirm').disabled = true;return;}
    const risk = preview.policy?.risk || preview.policy || {};
    text('product-start-policy',(names[preview.policy?.profile_id] || 'Выбранный профиль')+
      ' · риск '+fmt(numeric(risk.per_trade_pct)*100)+'% · общий '+fmt(numeric(risk.total_risk_pct)*100)+
      '% · до '+fmt(risk.max_positions,0)+' позиций · капитал '+fmt(risk.capital_limit)+' USDT · плечо 1×');
    text('product-start-account','Проверенный счёт агента Walt. Привязка счёта повторно проверяется при запуске.');
    text('product-start-resume',preview.auto_resume ? 'Автовозобновление включено после перезапуска с повторной сверкой.' : 'Автовозобновление выключено.');
    const valid = preview.expires_ms > Date.now() && preview.policy_revision === state.policy?.revision;
    text('product-start-expiry',valid ? 'Предпросмотр действует ещё '+Math.max(0,Math.ceil((preview.expires_ms-Date.now())/1000))+' с.' : 'Предпросмотр устарел. Запросите новый.');
    if ($('product-start-confirm')) $('product-start-confirm').disabled = state.busy || !valid || !$('product-start-ack')?.checked;
  }

  async function prepareStart(quick = false) {
    if (state.busy) return;
    if (state.snapshot?.live?.automatic) {status('Автобот уже работает.');return;}
    if (state.capitalDirty) {status('Сначала сохраните выделенный капитал или обновите поле.');return;}
    await refresh();
    if (state.policyError || state.connectionError || !state.policy || !state.onboarding?.connected || !state.onboarding?.trading_scope) {
      visible('product-onboarding-modal',true);renderAll();return;
    }
    state.busy = true;closePreview();renderAll();
    try {
      const desired = state.resumeChoice === true && state.executor?.resume_available === true;
      if (state.executor && state.executor.auto_resume !== desired) {
        const preference = await call('save_executor_settings',{auto_resume:desired},state.executor.revision);
        if (!preference?.ok) throw new Error(preference?.message || 'Не удалось сохранить режим возобновления.');
        state.executor = preference.result;
      }
      const response = await call('autobot_preview');
      const preview = response?.preview || response?.result?.preview;
      const previewRisk = preview?.policy?.risk || preview?.policy || {};
      if (!response?.ok || !preview || typeof preview.id !== 'string' || !preview.id || preview.id.length > 128 ||
        !Number.isFinite(preview.expires_ms) || preview.expires_ms <= Date.now() ||
        !revisionValid(preview.policy_revision) || preview.policy_revision !== state.policy.revision ||
        ['per_trade_pct','total_risk_pct','max_positions','capital_limit'].some(key => !Number.isFinite(numeric(previewRisk[key])) || numeric(previewRisk[key]) <= 0))
        throw new Error(response?.message || 'Не получен актуальный предпросмотр политики.');
      state.preview = preview;
      if (!quick) {
        visible('product-start-modal', true);
        renderPreview();
      }
      return preview;
    } catch (error) {status(errorMessage(error));}
    finally {state.busy = false;renderAll();}
  }

  async function startAutobot() {
    if (state.busy || state.starting) return;
    state.starting = true;renderAll();
    try {await prepareStart();}
    finally {state.starting = false;renderAll();}
  }

  // One-click start for the highlighted header button: same policy checks and
  // the same start_autobot call, but without the separate modal confirmation.
  async function quickStart() {
    if (state.busy || state.starting) return;
    if (state.snapshot?.live?.automatic) {status('Автобот уже работает.');return;}
    state.starting = true;renderAll();
    try {
      const preview = await prepareStart(true);
      if (!preview) return;
      if (preview.expires_ms <= Date.now() || preview.policy_revision !== state.policy?.revision) {
        status('Предпросмотр устарел. Повторите запуск.');return;
      }
      state.busy = true;renderAll();
      const response = await call('start_autobot', preview.id);
      if (!response?.ok) throw new Error(response?.message || 'Запуск не подтверждён.');
      state.preview = null;
      visible('product-start-modal', false);visible('product-onboarding-modal', false);
      status(response.message || 'Автобот Walt запущен. Ожидаем сигнал.');
      state.onRefresh?.();
    } catch (error) {status(errorMessage(error));}
    finally {
      state.busy = false;state.starting = false;
      if ($('product-start-ack')) $('product-start-ack').checked = false;
      renderAll();
    }
  }

  async function confirmStart() {
    const preview = state.preview;
    if (state.busy || !preview || !$('product-start-ack')?.checked || preview.expires_ms <= Date.now() || preview.policy_revision !== state.policy?.revision) return;
    state.busy = true;state.preview = null;renderAll();
    try {
      const response = await call('start_autobot',preview.id);
      if (!response?.ok) throw new Error(response?.message || 'Запуск не подтверждён. Обновите состояние.');
      visible('product-start-modal',false);visible('product-onboarding-modal',false);
      status(response.message || 'Запуск одобрен. Ожидаем готовности исполнителя.');state.onRefresh?.();
    } catch (error) {status(errorMessage(error));text('product-start-expiry','Предпросмотр использован. Для нового действия запросите новый.');}
    finally {state.busy = false;if ($('product-start-ack')) $('product-start-ack').checked = false;renderAll();}
  }

  async function accountAction(method) {
    if (state.busy || state.starting) return;
    const key=accountKey(state.onboarding),progress=method==='exchange_connect'?'Подключаем Walt. Проверяем соединение и открываем авторизацию…':
      method==='exchange_funding'?'Открываем Walt для пополнения…':'Запрашиваем состояние операций Walt…';
    state.busy = true;state.accountOperation=method;state.accountFeedback={key,message:progress};renderAll();
    try {const response = await call(method);if (!response?.ok) throw new Error(response?.message || 'Действие не завершено.');
      state.accountFeedback={key,message:response.message || 'Состояние счёта запрошено.'};status(state.accountFeedback.message);}
    catch(error) {state.accountFeedback={key,message:errorMessage(error)};status(state.accountFeedback.message);}
    finally {state.busy = false;state.accountOperation=null;await refresh();}
  }

  const operatorStatus = message => {state.operator.message=String(message || '').slice(0,600);text('product-operator-status',state.operator.message);};
  const operatorLocal = () => state.operator.executorVerified && state.executor?.role === 'executor';
  const operatorIdle = () => !state.operator.busy && !state.busy && !state.starting;
  const transferAllowed = () => operatorLocal() && operatorIdle() && !state.snapshot?.bot?.running &&
    !state.snapshot?.live?.enabled && !state.onboarding?.running;

  function clearPairing() {
    state.operator.pairing=null;visible('product-pairing-details',false);
    for(const id of ['product-pairing-origin','product-pairing-fingerprint','product-pairing-code']) if($(id))$(id).value='';
    text('product-pairing-expiry','');
  }

  function clearTransfer() {
    state.operator.transfer=null;visible('product-transfer-review',false);
    if($('product-transfer-ack'))$('product-transfer-ack').checked=false;
  }

  function renderOperator() {
    const op=state.operator;
    if(!op.open)return;
    const roles={executor:'Исполнитель',controller:'Пульт управления',retired:'Исполнитель отключён'};
    text('product-operator-role',roles[state.executor?.role] || 'Роль не проверена');
    text('product-operator-runtime',state.snapshot?.bot?.running || state.snapshot?.live?.enabled || state.onboarding?.running ? 'Алгоритм включён' : 'Алгоритм остановлен');
    text('product-operator-status',op.message);
    text('product-pairing-availability',op.pairingAvailable ?
      'HTTPS-исполнитель доступен. Код действует один раз и до пяти минут. Новый код отменяет предыдущий.' :
      'Устройства настраиваются только локально на исполнителе с уже включённым HTTPS. Это окно не запускает сетевой сервер. На удалённом пульте управление сопряжениями недоступно.');
    if($('product-pairing-create'))$('product-pairing-create').disabled=!operatorLocal() || !operatorIdle() || !op.pairingAvailable;
    if($('product-operator-refresh'))$('product-operator-refresh').disabled=!operatorIdle();
    if($('product-operator-recover'))$('product-operator-recover').disabled=!operatorIdle();
    const select=$('product-controller-select');
    if(select){
      const options=[['','Выберите подключённое устройство'],...op.devices.map(row=>[row.id,row.label])].map(([value,label])=>{
        const option=document.createElement('option');option.value=value;option.textContent=label;return option;
      });
      select.replaceChildren(...options);select.value=op.selected;select.disabled=!op.pairingAvailable || !operatorIdle();
    }
    const device=op.devices.find(row=>row.id===op.selected);
    text('product-controller-description',device ? 'Отзыв доступа «'+device.label+'» отключит этот пульт. Торговля на исполнителе продолжится по действующим правилам.' :
      op.devices.length ? 'Подключено устройств: '+op.devices.length+'. Выберите устройство для отзыва доступа.' : 'Подключённых устройств не получено.');
    if($('product-controller-revoke-ack'))$('product-controller-revoke-ack').disabled=!device || !operatorLocal() || !operatorIdle();
    if($('product-controller-revoke'))$('product-controller-revoke').disabled=!device || !operatorLocal() || !operatorIdle() || !$('product-controller-revoke-ack')?.checked;
    if(op.pairing){
      if(op.pairing.expires_ms<=Date.now())clearPairing();
      else{
        visible('product-pairing-details',true);
        for(const [id,key] of [['product-pairing-origin','origin'],['product-pairing-fingerprint','fingerprint'],['product-pairing-code','code']])if($(id))$(id).value=op.pairing[key];
        text('product-pairing-expiry','Код доступен ещё '+Math.ceil((op.pairing.expires_ms-Date.now())/1000)+' с. После успешного сопряжения повторное использование невозможно.');
      }
    }
    if($('product-transfer-prepare'))$('product-transfer-prepare').disabled=!transferAllowed();
    const transfer=op.transfer;
    visible('product-transfer-review',!!transfer);
    if(transfer)text('product-transfer-message',transfer.message+(transfer.expires_ms<=Date.now()?' Предпросмотр истёк. Выполните сверку заново.':''));
    if($('product-transfer-confirm'))$('product-transfer-confirm').disabled=!transfer || !transferAllowed() || transfer.expires_ms<=Date.now() || !$('product-transfer-ack')?.checked;
  }

  async function refreshOperator() {
    const op=state.operator;if(!op.open || !operatorIdle())return;
    op.busy=true;const serial=++op.serial;renderOperator();
    try{
      const [executor,devices]=await Promise.allSettled([call('executor_settings'),call('paired_controllers')]);
      if(!op.open || serial!==op.serial)return;
      op.executorVerified=executor.status==='fulfilled' && executor.value?.ok===true && ['executor','controller','retired'].includes(executor.value.result?.role);
      if(op.executorVerified)state.executor=executor.value.result;
      op.pairingAvailable=devices.status==='fulfilled' && devices.value?.ok===true && Array.isArray(devices.value.result);
      op.devices=op.pairingAvailable ? devices.value.result.slice(0,16).filter(row=>row && /^[a-f0-9]{32}$/.test(row.id || '') && typeof row.label==='string').map(row=>({id:row.id,label:row.label.slice(0,60)})) : [];
      if(!op.devices.some(row=>row.id===op.selected)){op.selected='';if($('product-controller-revoke-ack'))$('product-controller-revoke-ack').checked=false;}
      if(!op.pairingAvailable){
        clearPairing();const failure=devices.status==='fulfilled'?devices.value?.message:errorMessage(devices.reason);
        operatorStatus('Управление устройствами недоступно здесь. Откройте локальный интерфейс HTTPS-исполнителя.'+(failure?' '+String(failure).slice(0,250):''));
      }else operatorStatus(op.executorVerified?'Состояние обновлено. Сопряжение и передача требуют отдельных действий.':'Роль исполнителя не проверена. Изменения заблокированы.');
    }finally{op.busy=false;renderAll();}
  }

  async function operatorAction(method,args,onSuccess) {
    const op=state.operator;if(!op.open || !operatorIdle())return false;
    op.busy=true;state.busy=true;renderAll();
    try{
      const response=await call(method,...args);
      if(response?.ok!==true)throw new Error(response?.message || 'Действие не завершено. Обновите состояние перед повтором.');
      await onSuccess(response);return true;
    }catch(error){operatorStatus(errorMessage(error));return false;}
    finally{op.busy=false;state.busy=false;renderAll();}
  }

  function openOperator() {
    state.operator.open=true;clearPairing();clearTransfer();visible('product-operator-modal',true);renderOperator();return refreshOperator();
  }

  function closeOperator() {
    state.operator.open=false;state.operator.serial++;clearPairing();clearTransfer();visible('product-operator-modal',false);
  }

  async function createPairing() {
    const op=state.operator;if(!operatorLocal() || !op.pairingAvailable)return;
    clearPairing();const serial=op.serial;
    await operatorAction('create_controller_pairing',[],response=>{
      const value=response.result, fingerprint=typeof value?.fingerprint==='string'?value.fingerprint.replaceAll(':','').toLowerCase():'';
      if(!value || !/^https:\/\/[^/?#\s@]+$/.test(value.origin || '') || !/^[a-f0-9]{64}$/.test(fingerprint) ||
        !/^[A-Za-z0-9_-]{16,128}$/.test(value.code || '') || !Number.isSafeInteger(value.expires_ms) || value.expires_ms<=Date.now() || value.expires_ms>Date.now()+600000)
        throw new Error('Не получены проверенные параметры HTTPS-сопряжения. Код не показан.');
      if(!op.open || serial!==op.serial)return;
      op.pairing={origin:value.origin,fingerprint,code:value.code,expires_ms:value.expires_ms};
      operatorStatus('Код создан по вашему запросу. Передайте адрес, отпечаток и код только своему устройству.');
    });
  }

  async function revokeController() {
    const op=state.operator,device=op.devices.find(row=>row.id===op.selected);
    if(!operatorLocal() || !device || !$('product-controller-revoke-ack')?.checked)return;
    const ident=device.id;if($('product-controller-revoke-ack'))$('product-controller-revoke-ack').checked=false;
    if(await operatorAction('revoke_controller',[ident],()=>{
      op.devices=op.devices.filter(row=>row.id!==ident);op.selected='';operatorStatus('Доступ выбранного пульта отозван. Торговля не остановлена.');
    }))state.onRefresh?.();
  }

  async function recoverOperations() {
    await operatorAction('recover_walt_operations',[],response=>{
      const value=response.result;
      if(value?.busy===true){operatorStatus('Сверка уже выполняется. Повторный запрос автоматически не отправляется.');return;}
      const outcomes=Array.isArray(value?.outcomes)?value.outcomes.slice(0,100):[];
      const count=kind=>outcomes.filter(row=>row?.outcome===kind).length;
      operatorStatus('Сверка завершена: подтверждено '+count('confirmed')+', отклонено '+count('rejected')+', без подтверждения '+count('still_unknown')+'. Новые заявки не отправлялись.');
      state.onRefresh?.();
    });
  }

  async function prepareTransfer() {
    if(!transferAllowed())return;
    clearTransfer();clearPairing();const op=state.operator,serial=op.serial;
    await operatorAction('prepare_executor_transfer',[],response=>{
      const value=response.preview;
      if(!value || typeof value.id!=='string' || !/^[a-f0-9]{32}$/.test(value.id))throw new Error('Не получен действующий предпросмотр передачи. Отключение не выполнено.');
      if(!op.open || serial!==op.serial)return;
      op.transfer={id:value.id,expires_ms:Date.now()+90000,message:typeof value.message==='string'?value.message.slice(0,500):'Этот исполнитель будет отключён. На другом устройстве потребуется отдельная авторизация.'};
      operatorStatus('Проверка завершена. Отключение ещё не выполнено. Проверьте и подтвердите действие ниже.');
    });
  }

  async function completeExecutorTransfer() {
    const preview=state.operator.transfer;
    if(!preview || !transferAllowed() || preview.expires_ms<=Date.now() || !$('product-transfer-ack')?.checked)return;
    clearTransfer();closePreview();
    if(await operatorAction('complete_executor_transfer',[preview.id],response=>{
      state.executor={...state.executor,role:'retired',auto_resume:false};state.operator.executorVerified=true;
      state.resumeChoice=false;operatorStatus(response.message || 'Этот исполнитель отключён. Новый исполнитель нужно подключить и запустить отдельно.');state.onRefresh?.();
    }))await refresh();
  }

  function bind({api,onRefresh}={}) {
    if (state.bound) return;
    state.bound = true;state.api = api;state.onRefresh = onRefresh;
    for (const id of ids) if ($('product-risk-'+id)) $('product-risk-'+id).onclick = () => selectProfile(id);
    const handlers = {
      'product-profile-edit':openEditor,'product-capital-save':saveCapital,
      'product-profile-close':()=>{state.editor=null;visible('product-profile-modal',false);},
      'product-profile-save':saveEditor,'product-profile-reset':()=>visible('product-reset-check',true),
      'product-reset-cancel':()=>visible('product-reset-check',false),
      'product-reset-confirm':()=>state.editor && canEdit() ? mutation('reset_risk_profile',[state.editor.id,state.editor.revision],{editor:true}) : null,
      'product-onboarding-open':()=>{visible('product-onboarding-modal',true);return refresh();},
      'product-onboarding-close':()=>visible('product-onboarding-modal',false),
      'product-connect':()=>accountAction('exchange_connect'),'product-funding':()=>accountAction('exchange_funding'),
      'product-account-refresh':refresh,'product-account-recover':()=>accountAction('recover_walt_operations'),
      'product-operator-open':openOperator,'product-operator-close':closeOperator,
      'product-operator-refresh':refreshOperator,'product-pairing-create':createPairing,
      'product-controller-revoke':revokeController,'product-operator-recover':recoverOperations,
      'product-transfer-prepare':prepareTransfer,'product-transfer-cancel':clearTransfer,
      'product-transfer-confirm':completeExecutorTransfer,
      'product-start-cancel':closePreview,'product-start-confirm':confirmStart,
      'product-recovery-confirm':()=>{
        if (state.busy || !$('product-recovery-ack')?.checked || !/^[a-f0-9]{64}$/.test(state.policyError?.fingerprint || '')) return;
        return mutation('recover_risk_defaults',[state.policyError.fingerprint]);
      }
    };
    for (const [id,handler] of Object.entries(handlers)) if ($(id)) $(id).onclick = handler;
    if ($('product-auto-resume')) $('product-auto-resume').onchange = () => {state.resumeChoice = $('product-auto-resume').checked;closePreview();};
    if ($('product-capital')) $('product-capital').oninput = () => {state.capitalDirty = true;closePreview();};
    if ($('product-start-ack')) $('product-start-ack').onchange = renderPreview;
    if ($('product-recovery-ack')) $('product-recovery-ack').onchange = renderAll;
    if ($('product-controller-select')) $('product-controller-select').onchange = () => {state.operator.selected=$('product-controller-select').value;if($('product-controller-revoke-ack'))$('product-controller-revoke-ack').checked=false;renderOperator();};
    if ($('product-controller-revoke-ack')) $('product-controller-revoke-ack').onchange=renderOperator;
    if ($('product-transfer-ack')) $('product-transfer-ack').onchange=renderOperator;
    refresh();
  }

  window.ProductUI = Object.freeze({bind,render,startAutobot,quickStart,refresh});
})();

'use strict';
(() => {
  let csrf = null;
  async function readResponse(response) {
    if (!(response.headers.get('content-type') || '').toLowerCase().includes('application/json'))
      throw new Error('Сервер приложения недоступен. Закройте окно и запустите Breakout Desk заново. Настройки риска не изменены.');
    try {return await response.json();}
    catch (_) {throw new Error('Сервер приложения вернул некорректный ответ. Настройки риска не изменены.');}
  }
  const ready = (async () => {
    if (!['http:', 'https:'].includes(window.location.protocol)) throw new Error('Запустите установленное приложение Breakout Desk');
    const response = await fetch('/api/v1/session', {credentials:'same-origin', cache:'no-store'});
    const value = await readResponse(response);
    if (!response.ok || value.ok !== true || typeof value.csrf !== 'string') throw new Error(value.message || 'Сеанс приложения недоступен');
    csrf = value.csrf;
    return true;
  })();
  const requestId = () => {
    const bytes = new Uint8Array(24);
    window.crypto.getRandomValues(bytes);
    return Array.from(bytes, value => value.toString(16).padStart(2,'0')).join('');
  };
  async function call(method, ...args) {
    if (!/^[a-z][a-z0-9_]{0,63}$/.test(method)) throw new Error('Недопустимая команда приложения');
    await ready;
    const response = await fetch('/api/v1/rpc/'+method, {method:'POST', credentials:'same-origin', cache:'no-store',
      headers:{'Content-Type':'application/json','X-Breakout-CSRF':csrf,'X-Breakout-Request':requestId()},
      body:JSON.stringify({args})});
    const result = await readResponse(response);
    if (!response.ok) throw new Error(result.message || 'Запрос не выполнен');
    return result;
  }
  ready.catch(error => {const node=document.getElementById('footer-status');if(node)node.textContent=error.message;});
  window.BreakoutTransport = Object.freeze({ready,call});
})();

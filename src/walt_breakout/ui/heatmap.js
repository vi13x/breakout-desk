'use strict';
(() => {
  const number = value => value === null || value === undefined || value === '' ? NaN : Number(value);
  const finite = value => Number.isFinite(number(value));
  const categories = {commodities:['metals','energy'],forex:['fx'],indices:['indices','rates']};
  const state = {market:null,prepared:null,selectedSymbol:'',bound:false,open:false,
    nodes:new Map(),smallNodes:new Map(),onSelect:null,observer:null,hovered:null};
  const $ = id => document.getElementById(id);
  const percentage = value => (value > 0 ? '+' : '') + value.toLocaleString('ru-RU',
    {minimumFractionDigits:2,maximumFractionDigits:2}) + '%';
  const compact = value => '$' + value.toLocaleString('ru-RU',
    {notation:'compact',maximumFractionDigits:2});

  // Squarified treemap. Raw bounds preserve each positive weight's exact area;
  // visual gutters are inset afterwards and never change another tile's share.
  function layout(items,width,height,{gap=3}={}) {
    width = Math.max(0,number(width) || 0); height = Math.max(0,number(height) || 0);
    if (!Number.isFinite(width) || !Number.isFinite(height) || !width || !height) return [];
    const rows = items.filter(item => finite(item.weight) && number(item.weight) > 0)
      .map(item => ({...item,weight:number(item.weight)}))
      .sort((a,b) => b.weight-a.weight || String(a.symbol).localeCompare(String(b.symbol)));
    if (!rows.length) return [];
    const max = rows[0].weight, sum = rows.reduce((s,row) => s+row.weight/max,0);
    const pending = rows.map(row => ({...row,area:(row.weight/max)/sum*width*height}));
    const output = []; let x=0,y=0,w=width,h=height,row=[];
    const worst = (list,side) => {
      const area=list.reduce((s,item)=>s+item.area,0);
      const min=Math.min(...list.map(item=>item.area)), maxArea=Math.max(...list.map(item=>item.area));
      return !min || !area || !side ? Infinity : Math.max(side*side*maxArea/(area*area),area*area/(side*side*min));
    };
    const place = list => {
      const area=list.reduce((s,item)=>s+item.area,0), vertical=w>=h;
      const thickness=Math.min(vertical?w:h,area/(vertical?h:w));
      let cursor=vertical?y:x;
      list.forEach((item,index) => {
        const remaining=(vertical?y+h:x+w)-cursor;
        const length=index===list.length-1 ? Math.max(0,remaining) : Math.min(remaining,item.area/thickness);
        const rawX=vertical?x:cursor,rawY=vertical?cursor:y;
        const rawWidth=vertical?thickness:length,rawHeight=vertical?length:thickness;
        const inset=Math.min(Math.max(0,number(gap)||0)/2,rawWidth/2,rawHeight/2);
        output.push({...item,rawX,rawY,rawWidth,rawHeight,
          x:rawX+inset,y:rawY+inset,width:Math.max(0,rawWidth-2*inset),height:Math.max(0,rawHeight-2*inset)});
        cursor+=length;
      });
      if(vertical){x+=thickness;w=Math.max(0,w-thickness);}else{y+=thickness;h=Math.max(0,h-thickness);}
    };
    while(pending.length) {
      const next=pending[0],side=Math.min(w,h);
      if(!row.length || worst([...row,next],side)<=worst(row,side)){row.push(pending.shift());}
      else{place(row);row=[];}
    }
    if(row.length)place(row);
    return output;
  }

  // Unsupported, missing and stale observations remain distinct from a true 0%.
  function prepare(market={},options={}) {
    const now=finite(options.now)?number(options.now):Date.now(),category=options.category||'all';
    const types=categories[category]||[category],tickers=market.tickers||{};
    const catalog=Array.isArray(market.catalog)?market.catalog:[];
    let rows=catalog.filter(row=>category==='all'||types.includes(row.type)).map(row=>{
      const quote=tickers[row.symbol]||{},updated=number(quote.updated_ms);
      const age=Number.isFinite(updated)?Math.max(0,now-updated):null;
      const available=row.available!==false;
      const fresh=available && !market.stale && Number.isFinite(updated) && updated<=now+5000 &&
        age<=15000 && finite(quote.change24h) && finite(quote.price) && number(quote.price)>0;
      const volume=number(quote.volume24h),change=number(quote.change24h);
      let reason='';
      if(!available)reason='Для этого контракта нет подтверждённого публичного источника.';
      else if(!Number.isFinite(updated)||!finite(quote.price)||!finite(change))reason='Ожидаем подтверждённую котировку.';
      else if(!fresh)reason='Котировка устарела. Цвет появится после свежего обновления.';
      return {...row,quote,age,fresh,reason,change,volume:Number.isFinite(volume)&&volume>=0?volume:null};
    });
    rows.sort((a,b)=>(b.volume??-1)-(a.volume??-1)||a.symbol.localeCompare(b.symbol));
    const categoryCount=rows.length,limit=options.limit==='all'?Infinity:number(options.limit)||60;
    rows=rows.slice(0,Math.max(0,limit));
    const equal=options.weight==='equal';
    const main=rows.filter(row=>equal||row.volume>0).map(row=>({...row,weight:equal?1:row.volume}));
    const unweighted=equal?[]:rows.filter(row=>!(row.volume>0));
    return {rows,main,unweighted,equal,categoryCount,total:catalog.length,
      fresh:rows.filter(row=>row.fresh).length,unsupported:rows.filter(row=>row.available===false).length};
  }

  function palette(row) {
    if(!row.fresh)return {background:'#222d3c',border:'#344253',foreground:'#b5c1d2'};
    const value=row.change,t=Math.min(Math.abs(value)/10,1);
    if(!value)return {background:'#293a3a',border:'#405451',foreground:'#d3e7df'};
    const start=value>0?[28,72,57]:[85,35,49],end=value>0?[24,161,106]:[208,48,72];
    const rgb=start.map((channel,i)=>Math.round(channel+(end[i]-channel)*t));
    return {background:`rgb(${rgb.join(',')})`,border:value>0?'#6bd3a64d':'#ff8c9b42',
      foreground:value>0?'#d3f8e5':'#ffe0e4'};
  }
  function tooltip(row,event) {
    if(!state.open)return;
    const tip=$('heatmap-tooltip');tip.replaceChildren();
    const title=document.createElement('strong');title.textContent=row.symbol;
    const name=document.createElement('span');name.className='heatmap-tooltip-name';name.textContent=row.name||row.symbol;
    tip.append(title,name);
    const fields=[['Изменение за 24 ч',row.fresh?percentage(row.change):'Нет свежих данных'],
      ['Объём за 24 ч',row.volume!==null?compact(row.volume):'Не подтверждён']];
    if(finite(row.quote.price))fields.push(['Последняя цена','$'+number(row.quote.price).toLocaleString('ru-RU',
      {maximumSignificantDigits:8})]);
    if(row.age!==null)fields.push(['Возраст котировки',Math.floor(row.age/1000)+' с']);
    for(const [label,value] of fields){const line=document.createElement('div');
      const key=document.createElement('span'),val=document.createElement('b');
      key.textContent=label;val.textContent=value;line.append(key,val);tip.append(line);}
    const note=document.createElement('p');note.textContent=row.reason||'Нажмите, чтобы открыть свечной график.';tip.append(note);
    tip.hidden=false;
    const bounds=$('heatmap-view').getBoundingClientRect(),source=event?.currentTarget?.getBoundingClientRect();
    const px=event?.clientX??(source?source.x+source.width/2:bounds.x+16);
    const py=event?.clientY??(source?source.y+source.height:bounds.y+16);
    let left=px-bounds.x+15,top=py-bounds.y+15;
    if(left+tip.offsetWidth>bounds.width-10)left=px-bounds.x-tip.offsetWidth-13;
    if(top+tip.offsetHeight>bounds.height-10)top=py-bounds.y-tip.offsetHeight-13;
    tip.style.left=Math.max(8,left)+'px';tip.style.top=Math.max(8,top)+'px';
  }
  function hideTooltip(){const tip=$('heatmap-tooltip');if(tip)tip.hidden=true;state.hovered=null;}
  function select(row){hide();if(state.onSelect)state.onSelect(row.symbol);
    else window.dispatchEvent(new CustomEvent('marketselect',{detail:{symbol:row.symbol}}));}
  function makeTile(small=false) {
    const button=document.createElement('button');button.type='button';
    button.className=small?'heatmap-small-tile':'heatmap-tile';
    const symbol=document.createElement('strong'),change=document.createElement('span'),name=document.createElement('small');
    symbol.className='heatmap-tile-symbol';change.className='heatmap-tile-change';name.className='heatmap-tile-name';
    button.append(symbol,change,name);
    button.addEventListener('click',()=>select(button._marketRow));
    button.addEventListener('pointerenter',event=>{state.hovered=button;tooltip(button._marketRow,event);});
    button.addEventListener('pointermove',event=>tooltip(button._marketRow,event));
    button.addEventListener('pointerleave',hideTooltip);
    button.addEventListener('focus',event=>{state.hovered=button;tooltip(button._marketRow,event);});
    button.addEventListener('blur',hideTooltip);
    return button;
  }
  function updateTile(button,row) {
    button._marketRow=row;const colors=palette(row);
    button.style.background=colors.background;button.style.borderColor=colors.border;button.style.color=colors.foreground;
    button.classList.toggle('is-neutral',!row.fresh);button.classList.toggle('is-selected',row.symbol===state.selectedSymbol);
    button.children[0].textContent=row.symbol;button.children[1].textContent=row.fresh?percentage(row.change):'—';
    button.children[2].textContent=row.name||row.symbol;
    button.setAttribute('aria-label',row.symbol+', '+(row.fresh?percentage(row.change):row.reason)+' Открыть график.');
    button.setAttribute('aria-describedby','heatmap-tooltip');
  }
  function draw() {
    if(!state.open||!state.prepared)return;
    const stage=$('heatmap-stage'),prepared=state.prepared,bounds=stage.getBoundingClientRect();
    if(!bounds.width||!bounds.height)return;
    const rectangles=layout(prepared.main,bounds.width,bounds.height,{gap:4});
    const active=new Set(rectangles.map(row=>row.symbol));
    for(const [symbol,node]of state.nodes){if(!active.has(symbol)){node.remove();state.nodes.delete(symbol);}}
    stage.querySelector('.heatmap-empty')?.remove();
    if(!rectangles.length){const empty=document.createElement('div');empty.className='heatmap-empty';
      const title=document.createElement('strong'),detail=document.createElement('span');
      title.textContent=prepared.rows.length?'Нет подтверждённого объёма':'В этой категории пока нет рынков';
      detail.textContent=prepared.rows.length?'Выберите равный размер, чтобы увидеть все выбранные контракты.':'Попробуйте другую категорию.';
      empty.append(title,detail);stage.append(empty);}
    for(const row of rectangles){let button=state.nodes.get(row.symbol);
      if(!button){button=makeTile();state.nodes.set(row.symbol,button);stage.append(button);}
      updateTile(button,row);Object.assign(button.style,{left:row.x+'px',top:row.y+'px',width:row.width+'px',height:row.height+'px'});
      const font=Math.max(8,Math.min(38,Math.sqrt(row.width*row.height)*.15,row.width/Math.max(2.6,row.symbol.length*.65),row.height*.28));
      button.style.setProperty('--tile-font',font+'px');
      button.classList.toggle('is-tiny',row.width<45||row.height<32);
      button.classList.toggle('has-name',row.width>155&&row.height>110);
    }
  }
  function update() {
    if(!state.market||!state.bound)return;
    const prepared=prepare(state.market,{category:$('heatmap-category').value,weight:$('heatmap-weight').value,
      limit:$('heatmap-limit').value});state.prepared=prepared;
    $('heatmap-subtitle').textContent=prepared.total+' контрактов Walt · котировки Hyperliquid';
    $('heatmap-coverage').textContent=prepared.rows.length+' из '+prepared.categoryCount+' рынков · '+prepared.fresh+
      ' со свежими данными'+(prepared.rows.length-prepared.fresh?' · '+(prepared.rows.length-prepared.fresh)+' нейтральных':'');
    $('heatmap-size-note').textContent=prepared.equal?
      'Плитки равного размера. Топ выбран по суточному объёму. Нажмите на рынок, чтобы открыть график.':
      'Площадь — суточный номинальный объём Hyperliquid, не капитализация. Нажмите на рынок, чтобы открыть график.';
    const unweighted=$('heatmap-unweighted');unweighted.hidden=!prepared.unweighted.length;
    $('heatmap-unweighted-title').textContent='Нет положительного объёма · '+prepared.unweighted.length;
    const holder=$('heatmap-unweighted-items'),active=new Set(prepared.unweighted.map(row=>row.symbol));
    for(const [symbol,node]of state.smallNodes){if(!active.has(symbol)){node.remove();state.smallNodes.delete(symbol);}}
    for(const row of prepared.unweighted){let button=state.smallNodes.get(row.symbol);
      if(!button){button=makeTile(true);state.smallNodes.set(row.symbol,button);holder.append(button);}updateTile(button,row);}
    draw();
  }
  function show(){if(!state.bound)bind();if(!state.bound)return;state.open=true;$('heatmap-view').hidden=false;
    const terminal=$('heatmap-view').parentElement;terminal.classList.add('heatmap-active');
    terminal.querySelectorAll(':scope > .market-header,:scope > .chart-panel,:scope > .data-panel').forEach(node=>{node.inert=true;});
    $('nav-terminal').classList.remove('active');$('nav-terminal').removeAttribute('aria-current');
    $('nav-heatmap').classList.add('active');$('nav-heatmap').setAttribute('aria-pressed','true');
    requestAnimationFrame(()=>{update();draw();});}
  function hide(){if(!state.bound)return;state.open=false;$('heatmap-view').hidden=true;
    const terminal=$('heatmap-view').parentElement;terminal.classList.remove('heatmap-active');
    terminal.querySelectorAll(':scope > .market-header,:scope > .chart-panel,:scope > .data-panel').forEach(node=>{node.inert=false;});
    $('nav-heatmap').classList.remove('active');$('nav-heatmap').setAttribute('aria-pressed','false');
    $('nav-terminal').classList.add('active');$('nav-terminal').setAttribute('aria-current','page');hideTooltip();}
  function bind(options={}) {
    if(options.onSelect)state.onSelect=options.onSelect;
    if(state.bound||!$('heatmap-view'))return;state.bound=true;
    $('nav-heatmap').addEventListener('click',()=>state.open?hide():show());
    $('open-heatmap').addEventListener('click',show);$('heatmap-close').addEventListener('click',hide);
    $('nav-terminal').addEventListener('click',hide);
    for(const id of ['heatmap-category','heatmap-weight','heatmap-limit'])$(id).addEventListener('change',()=>{hideTooltip();update();});
    document.addEventListener('keydown',event=>{if(event.key==='Escape'&&state.open)hide();});
    if(typeof ResizeObserver!=='undefined'){state.observer=new ResizeObserver(()=>draw());state.observer.observe($('heatmap-stage'));}
    else window.addEventListener('resize',draw);
  }
  function render(market,options={}){state.market=market||{};state.selectedSymbol=options.selectedSymbol||'';if(state.bound)update();}
  const api={bind,render,show,hide,isOpen:()=>state.open,layout,prepare};
  if(typeof window!=='undefined')window.BreakoutHeatmap=api;
  if(typeof module!=='undefined'&&module.exports)module.exports=api;
})();

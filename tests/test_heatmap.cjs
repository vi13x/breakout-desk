'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {layout,prepare} = require('../src/walt_breakout/ui/heatmap.js');

test('treemap preserves weighted area without overlaps at desktop and compact sizes', () => {
  for(const count of [1,2,30,60,130])for(const [width,height]of [[440,410],[900,680]]) {
    const items=Array.from({length:count},(_,i)=>({symbol:'A'+i,weight:Math.exp((i%13)/2)}));
    const rectangles=layout(items,width,height,{gap:4});
    assert.equal(rectangles.length,count);
    const totalWeight=items.reduce((sum,item)=>sum+item.weight,0);
    let covered=0;
    for(const rect of rectangles) {
      assert(rect.x>=0&&rect.y>=0&&rect.width>=0&&rect.height>=0);
      assert(rect.x+rect.width<=width+1e-7&&rect.y+rect.height<=height+1e-7);
      const area=rect.rawWidth*rect.rawHeight;covered+=area;
      assert(Math.abs(area/(width*height)-rect.weight/totalWeight)<1e-9);
    }
    assert(Math.abs(covered-width*height)<1e-6);
    for(let i=0;i<rectangles.length;i++)for(let j=i+1;j<rectangles.length;j++) {
      const a=rectangles[i],b=rectangles[j];
      const x=Math.min(a.x+a.width,b.x+b.width)-Math.max(a.x,b.x);
      const y=Math.min(a.y+a.height,b.y+b.height)-Math.max(a.y,b.y);
      assert(!(x>1e-7&&y>1e-7),'tiles overlap');
    }
  }
});

test('geometry handles absent data, zero dimensions and invalid weights', () => {
  assert.deepEqual(layout([],440,300),[]);
  assert.deepEqual(layout([{symbol:'A',weight:1}],0,300),[]);
  assert.deepEqual(layout([{symbol:'A',weight:1}],Infinity,300),[]);
  assert.deepEqual(layout([{symbol:'A',weight:NaN},{symbol:'B',weight:0},
    {symbol:'C',weight:-3},{symbol:'D',weight:Infinity}],440,300),[]);
});

test('equal weights produce equal area and a deterministic tie order', () => {
  const items=[{symbol:'C',weight:1},{symbol:'A',weight:1},{symbol:'B',weight:1}];
  const rectangles=layout(items,440,300);
  assert.deepEqual(rectangles.map(item=>item.symbol),['A','B','C']);
  for(const rect of rectangles)assert(Math.abs(rect.rawWidth*rect.rawHeight-44000)<1e-7);
});

const now=100000;
function fixture() {
  return {stale:false,catalog:[{symbol:'A',type:'crypto',available:true},
    {symbol:'B',type:'stocks',available:false},{symbol:'C',type:'crypto',available:true},
    {symbol:'D',type:'crypto',available:true}],tickers:{
      A:{price:10,change24h:0,volume24h:500,updated_ms:99000},
      C:{price:10,change24h:5,volume24h:50,updated_ms:70000},
      D:{price:10,change24h:-2,volume24h:0,updated_ms:99000}}};
}

test('true zero change remains fresh while stale quotes and unsupported sources are neutral', () => {
  const prepared=prepare(fixture(),{limit:'all',now});
  assert.equal(prepared.fresh,2);
  assert.equal(prepared.rows.find(row=>row.symbol==='A').fresh,true);
  assert.equal(prepared.rows.find(row=>row.symbol==='A').change,0);
  assert.equal(prepared.rows.find(row=>row.symbol==='C').fresh,false);
  assert.equal(prepared.rows.find(row=>row.symbol==='B').fresh,false);
  assert.equal(prepared.unsupported,1);
});

test('volume mode keeps missing and zero volume in a separate list without inventing weights', () => {
  const prepared=prepare(fixture(),{limit:'all',now});
  assert.deepEqual(prepared.main.map(row=>[row.symbol,row.weight]),[['A',500],['C',50]]);
  assert.deepEqual(prepared.unweighted.map(row=>row.symbol),['D','B']);
  assert.equal(prepared.rows.length,prepared.main.length+prepared.unweighted.length);
});

test('equal mode includes every contract, including unavailable sources', () => {
  const prepared=prepare(fixture(),{limit:'all',weight:'equal',now});
  assert.equal(prepared.main.length,4);
  assert.equal(prepared.unweighted.length,0);
  assert(prepared.main.every(row=>row.weight===1));
});

test('global stale state and impossible future timestamps never create live colors', () => {
  assert.equal(prepare({...fixture(),stale:true},{limit:'all',now}).fresh,0);
  const market=fixture();market.tickers.A.updated_ms=now+10000;
  assert.equal(prepare(market,{limit:'all',now}).rows.find(row=>row.symbol==='A').fresh,false);
});

test('category and top filters retain catalog coverage and rank by real volume', () => {
  const prepared=prepare(fixture(),{category:'crypto',limit:1,weight:'equal',now});
  assert.equal(prepared.total,4);assert.equal(prepared.categoryCount,3);
  assert.deepEqual(prepared.rows.map(row=>row.symbol),['A']);
});

import test from 'node:test';
import assert from 'node:assert/strict';
import {createEntry, priceStats, priceHistory, alignShops, offerComparison, offerGroups, buyablePrices, shopClaim, parseMoney, endOfDay, recordPurchase,
  correctPurchase, voidPurchase, removeEntry, restoreEntry, resumeNotifications,
  remainingDays, visibleEntries, updateEntry, purchaseStatistics, statisticsPeriod,
  shiftStatisticsDate, money, signals, overviewSignals} from '../web/wishlist/model.mjs';

const now = '2026-11-18T12:00:00.000Z';
function entry(mode = 'once') {
  return createEntry({url:'https://shop.example.com/product', name:'Test product', category:'Domácnost', mode}, now);
}
const filters = {state:'default',search:'',shop:'',category:'',stock:'',mode:''};
test('overview price and filters use the same verified offer', () => {
  const e = entry();
  e.observations.push({at:now,cents:10000});
  e.overviewOffer = {url:'https://other.example.com/product', availability:'limited',
    status:'ok', current_price_cents:8000, last_price_cents:8000};
  const row = overviewSignals(e, now);
  assert.equal(row.price, 8000);
  assert.equal(row.change, null);
  assert.deepEqual(visibleEntries([e], {...filters,shop:'other.example.com',stock:'limited'}, now), [e]);
  assert.deepEqual(visibleEntries([e], {...filters,shop:'shop.example.com'}, now), []);
  e.overviewOffer = {primary:true, availability:'out_of_stock', status:'ok',
    current_price_cents:null, last_price_cents:10000};
  const known = overviewSignals(e, now);
  assert.equal(known.current, null);
  assert.equal(known.price, 10000);
  assert.equal(known.source.url, e.url);
});
test('the displayed offer carries its own clock, change, price and comparison with the original shop', () => {
  const e = entry();
  e.collection = 'ok';
  e.stats90 = {current:100000,price_change:{at:now,delta:20000}};
  e.observations = [{at:now,cents:100000}];
  const at = '2026-11-18T09:10:00.000Z';
  e.overviewOffer = {primary:false,url:'https://other.example.com/green',status:'ok',
    checked_at:at,last_price_at:at,availability:'in_stock',current_price_cents:75000,
    last_price_cents:75000,price_change:{at,delta:-1500},stock_change:{at,previous:'out_of_stock'}};
  e.automaticOffers = {status:'ready',offers:[{price:'725.00'}]};
  const quote = overviewSignals(e, now);
  assert.equal(quote.source.url,e.overviewOffer.url);
  assert.equal(quote.source.checkedAt,at);
  assert.equal(quote.price,75000);
  assert.equal(quote.change.delta,-1500);
  assert.equal(quote.stockChange.previous,'out_of_stock');
  assert.equal(quote.difference,25000);
  e.stats90.current = null;
  assert.equal(overviewSignals(e,now).difference,null);
  e.overviewOffer = {primary:true,status:'failed',last_price_cents:100000,current_price_cents:null,last_price_at:at};
  const known = overviewSignals(e,now);
  assert.equal(known.current,null);
  assert.equal(known.priceAt,at);
  assert.equal(known.source.url,e.url);
  assert.equal(known.difference,null);
});

test('tracked shops show the two lowest current prices first and keep unpriced shops in the disclosure', () => {
  const original = {id:'A',primary:true,current_price_cents:75000};
  const offers = [
    {id:'B',current_price_cents:null,last_price_cents:100},
    {id:'C',current_price_cents:75000}, {id:'D',current_price_cents:78000},
    original, {id:'E',current_price_cents:72000}, {id:'F',current_price_cents:null},
  ];
  const {visible, more} = offerGroups(offers);
  assert.deepEqual(visible.map(o=>o.id),['E','A']);
  assert.deepEqual(more.map(o=>o.id),['C','D','B','F']);
  assert.equal(offers[0].id,'B');
  assert.deepEqual(offerGroups([offers[0],original]),{visible:[original],more:[offers[0]]});
  assert.equal(offerGroups([offers[0]]).visible.length,0);
});
test('first observed price immediately establishes the average and minimum', () => {
  const e = entry(); e.collection='ok'; e.observations.push({at:now,cents:80000});
  const stats = priceStats(e,now);
  assert.equal(stats.average,80000); assert.equal(stats.minimum,80000); assert.equal(stats.saving,0);
});
test('calendar days have equal weight and missing dates add no invented price', () => {
  const e = entry();e.collection="ok";e.observations=[
    {at:'2026-11-16T08:00:00.000Z',cents:10000},
    {at:'2026-11-16T16:00:00.000Z',cents:20000},
    {at:now,cents:30000},
    {at:'2026-08-01T12:00:00.000Z',cents:100},
    {at:'2026-11-19T12:00:00.000Z',cents:100},
  ];
  const stats=priceStats(e,now);
  assert.equal(stats.average,22500);assert.equal(stats.daily.length,2);assert.equal(stats.minimum,10000);
  assert.equal(stats.latest.cents,30000);
});
test('price trend weights shops equally and marks changes across measured segments', () => {
  const sample = (day, cents, hour = '08') => ({at:`2026-11-${day}T${hour}:00:00.000Z`, cents});
  const result = priceHistory([
    [sample(13,10000), sample(13,12000,'12'), sample(14,10000), sample(14,12000,'12'),
      sample(15,10000), sample(18,9000), sample(18,200,'23')],
    [sample(13,13000), sample(14,13000), sample(15,12000), sample(18,10000)],
  ], now, 90);
  assert.deepEqual(result.daily.map(day => [day.minimum, day.average, day.shops]),
    [[10000,12000,2],[10000,12000,2],[10000,11000,2],[9000,9500,2]]);
  assert.deepEqual(result.segments.map(segment => segment.points.map(day => day.date)),
    [['2026-11-13','2026-11-15'],['2026-11-18']]);
  assert.equal(result.average,11125);
  assert.equal(result.minimum,9000);
});
test('a shop not measured on a day keeps its last price for at most a week', () => {
  const sample = (day, cents, extra = {}) => ({at:`2026-11-${day}T08:00:00.000Z`, cents, ...extra});
  const daily = histories => priceHistory(histories, now, 90).daily.map(day => [day.date.slice(8), day.minimum, day.average, day.shops]);
  const late = alignShops([[sample('16',20000), sample('17',36000)], [sample('16',20000)]], now);
  assert.deepEqual(daily(late), [['16',20000,20000,2],['17',20000,28000,2]]);
  assert.deepEqual(daily(alignShops([[sample('16',20000), sample('17',36000)], [sample('16',20000), sample('17',36000)]], now)),
    [['16',20000,20000,2],['17',36000,36000,2]]);
  // No shop measured on the 5th to the 7th, and the second shop expires after a week.
  assert.deepEqual(daily(alignShops([['04','08','11','12'].map(day => sample(day,30000)), [sample('04',10000)]], now)),
    [['04',10000,20000,2],['08',10000,20000,2],['11',10000,20000,2],['12',30000,30000,1]]);
  const soldOut = alignShops([[sample('15',30000), sample('17',30000)],
    [sample('15',10000), sample('16',10000,{unavailable:true})]], now);
  assert.deepEqual(daily(soldOut.map(buyablePrices)), [['15',10000,20000,2],['16',30000,30000,1],['17',30000,30000,1]]);
  const single = [sample('15',30000), sample('17',29000)];
  assert.deepEqual(alignShops([single], now), [single]);
});
test('offer comparison uses currently verified prices and their shop histories', () => {
  const primary = {id:'primary', primary:true, current_price_cents:20000};
  const alternative = {id:'alternative', current_price_cents:18000};
  const unavailable = {id:'unavailable', current_price_cents:null, last_price_cents:7000};
  const histories = new Map([
    ['unavailable', [{at:now, cents:7000}]],
    ['alternative', [{at:now, cents:18000}]],
    ['primary', [{at:'2026-11-16T08:00:00.000Z', cents:15000}, {at:now, cents:20000}]],
  ]);
  assert.deepEqual(offerComparison([primary, alternative, unavailable], histories, now),
    {best:alternative, average:17000, shops:2, days:2});
  assert.deepEqual(offerComparison([unavailable, alternative], histories, now),
    {best:alternative, average:18000, shops:1, days:1});
  assert.deepEqual(offerComparison([unavailable], histories, now),
    {best:null, average:null, shops:0, days:0});
  assert.equal(offerComparison([primary, {...alternative, current_price_cents:20000}], histories, now).best, primary);
});
test('usual price is the displayed shop median and needs enough buyable days', () => {
  const day = offset => new Date(Date.parse(now) - offset * 86400000).toISOString();
  const e = entry(); e.collection = 'ok'; e.availability = 'in_stock';
  e.observations = Array.from({length:13}, (_, index) => ({at:day(13 - index), cents:index < 8 ? 10000 : 8000}));
  assert.deepEqual(signals(e,now).usual, {cents:10000,days:13,known:false,percentage:null,notable:false});
  e.observations.push({at:now, cents:8000});
  assert.deepEqual(signals(e,now).usual, {cents:10000,days:14,known:true,percentage:20,notable:true});
  // A long promotion becomes the usual price instead of a permanent bargain.
  e.observations = e.observations.map((row, index) => ({...row, cents:index < 6 ? 10000 : 8000}));
  assert.equal(signals(e,now).usual.percentage,0);
  assert.equal(signals(e,now).usual.notable,false);
  // Production receives the same evidence for the exact displayed shop.
  e.stats90 = {current:10000,usual:10000,usual_days:90};
  e.overviewOffer = {primary:false,url:'https://other.example.com/green',status:'ok',availability:'in_stock',
    current_price_cents:9500,usual_price_cents:10000,usual_days:20};
  assert.equal(overviewSignals(e,now).usual.notable,true);
  e.overviewOffer.current_price_cents = 9501;
  assert.equal(overviewSignals(e,now).usual.notable,false);
  e.overviewOffer.current_price_cents = 11000;
  assert.equal(overviewSignals(e,now).usual.percentage,-10);
  e.overviewOffer.current_price_cents = null;
  assert.equal(overviewSignals(e,now).usual.percentage,null);
});
test('a shop discount claim follows only the displayed current price', () => {
  const e = entry(); e.collection = 'ok'; e.availability = 'in_stock';
  e.stats90 = {current:20200,usual:20200,usual_days:88};
  e.overviewOffer = {primary:true,status:'ok',availability:'in_stock',current_price_cents:20200,original_price_cents:26900};
  const quote = overviewSignals(e,now);
  assert.equal(Math.round(quote.claim.percentage),25);
  assert.equal(quote.claim.notable,true);
  assert.equal(shopClaim(10000,9600).notable,false);
  assert.equal(quote.usual.notable,false);
  e.overviewOffer.current_price_cents = null;
  assert.equal(overviewSignals(e,now).claim,null);
  assert.equal(shopClaim(20200,20200),null);
  assert.equal(shopClaim(undefined,20200),null);
});
test('a discount code belongs only to the displayed current price', () => {
  const e = entry(); e.collection = 'ok'; e.availability = 'in_stock';
  e.overviewOffer = {primary:true,status:'ok',availability:'in_stock',current_price_cents:20200,discount_code:'SYNTHETIC10'};
  assert.equal(overviewSignals(e,now).discountCode,'SYNTHETIC10');
  e.overviewOffer.current_price_cents = null;
  assert.equal(overviewSignals(e,now).discountCode,null);
  e.overviewOffer = null;
  assert.equal(overviewSignals(e,now).discountCode,null);
});
test('sold-out prices stay in history without becoming an achievable minimum or a rise', () => {
  const e = entry(); e.collection = 'ok'; e.availability = 'in_stock';
  e.observations = [{at:'2026-11-16T08:00:00.000Z',cents:10000},
    {at:'2026-11-17T08:00:00.000Z',cents:2000,unavailable:true}, {at:now,cents:10000}];
  assert.equal(signals(e,now).change.delta,0);
  assert.equal(signals(e,now).usual.cents,10000);
  assert.equal(priceHistory([e.observations],now,90).daily.length,3);
  assert.equal(priceHistory([buyablePrices(e.observations)],now,90).minimum,10000);
  e.observations = [{at:now,cents:2000,unavailable:true}];
  assert.equal(signals(e,now).usual,null);
});
test('Prague days end correctly in winter, summer and at clock changes', () => {
  assert.equal(endOfDay('2026-11-18'),'2026-11-18T22:59:59.999Z');
  assert.equal(endOfDay('2026-07-18'),'2026-07-18T21:59:59.999Z');
  assert.equal(endOfDay('2026-03-29'),'2026-03-29T21:59:59.999Z');
  assert.equal(endOfDay('2026-10-25'),'2026-10-25T22:59:59.999Z');
});
test('unavailable stock hides current price while retaining priced history', () => {
  const e=entry();e.collection='ok';e.observations=[{at:now,cents:80000}];e.availability='out_of_stock';
  const stats=priceStats(e,now);assert.equal(stats.current,null);assert.equal(stats.saving,null);
  assert.equal(stats.average,80000);assert.equal(stats.latest.cents,80000);
});
test('failed collection retains the last successfully observed price', () => {
  const e=entry();e.observations=[{at:now,cents:80000}];e.collection='failed';
  assert.equal(priceStats(e,now).latest.cents,80000);
  assert.equal(priceStats(e,now).current,null);
});
test('unverified or inactive offers never rank, match stock or report a recent drop', () => {
  const e = entry();
  e.observations = [{at:now,cents:80000}];
  e.availability = 'in_stock';
  e.stockChange = {at:now,previous:'out_of_stock'};
  e.stats90 = {current:null,price_change:{at:now,delta:-10000}};
  e.collection = 'ok';
  assert.equal(signals(e,now).current,null);
  for (const state of ['failed','pending','blocked','stale','purchased','removed']) {
    e.collection = ['purchased','removed'].includes(state) ? 'ok' : state;
    e.state = e.collection === 'ok' ? state : 'active';
    const row = overviewSignals(e,now);
    assert.deepEqual(signals(e,now),{current:null,change:null,stockChange:null,usual:null});
    assert.equal(row.price,80000);
    assert.equal(row.priceAt,now);
    assert.deepEqual(visibleEntries([e],{...filters,state:'history',stock:'in_stock'},now),[]);
    assert.deepEqual(visibleEntries([e],{...filters,state:'history',stock:'unknown'},now),[e]);
  }
});
test('backdated purchases preserve a later mute and cannot cross a manual resume', () => {
  const e = entry('recurring'), at = '2026-10-10T15:00:00.000Z';
  const values = {price:'50',quantity:1,date:'2026-10-10'};
  const a = recordPurchase(e, values, at);
  const b = recordPurchase(e, {...values,date:'2026-09-01'}, at);
  assert.equal(e.mutedUntil,'2026-11-09T16:00:00.000Z');
  voidPurchase(e,b.id,at);
  resumeNotifications(e);
  const c = recordPurchase(e, values, at);
  voidPurchase(e,c.id,at);
  correctPurchase(e,a.id,{...values,date:'2026-10-09'},at);
  assert.equal(e.mutedUntil,null);
  assert.throws(()=>voidPurchase(e,a.id,at));
});
test('money stays in exact integer haléře and malformed amounts are rejected', () => {
  assert.equal(parseMoney('120,35'),12035);assert.equal(parseMoney('0'),0);
  for(const text of ['1.234','-1','Infinity','1e3','','100000000'])assert.throws(()=>parseMoney(text));
});
test('purchase captures quantity and reference; later prices cannot rewrite saved savings', () => {
  const e=entry();e.observations=[{at:now,cents:100000}];
  const p=recordPurchase(e,{price:'800',quantity:'2',date:'2026-11-18'},now);
  assert.equal(p.unitCents*p.quantity,160000);assert.equal((p.reference-p.unitCents)*p.quantity,40000);
  assert.equal(e.state,'purchased');
  e.observations.push({at:'2026-11-19T12:00:00.000Z',cents:200000});
  correctPurchase(e,p.id,{price:'750',quantity:'2',date:'2026-11-18'},'2026-11-20T12:00:00.000Z');
  assert.equal(p.reference,100000);assert.equal(p.unitCents,75000);
});
test('backdated purchase uses only observations available by that Prague calendar date', () => {
  const e=entry();e.observations=[{at:'2026-07-17T21:00:00.000Z',cents:10000},
    {at:'2026-07-18T21:30:00.000Z',cents:20000},{at:'2026-07-18T22:30:00.000Z',cents:90000}];
  const p=recordPurchase(e,{price:'150',quantity:1,date:'2026-07-18'},now);
  assert.equal(p.reference,15000);
});
test('recurring purchase mutes notifications while keeping entry collectible and visible', () => {
  const e=entry('recurring');recordPurchase(e,{price:'120',quantity:'3',date:'2026-11-18'},now);
  assert.equal(e.state,'active');assert.equal(remainingDays(e,new Date(now)),30);
  assert.equal(visibleEntries([e],filters,now).length,1);
  resumeNotifications(e);assert.equal(e.mutedUntil,null);assert.equal(e.state,'active');
});
test('void restores lifecycle; removal and restoration never reopen a purchased item', () => {
  const e=entry();const p=recordPurchase(e,{price:'120',quantity:1,date:'2026-11-18'},now);
  removeEntry(e,now);restoreEntry(e);assert.equal(e.state,'purchased');
  voidPurchase(e,p.id,now);assert.equal(e.state,'active');assert.ok(p.voidedAt);
});
test('void refuses to overwrite later lifecycle changes', () => {
  const e=entry('recurring');const p=recordPurchase(e,{price:'120',quantity:1,date:'2026-11-18'},now);
  resumeNotifications(e);assert.throws(()=>voidPurchase(e,p.id,now));assert.equal(p.voidedAt,null);
});
test('multiple recurring purchases can be voided newest first without losing original state', () => {
  const e=entry('recurring');const a=recordPurchase(e,{price:'120',quantity:1,date:'2026-11-18'},now);
  const b=recordPurchase(e,{price:'110',quantity:1,date:'2026-11-18'},now);
  voidPurchase(e,b.id,now);voidPurchase(e,a.id,now);assert.equal(e.state,'active');assert.equal(e.mutedUntil,null);
});
test('invalid quantity and future dates cannot partially record a purchase', () => {
  for(const values of [{price:'1',quantity:0,date:'2026-11-18'},{price:'1',quantity:1.2,date:'2026-11-18'},
    {price:'1',quantity:1,date:'2026-11-19'},{price:'1',quantity:1,date:'2026-02-30'}]){
    const e=entry();assert.throws(()=>recordPurchase(e,values,now));assert.equal(e.purchases.length,0);assert.equal(e.state,'active');
  }
});
test('source URL is immutable and text search is case insensitive', () => {
  const e=entry();assert.throws(()=>updateEntry(e,{name:'Other',category:'Dárky',mode:'once',url:'https://other.example.com/'}));
  assert.equal(visibleEntries([e],{...filters,search:'TEST'},now).length,1);
  e.state='purchased';assert.equal(visibleEntries([e],filters,now).length,0);
  removeEntry(e);assert.equal(visibleEntries([e],{...filters,state:'removed'},now).length,1);
});
test('purchase totals use saved categories, current filters and exclude voids', () => {
  const e=entry('recurring');e.observations=[{at:now,cents:100000}];
  const p=recordPurchase(e,{price:'800',quantity:2,date:'2026-11-18'},now);
  updateEntry(e,{name:e.name,category:'Dárky',mode:'recurring',note:''});
  const options={period:'month',date:'2026-11-01',filters:{...filters,category:'Domácnost'}};
  assert.equal(purchaseStatistics([e],options).total.spending,'160000');
  assert.equal(purchaseStatistics([e],options).total.savings,'40000');
  assert.equal(purchaseStatistics([e],{...options,filters:{...filters,category:'Dárky'}}).total.count,0);
  assert.equal(purchaseStatistics([e],{...options,filters:{...filters,search:'other'}}).total.count,0);
  correctPurchase(e,p.id,{price:'1200',quantity:3,date:'2026-11-18'},now);
  assert.equal(purchaseStatistics([e],options).total.savings,'-60000');
  voidPurchase(e,p.id,now);assert.equal(purchaseStatistics([e],options).total.count,0);
});
test('unknown price, missing reference and empty selection never invent known totals', () => {
  const e=entry('recurring');
  e.purchases=[{date:'2026-11-18',quantity:1,unitCents:null,reference:null},
    {date:'2026-11-18',quantity:2,unitCents:10000,reference:null}];
  const options={period:'month',date:'2026-11-01',filters};
  let result=purchaseStatistics([e],options);
  assert.equal(result.categories[0].category,'Nezařazeno');
  assert.deepEqual(result.total,{count:2,unknown_price:1,unknown_reference:1,spending:'20000',savings:null});
  e.purchases.pop();result=purchaseStatistics([e],options);
  assert.equal(result.total.spending,null);assert.equal(result.total.savings,null);
  e.purchases=[];result=purchaseStatistics([e],options);
  assert.equal(result.total.spending,'0');assert.equal(result.total.savings,'0');
});
test('period boundaries cover leap years and navigation crosses years without day clipping', () => {
  assert.deepEqual(statisticsPeriod('month','2024-02-01'),{start:'2024-02-01',end:'2024-02-29'});
  assert.deepEqual(statisticsPeriod('year','2026-11-01'),{start:'2026-01-01',end:'2026-12-31'});
  assert.deepEqual(statisticsPeriod('all','2026-11-01'),{start:null,end:null});
  assert.equal(shiftStatisticsDate('2026-01-31','month',-1),'2025-12-01');
  assert.equal(shiftStatisticsDate('2024-02-29','year',1),'2025-02-01');
  assert.throws(()=>statisticsPeriod('month','2026-02-30'));
});
test('spending totals filter purchase dates rather than creation date', () => {
  const e=entry('recurring');
  for(const date of ['2025-11-18','2026-10-01','2026-11-01']) recordPurchase(e,{price:'10',quantity:1,date},now);
  const options={period:'month',date:'2026-11-01',filters};
  assert.equal(purchaseStatistics([e],options).total.count,1);
  assert.equal(purchaseStatistics([e],{...options,period:'year'}).total.count,2);
  assert.equal(purchaseStatistics([e],{...options,period:'all'}).total.count,3);
});
test('totals and money formatting preserve halere beyond safe integers', () => {
  const e=entry('recurring');
  e.purchases=Array.from({length:101},()=>({category:'Domácnost',unitCents:9999999999,quantity:9999,date:'2026-11-18',reference:0}));
  const result=purchaseStatistics([e],{period:'all',date:'2026-11-01',filters});
  const expected=9999999999n*9999n*101n;
  assert.equal(result.total.spending,String(expected));assert.equal(result.total.savings,String(-expected));
  assert.equal(money(String(expected)).replace(/\s/g,''),'100989899989901,01Kč');
  assert.equal(money('-1').replace(/\s/g,''),'-0,01Kč');
  assert.equal(money(null),'—');
});
test('production adapter requests aggregate statistics without loading entry details', async () => {
  const originalFetch=globalThis.fetch,originalLocation=globalThis.location;
  const calls=[];
  globalThis.location={origin:'https://haven.example.ts.net'};
  globalThis.fetch=async(url,options)=>{
    calls.push({url:String(url),options});
    return {status:200,json:async()=>String(url).endsWith('bootstrap')?{code:'ok',csrf:'a'.repeat(64)}
      :{code:'ok',data:{total:{count:2,spending:'1000',savings:null},categories:[{category:'home',count:2}],
        ...(Object.hasOwn(JSON.parse(options.body).arguments, 'purchase_cursor') && {
          purchases:[{category:'home',quantity:2,spending:'1000',savings:'-10'}], purchase_cursor:'2026-01-01:1',
        })}}};
  };
  try {
    const api=await import('../web/wishlist/api.mjs');
    const result=await api.statistics({period:'year',date:'2026-01-01',filters:{...filters,category:'Domácnost'}});
    assert.equal(result.categories[0].category,'Domácnost');
    assert.equal(calls.length,2);
    const request=JSON.parse(calls[1].options.body);
    assert.equal(request.operation,'web.statistics');assert.equal(request.arguments.filters.category,'home');
    assert.equal(Object.hasOwn(request.arguments, 'purchase_cursor'), false);
    const page=await api.statistics({period:'all',date:'2026-01-01',filters:{...filters,state:'history'},purchaseCursor:null});
    assert.equal(calls.length,3);
    assert.equal(JSON.parse(calls[2].options.body).arguments.purchase_cursor,null);
    assert.deepEqual(page.purchases,[{category:'Domácnost',quantity:2,spending:'1000',savings:'-10'}]);
    assert.equal(page.purchase_cursor,'2026-01-01:1');
  } finally {globalThis.fetch=originalFetch;globalThis.location=originalLocation;}
});

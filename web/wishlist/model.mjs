/** Local interaction model. Money is stored as integer haléře; no shop requests. */
export const categoryNames = {
  uncategorized:'Nezařazeno', home:'Domácnost', personal_care:'Drogerie', gifts:'Dárky',
  kitchen:'Kuchyně', clothing:'Oblečení', fitness:'Fitness',
};
export const CATEGORIES = Object.values(categoryNames);
export const ZONE = 'Europe/Prague';
export function money(value) {
  if (value == null) return '—';
  if (typeof value === 'number') return new Intl.NumberFormat('cs-CZ', {
    style:'currency', currency:'CZK', maximumFractionDigits:value % 100 ? 2 : 0,
  }).format(value / 100);
  const cents = BigInt(value), remainder = (cents < 0n ? -cents : cents) % 100n;
  const whole = cents / 100n, digits = remainder ? 2 : 0;
  return new Intl.NumberFormat('cs-CZ', {style:'currency',currency:'CZK',minimumFractionDigits:digits,maximumFractionDigits:digits})
    .formatToParts(cents < 0n && whole === 0n ? -0 : whole)
    .map(part => part.type === 'fraction' ? String(remainder).padStart(2,'0') : part.value).join('');
}
const pragueDayFormat = new Intl.DateTimeFormat('en-CA', {
  timeZone: ZONE, year: 'numeric', month: '2-digit', day: '2-digit',
});
export const dayKey = value => pragueDayFormat.format(new Date(value));
export const dayShift = (key, days) => new Date(Date.parse(key + 'T12:00:00Z') + days * 86400000).toISOString().slice(0, 10);
export function parseMoney(input) {
  const text = String(input).trim().replace(',', '.');
  if (!/^\d{1,8}(?:\.\d{1,2})?$/.test(text)) throw new Error('Zadej cenu v Kč, nejvýše na dvě desetinná místa.');
  const [whole, fraction = ''] = text.split('.');
  return Number(whole) * 100 + Number(fraction.padEnd(2, '0'));
}
export const inputMoney = cents => cents == null ? '' : (cents / 100).toFixed(2);
export function validURL(input) {
  let url;
  try { url = new URL(input); } catch { throw new Error('Vlož úplný platný odkaz začínající https://.'); }
  if (url.protocol !== 'https:' || url.username || url.password || (url.port && url.port !== '443')) {
    throw new Error('Vlož úplný odkaz začínající https:// bez přihlašovacích údajů.');
  }
  return url.href;
}
export function verifiedStock(entry) {
  return entry.state === 'active' && !entry.removedAt && entry.collection === 'ok';
}

function currentPrice(entry, latest) {
  if (!verifiedStock(entry) || ['out_of_stock','discontinued'].includes(entry.availability)) return null;
  // A null current quote is authoritative even when history is available.
  return entry.stats90 ? entry.stats90.current : latest?.cents ?? null;
}

export function priceStats(entry, at = new Date().toISOString(), days = 90) {
  const end = dayKey(at), start = dayShift(end, 1 - days);
  const buckets = new Map();
  for (const observation of entry.observations) {
    const date = dayKey(observation.at);
    if (observation.at > at || date < start || date > end || !Number.isSafeInteger(observation.cents)) continue;
    const values = buckets.get(date) || [];
    values.push(observation.cents);
    buckets.set(date, values);
  }
  const daily = [...buckets].sort(([a], [b]) => a.localeCompare(b)).map(([date, values]) => ({
    date, cents: values.reduce((a, b) => a + b, 0) / values.length,
  }));
  const observations = entry.observations.filter(o => o.at <= at).sort((a, b) => a.at.localeCompare(b.at));
  const latest = observations.at(-1) || null;
  const average = daily.length ? Math.round(daily.reduce((sum, d) => sum + d.cents, 0) / daily.length) : null;
  const prices = entry.observations.filter(o => o.at <= at && dayKey(o.at) >= start).map(o => o.cents);
  const minimum = prices.length ? Math.min(...prices) : null;
  const current = currentPrice(entry, latest);
  const saving = current != null && average != null ? average - current : null;
  return {daily, average, minimum, latest, current, saving,
    percentage: saving != null && average > 0 ? saving / average * 100 : null,
    ...(days === 90 && entry.stats90 ? entry.stats90 : {})};
}
const CARRY_DAYS = 7;

/**
 * Give every shop its last known price on days when only another shop was measured.
 * Shops are checked at different hours and sometimes miss a day. Without this the
 * lines would follow whichever shop happened to answer instead of the market.
 */
export function alignShops(histories, at) {
  const sorted = histories.map(history => history
    .filter(price => Number.isFinite(Date.parse(price.at)) && price.at <= at)
    .sort((a, b) => a.at.localeCompare(b.at)));
  const measured = new Map();
  for (const price of sorted.flat()) if (!measured.has(dayKey(price.at))) measured.set(dayKey(price.at), price.at);
  const days = [...measured.keys()].sort();
  return sorted.map(history => {
    const own = new Map(history.map(price => [dayKey(price.at), price]));
    const aligned = [...history];
    let last = null, lastDay;
    for (const day of days) {
      if (own.has(day)) [last, lastDay] = [own.get(day), day];
      // The copy keeps the sold-out flag, so a sold-out price never becomes buyable.
      else if (last && day <= dayShift(lastDay, CARRY_DAYS)) aligned.push({...last, at:measured.get(day)});
    }
    return aligned;
  });
}
export function priceHistory(histories, at, days) {
  const end = dayKey(at), start = dayShift(end, 1 - days);
  const combined = new Map();
  let shops = 0;
  for (const history of histories) {
    const shopDays = new Map();
    for (const {at: measured, cents} of history) {
      if (!Number.isSafeInteger(cents) || cents < 0 || !Number.isFinite(Date.parse(measured)) || measured > at) continue;
      const date = dayKey(measured);
      if (date < start || date > end) continue;
      const shop = shopDays.get(date) || {minimum:cents, sum:0, count:0};
      shop.minimum = Math.min(shop.minimum, cents);
      shop.sum += cents;
      shop.count++;
      shopDays.set(date, shop);
    }
    if (shopDays.size) shops++;
    for (const [date, shop] of shopDays) {
      const day = combined.get(date) || {date, minimum:shop.minimum, sum:0, shops:0};
      day.minimum = Math.min(day.minimum, shop.minimum);
      day.sum += shop.sum / shop.count;
      day.shops++;
      combined.set(date, day);
    }
  }
  const daily = [...combined.values()].sort((a, b) => a.date.localeCompare(b.date))
    .map(({date, minimum, sum, shops}) => ({date, minimum, average:Math.round(sum / shops), shops}));
  const segments = [];
  let previous;
  for (const day of daily) {
    if (!previous || dayShift(previous.date, 1) !== day.date) {
      segments.push({points:[day], end:day.date});
    } else {
      const segment = segments.at(-1);
      if (day.minimum !== previous.minimum || day.average !== previous.average) segment.points.push(day);
      segment.end = day.date;
    }
    previous = day;
  }
  return {
    daily, segments, shops,
    minimum: daily.length ? daily.reduce((lowest, day) => Math.min(lowest, day.minimum), Infinity) : null,
    average: daily.length ? Math.round([...combined.values()].reduce((sum, day) => sum + day.sum / day.shops, 0) / daily.length) : null,
  };
}
function currentOffers(offers) {
  return offers.filter(offer => offer.current_price_cents != null).sort((a,b) =>
    a.current_price_cents - b.current_price_cents || Number(Boolean(b.primary)) - Number(Boolean(a.primary)));
}

export function offerGroups(offers) {
  const priced = currentOffers(offers);
  return {visible:priced.slice(0,2), more:[...priced.slice(2), ...offers.filter(o => o.current_price_cents == null)]};
}

export function offerComparison(offers, histories, at) {
  const priced = currentOffers(offers);
  const best = priced[0] ?? null;
  const history = priceHistory(alignShops(priced.map(offer => histories?.get(offer.id) ?? []), at), at, 90);
  return {best, average:history.average, shops:history.shops, days:history.daily.length};
}
export function remainingDays(entry, now = new Date()) {
  return entry.mutedUntil ? Math.max(0, Math.ceil((Date.parse(entry.mutedUntil) - now.getTime()) / 86400000)) : 0;
}
export function entryMatches(entry, filters, source = entry) {
  const state = entry.removedAt ? 'removed' : entry.state;
  if (filters.state === 'default' ? state !== 'active' : !['all', 'history'].includes(filters.state) && state !== filters.state) return false;
  if (filters.state === 'all' && entry.removedAt) return false;
  if (filters.category && entry.category !== filters.category) return false;
  if (filters.shop && new URL(source.url).hostname !== filters.shop) return false;
  if (filters.mode && entry.mode !== filters.mode) return false;
  const stock = verifiedStock(source) ? source.availability : 'unknown';
  if (filters.stock && stock !== filters.stock) return false;
  return entry.name.toLocaleLowerCase('cs').includes(filters.search.trim().toLocaleLowerCase('cs'));
}
/** The shop's own statement, kept apart from the measured comparison. */
export function shopClaim(original, current) {
  if (original == null || current == null || original <= current) return null;
  const percentage = (original - current) / original * 100;
  return {original, percentage, notable:percentage >= USUAL_DIFFERENCE};
}
export const RECENT_DAYS = 7;
export const USUAL_DAYS = 14;
const USUAL_DIFFERENCE = 5;

/** Leave out prices published while the shop verifiably had nothing to sell. */
export const buyablePrices = history => history.filter(price => !price.unavailable);

function usualPrice(entry, current, now) {
  let cents = entry.stats90?.usual ?? null, days = entry.stats90?.usual_days ?? 0;
  if (!entry.stats90) {
    const daily = priceStats({...entry, observations:buyablePrices(entry.observations)}, now).daily
      .map(day => day.cents).sort((a, b) => a - b);
    days = daily.length;
    const middle = Math.floor(days / 2);
    cents = days ? Math.round(days % 2 ? daily[middle] : (daily[middle - 1] + daily[middle]) / 2) : null;
  }
  return compareUsual(cents, days, current);
}

export function compareUsual(cents, days, current) {
  if (cents == null) return null;
  const known = days >= USUAL_DAYS && cents > 0;
  const percentage = known && current != null ? (cents - current) / cents * 100 : null;
  return {cents, days, known, percentage, notable:percentage != null && Math.abs(percentage) >= USUAL_DIFFERENCE};
}

export function signals(entry, now = new Date().toISOString()) {
  const current = currentPrice(entry, entry.observations.at(-1));
  let observed = entry.stats90?.price_change ?? null;
  if (!entry.stats90 && entry.observations.length > 1) {
    // The standalone preview owns its entire price history.
    const [first, ...later] = buyablePrices(entry.observations);
    let previous = first;
    observed = first ? {at:first.at, delta:0} : null;
    for (const observation of later) {
      if (observation.cents !== previous.cents) {
        observed = {at:observation.at, delta:observation.cents - previous.cents};
      }
      previous = observation;
    }
  }
  const recent = at => {
    const age = Date.parse(now) - Date.parse(at);
    return age >= 0 && age < RECENT_DAYS * 86400000;
  };
  const change = current != null && observed ? {
    ...observed, recent:observed.delta !== 0 && recent(observed.at),
  } : null;
  const stockChange = verifiedStock(entry) && recent(entry.stockChange?.at) ? entry.stockChange : null;
  return {current, change, stockChange, usual:usualPrice(entry, current, now)};
}

export function overviewSignals(entry, now) {
  const offer = entry.overviewOffer;
  const source = offer ? {
    state:entry.state, removedAt:entry.removedAt,
    url:offer.url ?? entry.url, availability:offer.availability, collection:offer.status, checkedAt:offer.checked_at,
    observations:[], stats90:{current:offer.current_price_cents,
      price_change:offer.primary ? entry.stats90?.price_change : offer.price_change,
      usual:offer.primary ? entry.stats90?.usual : offer.usual_price_cents,
      usual_days:offer.primary ? entry.stats90?.usual_days : offer.usual_days},
    stockChange:offer.primary ? entry.stockChange : offer.stock_change,
  } : entry;
  const result = signals(source, now);
  const last = entry.observations.at(-1);
  // Only compare two current quotes. A shop difference is separate from
  // a change in the selected shop's own price over time.
  const original = entry.stats90?.current;
  const difference = offer && !offer.primary && result.current != null && original > result.current
    ? original - result.current : null;
  return {...result, source, difference, claim:shopClaim(offer?.original_price_cents, result.current),
    discountCode:result.current == null ? null : offer?.discount_code ?? null,
    price:result.current ?? (offer ? offer.last_price_cents : last?.cents),
    priceAt:offer ? offer.last_price_at : last?.at};
}

export function visibleEntries(entries, filters, now = new Date().toISOString(), measured = null) {
  const data = measured ?? new Map(entries.map(entry => [entry.id, overviewSignals(entry, now)]));
  const recentAt = value => [value.change?.recent ? value.change.at : '', value.stockChange?.at || ''].sort().at(-1);
  return entries.filter(entry => {
    const value = data.get(entry.id);
    if (!entryMatches(entry,filters,value.source)) return false;
    if (filters.event === 'drop') return value.change?.recent && value.change.delta < 0;
    if (filters.event === 'rise') return value.change?.recent && value.change.delta > 0;
    if (filters.event === 'stock') return Boolean(value.stockChange);
    return true;
  }).sort((a, b) => {
    const group = CATEGORIES.indexOf(a.category) - CATEGORIES.indexOf(b.category);
    if (group) return group;
    let order = 0;
    if (filters.sort === 'price') order = (data.get(a.id).current ?? Infinity) - (data.get(b.id).current ?? Infinity);
    if (filters.sort === 'newest') order = b.createdAt.localeCompare(a.createdAt);
    if (filters.sort === 'recent') order = recentAt(data.get(b.id)).localeCompare(recentAt(data.get(a.id)));
    return order || a.name.localeCompare(b.name, 'cs');
  });
}

export function historyCoverage(entry, at, range) {
  const end = dayKey(at), windowStart = dayShift(end, 1 - range);
  const added = dayKey(entry.createdAt);
  const start = added > windowStart ? added : windowStart;
  const observations = entry.observations.filter(observation => observation.at <= at && dayKey(observation.at) >= start);
  const days = new Set(observations.map(observation => dayKey(observation.at))).size;
  const missing = Math.max(0, Math.round((Date.parse(end) - Date.parse(start)) / 86400000) + 1 - days);
  return {start, end, count:observations.length, days, missing};
}
export function statisticsPeriod(period, anchor) {
  if (!['month','year','all'].includes(period) || !/^\d{4}-\d{2}-\d{2}$/.test(anchor)
      || new Date(anchor+'T12:00:00Z').toISOString().slice(0,10) !== anchor) throw new Error('Neplatné období.');
  if (period === 'all') return {start:null,end:null};
  const year = anchor.slice(0,4), month = anchor.slice(5,7);
  const next = new Date(anchor+'T12:00:00Z'); next.setUTCDate(1); next.setUTCMonth(next.getUTCMonth()+1);
  return period === 'year' ? {start:year+'-01-01',end:year+'-12-31'}
    : {start:year+'-'+month+'-01',end:dayShift(next.toISOString().slice(0,10),-1)};
}
export function shiftStatisticsDate(anchor, period, offset) {
  const [year,month] = anchor.split('-').map(Number);
  const shifted = new Date(anchor+'T12:00:00Z');
  shifted.setUTCDate(1);
  if (period === 'year') shifted.setUTCFullYear(year+offset);
  else shifted.setUTCMonth(month-1+offset);
  return shifted.toISOString().slice(0,10);
}
export function purchaseStatistics(entries, {period='month',date=dayKey(new Date()),filters,purchaseCursor}) {
  const {start,end} = statisticsPeriod(period,date);
  const empty = () => ({count:0,unknown_price:0,unknown_reference:0,spending:0n,savings:0n});
  const groups = new Map(CATEGORIES.filter(c => !filters.category || filters.category===c).map(c=>[c,empty()]));
  const purchases = [];
  for (const entry of entries) {
    if (!entryMatches(entry,{...filters,category:''})) continue;
    for (const purchase of entry.purchases) {
      const category = purchase.category || 'Nezařazeno';
      const group = groups.get(category);
      if (!group || purchase.voidedAt || start && (purchase.date < start || purchase.date > end)) continue;
      group.count++;
      const {id, quantity, unitCents, reference} = purchase;
      const spending = unitCents == null ? null : BigInt(unitCents) * BigInt(quantity);
      const savings = spending == null || reference == null ? null : (BigInt(reference) - BigInt(unitCents)) * BigInt(quantity);
      if (spending == null) group.unknown_price++;
      else {
        group.spending += spending;
        if (savings == null) group.unknown_reference++;
        else group.savings += savings;
      }
      if (purchaseCursor !== undefined) purchases.push({id, entry_id:entry.id, label:entry.name, date:purchase.date,
        category, quantity, unit_price:unitCents, reference, spending:spending?.toString() ?? null, savings:savings?.toString() ?? null});
    }
  }
  const total=empty();
  for (const group of groups.values()) for (const key of Object.keys(total)) total[key]+=group[key];
  const project=group=>({...group,
    spending:!group.count || group.count>group.unknown_price ? String(group.spending) : null,
    savings:!group.count || group.count>group.unknown_price+group.unknown_reference ? String(group.savings) : null});
  const result = {period,date,start,end,total:project(total),categories:[...groups].map(([category,group])=>({category,...project(group)}))};
  if (purchaseCursor !== undefined) {
    const offset = Number(purchaseCursor ?? 0), end = offset + 20;
    purchases.sort((a, b) => b.date.localeCompare(a.date) || String(b.id).localeCompare(String(a.id)));
    result.purchases = purchases.slice(offset, end);
    result.purchase_cursor = purchases.length > end ? String(end) : null;
  }
  return result;
}
export function createEntry({url, name, category, mode, note = ''}, now = new Date().toISOString()) {
  if (!CATEGORIES.includes(category) || !['once', 'recurring'].includes(mode)) throw new Error('Vyber kategorii a způsob nákupu.');
  return {id: crypto.randomUUID(), name: name.trim() || new URL(url).hostname, url: validURL(url), category, mode,
    note: note.trim(), createdAt: now, checkedAt: null, availability: 'unknown', collection: 'pending',
    observations: [], purchases: [], state: 'active', mutedUntil: null, removedAt: null, lifecycleRevision: 0};
}
export function updateEntry(entry, patch) {
  if (Object.keys(patch).some(key => !['name', 'category', 'mode', 'note'].includes(key))) throw new Error('Odkaz položky nelze změnit.');
  if (!patch.name?.trim() || !CATEGORIES.includes(patch.category) || !['once', 'recurring'].includes(patch.mode)) {
    throw new Error('Vyplň název, kategorii a způsob nákupu.');
  }
  Object.assign(entry, {...patch, name: patch.name.trim(), note: (patch.note || '').trim()});
}
export function endOfDay(date) {
  // Find the end of a Prague calendar day, including both DST transitions.
  let low = Date.parse(date + 'T00:00:00Z') - 86400000;
  let high = low + 3 * 86400000;
  while (high - low > 1) {
    const middle = Math.floor((low + high) / 2);
    if (dayKey(middle) <= date) low = middle; else high = middle;
  }
  return new Date(low).toISOString();
}
function purchaseValues(entry, values, now) {
  const quantity = Number(values.quantity);
  if (!Number.isInteger(quantity) || quantity < 1 || quantity > 9999) throw new Error('Počet kusů musí být celé číslo od 1 do 9 999.');
  if (!/^\d{4}-\d{2}-\d{2}$/.test(values.date) || values.date > dayKey(now)
      || dayKey(values.date + 'T12:00:00Z') !== values.date) throw new Error('Vyber platné datum, nejpozději dnes.');
  const at = values.date === dayKey(now) ? now : endOfDay(values.date);
  // Reference is captured once at the purchase date, never recalculated on reads.
  const reference = priceStats(entry, at).average;
  return {quantity, unitCents: parseMoney(values.price), date: values.date, reference};
}
// The local preview follows the same Prague calendar as the server.
const localTime = new Intl.DateTimeFormat('en-GB', {timeZone:ZONE, timeStyle:'medium', hourCycle:'h23'});
function purchaseDeadline(purchase) {
  const day = dayShift(purchase.date, 30);
  const time = dayKey(purchase.createdAt) === purchase.date ? localTime.format(new Date(purchase.createdAt)) : '12:00:00';
  // Prefer the first occurrence of an ambiguous time on the autumn transition.
  const summer = new Date(day + 'T' + time + '+02:00');
  return (localTime.format(summer) === time ? summer : new Date(day + 'T' + time + '+01:00')).toISOString();
}
function activePurchases(entry) {
  return entry.purchases.slice(entry.resumedAfter ?? 0).filter(p => !p.voidedAt);
}
function refreshMute(entry, purchases) {
  entry.mutedUntil = purchases.reduce((until, p) => {
    const deadline = purchaseDeadline(p);
    return until && until > deadline ? until : deadline;
  }, purchases[0]?.previous.mutedUntil ?? null);
}
export function recordPurchase(entry, values, now = new Date().toISOString()) {
  if (entry.removedAt || entry.state !== 'active') throw new Error('Tuto položku teď nelze označit jako koupenou.');
  const purchase = {id: crypto.randomUUID(), ...purchaseValues(entry, values, now), category:entry.category, createdAt: now,
    previous: {state: entry.state, mutedUntil: entry.mutedUntil}, voidedAt: null};
  entry.lifecycleRevision++;
  purchase.lifecycleRevision = entry.lifecycleRevision;
  entry.purchases.push(purchase);
  if (entry.mode === 'once') {entry.state = 'purchased'; entry.mutedUntil = null;}
  else refreshMute(entry, activePurchases(entry));
  return purchase;
}
export function correctPurchase(entry, id, values, now = new Date().toISOString()) {
  const purchase = entry.purchases.find(p => p.id === id && !p.voidedAt);
  if (!purchase) throw new Error('Nákup už není k dispozici.');
  const updated = purchaseValues(entry, values, now);
  // Changing only the amount/quantity preserves the original reference.
  if (updated.date === purchase.date) updated.reference = purchase.reference;
  Object.assign(purchase, updated, {correctedAt: now});
  const active = activePurchases(entry);
  if (entry.mode === 'recurring' && active.includes(purchase)) refreshMute(entry, active);
}
export function voidPurchase(entry, id, now = new Date().toISOString()) {
  const purchase = entry.purchases.find(p => p.id === id && !p.voidedAt);
  if (!purchase) throw new Error('Nákup už není k dispozici.');
  if (entry.lifecycleRevision !== purchase.lifecycleRevision) throw new Error('Od nákupu se změnil stav položky. Nejdřív vrať pozdější změny; storno nesmí přepsat novější stav.');
  purchase.voidedAt = now;
  Object.assign(entry, purchase.previous);
  entry.lifecycleRevision++;
  // Permit cancelling an earlier purchase after the latest one has been cancelled.
  const active = activePurchases(entry);
  if (active.length) {
    active.at(-1).lifecycleRevision = entry.lifecycleRevision;
    refreshMute(entry, active);
  }
}
export function removeEntry(entry, now = new Date().toISOString()) {
  if (entry.removedAt) return;
  entry.removedAt = now;
  entry.lifecycleRevision++;
}
export function restoreEntry(entry) {
  if (!entry.removedAt) return;
  entry.removedAt = null;
  entry.lifecycleRevision++;
  const latest = activePurchases(entry).at(-1);
  if (latest) latest.lifecycleRevision = entry.lifecycleRevision;
}
export function resumeNotifications(entry) {
  entry.resumedAfter = entry.purchases.length;
  entry.mutedUntil = null;
  entry.lifecycleRevision++;
}

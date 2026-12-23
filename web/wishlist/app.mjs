import {CATEGORIES, money, dayKey, priceStats, priceHistory, offerComparison, offerGroups, buyablePrices, compareUsual, shopClaim, USUAL_DAYS, remainingDays, visibleEntries, overviewSignals,
  RECENT_DAYS, verifiedStock, validURL,
  createEntry, updateEntry, recordPurchase, correctPurchase, voidPurchase,
  removeEntry, restoreEntry, resumeNotifications, inputMoney, parseMoney,
  purchaseStatistics, shiftStatisticsDate} from './model.mjs';
const live = document.querySelector('meta[name="haven-mode"]')?.content === 'production';
const overviewPath = live ? '/wishlist/' : '/';
const statisticsPath = overviewPath + 'statistics';
const detailPath = live ? /^\/wishlist\/items\/(wi_[a-f0-9]{32})\/?$/ : /^\/items\/([a-zA-Z0-9_-]{1,80})\/?$/;
const fontsReady = prepareFonts();
const api = live ? await import('./api.mjs') : null;
const {demoState} = live ? {demoState: null} : await import('./demo.mjs');

async function prepareFonts() {
  const fonts = document.fonts;
  if (!fonts) return;
  const ready = new Set();
  const options = [['generalSans', '1rem "General Sans"'], ['gambarino', '1rem Gambarino']];
  const requests = options.map(async ([key, font]) => {
    if ((await fonts.load(font)).length) ready.add(key);
  });
  let timer;
  await Promise.race([
    Promise.allSettled(requests),
    new Promise(resolve => { timer = setTimeout(resolve, 1500); }),
  ]);
  clearTimeout(timer);
  // Choose the fonts once per navigation so a late download can't resize visible content.
  for (const key of ready) document.documentElement.dataset[key] = '';
}

const $ = selector => document.querySelector(selector);
const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const paths = {
  back:'m10 6-6 6 6 6M4 12h16',
  previous:'m15 6-6 6 6 6', next:'m9 6 6 6-6 6', statistics:'M4 20h16M6 16v-4m6 4V8m6 8V4',
  plus:'M12 5v14M5 12h14', close:'m6 6 12 12M6 18 18 6', search:'M21 21l-4.4-4.4M19 10.5a8.5 8.5 0 1 1-17 0 8.5 8.5 0 0 1 17 0Z',
  package:'m12 3 8 4.5v9L12 21l-8-4.5v-9L12 3Zm0 9v9m-8-13.5 8 4.5 8-4.5M8 5.25l8 4.5',
  check:'m5 12 4 4L19 6', external:'M14 3h7v7M21 3 11 13M10 3H3v18h18v-7',
  sliders:'M4 7h16M4 17h16M8 4v6m8 4v6', bag:'M5 8h14l1 12H4L5 8Zm4 0V6a3 3 0 0 1 6 0v2',
  repeat:'m17 2 4 4-4 4M3 11V8a2 2 0 0 1 2-2h16M7 22l-4-4 4-4M21 13v3a2 2 0 0 1-2 2H3',
  muted:'M18 8a6 6 0 0 0-10-4M6 6a6 6 0 0 0 0 2c0 7-3 7-3 9h14M10 21h4M3 3l18 18',
  bell:'M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4',
  info:'M12 11v6M12 7h.01M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0Z',
  edit:'m16 3 5 5-12 12-6 1 1-6Z', trash:'M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7M14 10v7',
  more:'M5 12h.01M12 12h.01M19 12h.01', chevron:'m6 9 6 6 6-6',
  priceDown:'M12 5v14m-5-5 5 5 5-5', priceUp:'M12 19V5m-5 5 5-5 5 5',
  refresh:'M20 7v5h-5M4 17v-5h5M6 6a8 8 0 0 1 14 6M4 12a8 8 0 0 0 14 6', restore:'M3 3v6h6M3 9a9 9 0 1 1 1 9',
};
const icon = name => `<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[name] || paths.info}"/></svg>`;
function icons(root = document) { root.querySelectorAll('[data-icon]').forEach(node => node.replaceWith(document.createRange().createContextualFragment(icon(node.dataset.icon)))); }
icons();
const dateFormat = new Intl.DateTimeFormat('cs-CZ', {timeZone:'Europe/Prague', day:'numeric', month:'numeric', year:'numeric'});
const date = value => value ? dateFormat.format(new Date(value)) : 'Zatím neověřeno';
const clockFormat = new Intl.DateTimeFormat('cs-CZ', {timeZone:'Europe/Prague', hour:'numeric', minute:'2-digit'});
const checkedTime = value => value ? `${date(value)} v\u00a0${clockFormat.format(new Date(value))}` : 'Zatím neověřeno';
const numberFormat = new Intl.NumberFormat('cs-CZ');
const selectTrigger = typeof HTMLSelectedContentElement === 'function' && CSS.supports('appearance', 'base-select')
  ? '<button type="button"><selectedcontent></selectedcontent></button>' : '';
for (const field of document.querySelectorAll('select')) field.insertAdjacentHTML('afterbegin', selectTrigger);
const shopName = url => new URL(url).hostname.replace(/^www\./, '');
const imagePath = /^\/wishlist\/api\/image\/[ip]\/[a-f0-9]{32}$/;
const photoLoadTimeout = 5000;
function thumbnail(source, {large = false, lazy = false} = {}) {
  // Only authenticated same-origin raster responses can replace the placeholder.
  const image = imagePath.test(source)
    ? `<img src="${source}" alt="" width="160" height="160"${lazy ? ' loading="lazy"' : ''} decoding="async">` : '';
  return `<span class="thumbnail${large ? ' thumbnail-large' : ''}${image ? ' is-loading' : ''}" aria-hidden="true">${icon('package')}${image}</span>`;
}
function settleThumbnail(event) {
  const image = event.target;
  if (!(image instanceof HTMLImageElement)) return;
  const wrapper = image.closest('.thumbnail');
  if (!wrapper) return;
  wrapper.classList.remove('is-loading');
  if (event.type === 'error') image.remove();
}
document.addEventListener('load', settleThumbnail, true);
document.addEventListener('error', settleThumbnail, true);
const stock = value => ({in_stock:'Skladem',out_of_stock:'Vyprodáno',unknown:'Neověřená dostupnost',preorder:'Předobjednávka',backorder:'Na objednávku',limited:'Omezená dostupnost',discontinued:'Prodej ukončen'}[value] || 'Neověřená dostupnost');
const storageKey = 'haven.wishlist.preview.v1';
let state, lastSaved = null;
if (live) state = {version:1,entries:[]};
else try {
  const saved = localStorage.getItem(storageKey);
  lastSaved = saved;
  state = saved ? JSON.parse(saved) : demoState();
  if (state.version !== 1 || !Array.isArray(state.entries) || state.entries.length > 2000 || state.entries.some(entry =>
    typeof entry.name !== 'string' || !CATEGORIES.includes(entry.category) || !Array.isArray(entry.observations)
    || !Array.isArray(entry.purchases) || !/^https:\/\//.test(entry.url))) throw new Error('Invalid state');
} catch {
  state = demoState();
  $('#storage-error').hidden = false;
  $('#storage-error').textContent = 'Uloženou ukázku se nepodařilo načíst. Zobrazuji výchozí ukázková data.';
}
let selected = null, range = 90, formAction = null, formEntry = null, formPurchase = null, undoAction = null;
let toastTimer, loading = live, loadError = null, detailGeneration = 0, formRequestId = null, formVersion = null;
let eventFilter = '', detailError = null, editorReturn = null, formBusy = false, listGeneration = 0;
let listPhotoWait;
let editorInitialValues;
let previewTimer, previewRequest, suggestedName = '', suggestedCategory = '';
let duplicatePreview = null, savedPreview = null;
const pendingActions = new Map(), refreshing = new Set();
let toastReturn, highlightedId, highlightTimer;
let watchDraft = null, watchView = null, watchErrors = {}, watchRequests = {}, watchBusy = null;
let inbox = null, inboxFailed = false, inboxGeneration = 0;
let offerSearch = null;
let onStatistics = false, statisticsRequest, statisticsTimer;
let statisticsDate, statisticsCursors;
const rendered = new WeakMap();
const collapsedCategories = new Set();
const failedCheck = entry => ['failed','blocked','stale'].includes(entry.collection);

function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

function focusSelector(element) {
  if (!element) return null;
  if (element.id) return '#' + CSS.escape(element.id);
  return ['action', 'id', 'purchase', 'offer', 'range', 'event', 'close', 'shop']
    .filter(key => element.dataset[key] !== undefined)
    .map(key => `[data-${key}="${CSS.escape(element.dataset[key])}"]`).join('') || null;
}

function restoreFocus(selector, fallback, root = document) {
  const replacement = selector && root.querySelector(selector);
  const target = replacement && !replacement.disabled && !replacement.closest('[hidden]') ? replacement : $(fallback);
  target?.focus({preventScroll:true});
}

function renderMarkup(container, markup, fallback) {
  if (rendered.get(container) === markup) return;
  const active = document.activeElement;
  const hadFocus = container.contains(active);
  const selector = hadFocus ? focusSelector(active) : null;
  const open = [...container.querySelectorAll('details[open][id]')].map(detail => detail.id);
  container.innerHTML = markup;
  rendered.set(container, markup);
  for (const id of open) {
    const detail = container.querySelector('#' + CSS.escape(id));
    if (detail) detail.open = true;
  }
  if (hadFocus) restoreFocus(selector, fallback, container);
}

function dismissToast() {
  clearTimeout(toastTimer);
  const toast = $('#toast');
  const hadFocus = toast.contains(document.activeElement);
  toast.hidden = true;
  undoAction = null;
  if (hadFocus) restoreFocus(toastReturn, selected ? '#detail-close' : '#list-title');
}

function toast(message, undo = null) {
  const notice = $('#toast');
  const host = [...document.querySelectorAll('dialog[open]')].at(-1) || document.body;
  if (notice.parentElement !== host) host.append(notice, $('#toast-status'));
  if (!notice.contains(document.activeElement)) toastReturn = focusSelector(document.activeElement);
  clearTimeout(toastTimer);
  undoAction = undo;
  $('#toast-message').textContent = message;
  $('#toast-undo').hidden = !undo;
  notice.hidden = false;
  setText($('#toast-status'), message);
  if (!undo) toastTimer = setTimeout(() => {
    if (!notice.contains(document.activeElement) && !notice.matches(':hover')) dismissToast();
  }, 8000);
}
function commit(change) {
  if (live) throw new Error("Produkční změny musí potvrdit server.");
  const next = structuredClone(state);
  change(next);
  let current;
  try { current = localStorage.getItem(storageKey); } catch { current = lastSaved; }
  if (current !== lastSaved) throw new Error('Ukázka se změnila v jiné kartě. Nejdřív obnov stránku, aby se její změny nepřepsaly.');
  try {
    const serialized = JSON.stringify(next);
    localStorage.setItem(storageKey, serialized);
    lastSaved = serialized;
    $('#storage-error').hidden = true;
  } catch {
    $('#storage-error').hidden = false;
    $('#storage-error').textContent = 'Prohlížeč nedovolil změnu uložit. V této kartě zůstává, po obnovení stránky se může ztratit.';
  }
  state = next; render();
  if (selected) renderDetail();
}
const entryById = id => state.entries.find(entry => entry.id === id);
function filters() {
  return {search:$('#search').value,category:$('#filter-category').value,shop:$('#filter-shop').value,
    stock:$('#filter-stock').value,mode:$('#filter-mode').value,state:$('#filter-state').value,
    sort:$('#sort').value,event:eventFilter};
}
function resetFilters() {
  $('#search').value = '';
  for (const key of ['category','shop','stock','mode']) $(`#filter-${key}`).value = '';
  $('#filter-state').value = 'default';
  eventFilter = '';
  render();
  $('#search').focus();
}
$('#filter-category').insertAdjacentHTML('beforeend', CATEGORIES.map(c => `<option>${escape(c)}</option>`).join(''));
const stockValues = ['in_stock','out_of_stock','unknown','preorder','backorder','limited','discontinued'];
$('#filter-stock').insertAdjacentHTML('beforeend', stockValues.map(value => `<option value="${value}">${stock(value)}</option>`).join(''));
$('#statistics-category').insertAdjacentHTML('beforeend', CATEGORIES.map(c => `<option>${escape(c)}</option>`).join(''));

const events = {drop:'Zlevnění', rise:'Zdražení', stock:'Změny dostupnosti'};
function renderActivity(entries, measured) {
  const counts = {drop:0,rise:0,stock:0};
  let comparable = false;
  for (const entry of entries) {
    const {change, stockChange} = measured.get(entry.id);
    comparable ||= Boolean(change);
    if (change?.recent) counts[change.delta < 0 ? 'drop' : 'rise']++;
    if (stockChange) counts.stock++;
  }
  const buttons = Object.keys(events).filter(key => counts[key] || eventFilter === key);
  $('#activity').hidden = Boolean(loadError) || !entries.length && !eventFilter;
  setText($('#activity-label'), buttons.length ? `Za posledních ${RECENT_DAYS} dní` :
    comparable ? `Žádné zjištěné změny za posledních ${RECENT_DAYS} dní` : 'Zatím bez srovnatelných cenových měření');
  renderMarkup($('#activity-controls'), buttons.map(key => `<button type="button" class="activity-button"
    data-event="${key}" aria-pressed="${eventFilter === key}">${events[key]} · ${counts[key]}</button>`).join(''), '#search');
}

function render() {
  const rows = $('#rows');
  for (const group of rows.querySelectorAll('.product-group')) {
    if (group.open) collapsedCategories.delete(group.dataset.category);
    else collapsedCategories.add(group.dataset.category);
  }
  const now = new Date().toISOString();
  const measured = new Map(state.entries.map(entry => [entry.id, displayedOffer(entry, now)]));
  const selectedShop = $('#filter-shop').value;
  const shops = [...new Set([...measured.values()].map(({source}) => new URL(source.url).hostname))].sort();
  const shopOptions = '<option value="">Všechny</option>' + shops.map(s => `<option>${escape(s)}</option>`).join('');
  if (rendered.get($('#filter-shop')) !== shopOptions) {
    $('#filter-shop').innerHTML = selectTrigger + shopOptions;
    rendered.set($('#filter-shop'), shopOptions);
    $('#filter-shop').value = shops.includes(selectedShop) ? selectedShop : '';
  }
  const f = filters();
  const all = visibleEntries(state.entries, {...f,event:''}, now, measured);
  const entries = f.event ? visibleEntries(all, f, now, measured) : all;
  renderActivity(all, measured);
  setText($('#visible-count'), String(entries.length));
  $('#visible-count').hidden = loading || Boolean(loadError);
  const advanced = [f.shop, f.stock, f.mode, f.state !== 'default'].filter(Boolean).length;
  setText($('#more-count'), String(advanced));
  $('#more-count').hidden = advanced === 0;
  const filtered = Boolean(f.search || f.category || advanced || f.event);
  $('#reset-filters').hidden = !filtered;
  const titles = {default:'V hledáčku', purchased:'Koupené položky', removed:'Odstraněné položky', all:'Všechny položky'};
  setText($('#list-label'), titles[f.state]);
  $('#list-pending').hidden = !loading;
  $('#list-results').inert = loading;
  const groups = new Map();
  for (const entry of entries) {
    if (!groups.has(entry.category)) groups.set(entry.category, []);
    groups.get(entry.category).push(row(entry, measured.get(entry.id)));
  }
  const previousRows = rendered.get(rows);
  renderMarkup(rows, [...groups].map(([category, rows]) => `<details class="product-group" id="category-${CATEGORIES.indexOf(category)}"
    data-category="${escape(category)}"${collapsedCategories.has(category) ? '' : ' open'}>
    <summary class="group-heading" id="category-heading-${CATEGORIES.indexOf(category)}">
      ${escape(category)}${icon('chevron')}
    </summary>
    <div class="group-content"><ul class="product-list" role="list">${rows.join('')}</ul></div>
  </details>`).join(''), '#list-title');
  if (rendered.get(rows) !== previousRows) listPhotoWait?.update();
  $('#list-content').setAttribute('aria-busy', String(loading));
  const title = loadError ? 'Přehled se nepodařilo načíst' :
    entries.length ? '' : filtered ? 'Žádné odpovídající položky' : 'Wishlist je zatím prázdný';
  const message = title && (loadError || (filtered ? 'Uprav hledání nebo filtry.' : 'Přidej odkaz na první produkt.'));
  $('#empty').hidden = loading || !title;
  $('#empty-message').hidden = !message;
  setText($('#empty-title'), title);
  setText($('#empty-message'), message);
  $('#empty-action').hidden = loading || !title;
  setText($('#empty-action'), loadError ? 'Zkusit znovu' : filtered ? 'Zrušit filtry' : 'Přidat položku');
  $('#empty-action').onclick = loadError ? reloadList : filtered ? resetFilters : () => openEditor('add');
  setText($('#list-status'), loading ? 'Načítám wishlist…' : title || `Počet zobrazených položek: ${entries.length}`);
}

function priceChange(change, compact = false) {
  if (!change) return '';
  if (!change.recent) return '';
  const down = change.delta < 0;
  const movement = down ? 'Zlevnilo' : 'Zdražilo';
  return `<span class="price-change ${down ? 'drop' : 'rise'}"${compact ? ` title="${date(change.at)}"` : ''}>
    ${icon(down ? 'priceDown' : 'priceUp')}
    <span><span class="price-change-word">${movement} o </span>${money(Math.abs(change.delta))}${compact ? '' : ' · ' + date(change.at)}</span></span>`;
}

function usualComparison(usual, compact = false) {
  if (!usual?.notable) return '';
  const below = usual.percentage > 0;
  return `<span class="price-change usual ${below ? 'drop' : 'rise'}">${icon(below ? 'priceDown' : 'priceUp')}
    <span>${Math.round(Math.abs(usual.percentage))} % ${below ? 'pod' : 'nad'} obvyklou${compact ? '<span class="sr-only"> cenou</span>' : ` cenou ${money(usual.cents)}`}</span></span>`;
}

/** Until enough days are measured, the shop's own reference is the best evidence of a sale. */
function saleSignal(claim, usual) {
  if (usual?.known || !claim?.notable) return '';
  return `<span class="price-change usual drop">${icon('priceDown')}
    <span>Sleva ${Math.round(claim.percentage)} % z ${money(claim.original)}</span></span>`;
}

function claimedDiscount(claim, usual) {
  if (!claim) return '';
  return `<p class="shop-claim">Obchod uvádí slevu ${Math.round(claim.percentage)} % z ${money(claim.original)}.${
    usual?.known && !usual.notable ? ` Obvyklá cena je ${money(usual.cents)}.` : ''}</p>`;
}

function availability(entry, change, compact = false) {
  const text = change && entry.availability === 'in_stock' && change.previous === 'out_of_stock'
    ? 'Znovu skladem' : stock(entry.availability);
  const historical = !verifiedStock(entry) && entry.checkedAt;
  return `<span class="stock ${historical ? 'unknown' : escape(entry.availability)}${change ? ' stock-event' : ''}">${historical ? 'Poslední stav · ' : ''}${text}</span>
    ${!compact && change ? `<span class="subtext">Změna ${date(change.at)}</span>` : ''}`;
}

function row(entry, measured) {
  const {source, current, price, priceAt, change, stockChange, usual, claim} = measured;
  const id = escape(entry.id), name = escape(entry.name), days = remainingDays(entry);
  const shop = shopName(source.url);
  const type = entry.removedAt ? 'restore' : entry.state === 'active' ? 'purchase' : null;
  const actionLabel = type === 'restore' ? 'Obnovit' : 'Zapsat nákup';
  const knownOnly = price != null && current == null;
  const soldOut = verifiedStock(source) && source.availability === 'out_of_stock';
  // The movement filter selects rows by the last seven days, so its rows show that change.
  const movement = ['drop', 'rise'].includes(eventFilter) ? priceChange(change, true) : '';
  const status = soldOut ? stock('out_of_stock') : knownOnly ? `Poslední známá <time datetime="${escape(priceAt)}">${date(priceAt)}</time>` :
    source.collection === 'pending' ? 'Čeká na kontrolu' :
    source.collection === 'unsupported' ? 'Obchod bez sledování' : price == null ? 'Cena není k dispozici' : '';
  return `<li class="product-row${entry.id === highlightedId ? ' is-new' : ''}">
    <a class="item-title" href="${overviewPath}items/${id}" data-action="detail" data-id="${id}">
      ${thumbnail(entry.image, {lazy:true})}<span>${name}
      ${failedCheck(source) ? '<span aria-hidden="true"> ⚠</span><span class="sr-only"> Kontrola ceny se nepodařila</span>' : ''}</span></a>
    <div class="item-meta">
      <a href="${escape(source.url)}" data-shop="${id}" target="_blank" rel="noopener noreferrer">${escape(shop)}</a>
      ${soldOut ? '' : availability(source, stockChange, true)}
      ${days ? `<button type="button" class="text-button mute-button" data-action="unmute" data-id="${id}" aria-label="Obnovit upozornění pro ${name}; pozastavena ještě ${days} dní">Ztlumeno · ${days} d</button>` : ''}
    </div>
    <div class="product-price">
      ${price == null ? '' : `<strong class="price${knownOnly || soldOut ? ' is-stale' : ''}">${money(price)}</strong>`}
      ${status ? `<span class="subtext">${status}</span>` : movement || usualComparison(usual, true) || saleSignal(claim, usual)}
    </div>
    <div class="row-actions">
      ${type ? `<button type="button" class="row-action icon-button" data-action="${type}" data-id="${id}"
        aria-label="${actionLabel}: ${name}" title="${actionLabel}">${icon(type === 'restore' ? 'restore' : 'bag')}</button>` : ''}
      ${entry.removedAt ? '' : `<details class="row-menu" id="item-actions-${id}" name="wishlist-item-actions">
        <summary class="row-more" id="item-actions-trigger-${id}" aria-label="Další akce: ${name}" title="Další akce">${icon('more')}</summary>
        <div class="row-menu-panel">
          <button type="button" data-action="edit" data-id="${id}">${icon('edit')} Upravit</button>
          <button type="button" data-action="remove" data-id="${id}">${icon('trash')} Odstranit položku</button>
        </div></details>`}
    </div></li>`;
}

function saveOverview() {
  window.history.replaceState({
    scroll:window.scrollY,
    filters:filters(),
    expanded:$('#more-filters').open,
    focus:focusSelector(document.activeElement),
  }, '', location.href);
}

function openStatistics() {
  if (onStatistics) return;
  const source = selected ? {} : filters();
  if (!selected) saveOverview();
  window.history.pushState({fromOverview:!selected, statisticsView:{category:source.category, search:source.search}}, '', statisticsPath);
  showRoute();
}

function closeStatistics() {
  if (window.history.state?.fromOverview) window.history.back();
  else {
    window.history.replaceState(null, '', overviewPath);
    showRoute();
  }
}

function openDetail(id) {
  if (!live && !entryById(id)) return;
  const path = overviewPath + 'items/' + id;
  if (selected) {
    window.history.replaceState(window.history.state, '', path);
    showRoute();
    return;
  }
  if (onStatistics) saveStatistics({scroll:window.scrollY, focus:focusSelector(document.activeElement)});
  else saveOverview();
  window.history.pushState(onStatistics ? {fromStatistics:true} : {fromWishlist:true}, '', path);
  showRoute();
}

function closeDetail() {
  if (window.history.state?.fromWishlist || window.history.state?.fromStatistics) {
    window.history.back();
  } else {
    window.history.replaceState(null, '', overviewPath);
    showRoute();
  }
}

function showRoute() {
  const id = detailPath.exec(location.pathname)?.[1] ?? null;
  const statistics = location.pathname === statisticsPath || location.pathname === statisticsPath + '/';
  $('#overview').hidden = id !== null || statistics;
  $('#detail').hidden = id === null;
  $('#statistics').hidden = !statistics;
  if (statistics) $('#statistics-link').setAttribute('aria-current', 'page');
  else $('#statistics-link').removeAttribute('aria-current');
  if (id === selected && statistics === onStatistics) return;
  if (onStatistics) {
    clearTimeout(statisticsTimer);
    statisticsRequest?.abort();
  }
  const previous = selected;
  offerSearch?.controller?.abort();
  offerSearch = null;
  if (!undoAction) dismissToast();
  selected = id;
  onStatistics = statistics;
  detailGeneration++;
  if (statistics) {
    document.title = 'Nákupy v číslech · Haven';
    showStatistics();
    return;
  }
  if (!id) {
    document.title = 'Wishlist · Haven';
    if (previous === highlightedId) highlightTimer = setTimeout(() => { highlightedId = null; render(); }, 5500);
    if (live && loading) loadLive().then(restoreOverview).catch(showLoadError);
    else restoreOverview();
    return;
  }
  range = 90;
  watchDraft = null;
  watchErrors = {};
  watchRequests = {};
  detailError = null;
  const detailContent = $('#detail-content');
  detailContent.replaceChildren();
  rendered.delete(detailContent);
  setText($('#detail-announcement'), '');
  if (!live && !entryById(id)) detailError = 'Položka není v ukázce k dispozici.';
  renderDetail();
  window.scrollTo(0, 0);
  $('#detail-title').focus({preventScroll:true});
  if (live) loadDetail(id);
}

function restoreOverview() {
  if (selected || onStatistics) return;
  const view = window.history.state;
  if (view?.filters) {
    $('#search').value = view.filters.search;
    $('#sort').value = view.filters.sort;
    for (const filter of ['category', 'shop', 'stock', 'mode', 'state']) {
      const select = $('#filter-' + filter);
      if ([...select.options].some(option => option.value === view.filters[filter])) select.value = view.filters[filter];
    }
    $('#more-filters').open = view.expanded;
    eventFilter = view.filters.event;
    render();
  }
  requestAnimationFrame(() => {
    if (selected || onStatistics) return;
    window.scrollTo(0, view?.scroll ?? 0);
    if (!$('#editor').open) restoreFocus(view?.focus, '#list-title');
  });
}

const monthFormat = new Intl.DateTimeFormat('cs-CZ', {month:'long', year:'numeric', timeZone:'UTC'});
const purchaseCount = count => `${numberFormat.format(count)} ${count === 1 ? 'nákup' : count >= 2 && count <= 4 ? 'nákupy' : 'nákupů'}`;

function saveStatistics(position = {}) {
  window.history.replaceState({...window.history.state, statisticsView:{
    period:$('#statistics-period').value, date:statisticsDate, cursors:statisticsCursors,
    search:$('#statistics-search').value, category:$('#statistics-category').value, ...position,
  }}, '', location.href);
}

function showStatistics() {
  const view = window.history.state?.statisticsView;
  $('#statistics-period').value = view?.period ?? 'month';
  $('#statistics-search').value = view?.search ?? '';
  $('#statistics-category').value = view?.category ?? '';
  statisticsDate = view?.date ?? dayKey(new Date());
  statisticsCursors = view?.cursors ?? [null];
  window.scrollTo(0, 0);
  if (view?.scroll === undefined) shellReady.then(() => { if (onStatistics) $('#statistics-title').focus({preventScroll:true}); });
  loadStatistics(view);
}

function updateStatistics(periodShift = 0) {
  clearTimeout(statisticsTimer);
  if (periodShift) {
    const shifted = shiftStatisticsDate(statisticsDate, $('#statistics-period').value, periodShift);
    statisticsDate = [shifted, dayKey(new Date())].sort()[0];
  }
  statisticsCursors = [null];
  saveStatistics();
  loadStatistics();
}

function savingsTone(cents) {
  return cents == null || BigInt(cents) === 0n ? '' : BigInt(cents) > 0n ? ' gain' : ' loss';
}

function savingsValue(cents) {
  return (savingsTone(cents) === ' gain' ? '+' : '') + money(cents);
}

function missingAmounts({unknown_price, unknown_reference}) {
  return [unknown_price && `${purchaseCount(unknown_price)} bez zadané ceny`,
    unknown_reference && `${purchaseCount(unknown_reference)} bez cenového průměru`].filter(Boolean).join(' · ');
}

function statisticsMarkup({total, categories, purchases, purchase_cursor}) {
  const missing = missingAmounts(total);
  const rows = purchases.map(purchase => `<li><dl class="ledger-row">
    <div class="ledger-item"><dt class="sr-only">Položka</dt><dd><a class="item-title" href="${overviewPath}items/${escape(purchase.entry_id)}" id="receipt-${escape(purchase.id)}" data-action="detail" data-id="${escape(purchase.entry_id)}">${escape(purchase.label)}</a></dd></div>
    <div class="ledger-date"><dt class="sr-only">Datum a kategorie</dt><dd><time datetime="${escape(purchase.date)}">${calendarDate(purchase.date)}</time> · ${escape(purchase.category)}</dd></div>
    <div class="ledger-amount"><dt>Zaplaceno</dt><dd><strong>${purchase.spending == null ? 'Cena nezadaná' : money(purchase.spending)}</strong><span>${numberFormat.format(purchase.quantity)} ks${purchase.unit_price == null ? '' : ` · ${money(purchase.unit_price)} za kus`}</span></dd></div>
    <div class="ledger-difference"><dt>Úspora</dt><dd><strong class="${savingsTone(purchase.savings).trim()}">${savingsValue(purchase.savings)}</strong><span>${purchase.reference == null ? 'Průměr neznámý' : `Průměr ${money(purchase.reference)} / ks`}</span></dd></div>
  </dl></li>`).join('');
  const groups = categories.filter(group => group.count).map(group => `<div><dt>${escape(group.category)}${missingAmounts(group) ? `<small>${missingAmounts(group)}</small>` : ''}</dt>
    <dd><strong>${money(group.spending)}</strong><span>Úspora <span class="${savingsTone(group.savings).trim()}">${savingsValue(group.savings)}</span></span></dd></div>`).join('');
  const page = statisticsCursors.length;
  return `<div class="page-columns statistics-layout">
  <section class="panel statistics-summary" aria-labelledby="statistics-summary-title">
    <div class="panel-heading"><h2 id="statistics-summary-title">Souhrn</h2></div>
    <dl class="fact-list">
      <div><dt>Zaplaceno</dt><dd><strong>${money(total.spending)}</strong></dd></div>
      <div><dt>Čistá úspora</dt><dd><strong class="${savingsTone(total.savings).trim()}">${savingsValue(total.savings)}</strong></dd></div>
      <div><dt>Počet nákupů</dt><dd><strong>${numberFormat.format(total.count)}</strong></dd></div>
    </dl>
    <div class="statistics-notes">
      ${missing ? `<p>${missing}</p>` : ''}
      <details id="statistics-explainer" class="disclosure"><summary>Jak se počítá úspora</summary><p>Rozdíl mezi uloženým 90denním průměrem při nákupu a zaplacenou cenou za kus se násobí počtem kusů. Nákup nad průměrem čistou úsporu snižuje. Stornované nákupy se nezapočítávají.</p></details>
    </div>
  </section>
  <section class="panel purchase-ledger" aria-labelledby="ledger-title"><div class="panel-heading"><h2 id="ledger-title" tabindex="-1">Jednotlivé nákupy</h2></div>
    ${rows ? `<div class="ledger-row ledger-heading" aria-hidden="true"><span>Položka</span><span>Zaplaceno</span><span>Úspora</span></div><ul role="list">${rows}</ul>` : '<p class="panel-message">V tomto výběru nejsou žádné nákupy.</p>'}
    ${page > 1 || purchase_cursor ? `<nav class="statistics-pages" aria-label="Stránky nákupů">
      <button class="button secondary" id="statistics-prev-page" type="button" ${page === 1 ? 'disabled' : ''}>${icon('previous')} Předchozí</button>
      <span>Strana ${page}</span>
      <button class="button secondary" id="statistics-next-page" type="button" ${purchase_cursor ? '' : 'disabled'}>Další ${icon('next')}</button>
    </nav>` : ''}
  </section>
  ${groups ? `<section class="panel statistics-categories" aria-labelledby="statistics-categories-title"><div class="panel-heading"><h2 id="statistics-categories-title">Podle kategorií</h2></div>
    <dl class="fact-list">${groups}</dl></section>` : ''}</div>`;
}

async function loadStatistics(position) {
  statisticsRequest?.abort();
  const controller = new AbortController();
  statisticsRequest = controller;
  const {signal} = controller;
  const period = $('#statistics-period').value;
  $('#statistics-calendar').hidden = period === 'all';
  $('#statistics-period-label').textContent = period === 'year' ? statisticsDate.slice(0,4) : monthFormat.format(new Date(statisticsDate + 'T12:00Z'));
  const precision = period === 'year' ? 4 : 7;
  $('#statistics-later').disabled = statisticsDate.slice(0, precision) >= dayKey(new Date()).slice(0, precision);
  const content = $('#statistics-content');
  const focused = content.contains(document.activeElement);
  content.setAttribute('aria-busy', 'true');
  renderMarkup(content, '<p class="statistics-message">Načítám nákupy…</p>');
  setText($('#statistics-status'), 'Načítám nákupy.');
  const options = {period, date:statisticsDate, purchaseCursor:statisticsCursors.at(-1), filters:{state:'history',
    search:$('#statistics-search').value, category:$('#statistics-category').value}};
  try {
    const result = live ? await api.statistics(options, signal) : purchaseStatistics(state.entries, options);
    if (signal.aborted) return;
    renderMarkup(content, statisticsMarkup(result));
    $('#statistics-prev-page')?.addEventListener('click', () => changeStatisticsPage());
    $('#statistics-next-page')?.addEventListener('click', () => changeStatisticsPage(result.purchase_cursor));
    setText($('#statistics-status'), purchaseCount(result.total.count));
    if (position?.scroll !== undefined) {
      restoreFocus(position.focus, '#ledger-title', content);
      window.scrollTo(0, position.scroll ?? 0);
    } else if (focused && document.activeElement === document.body) $('#ledger-title').focus();
  } catch {
    if (signal.aborted) return;
    renderMarkup(content, '<p class="statistics-message">Přehled nákupů se nepodařilo načíst. <button class="text-button" id="statistics-retry" type="button">Zkusit znovu</button></p>');
    $('#statistics-retry').addEventListener('click', () => loadStatistics());
    setText($('#statistics-status'), 'Přehled nákupů se nepodařilo načíst.');
    if (focused && document.activeElement === document.body) $('#statistics-retry').focus();
  } finally {
    if (!signal.aborted) content.setAttribute('aria-busy', 'false');
  }
}

function changeStatisticsPage(cursor) {
  if (cursor) statisticsCursors.push(cursor);
  else statisticsCursors.pop();
  saveStatistics();
  loadStatistics();
}

for (const id of ['statistics-period', 'statistics-category']) $('#' + id).addEventListener('change', () => updateStatistics());
$('#statistics-earlier').addEventListener('click', () => updateStatistics(-1));
$('#statistics-later').addEventListener('click', () => updateStatistics(1));
$('#statistics-search').addEventListener('input', () => {
  clearTimeout(statisticsTimer);
  statisticsCursors = [null];
  statisticsRequest?.abort();
  statisticsTimer = setTimeout(updateStatistics, 250);
});

async function loadDetail(id) {
  if (live) {
    const generation = ++detailGeneration;
    detailError = null;
    renderDetail();
    try {
      const entry = await api.detail(id);
      if (selected === id && generation === detailGeneration) {
        const index = state.entries.findIndex(e => e.id === id);
        if (index < 0) state.entries.push(entry);
        else state.entries[index] = entry;
        renderDetail();
        setText($('#detail-announcement'), 'Historie ceny je načtená.');
      }
    } catch(error) {
      if (selected === id && generation === detailGeneration) {
        detailError = error.code === 'not_found' ? 'Položka už není k dispozici.' : error.message;
        renderDetail();
        setText($('#detail-announcement'), 'Historii se nepodařilo načíst.');
      }
    }
  }
}

const calendarDate = value => date(value + 'T12:00:00Z');
const axisDate = new Intl.DateTimeFormat('cs-CZ', {timeZone:'UTC', day:'numeric', month:'numeric'});
function chart(series) {
  const width = 800, height = 240, inset = 6;
  const first = Date.parse(series.daily[0].date), last = Date.parse(series.daily.at(-1).date);
  const low = series.minimum;
  const high = series.daily.reduce((highest, day) => Math.max(highest, day.average), low);
  const padding = Math.max((high - low) * .12, high * .025, 100);
  const bottom = Math.max(0, low - padding), top = high + padding;
  const ticks = Array.from({length:5}, (_, index) => index / 4);
  const x = day => last === first ? width / 2 : inset + (Date.parse(day) - first) / (last - first) * (width - 2 * inset);
  const y = cents => inset + (top - cents) / (top - bottom) * (height - 2 * inset);
  const drawSeries = key => series.segments.map(({points, end}) => {
    const [start] = points;
    let path = 'M' + x(start.date) + ',' + y(start[key]);
    for (const point of points.slice(1)) path += 'H' + x(point.date) + 'V' + y(point[key]);
    path += 'H' + x(end);
    return '<path class="price-series ' + key + '" d="' + path + '"/>';
  }).join('');
  const marks = series.segments.flatMap(({points}) => points).map(day => {
    const label = calendarDate(day.date) + ' · Minimum ' + money(day.minimum) + ' · Průměr ' + money(day.average);
    const markers = ['minimum','average'].map(key => {
      const cx = x(day.date), cy = y(day[key]);
      return '<line class="price-point ' + key + '" x1="' + cx + '" x2="' + cx + '" y1="' + cy + '" y2="' + cy + '"/>';
    }).join('');
    return '<g data-chart-value="' + escape(label) + '"><title>' + escape(label) + '</title>' + markers + '</g>';
  }).join('');
  const dates = [...new Set(ticks.map(fraction =>
    axisDate.format(new Date(Math.round((first + (last - first) * fraction) / 86400000) * 86400000))))];
  return '<figure class="price-figure">' +
    '<figcaption id="chart-title" class="sr-only">Vývoj denního minima a průměrné ceny</figcaption>' +
    '<div class="chart-axis" aria-hidden="true">' +
    ticks.map(tick => '<span>' + numberFormat.format(Math.round((top - tick * (top - bottom)) / 100)) + ' Kč</span>').join('') + '</div>' +
    '<svg class="chart" viewBox="0 0 ' + width + ' ' + height + '" preserveAspectRatio="none" role="img" aria-labelledby="chart-title">' +
    ticks.map(tick => '<line class="chart-gridline" x1="0" x2="' + width + '" y1="' + (inset + tick * (height - 2 * inset)) +
      '" y2="' + (inset + tick * (height - 2 * inset)) + '"/>').join('') +
    drawSeries('minimum') + drawSeries('average') + marks + '</svg>' +
    '<div class="chart-dates" aria-hidden="true">' + dates.map(day => '<span>' + day + '</span>').join('') + '</div></figure>';
}

function renderPriceHistory(entry, now, period, comparison) {
  if (detailError) return comparison + '<p class="detail-status warning">' + escape(detailError) + '</p>' +
    '<button type="button" class="button secondary" id="retry-history" data-action="retry-history" data-id="' + escape(entry.id) +
    '">Načíst znovu</button>';
  if (live && !entry.historyLoaded) return comparison + '<p class="chart-empty is-loading" role="status">Načítám cenovou historii…</p>';
  const histories = [...entry.priceHistories?.values() ?? [entry.observations]];
  const series = priceHistory(histories, now, period);
  if (!series.daily.length) return comparison + '<p class="chart-empty">V tomto období zatím nemáme ověřenou cenu.</p>';
  const available = priceHistory(histories.map(buyablePrices), now, period);
  const availableMinimum = new Map(available.daily.map(day => [day.date, day.minimum]));
  const last = series.daily.at(-1), first = series.daily[0], lastAvailable = available.daily.at(-1);
  const averageLabel = entry.offers?.length > 1 ? 'Průměr všech nabídek' : 'Průměrná cena za období';
  return '<div class="history-plot">' + chart(series) +
    '<ul class="chart-legend"><li><span class="minimum"></span> Denní minimum</li>' +
    '<li><span class="average"></span> Denní průměr</li></ul><p class="chart-reading" id="chart-reading" role="status" hidden></p></div>' +
    '<dl class="history-stats">' +
    '<div><dt>Poslední denní minimum</dt><dd>' + money(lastAvailable?.minimum) + '</dd>' +
    (lastAvailable ? '<dd class="history-stat-date">' + calendarDate(lastAvailable.date) + '</dd>' : '') + '</div>' +
    '<div><dt>Nejnižší cena za období</dt><dd>' + money(available.minimum) + '</dd></div>' +
    '<div><dt>' + averageLabel + '</dt><dd>' + money(series.average) + '</dd></div></dl>' + comparison +
    '<p class="chart-caption">Naměřeno od ' + calendarDate(first.date) + ' do ' + calendarDate(last.date) +
    ' · Dní s cenou: ' + series.daily.length + '</p>' +
    '<details id="daily-disclosure" class="disclosure"><summary id="daily-summary">Denní ceny v tabulce</summary>' +
    '<table class="daily-table"><caption class="sr-only">Denní minimum a průměr ceny v měřených obchodech</caption>' +
    '<thead><tr><th scope="col">Den</th><th scope="col">Minimum</th><th scope="col">Průměr</th><th scope="col">Obchody</th></tr></thead><tbody>' +
    series.daily.map(day => '<tr><th scope="row">' + calendarDate(day.date) + '</th><td>' + money(day.minimum) +
      (availableMinimum.get(day.date) === day.minimum ? '' : '<span class="subtext"> vyprodáno</span>') + '</td><td>' +
      money(day.average) + '</td><td>' + day.shops + '</td></tr>').join('') + '</tbody></table></details>';
}
function trackedOffer(entry, offer) {
  const shop = escape(shopName(offer.url));
  const status = {pending:'Čeká na kontrolu', failed:'Ověření se nepodařilo', blocked:'Obchod zablokoval kontrolu',
    stale:'Kontrola je po termínu', unsupported:'Cenu nelze sledovat'}[offer.status];
  const price = offer.current_price_cents ?? offer.last_price_cents;
  const historical = price != null && offer.current_price_cents == null;
  const label = entry.state === 'active' ? status || stock(offer.availability) : 'Sledování ukončeno';
  return `<li class="offer-row">
    <div class="offer-identity">
      <a href="${escape(offer.url)}" target="_blank" rel="noopener noreferrer">${shop}</a>
      <span>${offer.primary ? 'Původní obchod · ' : ''}${label}</span>
    </div>
    <div class="offer-price">
      <strong>${price == null ? '—' : money(price)}</strong>
      ${historical ? `<span>Poslední známá cena<br>${date(offer.last_price_at)}</span>` :
        offer.current_price_cents != null ? `<time datetime="${escape(offer.checked_at)}">${checkedTime(offer.checked_at)}</time>` : ''}
    </div>
    ${!offer.primary && entry.state === 'active' ? `<button type="button" class="icon-button" data-action="remove-offer"
      data-id="${escape(entry.id)}" data-offer="${escape(offer.id)}" aria-label="Odebrat nabídku z ${shop}"
      title="Odebrat nabídku z ${shop}">${icon('close')}</button>` : ''}
  </li>`;
}

const maxTrackedShops = 6;

function renderOffers(entry) {
  if (!live || !entry.historyLoaded || (entry.state !== 'active' && entry.offers.length < 2)) return '';
  const count = entry.offers.length;
  const {visible, more} = offerGroups(entry.offers);
  const rows = offers => `<ul class="offer-list">${offers.map(o => trackedOffer(entry,o)).join('')}</ul>`;
  const extra = more.some(o => o.current_price_cents != null) ? 'Další obchody' : 'Bez aktuální ceny';
  const full = count >= maxTrackedShops;
  const actions = full || entry.state !== 'active' ? '' : `<div class="offer-actions">
    <button type="button" class="text-button" data-action="find-offers" data-id="${escape(entry.id)}"
      aria-disabled="${offerSearch?.status === 'loading'}">${icon('search')} Najít další obchody</button>
    <button type="button" class="text-button" data-action="add-offer"
      data-id="${escape(entry.id)}">${icon('plus')} Přidat nabídku</button>
  </div>`;
  const tracked = count > 1 ? `<div class="tracked-shops">
    ${visible.length ? rows(visible) : ''}
    ${more.length ? `<details id="more-offers" class="disclosure"><summary>${extra} (${more.length})</summary>${rows(more)}</details>` : ''}
  </div>` : '';
  return `<section class="panel shop-comparison" aria-labelledby="offers-title">
    <div class="panel-heading"><h2 id="offers-title" tabindex="-1">${count > 1 ? `Sledované obchody (${count})` : 'Další obchody'}</h2>${actions}</div>
    ${tracked}
    ${entry.state === 'active' ? renderOfferSearch(entry, full) : ''}
  </section>`;
}

function offerSearchMessage(search, shown) {
  const partial = search.checked_shops < search.total_shops;
  if (search.status === 'ready') {
    if (shown) return partial ? 'Čeká na potvrzení varianty. Některé obchody se nepodařilo prověřit.' : 'Čeká na potvrzení varianty.';
    if (search.offers.length) return 'Všechny ověřené nabídky už jsou připojené.';
    return partial ? 'Mezi dostupnými výsledky jsme shodu nenašli. Některé obchody se nepodařilo prověřit.'
      : 'V prohledaných obchodech jsme nenašli nabídku se shodným EAN.';
  }
  return {
    loading:'Hledám stejnou variantu v dalších obchodech…',
    queued:'Stejnou variantu hledám na pozadí. Výsledek se zobrazí tady.',
    unsupported:'Pro původní obchod není vyhledávání dostupné. Nabídku můžeš přidat ručně.',
    no_identity:'Původní varianta nemá ověřený EAN. Nabídku můžeš přidat ručně.',
    source_changed:'Původní odkaz už neodpovídá sledované variantě.',
    no_shops:'Všechny dostupné katalogy už jsou k položce připojené.',
    retry_later:'Hledání je dočasně pozastavené. Zkus to za chvíli.',
    unavailable:'Nabídky se nepodařilo ověřit. Zkus hledání znovu.',
    limit:'Položka už má nejvyšší povolený počet nabídek.',
    changed:'Položka se mezitím změnila. Zkus hledání znovu.',
  }[search.status] || 'Nabídky se nepodařilo ověřit.';
}

function renderOfferSearch(entry, full) {
  const search = offerSearch ?? entry.automaticOffers;
  if (!search) return '';
  const existing = new Set(entry.offers.map(offer => shopName(offer.url)));
  const results = (search.offers || []).map((offer, index) => {
    const shop = shopName(offer.url);
    if (existing.has(shop)) return '';
    return `<li class="offer-row">
      <div class="offer-identity"><a href="${escape(offer.url)}" target="_blank" rel="noopener noreferrer">${escape(shop)}</a>
        <span>${escape(offer.name)} · ${escape(stock(offer.availability))}</span></div>
      <div class="offer-price"><strong>${offer.price == null ? '—' : money(Math.round(Number(offer.price) * 100))}</strong></div>
      ${full ? '' : `<button type="button" class="text-button" data-action="pick-found-offer" data-id="${escape(entry.id)}"
        data-offer="${index}" aria-label="Přidat nabídku z ${escape(shop)}">Přidat</button>`}
    </li>`;
  }).join('');
  const message = offerSearchMessage(search, Boolean(results));
  if (!results) return full ? '' : `<p class="offer-search-status">${message}</p>`;
  return `<div class="offer-search-results">
    <h3>Nalezeno podle EAN</h3>
    <p class="offer-search-status">${message} ${search.checked_at ? `<time datetime="${escape(search.checked_at)}">Hledáno ${checkedTime(search.checked_at)}</time>` : ''}</p>
    ${full ? '<p class="offer-search-status">Sleduješ už šest obchodů. Pro přidání dalšího nejdřív jeden odeber.</p>' : ''}
    <ul class="offer-list" aria-label="Návrhy ke schválení">${results}</ul></div>`;
}

async function findOffers(id) {
  if (selected !== id || offerSearch?.status === 'loading') return;
  const controller = new AbortController();
  offerSearch = {status:'loading', controller};
  renderDetail();
  setText($('#detail-announcement'), offerSearchMessage(offerSearch));
  try {
    const {data} = await api.command('find_offers', {entry_id:id}, api.requestId(), true, controller.signal);
    if (controller.signal.aborted || selected !== id) return;
    offerSearch = data.entry_version != null && data.entry_version !== entryById(id)?.version
      ? {status:'changed'} : data;
  } catch {
    if (controller.signal.aborted || selected !== id) return;
    offerSearch = {status:'unavailable'};
  }
  renderDetail();
  setText($('#detail-announcement'), offerSearchMessage(offerSearch, Boolean(offerSearch.offers?.length)));
}

function watchPrice(value) {
  try {
    const target = parseMoney(value.replace(/[ \u00a0\u202f]/g, ''));
    return target > 0 ? target : null;
  } catch {
    return null;
  }
}

function watchMessage(value, {current, history}) {
  const limit = watchPrice(value);
  let saving = '';
  if (current != null && limit != null) {
    if (current > limit) {
      const percent = new Intl.NumberFormat('cs-CZ', {maximumFractionDigits:1}).format((current - limit) / current * 100);
      saving = `Při téhle ceně ušetříš ${money(current - limit)} (${percent} %). `;
    } else if (current < limit) saving = 'Aktuální cena už je pod limitem. ';
    else saving = 'Aktuální cena je právě na limitu. ';
  }
  if (history.minimum == null) return saving + 'Zatím chybí cenová historie za posledních 90 dní.';
  if (limit == null) return saving + `Nejnižší naměřená cena za 90 dní byla ${money(history.minimum)}.`;
  const previouslyMet = history.daily.findLast(day => day.minimum <= limit);
  if (previouslyMet) return saving + `Cílové ceny dosáhla naposledy ${calendarDate(previouslyMet.date)}. ` +
    `Nejnižší naměřená cena za 90 dní byla ${money(history.minimum)}.`;
  if (history.daily.length < 2) return saving + `Zatím máme cenu z jediného dne (${money(history.minimum)}).`;
  const difference = history.minimum - limit;
  return saving + `Limit je o ${money(difference)} níž než nejnižší naměřená cena za 90 dní (${money(history.minimum)}).`;
}

const watchInputValue = value => value == null ? '' : numberFormat.format(value / 100);
const sliderPosition = (value, min, max) => Math.min(100, Math.max(0, Math.round((value - min) / (max - min) * 100)));
function sliderPrice(position, min, max) {
  if (position === 0) return min;
  if (position === 100) return max;
  const value = min + (max - min) * position / 100;
  return max - min >= 10000 ? Math.round(value / 100) * 100 : Math.round(value);
}

function renderPriceWatch(entry, now, quote) {
  if (!live || entry.state !== 'active' || entry.removedAt || entry.priceWatchTarget === undefined) return '';
  const current = quote.current ?? Infinity;
  const history = priceHistory([...entry.priceHistories?.values() ?? [entry.observations]].map(buyablePrices), now, 90);
  const saved = entry.priceWatchTarget, busy = watchBusy != null;
  const saving = watchBusy === 'price', error = watchErrors.price || '';
  const suggested = Number.isFinite(current) && current > 1 ? Math.max(1, Math.floor(current * .93 / 100) * 100) : null;
  const text = watchDraft ?? watchInputValue(saved ?? suggested);
  const min = Number.isFinite(current) ? Math.max(1, Math.floor(Math.min(current * .7, history.minimum ?? current) / 100) * 100) : null;
  watchView = {current:Number.isFinite(current) ? current : null, history, min};
  const slider = min != null && min < current ? sliderPosition(watchPrice(text) ?? suggested ?? min, min, current) : null;
  return `<div class="panel price-watch"><section aria-labelledby="price-watch-title">
    <div class="panel-heading"><h2 id="price-watch-title" tabindex="-1">Hlídat cenu</h2></div>
    <div class="watch-current"><span>Nejnižší sledovaná cena</span><strong>${watchView.current == null ? 'Zatím neověřena' : money(current)}</strong></div>
    <form id="price-watch-form" novalidate>
      <label for="watch-price">Cílová cena<span class="sr-only"> (v korunách)</span></label>
      <div class="watch-input"><input id="watch-price" inputmode="decimal" maxlength="16" required
        aria-describedby="watch-message watch-error" aria-invalid="${Boolean(error)}" value="${escape(text)}" ${busy ? 'disabled' : ''}><span aria-hidden="true">Kč</span></div>
      ${slider != null ? `<input id="watch-range" type="range" min="0" max="100" step="1"
        value="${slider}" aria-label="Nastavit cenový limit posuvníkem" aria-valuetext="${money(sliderPrice(slider, min, current))}" ${busy ? 'disabled' : ''}>
        <div class="watch-range-labels" aria-hidden="true"><span>${money(min)}</span><span>${money(current)}</span></div>` : ''}
      <p class="watch-message" id="watch-message">${escape(watchMessage(text, watchView))}</p>
      <p class="watch-error" id="watch-error" role="alert" ${error ? '' : 'hidden'}>${escape(error)}</p>
      <div class="watch-actions"><button id="watch-save" type="submit" class="button secondary" ${busy ? 'disabled' : ''}>
        ${icon('bell')} ${saving ? 'Ukládám…' : saved != null ? 'Uložit limit' : 'Zapnout hlídání'}</button>
        ${saved != null ? `<button type="button" id="watch-stop" class="text-button" ${busy ? 'disabled' : ''}>Vypnout</button>` : ''}</div>
    </form>
    <p class="watch-delivery">${saved == null ? 'Upozornění v Havenu a od Nory na Telegramu.' :
      `<strong>Hlídám ${money(saved)} nebo méně.</strong> Upozornění přijde do Havenu a na Telegram.`}</p>
  </section>${renderRestockWatch(entry)}</div>`;
}

function renderRestockWatch(entry) {
  const enabled = entry.restockWatchEnabled;
  if (enabled === undefined) return '';
  const error = watchErrors.restock || '';
  return `<form id="restock-watch-form" aria-labelledby="restock-watch-title">
    <h3 id="restock-watch-title">Návrat na sklad</h3>
    <p class="watch-delivery" id="restock-watch-message">${enabled
      ? '<strong>Hlídání zapnuté.</strong> Upozornění přijde do Havenu a na Telegram.'
      : 'Upozorní tě, až se nedostupná položka vrátí na sklad alespoň v jednom sledovaném obchodě.'}</p>
    <p class="watch-error" role="alert" ${error ? '' : 'hidden'}>${escape(error)}</p>
    <button class="button secondary" id="restock-watch-save" type="submit" aria-describedby="restock-watch-message"
      aria-disabled="${watchBusy != null}">${watchBusy === 'restock' ? 'Ukládám…' :
        enabled ? 'Vypnout hlídání skladu' : 'Zapnout hlídání skladu'}</button>
  </form>`;
}

function watchInput(event) {
  if (!['watch-price', 'watch-range'].includes(event.target.id)) return;
  const field = $('#watch-price'), slider = $('#watch-range');
  const {min, current} = watchView;
  if (event.target === slider) field.value = watchInputValue(sliderPrice(Number(slider.value), min, current));
  watchDraft = field.value;
  watchErrors.price = '';
  field.setAttribute('aria-invalid', 'false');
  $('#watch-error').hidden = true;
  if (slider) {
    const target = watchPrice(watchDraft);
    if (target != null) slider.value = String(sliderPosition(target, min, current));
    slider.setAttribute('aria-valuetext', money(sliderPrice(Number(slider.value), min, current)));
  }
  setText($('#watch-message'), watchMessage(watchDraft, watchView));
}

function savePriceWatch(disable = false) {
  const field = $('#watch-price');
  if (!field || watchBusy) return;
  const target = disable ? null : watchPrice(field.value);
  if (!disable && target == null) {
    watchErrors.price = 'Zadej kladnou cenu v Kč, nejvýše na dvě desetinná místa.';
    field.setAttribute('aria-invalid', 'true');
    $('#watch-error').hidden = false;
    setText($('#watch-error'), watchErrors.price);
    field.focus();
    return;
  }
  return saveWatch('price', target);
}

async function saveWatch(type, value) {
  const entry = entryById(selected);
  if (!entry || watchBusy) return;
  const id = entry.id, price = type === 'price';
  const key = price ? 'target_cents' : 'enabled';
  const previous = watchRequests[type];
  if (previous?.args.entry_id !== id || previous.args[key] !== value) {
    watchRequests[type] = {id:api.requestId(), args:{entry_id:id, expected_version:entry.version, [key]:value}};
  }
  const request = watchRequests[type];
  watchBusy = type;
  watchErrors[type] = '';
  renderDetail();
  let success = false;
  try {
    const result = await api.command(`set_${type}_watch`, request.args, request.id);
    if (selected === id) {
      const current = entryById(id);
      if (current && result.version >= current.version) {
        detailGeneration++;
        current.version = result.version;
        if (price) current.priceWatchTarget = result.data.price_watch_target_cents;
        else current.restockWatchEnabled = result.data.restock_watch_enabled;
      } else await loadDetail(id);
      if (price) watchDraft = null;
      delete watchRequests[type];
      success = true;
    }
  } catch (error) {
    if (selected === id) {
      watchErrors[type] = error.code === 'conflict' ? 'Položka se mezitím změnila. Zkontroluj nastavení a zkus to znovu.' : error.message;
      if (!error.uncertain) delete watchRequests[type];
      if (error.code === 'conflict') await loadDetail(id);
    }
  } finally {
    watchBusy = null;
    if (selected) renderDetail();
    if (selected === id) {
      if (price && document.activeElement?.id === 'detail-close') $('#watch-save')?.focus({preventScroll:true});
      if (success) toast(price ? (value == null ? 'Hlídání ceny je vypnuté.' : 'Cenový limit je uložený.')
        : (value ? 'Hlídání skladu je zapnuté.' : 'Hlídání skladu je vypnuté.'));
    }
  }
}

function displayedOffer(entry, now) {
  if (refreshing.has(entry.id) && entry.overviewOffer?.primary !== false) {
    return overviewSignals({...entry, collection:'pending', overviewOffer:null}, now);
  }
  return overviewSignals(entry, now);
}

function renderQuote(entry, quote, multiple) {
  const {source, price, current, priceAt, difference, change, stockChange, usual, claim} = quote;
  const shop = escape(shopName(source.url));
  const historical = current == null && price != null;
  const label = historical ? 'Poslední známá cena' : current == null ? '' :
    multiple ? 'Nejnižší cena ve sledovaných obchodech' : 'Aktuální cena';
  const at = historical ? priceAt : source.checkedAt;
  return `<div class="detail-quote">
    <div class="detail-price">
      ${label ? `<small>${label}</small>` : ''}
      ${price != null ? `<strong${historical ? ' class="is-stale"' : ''}>${money(price)}</strong>` : '<span>Cena není k dispozici</span>'}
      ${usualComparison(usual)}
    </div>
    <div class="product-signals"><span class="quote-shop">${shop}</span> ${availability(source, stockChange)}
      ${at ? `<span class="subtext">${historical ? 'Cena z' : verifiedStock(source) ? 'Ověřeno' : 'Poslední kontrola'}
        <time datetime="${escape(at)}">${historical ? date(at) : checkedTime(at)}</time></span>` : ''}
    </div>
    ${priceChange(change)}
    ${difference != null ? `<p class="shop-difference">O ${money(difference)} méně než v původním obchodě
      <a href="${escape(entry.url)}" target="_blank" rel="noopener noreferrer">${escape(shopName(entry.url))}</a></p>` : ''}
    ${claimedDiscount(claim, usual)}
  </div>`;
}

function purchaseRow(entry, purchase) {
  const {unitCents, quantity, reference, voidedAt} = purchase;
  const id = escape(entry.id), key = escape(purchase.id);
  const compared = reference != null && unitCents != null;
  const saved = compared && reference >= unitCents;
  return `<li class="purchase-card${voidedAt ? ' voided' : ''}">
    <div class="purchase-when"><strong>${calendarDate(purchase.date)}</strong>
      <span>${unitCents == null ? `${quantity} ks` : `${quantity} × ${money(unitCents)} za kus`}</span>
      <span>${compared ? `Průměr při nákupu ${money(reference)}` : 'Srovnání zatím není známé.'}</span></div>
    <div class="purchase-paid"><strong>${unitCents == null ? 'Cena nezadaná' : money(unitCents * quantity)}</strong>
      ${voidedAt ? '<span>Stornováno</span>' : compared ? `<span class="${saved ? 'gain' : 'loss'}">${saved ? 'Úspora' : 'Nad průměrem'} ${
        money(Math.abs(reference - unitCents) * quantity)}</span>` : ''}</div>
    <div class="purchase-edit-actions">${voidedAt ? '' : `<button type="button" class="icon-button" data-action="correct" data-id="${id}" data-purchase="${key}"
        aria-label="Opravit" title="Opravit">${icon('edit')}</button>
      <button type="button" class="icon-button" ${purchase.canVoid === false
        ? 'disabled title="Předchozí stav nelze bezpečně obnovit po novější změně nebo u historického nákupu."' : 'title="Stornovat nákup"'}
        data-action="void" data-id="${id}" data-purchase="${key}" aria-label="Stornovat nákup">${icon('close')}</button>`}</div></li>`;
}

function purchaseSuggestion(entry) {
  const {price, current, source, priceAt} = displayedOffer(entry);
  if (price == null) return '';
  const shop = escape(shopName(source.url));
  const label = current != null ? `Použít ${money(current)} z ${shop}`
    : `Použít poslední známou cenu ${money(price)} z ${shop} (${date(priceAt)})`;
  return `<button type="button" class="text-button use-price" id="use-last-price" value="${inputMoney(price)}">${label}</button>`;
}

function renderDetail() {
  const entry = entryById(selected);
  const fromStatistics = window.history.state?.fromStatistics;
  const back = `<a class="detail-back text-button" id="detail-close" data-action="back" href="${fromStatistics ? statisticsPath : overviewPath}">${icon('back')} ${fromStatistics ? 'Zpět na statistiky' : 'Zpět na wishlist'}</a>`;
  if (!entry) {
    renderMarkup($('#detail-content'), `${back}<h1 id="detail-title" tabindex="-1">${detailError ? 'Detail položky' : 'Načítám položku…'}</h1>
      ${detailError ? `<p class="detail-status warning" role="alert">${escape(detailError)}</p>
        ${live ? `<button type="button" class="button secondary" data-action="retry-history" data-id="${escape(selected)}">Načíst znovu</button>` : ''}` : ''}`,
      '#detail-close');
    return;
  }
  document.title = `${entry.name} · Wishlist · Haven`;
  const now = new Date().toISOString(), stats = priceStats(entry, now), days = remainingDays(entry);
  const quote = displayedOffer(entry, now);
  const pending = entry.collection === 'pending' || (refreshing.has(entry.id) && !failedCheck(entry));
  const multipleOffers = entry.state === 'active' && entry.offers?.length > 1;
  const hasAlternative = multipleOffers || entry.overviewOffer?.primary === false;
  const market = multipleOffers ? offerComparison(entry.offers, entry.priceHistories, now) : null;
  const failed = failedCheck(entry), id = escape(entry.id);
  const edit = `<button type="button" class="text-button" data-action="edit" data-id="${id}">${icon('edit')} Upravit</button>`;
  let comparisonText = '';
  if (market?.average != null) {
    const coverage = market.days === 1 ? 'den' : market.days < 5 ? 'dny' : 'dní';
    comparisonText = `<p class="detail-reference">90denní průměr aktuálních nabídek ${money(market.average)} · ${market.shops}
      ${market.shops === 1 ? 'obchod' : market.shops < 5 ? 'obchody' : 'obchodů'} · ${market.days} ${coverage} s cenou</p>`;
  }
  if (quote.usual) {
    const {cents, days:measuredDays, known} = quote.usual;
    comparisonText = `<p class="detail-reference">${known ? `Obvyklá cena za 90 dní ${money(cents)}` :
      `Obvyklou cenu určíme po ${USUAL_DAYS} dnech s cenou`} · ${escape(shopName(quote.source.url))} · Dní s cenou: ${measuredDays}</p>${comparisonText}`;
  }
  const watch = renderPriceWatch(entry, now, quote);
  renderMarkup($('#detail-content'), `<div class="detail-nav">${back}${entry.removedAt ? '' : edit}</div>
    <div class="detail-product">${thumbnail(entry.image, {large:true})}<div>
      <h1 id="detail-title" tabindex="-1">${escape(entry.name)}</h1>
      <p class="context-label">${escape(entry.category)} · ${entry.mode === 'recurring' ? 'Opakovaně' : 'Jednorázově'}</p>
    </div></div>
    ${failed ? `<p class="detail-status warning">${hasAlternative ? 'Poslední kontrola v původním obchodě se nepodařila.'
      : 'Poslední kontrola se nepodařila. Zobrazený stav pochází z posledního úspěšného ověření.'}</p>` : ''}
    ${pending ? `<p class="detail-status">${live ? hasAlternative
      ? 'Původní nabídka čeká na ověření ceny a dostupnosti.'
      : stats.latest || entry.checkedAt ? 'Čeká na další ověření ceny a dostupnosti.'
      : 'Odkaz je uložený. Čeká na první ověření ceny a dostupnosti.' : 'Odkaz je uložený v ukázce.'}</p>` : ''}
    ${entry.collection === 'unsupported' ? '<p class="detail-status">Původní obchod Haven zatím neumí sledovat.</p>' : ''}
    ${entry.state === 'purchased' && !entry.removedAt ? '<p class="detail-status">Tato položka už je koupená.</p>' : ''}
    ${days ? `<div class="detail-quiet">Upozornění pozastavena ještě ${days} dní.<button type="button" class="text-button" data-action="unmute" data-id="${id}">Obnovit</button></div>` : ''}
    <div class="page-columns"><div class="detail-main">
    <section class="panel quote-panel" aria-label="Cena a nákup">${renderQuote(entry, quote, hasAlternative)}
    <div class="detail-actions buying-actions">
      <a class="button primary" id="open-shop" href="${escape(quote.source.url)}" target="_blank" rel="noopener noreferrer">
        <span>Otevřít ${escape(shopName(quote.source.url))}${quote.current != null ? ` za ${money(quote.current)}` : ''}</span> ${icon('external')}</a>
      ${entry.removedAt ? `<button type="button" class="button secondary" data-action="restore" data-id="${id}">${icon('restore')} Obnovit položku</button>` :
        (entry.state === 'active' ? `<button type="button" class="button secondary" data-action="purchase" data-id="${id}">${icon('bag')} Zapsat nákup</button>` : '')}
      ${multipleOffers ? `<a class="text-button detail-jump" data-action="jump" href="#offers-title">Obchody (${entry.offers.length})</a>` : ''}
      ${watch ? `<a class="text-button detail-jump" data-action="jump" href="#price-watch-title">${icon('bell')} ${entry.restockWatchEnabled !== undefined
        ? 'Hlídat položku' : entry.priceWatchTarget == null ? 'Hlídat cenu' : 'Cenový limit'}</a>` : ''}
    </div>
    </section>
    ${renderOffers(entry)}
    <section class="panel" aria-labelledby="price-history-title">
      <div class="panel-heading"><h2 id="price-history-title">Vývoj ceny</h2><button type="button" class="text-button" id="history-info">Jak číst historii</button></div>
      <div class="detail-history"><div class="chart-tabs" role="group" aria-label="Období cenové historie">${[[30,'Měsíc'],[90,'90 dní'],[180,'6 měsíců'],[365,'Rok'],[36500,'Vše']].map(([value,label])=>`<button type="button" data-range="${value}" aria-pressed="${range===value}">${label}</button>`).join('')}</div>
        ${renderPriceHistory(entry, now, range, comparisonText)}</div>
    </section>
    ${entry.purchases.length ? `<section class="panel" aria-labelledby="purchases-title"><div class="panel-heading"><h2 id="purchases-title">Nákupy této položky</h2></div>
      <ul class="purchase-list" role="list">${[...entry.purchases].reverse().map(purchase => purchaseRow(entry, purchase)).join('')}</ul></section>` : ''}
    </div><div class="detail-side">${watch}
    ${entry.note ? `<section class="panel" aria-labelledby="note-title"><div class="panel-heading"><h2 id="note-title">Tvoje poznámka</h2></div><p class="detail-note">${escape(entry.note)}</p></section>` : ''}
    <section class="panel" aria-labelledby="about-title"><div class="panel-heading"><h2 id="about-title">O položce</h2></div>
      <dl class="fact-list detail-meta"><div><dt>Přidáno</dt><dd>${date(entry.createdAt)}</dd></div>
        <div><dt>Poslední úspěšná kontrola · ${escape(shopName(quote.source.url))}</dt><dd>${checkedTime(quote.source.checkedAt)}</dd></div></dl>
      ${!entry.removedAt ? `<div class="detail-actions" id="detail-refresh">
        ${entry.state === 'active' ? `<button type="button" class="button secondary" aria-disabled="${refreshing.has(entry.id)}" data-action="refresh" data-id="${id}">${icon('refresh')} ${refreshing.has(entry.id) ? 'Kontroluji…' :
          entry.offers?.length > 1 ? 'Zkontrolovat původní cenu' : 'Zkontrolovat cenu'}</button>` : ''}
        <button type="button" class="text-button remove-link" data-action="remove" data-id="${id}">${icon('trash')} Odstranit položku</button></div>` : ''}</section>
    </div></div>`,
    '#detail-close');
}
function field(label, name, value = '', attributes = '', help = '') {
  return `<div class="form-field"><label for="field-${name}">${label}</label>
    <input id="field-${name}" name="${name}" autocomplete="off" value="${escape(value)}"
    ${help ? `aria-describedby="field-help-${name}"` : ''} ${attributes}>
    ${help ? `<small id="field-help-${name}">${help}</small>` : ''}
    <p class="field-error" id="field-error-${name}" hidden></p></div>`;
}

function fieldError(input, message = '') {
  const error = $('#field-error-' + input.name);
  if (!error) return;
  error.textContent = message;
  error.hidden = !message;
  if (message) input.setAttribute('aria-invalid', 'true');
  else input.removeAttribute('aria-invalid');
  const references = [$('#field-help-' + input.name)?.id, message && error.id].filter(Boolean);
  if (references.length) input.setAttribute('aria-describedby', references.join(' '));
  else input.removeAttribute('aria-describedby');
}

function validateForm(form, data) {
  const issues = new Map();
  if (['add', 'add-offer'].includes(formAction)) {
    try {
      data.url = validURL(data.url);
      if (data.url.length > 4096 || new URL(data.url).hash) {
        throw new Error('Vlož HTTPS odkaz bez části za znakem #, nejvýše 4 096 znaků.');
      }
    } catch (error) {
      issues.set(form.elements.url, error.message);
    }
  }
  if (formAction === 'add-offer' && data.same_variant !== 'on') {
    issues.set(form.elements.same_variant, 'Potvrď, že nabídka odpovídá stejné variantě.');
  }
  if (formAction === 'edit' && !data.name.trim()) issues.set(form.elements.name, 'Zadej název položky.');
  if (['purchase', 'correct'].includes(formAction)) {
    try { parseMoney(data.price); }
    catch (error) { issues.set(form.elements.price, error.message); }
    if (!/^\d{1,4}$/.test(data.quantity) || Number(data.quantity) < 1) {
      issues.set(form.elements.quantity, 'Zadej celé číslo od 1 do 9 999.');
    }
    if (!/^\d{4}-\d{2}-\d{2}$/.test(data.date) || data.date > dayKey(new Date())) {
      issues.set(form.elements.date, 'Zadej platné datum nákupu, nejpozději dnes.');
    }
  }
  for (const [input, message] of issues) fieldError(input, message);
  const first = issues.keys().next().value;
  first?.focus();
  return !first;
}

function select(label, name, choices, value, description = '') {
  const options = choices.map(([code, title]) => `<option value="${escape(code)}"${code === value ? ' selected' : ''}${code ? '' : ' disabled'}>${escape(title)}</option>`);
  const describedBy = description ? ` aria-describedby="${description}"` : '';
  return `<label class="form-field"><span>${label}</span><select name="${name}"${describedBy}>${selectTrigger}${options.join('')}</select></label>`;
}
const previewPanel = `<p class="sr-only" id="preview-announcement" role="status"></p>
<p class="sr-only" id="category-announcement" role="status"></p>
<section class="product-preview" id="product-preview" aria-label="Náhled produktu" hidden>
  <div class="preview-skeleton skeleton" id="preview-skeleton" aria-hidden="true" hidden>
    <span class="skeleton-photo skeleton-fill"></span>
    <div class="skeleton-product"><span class="skeleton-fill"></span><span class="skeleton-fill"></span><span class="skeleton-fill"></span></div>
    <div class="skeleton-category"><span class="skeleton-fill"></span><span class="skeleton-fill"></span></div>
  </div>
  <p id="preview-message"></p>
  <label class="form-field" id="preview-size-field" hidden><span>Velikost</span><select id="preview-size"></select></label>
  <div id="preview-product" class="preview-product" hidden></div>
  <div id="preview-duplicates" hidden></div>
  <button type="button" class="text-button" id="preview-action" hidden></button>
</section>`;

function stopPreview() {
  clearTimeout(previewTimer);
  previewRequest?.abort();
  previewRequest = null;
}

async function loadPreviewPhoto(source, signal) {
  if (!imagePath.test(source)) return null;
  const photo = new Image(160, 160);
  photo.alt = '';
  const bounded = AbortSignal.any([signal, AbortSignal.timeout(photoLoadTimeout)]);
  if (bounded.aborted) return null;
  const cancel = () => photo.removeAttribute('src');
  bounded.addEventListener('abort', cancel, {once:true});
  try {
    photo.src = source;
    await photo.decode();
    return bounded.aborted ? null : photo;
  } catch {
    return null;
  } finally {
    bounded.removeEventListener('abort', cancel);
  }
}

function shortProductName(name) {
  const normalized = name.trim().replace(/\s+/g, ' ');
  const headline = normalized.split(/\s+(?:[-–—]|\|)\s+/, 1)[0];
  const title = normalized.length > 70 && headline.length >= 12 ? headline : normalized;
  if (title.length <= 70) return title;
  const fragment = title.slice(0, 69);
  const space = fragment.lastIndexOf(' ');
  return (space >= 45 ? fragment.slice(0, space) : fragment).trimEnd() + '…';
}

function showPreview(status, message, product = null, variants = []) {
  const panel = $('#product-preview'), content = $('#preview-product'), action = $('#preview-action');
  const focusedAction = document.activeElement === action;
  const alternative = formAction === 'add-offer';
  const duplicates = $('#preview-duplicates');
  duplicatePreview = !alternative && product?.duplicates?.length ? product : null;
  duplicates.hidden = !duplicatePreview;
  duplicates.innerHTML = duplicatePreview ? `<p>Stejná varianta už je ve wishlistu.</p><div class="form-actions">
    ${product.duplicates.map(({entry_id, label, shop_host}) => `<button type="button" class="text-button"
      data-action="attach-duplicate" data-id="${escape(entry_id)}">Připojit k ${escape(label || product.name)} · ${escape(shop_host)}</button>`).join('')}</div>` : '';
  // Every saved offer starts with the price or sold-out state shown here.
  const canSave = status === 'ready';
  savedPreview = canSave ? {token:product.result_token, url:product.url} : null;
  const extra = $('#editor-fields .extra-fields'), submit = $('#editor-submit');
  panel.hidden = !status;
  panel.dataset.state = status;
  $('#preview-skeleton').hidden = status !== 'loading';
  $('#preview-size-field').hidden = status !== 'choose_variant';
  $('#preview-size').innerHTML = variants.length ? selectTrigger +
    '<option value="" disabled selected>Vyber velikost</option>' +
    variants.map(({size, url}) => `<option value="${escape(url)}">${escape(size)}</option>`).join('') : '';
  const price = product?.price == null ? null : Math.round(Number(product.price) * 100);
  const original = product?.original_price == null ? null : Math.round(Number(product.original_price) * 100);
  const usual = compareUsual(product?.usual_price_cents, product?.usual_days, price);
  content.hidden = !product;
  content.innerHTML = product ? `${thumbnail()}<div class="preview-identity">
    <strong>${escape(product.name)}</strong>
    <div class="preview-facts"><span>${escape(product.shop)}</span> · <span>${stock(product.availability)}</span></div></div>
    <div class="preview-cost"><span class="preview-price">${price == null ? 'Cena nezjištěna' : money(price)}</span>
    ${usualComparison(usual, true)}</div>
    <div class="preview-notes">${claimedDiscount(shopClaim(original, price), usual)}
    ${product.variant_url ? '<p>Odkaz doplněn o variantu.</p>' : ''}</div>` : '';
  if (product?.photo) content.querySelector('.thumbnail').append(product.photo);
  action.hidden = !['unavailable', 'retry_later'].includes(status);
  setText(action, 'Zkusit znovu');
  setText($('#preview-message'), product ? '' : message);
  $('#preview-message').hidden = Boolean(product);
  setText($('#preview-announcement'), product ? `${message} ${content.textContent.replace(/\s+/g, ' ').trim()}` : message);
  if (alternative) {
    const confirmation = $('#offer-confirmation');
    confirmation.hidden = !canSave;
    const checkbox = confirmation.querySelector('input');
    checkbox.checked = false;
    fieldError(checkbox);
  } else {
    $('#add-category').hidden = extra.hidden = submit.hidden = !canSave;
  }
  submit.disabled = !canSave;
  if (focusedAction && action.hidden) {
    (canSave ? extra?.querySelector('summary') || $('#field-same_variant') : $('#field-url')).focus();
  }
}

function showCategory(state = '', label = '') {
  const status = $('#category-status');
  if (!status) return;
  const messages = {suggested:'Navrženo automaticky', unavailable:'Bez návrhu. Kategorii můžeš vybrat.'};
  status.dataset.state = state;
  status.hidden = !state;
  setText(status, messages[state] || '');
  setText($('#category-announcement'), state === 'suggested' ? `Návrh kategorie: ${label}.` : messages[state] || '');
}

const previewLoading = 'Načítám údaje o produktu a kategorii…';

function schedulePreview(input, delay = 450) {
  stopPreview();
  const alternative = formAction === 'add-offer';
  const {name, category} = input.form.elements;
  if (alternative) {
    formRequestId = api.requestId();
  } else {
    if (suggestedName && name.value === suggestedName) name.value = '';
    suggestedName = '';
    if (!category.value || suggestedCategory && category.value === suggestedCategory) category.value = 'Nezařazeno';
    suggestedCategory = '';
  }
  showPreview('', '');
  showCategory();
  if (!input.value.trim()) return;
  previewTimer = setTimeout(async () => {
    let url;
    try {
      url = validURL(input.value);
      if (url.length > 4096 || new URL(url).hash) throw new Error();
    } catch {
      showPreview('invalid', 'Vlož platný HTTPS odkaz na produkt.');
      input.setAttribute('aria-invalid', 'true');
      input.setAttribute('aria-describedby', 'preview-message');
      return;
    }
    const controller = new AbortController();
    previewRequest = controller;
    showPreview('loading', alternative ? 'Načítám nabídku…' : previewLoading);
    try {
      const result = await api.preview(url, controller.signal);
      if (controller.signal.aborted) return;
      if (result.status === 'ready') {
        const offerCategory = !alternative && /^[a-f0-9]{32}$/.test(result.category_token) && !category.dataset.edited;
        const [code, photo] = await Promise.all([
          offerCategory ? api.previewCategory(result.category_token, controller.signal).catch(() => null) : null,
          loadPreviewPhoto(result.image, controller.signal),
        ]);
        if (controller.signal.aborted) return;
        const title = alternative ? result.name : shortProductName(result.name);
        if (!alternative && !name.value.trim()) name.value = suggestedName = title;
        if (result.variant_url) input.value = result.variant_url;
        showPreview('ready', 'Náhled je připravený.', {...result, photo, name: title, shop:shopName(url), url:result.variant_url || url});
        if (offerCategory) {
          const label = Object.hasOwn(api.categoryNames, code) && api.categoryNames[code];
          if (label) category.value = suggestedCategory = label;
          showCategory(label ? 'suggested' : 'unavailable', label);
        }
      } else if (result.status === 'choose_variant') {
        showPreview('choose_variant', 'Pro ověření ceny a dostupnosti vyber velikost.', null, result.variants);
      } else if (result.status === 'unsupported') {
        showPreview('unsupported', 'Ceny z tohoto obchodu Haven zatím neumí sledovat, proto odkaz nejde přidat.');
      } else if (result.status === 'retry_later') {
        showPreview('retry_later', 'Obchod teď načítání dočasně omezuje. Zkus to za chvíli.');
      } else {
        showPreview('unavailable', 'Cenu se nepodařilo načíst. Bez ní odkaz nejde přidat.');
      }
    } catch {
      if (!controller.signal.aborted) {
        showPreview('unavailable', 'Cenu se nepodařilo načíst. Bez ní odkaz nejde přidat.');
      }
    } finally {
      if (previewRequest === controller) previewRequest = null;
    }
  }, delay);
}

async function openDuplicateOffer(button) {
  const preview = duplicatePreview;
  const id = button.dataset.id;
  if (formBusy || formAction !== 'add' || !preview?.duplicates.some(entry => entry.entry_id === id)) return;
  button.disabled = true;
  try {
    const {data} = await api.command('get', {entry_id:id});
    if (!$('#editor').open || preview !== duplicatePreview || formBusy) return;
    const entry = api.toUI(data.entry);
    if (entry.state !== 'active' || entry.offers.some(offer => shopName(offer.url) === shopName(preview.url))) {
      toast('Nabídku už k této položce nelze připojit.');
      return;
    }
    const index = state.entries.findIndex(item => item.id === entry.id);
    if (index < 0) state.entries.push(entry);
    else state.entries[index] = {...state.entries[index], version:entry.version, name:entry.name};
    openEditor('add-offer', id, null, preview);
  } catch (error) {
    if (preview === duplicatePreview && $('#editor').open) toast(error.message);
  } finally {
    button.disabled = false;
  }
}

function openEditor(action, id = null, purchaseId = null, found = null) {
  if (formBusy) return;
  if (!undoAction) dismissToast();
  stopPreview();
  suggestedName = '';
  suggestedCategory = '';
  $('#editor-submit').hidden = $('#editor-submit').disabled = false;
  editorReturn=focusSelector(document.activeElement);
  formAction=action;formEntry=id;formPurchase=purchaseId;
  formRequestId=live?api.requestId():null;formVersion=id?entryById(id)?.version:null;
  const entry = id ? entryById(id) : null;
  $('#form-error').hidden=true;
  $('#editor-eyebrow').hidden=!entry || !['purchase','correct'].includes(action);
  if (action === 'add-offer') {
    setText($('#editor-title'), 'Přidat nabídku');
    setText($('#editor-submit'), 'Uložit nabídku');
    $('#editor-fields').innerHTML = field('Odkaz z jiného obchodu', 'url', found?.url || '',
      'required type="url" maxlength="4096" spellcheck="false" placeholder="https://…"',
      `Stejná varianta jako u položky <strong>${escape(entry.name)}</strong>.`) + previewPanel +
      `<div id="offer-confirmation" hidden>
        <label class="offer-confirmation"><input id="field-same_variant" type="checkbox" name="same_variant" required>
          <span>Je to stejná varianta produktu.</span></label>
        <p class="field-error" id="field-error-same_variant" hidden></p>
      </div>`;
    showPreview('', '');
  } else if (['purchase','correct'].includes(action)) {
    const p = entry.purchases.find(p=>String(p.id)===String(purchaseId));
    $('#editor-title').textContent=action==='correct'?'Opravit nákup':'Zapsat nákup';
    $('#editor-eyebrow').textContent=entry.name;
    $('#editor-submit').textContent=action==='correct'?'Uložit opravu':'Potvrdit nákup';
    $('#editor-fields').innerHTML = `<div class="form-pair">
      ${field('Cena za kus (Kč)', 'price', inputMoney(p?.unitCents), 'required inputmode="decimal" maxlength="11"')}
      ${field('Počet kusů', 'quantity', p?.quantity ?? 1, 'required type="number" min="1" max="9999" step="1"')}</div>
      ${action === 'purchase' ? purchaseSuggestion(entry) : ''}
      ${field('Datum nákupu', 'date', p?.date ?? dayKey(new Date()), `required type="date" max="${dayKey(new Date())}"`)}
      <div class="purchase-total"><span>Celkem zaplaceno</span><output id="purchase-total" for="field-price field-quantity">—</output></div>
      <p class="purchase-reference">${entry.mode === 'recurring' ? 'Po nákupu ztlumíme upozornění na 30 dní od data nákupu.' : 'Po nákupu položku najdeš ve filtru Koupené.'}</p>`;
    updatePurchaseTotal();
  } else {
    $('#editor-title').textContent=action==='add'?'Přidat položku':'Upravit položku';
    $('#editor-submit').textContent=action==='add'?'Přidat položku':'Uložit změny';
    const url = field('Odkaz na produkt','url',entry?.url||'',`required type="url" maxlength="4096"
      spellcheck="false" placeholder="https://…" ${entry?'readonly':''}`,
      entry ? 'Odkaz patří ke sledované variantě.' : '');
    const liveAdd = live && action === 'add';
    const categoryOptions = CATEGORIES.map(c => [c, c]);
    const category = select('Kategorie', 'category', categoryOptions,
      entry?.category || 'Nezařazeno', liveAdd ? 'category-status' : '');
    const addCategory = liveAdd ? `<div id="add-category" hidden>${category}
      <p class="category-status" id="category-status" hidden></p></div>` : '';
    const mode = select('Nákup','mode',[['once','Jednorázově'],['recurring','Opakovaně']],entry?.mode||'once');
    const extra = field('Název','name',entry?.name||'',`${entry?'required':''} maxlength="200"`) +
      (liveAdd ? mode : `<div class="form-pair">${category}${mode}</div>`) +
      `<label class="form-field"><span>Poznámka</span><textarea name="note" maxlength="2000">${escape(entry?.note||'')}</textarea></label>`;
    $('#editor-fields').innerHTML = url + (action === 'add'
      ? `${liveAdd ? previewPanel + addCategory : ''}<details class="extra-fields disclosure"><summary>Další údaje</summary>
        <div class="disclosure-content"><div class="extra-field-inputs">${extra}</div></div></details>` : extra);
    if (liveAdd) showPreview('', '');
  }
  editorInitialValues = editorValues();
  if (!$('#editor').open) $('#editor').showModal();
  const initialFocus = matchMedia('(pointer: coarse)').matches ? '#editor-title' : '#editor-fields input:not([readonly])';
  $(initialFocus)?.focus({preventScroll:true});
  // Search results may be old. Read the shop again so the saved price is current.
  if (found) schedulePreview($('#field-url'), 0);
}
function editorValues() {
  return JSON.stringify([...new FormData($('#editor-form'))]);
}

function editorChanged() {
  return editorValues() !== editorInitialValues;
}

function requestEditorClose() {
  if (formBusy || $('#discard-dialog').open) return;
  if (!editorChanged()) {
    $('#editor').close();
    return;
  }
  const confirmation = $('#discard-dialog');
  confirmation.returnValue = '';
  confirmation.showModal();
}

$('#discard-dialog').addEventListener('close', event => {
  if (event.target.returnValue === 'discard') $('#editor').close();
});

function updatePurchaseTotal(){
  if(!$('#purchase-total'))return;
  try{const data=new FormData($('#editor-form'));const quantity=Number(data.get('quantity'));$('#purchase-total').textContent=Number.isInteger(quantity)&&quantity>0?money(parseMoney(data.get('price'))*quantity):'—';}catch{$('#purchase-total').textContent='—';}
}
$('#editor-form').addEventListener('input', event => {
  fieldError(event.target);
  if (live && ['add', 'add-offer'].includes(formAction) && event.target.name === 'url') schedulePreview(event.target);
  if (event.target.name === 'name') suggestedName = '';
  $('#form-error').hidden = true;
  updatePurchaseTotal();
});
$('#editor-form').addEventListener('change', event => {
  if (event.target.id === 'preview-size' && event.target.value) {
    const input = event.target.form.elements.url;
    input.value = event.target.value;
    input.focus({preventScroll:true});
    // The follow-up fetch still uses the shop's preview cooldown.
    schedulePreview(input, 2000);
    showPreview('loading', formAction === 'add-offer' ? 'Načítám nabídku…' : previewLoading);
  }
  if (event.target.name === 'category') {
    event.target.dataset.edited = 'true';
    suggestedCategory = '';
    showCategory();
  }
});
$('#editor-form').addEventListener('submit',async event=>{
  event.preventDefault();
  if (formBusy || $('#editor-submit').disabled) return;
  const data=Object.fromEntries(new FormData(event.target));
  const submit = $('#editor-submit');
  const label = submit.textContent;
  const inputs = [...$('#editor-fields').querySelectorAll('input,select,textarea')].filter(input => !input.disabled);
  if (!validateForm(event.target, data)) return;
  let addedId = null, saved = false, expired = false;
  try{
    if (['add', 'add-offer'].includes(formAction)) stopPreview();
    formBusy = true;
    submit.disabled = true;
    submit.textContent = 'Ukládám…';
    setText($('#editor-status'), 'Ukládám…');
    for (const input of inputs) input.disabled = true;
    if(live){addedId=await submitLiveForm(data);}
    else if(formAction==='add'){const entry = createEntry(data); commit(next=>next.entries.push(entry)); addedId = entry.id;}
    else if(formAction==='edit'){delete data.url;commit(next=>updateEntry(next.entries.find(e=>e.id===formEntry),data));}
    else if(formAction==='purchase'){commit(next=>recordPurchase(next.entries.find(e=>e.id===formEntry),data));}
    else if(formAction==='correct'){commit(next=>correctPurchase(next.entries.find(e=>e.id===formEntry),formPurchase,data));}
    saved = true;
    $('#editor').close();
  }catch(error){
    $('#form-error').textContent=error.code === 'invalid_request' && ['add','edit','add-offer'].includes(formAction)
      ? 'Údaje se nepodařilo uložit. Zkontroluj odkaz a vyplněná pole.' : error.message;
    $('#form-error').hidden=false;
    setText($('#editor-status'), '');
    expired = error.code === 'price_required';
  }finally{
    formBusy=false;
    submit.disabled=false;
    submit.textContent=label;
    for (const input of inputs) input.disabled = false;
    if (!$('#form-error').hidden) $('#form-error').focus();
  }
  if (expired) schedulePreview($('#field-url'), 0);
  if (addedId && entryById(addedId)) {
    highlightedId = addedId;
    clearTimeout(highlightTimer);
    render();
    $('#add-button').focus({preventScroll:true});
    openDetail(addedId);
  }
  if (saved) toast({add:'Položka je přidaná.', 'add-offer':'Nabídka je přidaná.',
    edit:'Změny jsou uložené.', purchase:'Nákup je zapsaný.', correct:'Nákup je opravený.'}[formAction]);
});
function action(button){
  const id=button.dataset.id,kind=button.dataset.action;
  if(button.getAttribute('aria-disabled') === 'true')return;
  if(kind==='statistics'){openStatistics();return;}
  if(kind==='statistics-back'){closeStatistics();return;}
  if(kind==='back'){closeDetail();return;}
  if (kind === 'jump') {
    const target = $(button.hash);
    target.focus({preventScroll:true});
    target.scrollIntoView({block:'start'});
    return;
  }
  if(kind==='detail'){openDetail(id);return;}
  if(kind==='retry-history'){loadDetail(id);return;}
  if(live && kind==='find-offers'){findOffers(id);return;}
  if(live && kind==='attach-duplicate'){openDuplicateOffer(button);return;}
  if(live && kind==='pick-found-offer'){
    const search = offerSearch ?? entryById(id)?.automaticOffers;
    const found = search?.offers?.[Number(button.dataset.offer)];
    if (found && selected === id) openEditor('add-offer', id, null, found);
    return;
  }
  if(live && kind==='add-offer'){openEditor(kind,id);return;}
  if(live && !['purchase','edit','correct'].includes(kind)){liveAction(button).catch(error=>toast(error.message));return;}
  if(['purchase','edit','correct'].includes(kind)){openEditor(kind,id,button.dataset.purchase);return;}
  try{
    if(kind==='remove'){
      commit(next=>removeEntry(next.entries.find(e=>e.id===id)));
      if (selected === id) closeDetail();
      toast('Položka je odstraněná. Historie zůstává.',()=>{commit(next=>restoreEntry(next.entries.find(e=>e.id===id)));toast('Položka je zpět.');});
    }else if(kind==='restore'){commit(next=>restoreEntry(next.entries.find(e=>e.id===id)));toast('Položka je obnovená.');}
    else if(kind==='unmute'){commit(next=>resumeNotifications(next.entries.find(e=>e.id===id)));toast('Upozornění jsou znovu zapnutá.');}
    else if(kind==='void'){commit(next=>voidPurchase(next.entries.find(e=>e.id===id),button.dataset.purchase));toast('Nákup je stornovaný a předchozí stav obnovený.');}
    else if(kind==='refresh')toast('V této ukázce se živé ceny nenačítají. Ruční kontrola se připojí k produkčnímu sběrači.');
  }catch(error){toast(error.message);}
}
document.addEventListener('click',event=>{
  const menu = $('#rows .row-menu[open]');
  if (menu && !menu.contains(event.target) && !event.target.closest('.row-more')) menu.open = false;
  const usePrice = event.target.closest('#use-last-price');
  if (usePrice) {
    const price = $('#field-price');
    price.value = usePrice.value.replace('.', ',');
    fieldError(price);
    updatePurchaseTotal();
    price.focus();
    return;
  }
  if (event.target.closest('#preview-action')) {
    const input = $('#editor-form').elements.url;
    input.focus({preventScroll:true});
    schedulePreview(input, 0);
    return;
  }
  const close=event.target.closest('[data-close]');
  if(close){
    if (close.dataset.close === 'editor') requestEditorClose();
    else $('#'+close.dataset.close).close();
    return;
  }
  if (event.target.closest('#history-info')) {$('#info-dialog').showModal();return;}
  if (event.target.closest('[data-action="void"]')) {
    const button = event.target.closest('[data-action="void"]');
    const confirmation = $('#confirm-dialog');
    confirmation.returnValue = '';
    confirmation.addEventListener('close', () => { if (confirmation.returnValue === 'confirm') action(button); }, {once:true});
    confirmation.showModal();
    return;
  }
  const eventButton = event.target.closest('[data-event]');
  if (eventButton) {
    eventFilter = eventFilter === eventButton.dataset.event ? '' : eventButton.dataset.event;
    render();
    return;
  }
  const button=event.target.closest('[data-action]');
  if (button) {
    if (button instanceof HTMLAnchorElement) {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
    }
    const rowMenu = button.closest('.row-menu');
    if (rowMenu) {
      rowMenu.open = false;
      rowMenu.querySelector('summary').focus({preventScroll:true});
    }
    action(button);
    return;
  }
  const point = event.target.closest('[data-chart-value]');
  if (point) {
    const reading = $('#chart-reading');
    reading.hidden = false;
    setText(reading, point.dataset.chartValue);
    return;
  }
  const tab=event.target.closest('[data-range]');if(tab){range=Number(tab.dataset.range);renderDetail();}
});
$('#rows').addEventListener('keydown', event => {
  const menu = event.target.closest('.row-menu[open]');
  if (event.key !== 'Escape' || !menu) return;
  event.preventDefault();
  menu.open = false;
  menu.querySelector('summary').focus({preventScroll:true});
});
for(const dialog of document.querySelectorAll('dialog')){
  dialog.addEventListener('click',event=>{
    if (event.target !== dialog || dialog.id === 'discard-dialog') return;
    if (dialog.id === 'editor' && (formBusy || editorChanged())) return;
    const rect=dialog.getBoundingClientRect();
    if(event.clientX<rect.left||event.clientX>rect.right||event.clientY<rect.top||event.clientY>rect.bottom)dialog.close();
  });
  dialog.addEventListener('close', () => {
    if ($('#toast').parentElement === dialog) {
      dismissToast();
      document.body.append($('#toast'), $('#toast-status'));
    }
  });
}
$('#editor').addEventListener('cancel', event => {
  event.preventDefault();
  requestEditorClose();
});
$('#editor').addEventListener('close', () => {
  if ($('#editor').open) return;
  stopPreview();
  setText($('#editor-status'), '');
  if (selected) {
    if (!$('#detail').contains(document.activeElement)) restoreFocus(editorReturn, '#detail-close', $('#detail'));
  } else restoreFocus(editorReturn, '#list-title');
});
$('#add-button').onclick=()=>openEditor('add');
$('#reset-filters').onclick=resetFilters;
$('#search').addEventListener('input',render);
for(const select of document.querySelectorAll('.filters select,.secondary-filters select'))select.addEventListener('change',render);
$('#toast-close').onclick = dismissToast;
$('#toast-undo').onclick = async () => {
  const undo = undoAction;
  dismissToast();
  try { if (undo) await undo(); }
  catch (error) { toast(error.message); }
};
$('#reset-demo').onclick=()=>{
  const previous=structuredClone(state);commit(next=>Object.assign(next,demoState()));
  toast('Ukázková data jsou obnovená.',()=>{commit(next=>Object.assign(next,previous));toast('Obnovení ukázky je vrácené.');});
};
window.addEventListener('storage',event=>{
  if(!live && event.key===storageKey)toast('Ukázka se změnila v jiné kartě. Obnov stránku, než budeš pokračovat.');
});
if (live) render();
const shellReady = fontsReady.then(() => {
  if (!live) render();
  document.documentElement.removeAttribute('data-wishlist-starting');
});

async function showLoadError(error) {
  await shellReady;
  loading=false;loadError=error.message;render();
}
function reloadList() {
  if (loading) return;
  const retryFocused = document.activeElement === $('#empty-action');
  loading = true;
  loadError = null;
  render();
  if (retryFocused) $('#list-title').focus({preventScroll:true});
  loadLive().catch(showLoadError);
}
function waitForListPhotos() {
  return new Promise(resolve => {
    let revision = 0;
    function finish() {
      revision++;
      clearTimeout(timer);
      window.removeEventListener('resize', update);
      listPhotoWait = null;
      resolve();
    }
    function update() {
      const current = ++revision;
      const viewportHeight = document.documentElement.clientHeight;
      const photos = [];
      // The hidden results keep their layout so the real rows determine which photos to wait for.
      for (const row of document.querySelectorAll('#rows .product-row')) {
        const {top, bottom} = row.getBoundingClientRect();
        if (top >= viewportHeight) break;
        const photo = row.querySelector('img');
        if (bottom > 0 && photo) photos.push(photo);
      }
      const operations = photos.map(photo => {
        photo.loading = 'eager';
        return photo.decode();
      });
      Promise.allSettled(operations).then(() => {
        if (current === revision) finish();
      });
    }
    const timer = setTimeout(finish, photoLoadTimeout);
    listPhotoWait = {update, finish};
    window.addEventListener('resize', update);
    update();
  });
}
async function loadLive() {
  const generation = ++listGeneration;
  listPhotoWait?.finish();
  let entries;
  try { entries = await api.list(); }
  catch (error) {
    if (generation === listGeneration) throw error;
    return;
  }
  if (generation !== listGeneration) return;
  // The refreshed summary can select a different shop. Wait for its matching
  // detail before showing tracked rows or watch settings again.
  state = {version:1,entries};
  loadError = null;
  if (loading) {
    render();
    await shellReady;
    if (generation !== listGeneration) return;
    await waitForListPhotos();
    if (generation !== listGeneration) return;
  }
  loading = false;
  render();
  if(selected) {
    if (entryById(selected)) await loadDetail(selected);
    else closeDetail();
  }
}
async function submitLiveForm(data) {
  const entry=formEntry?entryById(formEntry):null;
  const ref=entry?{entry_id:entry.id,expected_version:formVersion}:{};
  let operation,args;
  if(formAction==='add'||formAction==='edit'){
    const fields={category:api.categoryCode(data.category),purchase_mode:data.mode,note:data.note||null};
    if(data.name.trim())fields.label=data.name.trim();
    operation=formAction==='add'?'add':'update';args=operation==='add'?{url:data.url,details:fields}:{...ref,patch:fields};
  }else if(formAction==='add-offer'){
    operation='add_offer';args={...ref,url:data.url,same_variant:data.same_variant==='on'};
  }else{
    operation=formAction==='purchase'?'purchase':'correct_purchase';
    args={...ref,unit_price:data.price,quantity:Number(data.quantity),purchase_date:data.date};
    if(operation==='correct_purchase')args.purchase_id=Number(formPurchase);
  }
  if (['add','add_offer'].includes(operation)) Object.assign(args, {url:savedPreview.url, preview:savedPreview.token});
  const result=await api.command(operation,args,formRequestId);
  const saved = result.data?.entry;
  if (saved && !entryById(saved.entry_id)) state.entries.push(api.toUI(saved));
  await loadLive().catch(showLoadError);
  if(operation==='add' && result.entry_id && saved?.collection_status==='pending') {
    pollRefresh(result.entry_id, saved.last_attempt_at).catch(error=>toast(error.message));
  }
  if(operation==='add_offer') pollOffer(result.entry_id, result.data.offer_id).catch(error=>toast(error.message));
  return operation === 'add' || (operation === 'add_offer' && selected !== result.entry_id) ? result.entry_id : null;
}
async function liveAction(button) {
  const id=button.dataset.id,kind=button.dataset.action,entry=entryById(id);
  if(kind==='refresh' && refreshing.has(id))return;
  const operation={remove:'remove',restore:'restore',unmute:'unmute',void:'void_purchase',refresh:'refresh','remove-offer':'remove_offer'}[kind];
  if(!operation)return;
  const args={entry_id:id,expected_version:entry.version,...(kind==='void'?{purchase_id:Number(button.dataset.purchase)}:{})};
  if (kind === 'remove-offer') args.offer_id = button.dataset.offer;
  const binding=JSON.stringify([operation,args]);
  if(!pendingActions.has(binding))pendingActions.set(binding,{id:api.requestId(),busy:false});
  const pending=pendingActions.get(binding);if(pending.busy)return;
  pending.busy=true;button.disabled=true;
  try{
    const result=await api.command(operation,args,pending.id);
    pendingActions.delete(binding);await loadLive();
    if(kind==='remove'){
      if (selected === id) closeDetail();
      toast('Položka je odstraněná. Historie zůstává.',async()=>{
        const current=entryById(id);await api.command('restore',{entry_id:id,expected_version:current.version});await loadLive();toast('Položka je zpět.');
      });
    }else if(kind==='refresh'){
      const updated = entryById(id);
      if (updated?.lastAttemptAt && updated.lastAttemptAt !== entry.lastAttemptAt) {
        announceRefresh(updated);
        return;
      }
      toast(result.data?.refresh_status === 'running' ? 'Kontrola ceny už probíhá.' : 'Kontrola ceny je zařazená.');
      pollRefresh(id, entry.lastAttemptAt ?? null).catch(error => toast(error.message));
    }else toast({restore:'Položka je obnovená.',unmute:'Upozornění jsou znovu zapnutá.',void:'Nákup je stornovaný.',
      'remove-offer':'Nabídka je odebraná.'}[kind]);
  }catch(error){if(!error.uncertain)pendingActions.delete(binding);if(error.code==='conflict')await loadLive();throw error;}
  finally{pending.busy=false;button.disabled=false;}
}
async function pollOffer(entryId, offerId) {
  for (let attempt = 0; attempt < 20; attempt++) {
    await new Promise(resolve => setTimeout(resolve, 3000));
    if (selected !== entryId) return;
    const response = await api.command('get', {entry_id:entryId});
    const offer = response.data.entry.offers?.find(value => value.id === offerId);
    if (offer?.status === 'pending') continue;
    if (selected === entryId) await loadDetail(entryId);
    return;
  }
}
function announceRefresh(entry) {
  const verified = ['structured_offer_candidate', 'source_out_of_stock'].includes(entry.collectionReason);
  const message = verified ? 'Kontrola ceny a dostupnosti je dokončená.' :
    entry.collectionReason === 'unsupported_shop' ? 'Odkaz je uložený. Tento obchod Haven zatím neumí sledovat.' :
    'Kontrola skončila bez ověřené ceny. Podrobnosti najdeš v detailu.';
  if (selected === entry.id) setText($('#detail-announcement'), message);
  toast(message);
}
async function pollRefresh(id, start = entryById(id)?.lastAttemptAt) {
  if(refreshing.has(id))return;
  refreshing.add(id);if(selected===id)renderDetail();
  try{
    for(let attempt=0;attempt<35;attempt++){
      await new Promise(resolve=>setTimeout(resolve,2000));
      const response=await api.command('get',{entry_id:id}),entry=api.toUI(response.data.entry);
      if(entry.lastAttemptAt && entry.lastAttemptAt!==start){
        await loadLive();
        announceRefresh(entry);
        return;
      }
    }
    const message = 'Kontrola zatím čeká na dokončení. Výsledek se objeví v přehledu.';
    if (selected === id) setText($('#detail-announcement'), message);
    toast(message);
  } finally {
    refreshing.delete(id);
    if (selected === id) renderDetail();
    else if (!selected && !onStatistics) render();
  }
}
function alertMessage(alert) {
  if (alert.kind === 'restock') return `Znovu skladem na ${alert.shop.replace(/^www\./, '')}.`;
  if (alert.previous_price_cents > alert.price_cents) {
    return `Cena klesla o ${money(alert.previous_price_cents - alert.price_cents)} na ${money(alert.price_cents)}.`;
  }
  return `Cena dosáhla cíle · ${money(alert.price_cents)}`;
}

function renderInbox() {
  const count = inbox?.unread ?? 0, badge = $('#unread-count');
  badge.hidden = !count;
  setText(badge, count > 99 ? '99+' : String(count));
  $('#notifications-toggle').setAttribute('aria-label', count ? `Upozornění, nepřečtené: ${count}` : 'Upozornění');
  if ($('#notifications-panel').hidden) return;
  const empty = inbox ? 'Zatím žádná upozornění.' : 'Načítám upozornění…';
  const alerts = inbox?.alerts.length ? `<ul>${inbox.alerts.map(alert => `<li>
    <a class="alert-row" href="${overviewPath}items/${escape(alert.entry_id)}" data-alert="${alert.id}" id="alert-${alert.id}">
      <span class="alert-state" ${alert.read_at ? 'hidden' : ''}><span class="sr-only">Nepřečtené upozornění. </span></span>
      <strong>${escape(alert.label)}</strong><time datetime="${escape(alert.observed_at)}">${date(alert.observed_at)}</time>
      <span class="alert-meta">${escape(alertMessage(alert))}</span>
    </a></li>`).join('')}</ul>` : (inboxFailed ? '' : `<p class="inbox-message" role="status">${empty}</p>`);
  renderMarkup($('#notifications-content'), alerts +
    (inboxFailed ? '<p class="inbox-message" role="status">Upozornění se nepodařilo načíst.</p><button type="button" class="text-button inbox-more" id="inbox-retry">Zkusit znovu</button>' : '') +
    (inbox?.next_before ? '<button type="button" class="text-button inbox-more" id="inbox-more">Starší upozornění</button>' : ''),
    '#notifications-title');
}

async function loadInbox(before = null, interactive = false) {
  const generation = ++inboxGeneration;
  try {
    const {data} = await api.command('notifications', before == null ? {} : {before});
    if (generation !== inboxGeneration) return;
    const previous = inbox?.alerts ?? [];
    if (before != null) {
      inbox = {...data, alerts:[...previous, ...data.alerts]};
    } else {
      const last = data.alerts.at(-1)?.id;
      const older = last == null ? [] : previous.filter(alert => alert.id < last);
      inbox = {...data, alerts:[...data.alerts, ...older],
        next_before:older.length ? inbox.next_before : data.next_before};
    }
    inboxFailed = false;
  } catch {
    if (generation === inboxGeneration && (interactive || !inbox)) inboxFailed = true;
  }
  if (generation === inboxGeneration) renderInbox();
}

function showInbox(open, focus = true) {
  const panel = $('#notifications-panel');
  panel.inert = !open;
  panel.hidden = !open;
  $('#notifications-toggle').setAttribute('aria-expanded', String(open));
  if (open) {
    inboxFailed = false;
    renderInbox();
    $('#notifications-title').focus({preventScroll:true});
    loadInbox(null, true);
  } else if (focus) $('#notifications-toggle').focus({preventScroll:true});
}

function inboxClick(event) {
  if (event.target.closest('#notifications-toggle')) {
    showInbox($('#notifications-panel').hidden);
  } else if (!$('#notifications-panel').hidden) {
    if (event.target.closest('#notifications-close')) showInbox(false);
    else if (event.target.closest('#inbox-more')) loadInbox(inbox.next_before, true);
    else if (event.target.closest('#inbox-retry')) loadInbox(null, true);
    else if (event.target.closest('[data-alert]')) {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      const alert = inbox.alerts.find(alert => alert.id === Number(event.target.closest('[data-alert]').dataset.alert));
      showInbox(false, false);
      if (selected === alert.entry_id) $('#detail-title').focus({preventScroll:true});
      else openDetail(alert.entry_id);
      if (!alert.read_at) api.command('read_notification', {id:alert.id}).then(() => loadInbox())
        .catch(() => toast('Upozornění se nepodařilo označit jako přečtené.'));
    } else if (!event.target.closest('#notifications')) showInbox(false, false);
  }
}

window.history.scrollRestoration = 'manual';
window.addEventListener('popstate', showRoute);
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape' || document.querySelector('dialog[open]')) return;
  if (!$('#notifications-panel').hidden) showInbox(false);
  else if (selected) closeDetail();
});
showRoute();
if(live){
  $('.preview-note').hidden=true;
  $('#notifications').hidden=false;
  document.addEventListener('input', watchInput);
  document.addEventListener('submit', event => {
    const form = event.target.id;
    if (form !== 'price-watch-form' && form !== 'restock-watch-form') return;
    event.preventDefault();
    if (form === 'price-watch-form') savePriceWatch();
    else {
      const enabled = entryById(selected)?.restockWatchEnabled;
      if (typeof enabled === 'boolean') saveWatch('restock', !enabled);
    }
  });
  document.addEventListener('click', event => {
    if (event.target.closest('#watch-stop')) savePriceWatch(true);
    inboxClick(event);
  });
  loadInbox();
  if (!selected && !onStatistics) loadLive().catch(showLoadError);
  setInterval(() => {
    if (document.hidden || document.querySelector('dialog[open]')) return;
    if ($('#notifications-panel').hidden) loadInbox();
    if (selected) {
      if (!watchBusy && !document.activeElement.closest('.price-watch')) loadDetail(selected);
    }
    else if (!loading && !onStatistics) loadLive().catch(showLoadError);
  }, 30000);
}

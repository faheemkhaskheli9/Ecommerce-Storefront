const $ = selector => document.querySelector(selector);
const API = window.API_BASE_URL || 'http://127.0.0.1:8000';
let slug = new URLSearchParams(location.search).get('slug');
// Emailed tokens ride in the fragment (never sent to servers); strip it before loadStore copies the URL.
const emailedTokens = new URLSearchParams(location.hash.slice(1));
const historyToken = emailedTokens.get('history');
const verifyToken = emailedTokens.get('customer_verify');
const resetToken = emailedTokens.get('customer_reset');
const restoreToken = emailedTokens.get('cart_restore');
if (historyToken || verifyToken || resetToken || restoreToken) window.history.replaceState(null, '', location.pathname + location.search);
const productParam = Number(new URLSearchParams(location.search).get('product')) || null;
let store = null;
let products = [];
const known = new Map();
let catalogNext = null;
let catalogGen = 0;
let focusedProduct = null;
let searchTimer;
let cart = [];
let shippingQuote = null;  // null = not loaded yet or v1 flat fee; the server re-checks everything at order time
let methodPicked = false;
let quoteGeneration = 0;
let toastTimer;
let lastOrder = null;
let customerConversation = null;
let customerCallPeer = null;
let customerCallStream = null;
let customerCallTimer = null;
let customerCallId = null;
let customerCallCursor = 0;
let handledIncomingCall = '';
const eventSessionKey = () => `marketday:event-session:${slug || location.hostname}`;
function eventSessionId() {
  let value = sessionStorage.getItem(eventSessionKey());
  if (!value) {
    value = crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}:${Math.random().toString(36).slice(2)}`;
    sessionStorage.setItem(eventSessionKey(), value);
  }
  return value;
}
function recordEvent(event_type, product_id = null) {
  if (!slug || store?.analytics_enabled === false) return;
  request(`/stores/${encodeURIComponent(slug)}/events`, {method:'POST', body:JSON.stringify({session_id:eventSessionId(), event_type, product_id})}).catch(() => {});
}
async function callIceServers() {
  try { return (await request('/config/calls')).ice_servers || [{urls:'stun:stun.l.google.com:19302'}]; }
  catch { return [{urls:'stun:stun.l.google.com:19302'}]; }
}
const money = (value, currency) => new Intl.NumberFormat(undefined, { style: 'currency', currency: currency || store?.currency || 'USD', maximumFractionDigits: 2 }).format(Number(value || 0));
// Every price a product can be bought at: only variants sell once it has any, and a variant with no
// price of its own sells at the base price. Cards and the sort both read the lowest of these.
const buyablePrices = p => (p.variants?.length ? p.variants.map(v => Number(v.price ?? p.price)) : [Number(p.price)]);
const cartKey = () => `marketday:cart:${slug}`;
const orderKey = () => `marketday:order-key:${slug}`;
function nextOrderKey() {
  let key = sessionStorage.getItem(orderKey());
  if (!key) {
    key = crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`;
    sessionStorage.setItem(orderKey(), key);
  }
  return key;
}
const cartTokenKey = () => `marketday:cart-token:${slug}`;
const cartConsentKey = () => `marketday:cart-consent:${slug}`;
function cartToken() {
  let token = localStorage.getItem(cartTokenKey());
  if (!token) {
    token = crypto.randomUUID ? crypto.randomUUID() : Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
    localStorage.setItem(cartTokenKey(), token);
  }
  return token;
}
function syncRecoveryCart(event) {
  if (!slug) return;
  const form = $('#checkout-form'), consent = form.elements.cart_reminder_consent.checked, email = form.elements.buyer_email;
  const items = cart.map(({ product_id, variant_id, quantity }) => ({ product_id, variant_id: variant_id || null, quantity }));
  const existing = localStorage.getItem(cartTokenKey()), cleared = event?.target === email && !email.value.trim();
  const path = `/stores/${encodeURIComponent(slug)}/carts`;
  if (consent && items.length && !cleared && email.value && email.checkValidity()) {
    localStorage.setItem(cartConsentKey(), '1');
    request(path, { method: 'POST', body: JSON.stringify({ consent: true, email: email.value.trim(), cart_token: cartToken(), items }) }).catch(() => {});
  } else if (existing && (!consent || !items.length || cleared)) { // withdrawn, emptied bag, or cleared email
    // The token is kept until the server confirms, so the next bag change retries a failed withdrawal.
    // The email, when known, also withdraws a bag first saved from another device.
    const known = !cleared && email.value && email.checkValidity() ? email.value.trim() : undefined;
    request(path, { method: 'POST', body: JSON.stringify({ consent: false, cart_token: existing, email: known }) })
      .then(() => { localStorage.removeItem(cartTokenKey()); localStorage.removeItem(cartConsentKey()); })
      .catch(() => notify('We could not stop your bag reminder. Please try again.'));
  }
}
function safe(value) { const span = document.createElement('span'); span.textContent = value ?? ''; return span.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;'); }
const stars = n => '★'.repeat(Math.round(n)) + '☆'.repeat(5 - Math.round(n));
let trackingCreds = null;
function notify(message) { const toast = $('#toast'); toast.textContent = message; toast.classList.add('show'); clearTimeout(toastTimer); toastTimer = setTimeout(() => toast.classList.remove('show'), 2500); }
async function request(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (options.body && !(options.body instanceof FormData)) headers.set('Content-Type', 'application/json');
  if (customerConversation?.token) headers.set('X-Conversation-Token', customerConversation.token);
  if (customerToken()) headers.set('Authorization', `Bearer ${customerToken()}`);
  let response;
  try { response = await fetch(`${API}${path}`, {...options, headers}); } catch { throw new Error(navigator.onLine === false ? 'You are offline, so nothing was sent. Reconnect and try again.' : 'Could not reach this shop. Please try again later.'); }
  const body = await response.json().catch(() => ({}));
  if (!response.ok) { const d = body.detail; throw Object.assign(new Error(Array.isArray(d) ? (d[0]?.msg || 'Check the form and try again.') : (d?.message || d || 'Could not complete your request.')), {code: d?.code}); }
  return body;
}
// Guests keep favorites in this browser; signed-in shoppers also keep them on the account, so they follow to any device.
const savedKey = () => `marketday:saved:${slug}`;
let favorites = new Set();
let savedItems = null; // null = showing the catalog, array = showing the saved list
function readSaved() { try { return new Set(JSON.parse(localStorage.getItem(savedKey()) || '[]').filter(Number.isInteger).slice(0, 200)); } catch { return new Set(); } }
function writeSaved() { try { localStorage.setItem(savedKey(), JSON.stringify([...favorites])); } catch {} $('#saved-count').textContent = favorites.size; }
function adoptSaved(ids) {
  const next = new Set(ids);
  if (next.size === favorites.size && [...next].every(id => favorites.has(id))) return;
  favorites = next; writeSaved(); renderProducts();
}
async function pullSaved() {
  if (!customerToken()) return;
  try { adoptSaved((await accountApi('/favorites')).product_ids); } catch { /* the browser copy stands */ }
}
async function pushSaved(merge = false) {
  // merge only at sign-in: afterwards the browser's list is the edit, so a removal here must remove it on the account too.
  if (!customerToken()) return;
  try { adoptSaved((await accountApi('/favorites', {method: 'PUT', body: JSON.stringify({product_ids: [...favorites], merge})})).product_ids); }
  catch { /* the browser copy stands; the next change retries */ }
}
async function showSaved() {
  const ids = [...favorites];
  const items = ids.length ? (await request(`/stores/${encodeURIComponent(slug)}/catalog?${new URLSearchParams([...ids.map(id => ['ids', id]), ['limit', '200']])}`)).items : [];
  items.forEach(p => known.set(p.id, p));
  // Deleted or unpublished products drop out of the public catalog, so forget them.
  favorites = new Set(items.map(p => p.id)); writeSaved();
  savedItems = items; $('#shop-more').hidden = true; renderProducts();
  $('#collection').scrollIntoView();
}
function saveCart() { localStorage.setItem(cartKey(), JSON.stringify(cart)); updateBag(); if (localStorage.getItem(cartTokenKey()) || $('#checkout-form').elements.cart_reminder_consent.checked) syncRecoveryCart(); }
function updateBag() { $('#bag-count').textContent = cart.reduce((sum, item) => sum + item.quantity, 0); }
function catalogParams() {
  const params = new URLSearchParams();
  const q = $('#shop-search').value.trim(), category = $('#shop-category').value, sort = $('#shop-sort').value;
  if (q) params.set('q', q);
  if (category) params.set('category', category);
  if (sort !== 'newest') params.set('sort', sort);
  if ($('#shop-in-stock').checked) params.set('in_stock', 'true');
  if ($('#shop-option').value) params.set('option', $('#shop-option').value);
  // A blank or negative box means "no bound" rather than an invalid request the API would 422 on.
  [['min_price', '#shop-min-price'], ['max_price', '#shop-max-price']].forEach(([key, selector]) => {
    const value = Number($(selector).value);
    if ($(selector).value.trim() && Number.isFinite(value) && value >= 0) params.set(key, String(value));
  });
  return params;
}
const FILTER_KEYS = ['q', 'category', 'sort', 'in_stock', 'option', 'min_price', 'max_price'];
function syncUrl() {
  // Rewrite only the filter keys so ?slug= (absent on custom domains) and utm_* survive.
  const params = new URLSearchParams(location.search);
  FILTER_KEYS.forEach(key => params.delete(key));
  catalogParams().forEach((value, key) => params.set(key, value));
  history.replaceState(null, '', `${location.pathname}${String(params) ? `?${params}` : ''}${location.hash}`);
}
async function loadCatalog(more = false) {
  if (more && !catalogNext) return;
  const params = catalogParams();
  if (!more && params.get('q')) recordEvent('search');  // the term itself is never sent, only that a search happened
  if (!more) { catalogNext = null; savedItems = null; $('#shop-more').hidden = true; syncUrl(); }
  const gen = more ? catalogGen : ++catalogGen;
  params.set('limit', '24');
  if (more && catalogNext) Object.entries(catalogNext).forEach(([key, value]) => params.set(key, value));
  $('#shop-products').setAttribute('aria-busy', 'true');
  let page;
  try {
    page = await request(`/stores/${encodeURIComponent(slug)}/catalog?${params}`);
  } finally {
    if (gen === catalogGen) $('#shop-products').setAttribute('aria-busy', 'false');
  }
  if (gen !== catalogGen) return;
  products = more ? products.concat(page.items) : page.items;
  page.items.forEach(p => known.set(p.id, p));
  catalogNext = page.next_before_id ? {before_id: page.next_before_id} : page.next_offset ? {offset: page.next_offset} : null;
  $('#shop-more').hidden = !catalogNext;
  renderProducts();
}
async function loadFocused() {
  // A shared ?product= link may point past the first catalog page, so fetch that product by id.
  if (!productParam) return;
  const [item] = (await request(`/stores/${encodeURIComponent(slug)}/catalog?ids=${productParam}&limit=1`)).items;
  focusedProduct = item || null;
  if (item) known.set(item.id, item);
}
function renderProducts() {
  const focused = !savedItems && focusedProduct && !String(catalogParams()) ? focusedProduct : null;
  const visible = savedItems || (focused ? [focused] : products);
  if (focused) $('#shop-more').hidden = true;
  if (savedItems && !savedItems.length) { $('#shop-products').innerHTML = '<button type="button" class="view-all" data-show-all><span aria-hidden="true">←</span> All products</button><div class="shop-error"><b>No saved products yet.</b>Tap ♡ Save on anything you like.</div>'; return; }
  $('#shop-products').innerHTML = (savedItems ? '<button type="button" class="view-all" data-show-all><span aria-hidden="true">←</span> All products</button>' : '') + (focused ? `<a class="view-all" href="${new URLSearchParams(location.search).has('slug') ? `store.html?slug=${encodeURIComponent(slug)}` : 'store.html'}">View all products</a>` : '') + (visible.length ? visible.map(p => {
    const variants = p.variants || [];
    const firstStock = variants.length ? variants[0].inventory : p.inventory;
    const choices = variants.length ? `<label class="variant-choice">Option<select data-variant-for="${p.id}">${variants.map(v => `<option value="${v.id}" data-stock="${v.inventory}">${safe(v.name)} · ${money(v.price ?? p.price)} · ${v.inventory} left</option>`).join('')}</select></label>` : '';
    const soldOut = variants.length ? variants.every(v => v.inventory < 1) : p.inventory < 1;
    const prices = buyablePrices(p), lowest = Math.min(...prices);
    return `<article class="product-card"><div class="product-image">${p.image_url ? `<img src="${safe(p.image_url)}" alt="${safe(p.name)}" loading="lazy" decoding="async" />` : '<div class="product-art art-tote"><span class="art-object"></span></div>'}</div><div class="product-details"><div class="product-name">${safe(p.name)}</div><div class="product-category">${safe(p.category)}${firstStock < 5 && firstStock > 0 ? ` · only ${firstStock} left` : ''}</div><div class="product-price">${prices.some(value => value !== lowest) ? 'from ' : ''}${money(lowest)}</div>${p.rating?.count ? `<details class="product-reviews" data-reviews-for="${p.id}"><summary><span aria-label="${p.rating.average} out of 5">${stars(p.rating.average)}</span> ${p.rating.count} review${p.rating.count === 1 ? '' : 's'}</summary><div></div></details>` : ''}${choices}<button class="buy-button" data-add="${p.id}" ${soldOut ? 'disabled' : ''}>${soldOut ? 'Sold out' : 'Add to bag'}</button><button type="button" class="share-button" data-save="${p.id}" aria-pressed="${favorites.has(p.id)}">${favorites.has(p.id) ? '♥ Saved' : '♡ Save'}</button><button type="button" class="share-button" data-share="${p.id}">Share</button></div></article>`;
  }).join('') : '<div class="shop-error"><b>No products found.</b>Try another search or check back soon.</div>');
}
function renderCart() {
  const lines = cart.map(row => {
    const product = known.get(row.product_id);
    const variant = product?.variants?.find(v => v.id === row.variant_id);
    return { ...row, product, variant, unitPrice: variant?.price ?? product?.price ?? 0 };
  }).filter(row => row.product);
  const subtotal = lines.reduce((sum, row) => sum + Number(row.unitPrice) * row.quantity, 0);
  const method = selectedMethod();
  // Mirrors the server: free-over compares the item subtotal before any discount code.
  const shipping = shippingQuote?.configured ? (method ? (method.free_over != null && subtotal >= method.free_over ? 0 : Number(method.fee)) : 0) : Number(store?.shipping_fee || 0);
  const tax = Math.round(Math.max(0, subtotal) * Number(store?.tax_rate || 0)) / 100;
  const estimate = subtotal + shipping + tax;
  $('#cart-lines').innerHTML = lines.length ? lines.map(row => `<div class="cart-line"><span><b>${safe(row.product.name)}</b>${row.variant ? ` · ${safe(row.variant.name)}` : ''} × ${row.quantity}</span><span>${money(Number(row.unitPrice) * row.quantity)}</span><button type="button" data-remove="${row.product.id}" data-variant="${row.variant_id || ''}">Remove</button></div>`).join('') : '<div class="empty-products">Your bag is empty.</div>';
  $('#cart-breakdown').innerHTML = `<div><span>Items</span><b>${money(subtotal)}</b></div><div><span>Delivery</span><b>${money(shipping)}</b></div>${tax ? `<div><span>Estimated tax</span><b>${money(tax)}</b></div>` : ''}<small>Discount codes are validated at checkout. Final totals are calculated by the store.</small>`;
  $('#cart-total').textContent = money(estimate);
  $('#checkout-form button[type="submit"]').disabled = !lines.length;
}
function selectedMethod() {
  const id = Number(new FormData($('#checkout-form')).get('shipping_method'));
  return shippingQuote?.methods.find(m => m.id === id) || null;
}
function renderShipping() {
  const form = $('#checkout-form'), box = $('#shipping-choice'), quote = shippingQuote;
  box.hidden = !quote?.configured;
  if (!quote?.configured) { setAddressRequired(true); return; }
  // Keep only a choice the buyer made; never preselect pickup, or a buyer could order it without noticing.
  const previous = methodPicked ? selectedMethod()?.id : null, usable = quote.methods.filter(m => m.cod_allowed);
  const chosen = usable.some(m => m.id === previous) ? previous : usable.find(m => !m.pickup)?.id;
  // A quote lands after the buyer has tabbed on from the address, so the rebuild below would drop keyboard focus to the page.
  const list = $('#shipping-methods'), hadFocus = list.contains(document.activeElement);
  list.innerHTML = quote.methods.map(m => `<label class="shipping-option"><input type="radio" name="shipping_method" value="${m.id}" ${m.id === chosen ? 'checked' : ''} ${m.cod_allowed ? '' : 'disabled'} /> <span><b>${safe(m.name)}</b> · ${m.free_over != null ? `${money(m.fee)}, free from ${money(m.free_over)}` : money(m.fee)}${m.estimate ? ` · ${safe(m.estimate)}` : ''}${m.cod_allowed ? '' : ' · needs online payment (not available yet)'}${m.pickup && m.instructions ? `<br><small style="white-space:pre-line">${safe(m.instructions)}</small>` : ''}</span></label>`).join('');
  if (hadFocus) (list.querySelector('input:checked') || list.querySelector('input:not(:disabled)'))?.focus();
  const country = form.elements.country.value.trim();
  $('#shipping-note').textContent = quote.zone ? '' : !country ? 'Enter your country, province and city to see delivery options.' : "This shop doesn't deliver to this address yet. Check the country, province and city.";
  setAddressRequired(!selectedMethod()?.pickup);
}
function setAddressRequired(required) {
  const address = $('#checkout-form').elements.delivery_address;
  address.required = required; address.minLength = required ? 5 : 0;
}
async function refreshShipping() {
  const parts = addressParts(new FormData($('#checkout-form')));
  if (parts.country) parts.country = parts.country.toUpperCase();
  const generation = ++quoteGeneration;  // each address field fires its own quote; only the latest may render
  let quote = null;
  try { quote = await request(`/stores/${encodeURIComponent(slug)}/shipping/quote`, { method: 'POST', body: JSON.stringify(parts) }); } catch { /* flat fee view; the server still checks */ }
  if (generation !== quoteGeneration) return;
  shippingQuote = quote;
  renderShipping(); renderCart();
}
async function loadStore() {
  if (!slug) {
    const mapped = await request(`/domains/resolve?host=${encodeURIComponent(location.hostname)}`);
    slug = mapped.slug;
  }
  try { customerConversation = JSON.parse(sessionStorage.getItem(conversationStorageKey()) || 'null'); } catch { customerConversation = null; }
  $('#customer-chat-open').hidden = !customerConversation;
  if (!slug || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(slug)) throw new Error('This store link is not valid.');
  store = await request(`/stores/${encodeURIComponent(slug)}`);
  favorites = readSaved(); $('#saved-count').textContent = favorites.size;
  document.body.dataset.palette = store.palette || 'sage';
  document.body.dataset.template = store.template || 'botanical';
  $('#shop-name').textContent = store.name; $('#shop-owner').textContent = store.name;
  $('#shop-description').textContent = store.description || 'Thoughtfully chosen things, made to be part of your everyday.';
  $('#about-copy').textContent = store.description || `Welcome to ${store.name}. Take a look around and find something that feels just right.`;
  document.title = store.seo_title || `${store.name} · Marketday`;
  document.querySelector('meta[name="description"]').content = store.seo_description || store.description || `Shop ${store.name} on Marketday.`;
  let canonical = document.querySelector('link[rel="canonical"]'); if (!canonical) { canonical = document.createElement('link'); canonical.rel = 'canonical'; document.head.append(canonical); } canonical.href = location.href;
  (store.categories || []).forEach(category => $('#shop-category').append(new Option(category, category)));
  (store.options || []).forEach(option => $('#shop-option').append(new Option(option, option)));
  $('#shop-option').hidden = !(store.options || []).length;
  const [low, high] = store.price_range || [];
  if (low !== undefined) { $('#shop-min-price').placeholder = `Min ${Math.floor(Number(low))}`; $('#shop-max-price').placeholder = `Max ${Math.ceil(Number(high))}`; }
  const query = new URLSearchParams(location.search);
  $('#shop-search').value = query.get('q') || '';
  const pick = (select, value) => { if ([...select.options].some(option => option.value === value)) select.value = value; };
  pick($('#shop-category'), query.get('category')); pick($('#shop-sort'), query.get('sort')); pick($('#shop-option'), query.get('option'));
  $('#shop-in-stock').checked = query.get('in_stock') === 'true';
  $('#shop-min-price').value = query.get('min_price') || ''; $('#shop-max-price').value = query.get('max_price') || '';
  // The bag can hold products that are not on the first catalog page, so look them up by id.
  // ponytail: one lookup of at most 200 ids (the API cap); lines past that are dropped, batch the lookup if bags ever get that big.
  let saved = [];
  try { saved = JSON.parse(localStorage.getItem(cartKey()) || '[]'); } catch {} // a damaged bag must not stop the shop from opening
  saved = Array.isArray(saved) ? saved.filter(line => Number.isInteger(line?.product_id) && line.quantity > 0) : [];
  if (restoreToken) {
    // The reminder's link refills the bag on any device. Merge, never replace: this browser may hold a newer bag.
    try {
      const { items } = await request(`/stores/${encodeURIComponent(slug)}/carts/restore`, { method: 'POST', body: JSON.stringify({ token: restoreToken }) });
      items.forEach(line => { if (!saved.some(row => row.product_id === line.product_id && (row.variant_id || null) === line.variant_id)) saved.push(line); });
      localStorage.setItem(cartKey(), JSON.stringify(saved));
      notify(items.length ? 'Your saved bag is back. Prices and stock are confirmed at checkout.' : 'The items in your saved bag are no longer available.');
    } catch (error) { notify(error.message); }
  }
  const ids =[...new Set(saved.map(line => line.product_id))].filter(Number.isInteger).slice(0, 200);
  if (ids.length) (await request(`/stores/${encodeURIComponent(slug)}/catalog?${new URLSearchParams([...ids.map(id => ['ids', id]), ['limit', '200']])}`)).items.forEach(p => known.set(p.id, p));
  await loadFocused();
  const focused = focusedProduct;
  if (focused) {
    const price = Math.min(...buyablePrices(focused)), inStock = focused.variants?.length ? focused.variants.some(v => v.inventory > 0) : focused.inventory > 0;
    document.title = `${focused.name} · ${store.name}`;
    document.querySelector('meta[name="description"]').content = focused.description || `${focused.name} from ${store.name}`;
    const ld = document.createElement('script'); ld.type = 'application/ld+json';
    ld.textContent = JSON.stringify({'@context':'https://schema.org', '@type':'Product', name:focused.name, description:focused.description || `${focused.name} from ${store.name}`, ...(focused.image_url ? {image:[focused.image_url]} : {}), url:location.href,
      ...(focused.rating?.count ? {aggregateRating:{'@type':'AggregateRating', ratingValue:focused.rating.average, reviewCount:focused.rating.count}} : {}),
      offers:{'@type':'Offer', price:Number(price).toFixed(2), priceCurrency:store.currency, availability:`https://schema.org/${inStock ? 'InStock' : 'OutOfStock'}`, url:location.href}});
    document.head.append(ld);
    recordEvent('product_view', focused.id);
  }
  cart = saved.filter(line => known.has(line.product_id));
  // Restore consent so unticking after a reload still withdraws the saved bag.
  // A store with reminders off hides the offer; an old saved token then withdraws on the next bag sync.
  const reminders = store.cart_reminders_enabled !== false, consentBox = $('#checkout-form').elements.cart_reminder_consent;
  consentBox.closest('label').style.display = reminders ? 'flex' : 'none'; // inline display:flex would beat [hidden]
  consentBox.checked = reminders && Boolean(localStorage.getItem(cartTokenKey()) && localStorage.getItem(cartConsentKey()));
  saveCart(); await loadCatalog();
  recordEvent('store_view');
}

function conversationStorageKey() { return `marketday:conversation:${slug}`; }
async function loadCustomerMessages() {
  if (!customerConversation) return;
  const rows = await request(`/stores/${encodeURIComponent(slug)}/conversations/${customerConversation.id}/messages`);
  $('#customer-chat-log').innerHTML = rows.map(row => `<div class="bubble ${row.sender === 'customer' ? 'customer' : 'seller'}">${safe(row.body)}</div><small class="message-time">${new Date(row.created_at).toLocaleString()}</small>`).join('');
  $('#customer-chat-log').scrollTop = $('#customer-chat-log').scrollHeight;
}
$('#contact-shop').addEventListener('click', async () => {
  if (customerConversation) { $('#confirmation-dialog').close(); $('#customer-chat-dialog').showModal(); await loadCustomerMessages(); return; }
  if (!lastOrder) return notify('Place an order first to start a private conversation.');
  if (!lastOrder.buyer_phone || lastOrder.buyer_phone.trim().length < 3) return notify('A phone number is required to securely verify your order.');
  const initialMessage = prompt('What would you like to ask the shop?');
  if (!initialMessage?.trim()) return;
  try {
    const result = await request(`/stores/${encodeURIComponent(slug)}/conversations`, {method:'POST', body:JSON.stringify({order_number:lastOrder.order_number,email:lastOrder.buyer_email,phone:lastOrder.buyer_phone,message:initialMessage.trim()})});
    customerConversation = {id:result.conversation_id, token:result.access_token};
    sessionStorage.setItem(conversationStorageKey(), JSON.stringify(customerConversation));
    $('#confirmation-dialog').close(); $('#customer-chat-dialog').showModal(); await loadCustomerMessages();
  } catch(error) { notify(error.message); }
});
$('#customer-chat-open').addEventListener('click', async () => { if (!customerConversation) return; $('#customer-chat-dialog').showModal(); await loadCustomerMessages(); });
$('#customer-chat-close').addEventListener('click', () => $('#customer-chat-dialog').close());
$('#customer-chat-form').addEventListener('submit', async event => {
  event.preventDefault(); const input = $('#customer-chat-input'); const body = input.value.trim(); if (!body || !customerConversation) return;
  try { await request(`/stores/${encodeURIComponent(slug)}/conversations/${customerConversation.id}/messages`, {method:'POST', body:JSON.stringify({body})}); input.value=''; await loadCustomerMessages(); }
  catch(error) { notify(error.message); }
});
$('#customer-chat-dialog').addEventListener('close', () => {});
$('#shop-products').addEventListener('click', async event => {
  if (event.target.closest('[data-show-all]')) { savedItems = null; $('#shop-more').hidden = !catalogNext; renderProducts(); return; }
  const save = event.target.closest('[data-save]');
  if (save) {
    const id = Number(save.dataset.save);
    if (favorites.has(id)) { favorites.delete(id); if (savedItems) savedItems = savedItems.filter(p => p.id !== id); }
    else if (favorites.size >= 200) return notify('You can save up to 200 products.');
    else favorites.add(id);
    writeSaved(); renderProducts(); pushSaved(); return;
  }
  const share = event.target.closest('[data-share]');
  if (share) {
    const item = known.get(Number(share.dataset.share)); if (!item) return;
    const url = `${API}/stores/${encodeURIComponent(slug)}/products/${item.id}/share`;
    try {
      if (navigator.share) await navigator.share({url, title: item.name});
      else { await navigator.clipboard.writeText(url); notify('Link copied.'); }
    } catch (error) { if (error.name !== 'AbortError') notify('Could not share this product.'); }
    return;
  }
  const button = event.target.closest('[data-add]'); if (!button) return;
  const id = Number(button.dataset.add); const product = known.get(id); if (!product) return;
  const selector = document.querySelector(`[data-variant-for="${id}"]`);
  const variantId = selector ? Number(selector.value) : null;
  const variant = product.variants?.find(v => v.id === variantId);
  const stock = variant ? variant.inventory : product.inventory;
  const row = cart.find(line => line.product_id === id && (line.variant_id || null) === variantId);
  const quantity = (row?.quantity || 0) + 1;
  if (quantity > stock) return notify('There is not enough stock for that option.');
  if (quantity > 50) return notify('You can order up to 50 of one item.'); // the API refuses more per line
  if (row) row.quantity = quantity; else cart.push({ product_id: id, variant_id: variantId, quantity });
  saveCart(); recordEvent('cart_add', id); notify('Added to your bag.');
});
$('#saved-open').addEventListener('click', () => showSaved().catch(error => notify(error.message)));
const reloadCatalog =() => loadCatalog().catch(error => notify(error.message));
['#shop-search', '#shop-min-price', '#shop-max-price'].forEach(selector => $(selector).addEventListener('input', () => { $('#shop-more').hidden = true; clearTimeout(searchTimer); searchTimer = setTimeout(reloadCatalog, 250); }));
['#shop-category', '#shop-sort', '#shop-in-stock', '#shop-option'].forEach(selector => $(selector).addEventListener('change', reloadCatalog));
$('#shop-more').addEventListener('click', async event => {
  const button = event.currentTarget; button.disabled = true;
  try { await loadCatalog(true); } catch (error) { notify(error.message); } finally { button.disabled = false; }
});
// 'toggle' does not bubble, so listen in the capture phase; each card loads its approved reviews once.
document.addEventListener('toggle', async event => {
  const details = event.target;
  if (!details.matches?.('details[data-reviews-for]') || !details.open || details.dataset.loaded) return;
  details.dataset.loaded = '1';
  const list = details.querySelector('div');
  try {
    const page = await request(`/stores/${encodeURIComponent(slug)}/products/${details.dataset.reviewsFor}/reviews`);
    list.innerHTML = page.items.map(r => `<p>${stars(r.rating)} <b>${safe(r.display_name)}</b>${r.title ? ` <b>${safe(r.title)}</b>` : ''} ${safe(r.text)}${r.reply ? `<br><small><b>${safe(store?.name || 'Shop')} replied:</b> ${safe(r.reply)}</small>` : ''}</p>`).join('');
  } catch (error) { delete details.dataset.loaded; list.textContent = error.message; }
}, true);
$('#bag-open').addEventListener('click', () => { renderCart(); $('#checkout-error').textContent = ''; prefillCheckout(); $('#checkout-dialog').showModal(); refreshShipping(); if (cart.length) recordEvent('checkout_start'); });
for (const field of ['country', 'region', 'city']) $('#checkout-form').elements[field].addEventListener('change', refreshShipping);
$('#shipping-methods').addEventListener('change', () => { methodPicked = true; setAddressRequired(!selectedMethod()?.pickup); renderCart(); });
$('#checkout-close').addEventListener('click', () => $('#checkout-dialog').close());
$('#cart-lines').addEventListener('click', event => { const button = event.target.closest('[data-remove]'); if (!button) return; cart = cart.filter(line => !(line.product_id === Number(button.dataset.remove) && String(line.variant_id || '') === button.dataset.variant)); saveCart(); renderCart(); });
$('#checkout-form').addEventListener('submit', async event => {
  event.preventDefault(); $('#checkout-error').textContent = '';
  const form = new FormData(event.currentTarget);
  const payload = { buyer_name: form.get('buyer_name'), buyer_email: form.get('buyer_email'), buyer_phone: form.get('buyer_phone'), delivery_address: form.get('delivery_address'), ...addressParts(form), discount_code: form.get('discount_code').trim() || null, shipping_method_id: Number(form.get('shipping_method')) || null, idempotency_key: nextOrderKey(), cart_token: localStorage.getItem(cartTokenKey()), items: cart.map(({ product_id, variant_id, quantity }) => ({ product_id, variant_id: variant_id || null, quantity })) };
  const button = $('#checkout-form button[type="submit"]'); button.disabled = true;
  try {
    const result = await request(`/stores/${encodeURIComponent(slug)}/orders`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
    lastOrder = {...payload, order_number:result.order_number};
    recordEvent('checkout_complete');
    cart = []; sessionStorage.removeItem(orderKey()); localStorage.removeItem(cartTokenKey()); localStorage.removeItem(cartConsentKey()); saveCart(); $('#checkout-dialog').close(); const advance = result.advance_due > 0;
    $('#confirmation-message').textContent = advance ? `Order ${result.order_number} was placed for ${money(result.total)}. The store will contact you to confirm before shipping. Send an advance of ${money(result.advance_due)} using the details below; pay the rest on delivery.` : `Order ${result.order_number} was placed for ${money(result.total)}. The store will contact you to confirm before shipping. Pay cash when your order is delivered.`;
    $('#confirmation-advance').textContent = advance ? (result.advance_instructions || 'The shop will contact you with payment details.') : ''; $('#confirmation-advance').hidden = !advance; $('#confirmation-dialog').showModal();
    // Refresh stock on the focused product and the listing.
    loadFocused().then(() => loadCatalog()).catch(() => {});
  } catch (error) {
    $('#checkout-error').textContent = error.message;
    if (error.code === 'order_key_reused') { // the first attempt did go through, so the next press is a new order
      sessionStorage.removeItem(orderKey());
      $('#checkout-error').textContent += ' Remove anything you already ordered from your bag, or press the button again to place this as another order.';
    }
  } finally { button.disabled = false; }
});
$('#checkout-form').elements.cart_reminder_consent.addEventListener('change', syncRecoveryCart);
$('#checkout-form').elements.buyer_email.addEventListener('change', syncRecoveryCart);
$('#confirmation-close').addEventListener('click', () => $('#confirmation-dialog').close());

$('#tracking-form').addEventListener('submit', async event => {
  event.preventDefault();
  $('#tracking-error').textContent = '';
  $('#tracking-result').textContent = '';
  const form = new FormData(event.currentTarget);
  const query = new URLSearchParams({
    order_number: String(form.get('order_number')).trim(),
    email: String(form.get('email')).trim(),
    phone: String(form.get('phone')).trim(),
  });
  const button = event.currentTarget.querySelector('button[type="submit"]');
  button.disabled = true;
  try {
    const result = await request(`/stores/${encodeURIComponent(slug)}/orders/track?${query}`);
    const resultNode = $('#tracking-result');
    resultNode.textContent = `Order ${result.order_number} · ${statusLabel(result.status)} · ${money(result.total, result.currency)} · ${new Date(result.created_at).toLocaleDateString()}`;
    if (result.tracking_number || result.courier) resultNode.textContent += ` · ${[result.courier, result.tracking_number].filter(Boolean).join(' ')}`;
    trackingCreds = Object.fromEntries(query);
    // One form per product even when the order holds several variants of it.
    const reviewable = result.items.filter((item, index, all) => item.product_id && all.findIndex(other => other.product_id === item.product_id) === index);
    if (result.status === 'completed') resultNode.insertAdjacentHTML('beforeend', reviewable.map(item => `<form class="review-form" data-product="${item.product_id}"><b>${safe(item.name)}</b><label>Name shown with your review<input name="display_name" maxlength="40" /></label><small>Shown publicly with your review.</small><label>Rating for ${safe(item.name)}<select name="rating">${[5,4,3,2,1].map(n => `<option value="${n}">${stars(n)} ${n}</option>`).join('')}</select></label><label>Headline (optional)<input name="title" maxlength="80" /></label><label>Your review of ${safe(item.name)}<textarea name="text" required maxlength="1000" rows="3"></textarea></label><button class="button dark" type="submit">Write a review</button><small role="status"></small></form>`).join(''));
    if (['unconfirmed', 'pending'].includes(result.status)) resultNode.insertAdjacentHTML('beforeend', '<form class="review-form cancel-form"><label>Reason (optional)<input name="reason" maxlength="500" /></label><button class="button secondary" type="submit">Cancel this order</button><small role="status"></small></form>');
    if (result.return) resultNode.insertAdjacentHTML('beforeend', `<p>Return request: ${safe(result.return.reason_label)} · ${safe(result.return.status)}${result.return.refund_status === 'none' ? '' : ` · refund ${safe(result.return.refund_status)}`}${result.return.resolution ? `<br><small>${safe(result.return.resolution)}</small>` : ''}</p>`);
    if (result.returns_open) resultNode.insertAdjacentHTML('beforeend', `<form class="review-form return-form"><b>Return this order</b>${store?.return_policy ? `<small>${safe(store.return_policy)}</small>` : ''}<label>Reason<select name="reason">${Object.entries(returnReasons).map(([value, label]) => `<option value="${value}">${label}</option>`).join('')}</select></label><label>Anything else we should know? (optional)<textarea name="notes" maxlength="1000" rows="2"></textarea></label><button class="button secondary" type="submit">Request a return</button><small role="status"></small></form>`);
    // Prefill via the DOM, not the HTML string: safe() does not escape quotes, so an attribute would allow breakout.
    resultNode.querySelectorAll('.review-form [name=display_name]').forEach(input => { input.value = result.review_name || ''; });
  } catch (error) {
    $('#tracking-error').textContent = error.message;
  } finally {
    button.disabled = false;
  }
});
$('#history-request').addEventListener('click', async event => {
  const input = $('#tracking-form [name="email"]'), button = event.currentTarget;
  if (!input.reportValidity()) return;
  button.disabled = true;
  try {
    const result = await request(`/stores/${encodeURIComponent(slug)}/order-history/request`, { method: 'POST', body: JSON.stringify({ email: input.value.trim() }) });
    notify(result.message);
  } catch (error) { notify(error.message); }
  finally { button.disabled = false; }
});
const returnReasons = {damaged:'Arrived damaged', wrong_item:'Wrong item sent', not_as_described:'Not as described', no_longer_needed:'No longer needed', other:'Other'};
function statusLabel(status) {
  return ({ unconfirmed: 'awaiting confirmation', pending: 'received', returned_to_origin: 'returned to the shop' })[status] || status;
}
async function showOrderHistory(token) {
  const node = $('#history-result');
  try {
    const { orders } = await request(`/stores/${encodeURIComponent(slug)}/order-history`, { method: 'POST', body: JSON.stringify({ token }) });
    node.innerHTML = `<h3>Your orders</h3>${orderListHtml(orders)}`;
  } catch (error) { $('#tracking-error').textContent = error.message; }
  $('#tracking-form').scrollIntoView({ behavior: 'smooth' });
}
function orderListHtml(orders) {
  if (!orders.length) return '<div class="empty-products">No orders found.</div>';
  return orders.map(o => `<div class="cart-line"><span><b>Order ${safe(o.order_number)}</b> · ${safe(new Date(o.created_at).toLocaleDateString())} · ${safe(statusLabel(o.status))}${o.courier || o.tracking_number ? ` · ${safe([o.courier, o.tracking_number].filter(Boolean).join(' '))}` : ''}<br><small>${o.items.map(i => `${safe(i.name)} × ${safe(i.quantity)}`).join(', ')}</small></span><span>${safe(money(o.total, o.currency))}</span></div>`).join('');
}
$('#tracking-result').addEventListener('submit', async event => {
  const form = event.target.closest('.review-form'); if (!form || !trackingCreds) return;
  event.preventDefault();
  if (form.classList.contains('return-form')) {
    const data = new FormData(form), button = form.querySelector('button'); button.disabled = true;
    try {
      const {order_number, email, phone} = trackingCreds;
      await request(`/stores/${encodeURIComponent(slug)}/orders/${encodeURIComponent(order_number)}/return`, {method:'POST', body:JSON.stringify({email, phone, reason:String(data.get('reason')), notes:String(data.get('notes')).trim()})});
      form.replaceWith(Object.assign(document.createElement('p'), {textContent:'Return requested. The shop will email you its decision.'}));
    } catch (error) { form.querySelector('small[role="status"]').textContent = error.message; button.disabled = false; }
    return;
  }
  if (form.classList.contains('cancel-form')) {
    if (!confirm('Cancel this order?')) return;
    const button = form.querySelector('button'); button.disabled = true;
    try {
      const {order_number, email, phone} = trackingCreds;
      await request(`/stores/${encodeURIComponent(slug)}/orders/${encodeURIComponent(order_number)}/cancel`, {method:'POST', body:JSON.stringify({email, phone, reason:String(new FormData(form).get('reason')).trim()})});
      form.replaceWith(Object.assign(document.createElement('p'), {textContent:'Your order has been cancelled.'}));
    } catch (error) { form.querySelector('small[role="status"]').textContent = error.message; button.disabled = false; }
    return;
  }
  const data = new FormData(form); const button = form.querySelector('button'); button.disabled = true;
  try {
    await request(`/stores/${encodeURIComponent(slug)}/reviews`, {method:'POST', body:JSON.stringify({...trackingCreds, product_id:Number(form.dataset.product), rating:Number(data.get('rating')), title:String(data.get('title')).trim(), text:String(data.get('text')).trim(), display_name:String(data.get('display_name')).trim() || null})});
    form.replaceWith(Object.assign(document.createElement('p'), {textContent:'Thanks - your review will appear once the shop approves it.'}));
  } catch (error) { form.querySelector('small[role="status"]').textContent = error.message; button.disabled = false; }
});

// --- Buyer accounts: optional, so guest checkout and the emailed history link both keep working ---
const customerTokenKey = () => `marketday:customer:${slug}`;
function customerToken() { return slug ? localStorage.getItem(customerTokenKey()) : null; }
let customer = null;
let addresses = [];
let registering = false;
let editingAddress = null;
const accountApi = (path, options) => request(`/stores/${encodeURIComponent(slug)}/customers${path}`, options);
function renderAccount() {
  $('#account-guest').hidden = !!customer;
  $('#account-signed-in').hidden = !customer;
  $('#account-open').textContent = customer ? 'Account ✓' : 'Account';
  if (!customer) return;
  $('#account-title').textContent = 'Your account';
  $('#account-who').textContent = `Signed in as ${customer.email}${customer.name ? ` (${customer.name})` : ''}.`;
  $('#account-unverified').hidden = customer.email_verified;
}
async function loadAccount() {
  if (!customerToken()) { customer = null; addresses = []; renderAccount(); return; }
  try { customer = await accountApi('/me'); }
  catch { localStorage.removeItem(customerTokenKey()); customer = null; }
  renderAccount();
  if (!customer) return;
  await Promise.all([loadAccountOrders(), loadAddresses(), pullSaved()]);
}
async function loadAccountOrders() {
  const node = $('#account-orders');
  if (!customer.email_verified) { node.textContent = 'Your orders appear here once you confirm your email address.'; return; }
  try { node.innerHTML = orderListHtml((await accountApi('/orders')).orders); }
  catch (error) { node.textContent = error.message; }
}
const ADDRESS_PARTS = ['country', 'region', 'city', 'postal_code'];
// Optional structured parts from a FormData; blanks go as null so the API stores nothing.
function addressParts(data) { return Object.fromEntries(ADDRESS_PARTS.map(f => [f, String(data.get(f) || '').trim() || null])); }
async function loadAddresses() {
  try { addresses = (await accountApi('/addresses')).addresses; } catch { addresses = []; }
  $('#account-addresses').innerHTML = addresses.length
    ? addresses.map(a => `<div class="cart-line"><span><b>${safe(a.label || a.recipient_name)}</b>${a.is_default ? ' · default' : ''}<br><small>${safe(a.recipient_name)} · ${safe(a.phone)}<br>${safe(a.address)}${ADDRESS_PARTS.some(f => a[f]) ? `<br>${[a.city, a.region, a.postal_code, a.country].filter(Boolean).map(safe).join(', ')}` : ''}</small></span><span><button type="button" class="button secondary" data-edit="${a.id}">Edit</button> <button type="button" class="button secondary" data-remove="${a.id}">Delete</button></span></div>`).join('')
    : '<div class="empty-products">No saved addresses yet.</div>';
}
function prefillCheckout() {
  const form = $('#checkout-form'), preferred = addresses.find(a => a.is_default) || addresses[0];
  if (customer && !form.elements.buyer_email.value) form.elements.buyer_email.value = customer.email;
  if (!preferred) return;
  if (!form.elements.buyer_name.value) form.elements.buyer_name.value = preferred.recipient_name;
  if (!form.elements.buyer_phone.value) form.elements.buyer_phone.value = preferred.phone;
  if (!form.elements.delivery_address.value) {
    // Copy the saved address as one unit, never mix its parts into a typed address.
    form.elements.delivery_address.value = preferred.address;
    for (const field of ADDRESS_PARTS) form.elements[field].value = preferred[field] ?? '';
    prefilledAddress = preferred;
  }
}
// Rewriting the prefilled address text drops the saved parts the buyer left alone, so a stale city or country
// cannot pick the delivery zone or reach the order. Even a typo fix clears them; the shipping note asks again.
let prefilledAddress = null;
$('#checkout-form').elements.delivery_address.addEventListener('change', event => {
  const saved = prefilledAddress, form = event.target.form;
  if (!saved || event.target.value === saved.address) return;
  prefilledAddress = null;
  for (const field of ADDRESS_PARTS) if (form.elements[field].value === (saved[field] ?? '')) form.elements[field].value = '';
  refreshShipping();
});
$('#account-open').addEventListener('click', () => { $('#account-error').textContent = ''; $('#account-dialog').showModal(); });
$('#account-close').addEventListener('click', () => $('#account-dialog').close());
$('#account-toggle').addEventListener('click', () => {
  registering = !registering;
  $('#account-title').textContent = registering ? 'Create an account' : 'Sign in';
  $('#account-submit').textContent = registering ? 'Create account' : 'Sign in';
  $('#account-toggle').textContent = registering ? 'I already have an account' : 'Create an account';
  $('#account-name-field').hidden = !registering;
  $('#account-form').elements.password.autocomplete = registering ? 'new-password' : 'current-password';
});
$('#account-form').addEventListener('submit', async event => {
  event.preventDefault();
  const data = new FormData(event.target), button = $('#account-submit');
  $('#account-error').textContent = ''; button.disabled = true;
  try {
    const body = { email: String(data.get('email')).trim(), password: String(data.get('password')) };
    if (registering) body.name = String(data.get('name') || '').trim();
    const result = await accountApi(registering ? '/register' : '/login', { method: 'POST', body: JSON.stringify(body) });
    localStorage.setItem(customerTokenKey(), result.token);
    event.target.reset();
    await pushSaved(true);  // whatever this browser saved as a guest joins the account's list
    await loadAccount();
    notify(registering ? 'Account created - check your email for the confirmation link.' : 'Signed in.');
  } catch (error) { $('#account-error').textContent = error.message; }
  finally { button.disabled = false; }
});
$('#account-forgot').addEventListener('click', async () => {
  const input = $('#account-form').elements.email;
  if (!input.reportValidity()) return;
  try { notify((await accountApi('/password-reset/request', { method: 'POST', body: JSON.stringify({ email: input.value.trim() }) })).message); }
  catch (error) { $('#account-error').textContent = error.message; }
});
$('#account-reset-form').addEventListener('submit', async event => {
  event.preventDefault();
  $('#account-reset-error').textContent = '';
  try {
    // The reset revokes every session, so any stale token here is already dead.
    localStorage.removeItem(customerTokenKey());
    await accountApi('/password-reset/confirm', { method: 'POST', body: JSON.stringify({ token: resetToken, new_password: String(new FormData(event.target).get('new_password')) }) });
    event.target.hidden = true; $('#account-form').hidden = false;
    $('#account-title').textContent = 'Sign in';
    $('#account-toggle').hidden = $('#account-forgot').hidden = false;
    notify('Password updated. Sign in with your new password.');
  } catch (error) { $('#account-reset-error').textContent = error.message; }
});
$('#account-resend').addEventListener('click', async () => {
  try { notify((await accountApi('/email-verification/request', { method: 'POST' })).message); } catch (error) { notify(error.message); }
});
$('#account-signout').addEventListener('click', async () => {
  try { await accountApi('/logout', { method: 'POST' }); } catch { /* the local token is dropped either way */ }
  localStorage.removeItem(customerTokenKey());
  customer = null; addresses = []; renderAccount(); notify('Signed out.');
});
$('#account-addresses').addEventListener('click', async event => {
  const edit = event.target.closest('[data-edit]'), remove = event.target.closest('[data-remove]');
  if (edit) {
    const address = addresses.find(a => a.id === Number(edit.dataset.edit)); if (!address) return;
    editingAddress = address.id;
    const form = $('#address-form');
    for (const field of ['label', 'recipient_name', 'phone', 'address', ...ADDRESS_PARTS]) form.elements[field].value = address[field] ?? '';
    form.elements.is_default.checked = address.is_default;
    $('#address-submit').textContent = 'Update address';
    $('#address-cancel').hidden = false;
    form.scrollIntoView({ behavior: 'smooth' });
    return;
  }
  if (!remove || !confirm('Delete this saved address?')) return;
  try { await accountApi(`/addresses/${Number(remove.dataset.remove)}`, { method: 'DELETE' }); resetAddressForm(); await loadAddresses(); }
  catch (error) { $('#address-error').textContent = error.message; }
});
function resetAddressForm() {
  editingAddress = null;
  $('#address-form').reset();
  $('#address-error').textContent = '';
  $('#address-submit').textContent = 'Save address';
  $('#address-cancel').hidden = true;
}
$('#address-cancel').addEventListener('click', resetAddressForm);
$('#address-form').addEventListener('submit', async event => {
  event.preventDefault();
  const data = new FormData(event.target), button = $('#address-submit');
  $('#address-error').textContent = ''; button.disabled = true;
  try {
    const body = { label: String(data.get('label') || '').trim(), recipient_name: String(data.get('recipient_name')).trim(),
                   phone: String(data.get('phone')).trim(), address: String(data.get('address')).trim(), ...addressParts(data), is_default: data.get('is_default') === 'on' };
    await accountApi(editingAddress ? `/addresses/${editingAddress}` : '/addresses', { method: editingAddress ? 'PUT' : 'POST', body: JSON.stringify(body) });
    resetAddressForm();
    await loadAddresses();
    notify('Address saved.');
  } catch (error) { $('#address-error').textContent = error.message; }
  finally { button.disabled = false; }
});
async function startAccount() {
  if (resetToken) {
    $('#account-form').hidden = true; $('#account-reset-form').hidden = false;
    $('#account-title').textContent = 'Choose a new password';
    $('#account-toggle').hidden = $('#account-forgot').hidden = true;
    $('#account-dialog').showModal();
    return;
  }
  if (verifyToken) {
    try {
      const result = await accountApi('/email-verification/confirm', { method: 'POST', body: JSON.stringify({ token: verifyToken }) });
      notify(result.claimed_orders ? `Email confirmed - ${result.claimed_orders} order(s) are now in your account.` : 'Email confirmed.');
    } catch (error) { notify(error.message); }
  }
  await loadAccount();
}

function customerCallSignal(payload) {
  return request(`/stores/${encodeURIComponent(slug)}/conversations/${customerConversation.id}/calls/${customerCallId}/signals`, {method:'POST', body:JSON.stringify(payload)});
}
// ICE candidates can arrive before the remote description, and adding one that early throws; hold them until it is set.
let customerPendingCandidates = [];
async function addCustomerCandidate(candidate) {
  if (!customerCallPeer?.remoteDescription) { customerPendingCandidates.push(candidate); return; }
  await customerCallPeer.addIceCandidate(candidate).catch(() => {}); // one bad candidate must not drop the signals after it
}
async function setCustomerRemote(description) {
  await customerCallPeer.setRemoteDescription(description);
  for (const candidate of customerPendingCandidates.splice(0)) await addCustomerCandidate(candidate);
}
async function joinCustomerCall(type, incoming = null) {
  if (!customerConversation) return notify('Start a private order conversation before calling.');
  if (customerCallId) return;
  const joined = customerCallId = incoming?.call_id || (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`);
  const ended = () => customerCallId !== joined;
  customerPendingCandidates = [];
  try {
    const stream = await navigator.mediaDevices.getUserMedia({audio:true, video:type === 'video'});
    if (ended()) { stream.getTracks().forEach(track => track.stop()); return; } // the chat was closed while the permission prompt was up
    customerCallStream = stream;
    const localVideo=$('#customer-local-video');
    if(type==='video'){localVideo.srcObject=customerCallStream;localVideo.style.display='block';}
    const iceServers = await callIceServers();
    if (ended()) return;
    customerCallPeer = new RTCPeerConnection({iceServers});
    customerCallStream.getTracks().forEach(track => customerCallPeer.addTrack(track, customerCallStream));
    customerCallPeer.ontrack = event => { const video=$('#customer-remote-video'); video.srcObject=event.streams[0]; video.style.display='block'; };
    customerCallPeer.onicecandidate = event => { if(event.candidate) customerCallSignal({type:'ice',candidate:event.candidate.toJSON()}).catch(()=>{}); };
    if (incoming) {
      await setCustomerRemote(incoming.description);
      const answer = await customerCallPeer.createAnswer(); await customerCallPeer.setLocalDescription(answer);
      await customerCallSignal({type:'answer',description:customerCallPeer.localDescription.toJSON()});
    } else {
      const offer=await customerCallPeer.createOffer(); await customerCallPeer.setLocalDescription(offer);
      await customerCallSignal({type:'offer',description:customerCallPeer.localDescription.toJSON(),media:type});
      notify('Calling the shop. Keep this page open while it connects.');
    }
    if (ended()) return;
    customerCallCursor=0;
    let polling = false; // a slow response must not overlap the next tick and handle the same signals twice
    customerCallTimer=setInterval(async()=>{
      if(!customerCallPeer||polling)return;
      polling = true;
      try {
        const rows=await request(`/stores/${encodeURIComponent(slug)}/conversations/${customerConversation.id}/calls/${customerCallId}/signals?after_id=${customerCallCursor}`);
        for(const row of rows){if(ended())return;customerCallCursor=Math.max(customerCallCursor,row.id);const p=row.payload;
          if(p.type==='answer'&&customerCallPeer.signalingState==='have-local-offer')await setCustomerRemote(p.description);
          if(p.type==='ice'&&p.candidate)await addCustomerCandidate(p.candidate);
          if(p.type==='recording_request'){const agreed=confirm('The shop owner requests permission to record their local camera and microphone. Allow recording?');await customerCallSignal({type:agreed?'recording_accept':'recording_decline'});}
          if(p.type==='recording_started')$('#customer-chat-status').textContent='The shop owner is recording their local camera and microphone with your consent.';
          if(p.type==='recording_stopped')$('#customer-chat-status').textContent='The shop owner stopped recording.';
          if(p.type==='bye')endCustomerCall(false);
        }
      }catch{}finally{polling = false;}
    },1500);
  } catch(error) { if (ended()) return; endCustomerCall(false); notify(error.name==='NotAllowedError'?'Allow microphone or camera access to call.':error.message||'Could not start the call.'); }
}
function endCustomerCall(notifyPeer = true) {
  if(notifyPeer&&customerCallPeer&&customerCallId)customerCallSignal({type:'bye'}).catch(()=>{});
  clearInterval(customerCallTimer); customerCallTimer=null; customerCallId=null; customerCallPeer?.close(); customerCallPeer=null;
  customerCallStream?.getTracks().forEach(track=>track.stop()); customerCallStream=null;
  const video=$('#customer-remote-video'); video.srcObject=null; video.style.display='none';
  const local=$('#customer-local-video'); local.srcObject=null; local.style.display='none';
}
async function pollIncomingCustomerCall() {
  if(!customerConversation||!$('#customer-chat-dialog').open)return;
  try {
    const calls=await request(`/stores/${encodeURIComponent(slug)}/conversations/${customerConversation.id}/calls`);
    const call=calls.find(item=>item.call_id!==handledIncomingCall);
    if(call){handledIncomingCall=call.call_id;$('#customer-incoming-call').textContent=`The shop is calling you for an ${call.media} call.`;const button=$('#customer-answer-call');button.hidden=false;button.onclick=()=>{button.hidden=true;joinCustomerCall(call.media,call).catch(()=>{});};}
  }catch{}
}
$('#customer-call-audio').addEventListener('click',()=>joinCustomerCall('audio').catch(()=>{}));
$('#customer-call-video').addEventListener('click',()=>joinCustomerCall('video').catch(()=>{}));
$('#customer-chat-dialog').addEventListener('close',()=>endCustomerCall());
setInterval(pollIncomingCustomerCall,2500);

// Read from the fragment, which never reaches server logs or a Referer header.
const unsubscribeToken = new URLSearchParams(location.hash.slice(1)).get('cart_unsubscribe');
if (unsubscribeToken) {
  // Handled before and apart from the store, so the link works after a rename or deletion. The emailed link only opens the page;
  // deleting needs this POST, so mail scanners that prefetch links cannot unsubscribe.
  const showResult = message => { notify(message); if (!slug) { $('#shop-name').textContent = 'Marketday'; $('#shop-description').textContent = message; } };
  request('/carts/unsubscribe', { method: 'POST', body: JSON.stringify({ token: unsubscribeToken }) })
    .then(() => showResult('Bag reminders are stopped for this email at all Marketday shops.')).catch(error => showResult(error.message));
  history.replaceState(null, '', location.pathname + location.search);
}
if ('serviceWorker' in navigator) navigator.serviceWorker.register('sw.js').catch(() => {});
if (!unsubscribeToken || slug) loadStore().then(() => { if (historyToken) showOrderHistory(historyToken); return startAccount(); }).catch(error => { document.title = 'Store unavailable · Marketday'; $('#shop-name').textContent = 'Shop unavailable'; $('#shop-description').textContent = error.message; $('#shop-products').innerHTML = `<div class="shop-error"><b>We could not open this shop.</b>${safe(error.message)}</div>`; });

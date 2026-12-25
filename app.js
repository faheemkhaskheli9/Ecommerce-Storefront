const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const API = window.API_BASE_URL || 'http://127.0.0.1:8000';
const TOKEN_KEY = 'marketday:session-token';
let token = sessionStorage.getItem(TOKEN_KEY) || '';
if ('serviceWorker' in navigator) navigator.serviceWorker.register('sw.js').catch(() => {});
let stores = [];
let tenant = null;
let products = [];
let productsNext = null, productsTotal = 0, orders = [], ordersNext = null;
let productsGen = 0, ordersGen = 0; // bumped by every fresh load so late "Load more" pages are dropped
let pendingImage = null;
let pendingImagePreview = '';
let imageRemoved = false;
let mediaStream = null;
let cameraStream = null;
let recorder = null;
let recordingChunks = [];
let recordingUrl = '';
let toastTimer;
let authMode = 'login';
let editingProductId = null;
let notifications = [];
let conversations = [];
let activeConversationId = null;
let callPeer = null;
let callId = null;
let callSignalCursor = 0;
let remoteRecordingConsent = false;
let recordingConsentPending = false;
let callSignalTimer = null;
const handledCalls = new Set();
// Consent covers one call only, so it is dropped whenever a call starts or ends.
function resetRecordingConsent() { remoteRecordingConsent = false; recordingConsentPending = false; $('#record-consent').checked = false; }
// ICE candidates can arrive before the remote description, and adding one that early throws; hold them until it is set.
let pendingCandidates = [];
async function addCandidate(candidate) {
  if (!callPeer?.remoteDescription) { pendingCandidates.push(candidate); return; }
  await callPeer.addIceCandidate(candidate).catch(() => {}); // one bad candidate must not drop the signals after it
}
async function setRemote(description) {
  await callPeer.setRemoteDescription(description);
  for (const candidate of pendingCandidates.splice(0)) await addCandidate(candidate);
}
const money = value => new Intl.NumberFormat(undefined, { style: 'currency', currency: tenant?.currency || 'USD', maximumFractionDigits: 2 }).format(Number(value || 0));
async function callIceServers() {
  try { return (await api('/config/calls')).ice_servers || [{urls:'stun:stun.l.google.com:19302'}]; }
  catch { return [{urls:'stun:stun.l.google.com:19302'}]; }
}

function notify(message) {
  const toast = $('#toast'); toast.textContent = message; toast.classList.add('show');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => toast.classList.remove('show'), 2600);
}
function safe(value) { const el = document.createElement('span'); el.textContent = value ?? ''; return el.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;'); }
async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (token) headers.set('Authorization', `Bearer ${token}`);
  if (options.body && !(options.body instanceof FormData)) headers.set('Content-Type', 'application/json');
  let response;
  try { response = await fetch(`${API}${path}`, { ...options, headers }); }
  catch { throw new Error('Could not reach the service. Check the API URL and your connection.'); }
  const data = response.status === 204 ? null : await response.json().catch(() => ({}));
  if (!response.ok) {
    if (response.status === 401 && token) { logout(false); }
    const d = data.detail;
    throw Object.assign(new Error(Array.isArray(d) ? (d[0]?.msg || 'Check the form and try again.') : (d || 'Something went wrong. Please try again.')), {status: response.status});
  }
  return data;
}
function renderProducts(container, items, filter = '', merchant = false) {
  const matches = items.filter(p => `${p.name} ${p.category}`.toLowerCase().includes(filter.toLowerCase()));
  const isLow = p => { const t = p.low_stock_threshold ?? tenant?.low_stock_threshold ?? 0; return t > 0 && (p.variants?.length ? p.variants.some(v => v.inventory < t) : p.inventory < t); };
  container.innerHTML = matches.length ? matches.map(p => `<article class="product-card"><div class="product-image">${p.image_url ? `<img src="${safe(p.image_url)}" alt="${safe(p.name)}" />` : `<div class="product-art art-tote"><span class="art-object"></span></div>`}</div><div class="product-details"><div class="product-name" title="${safe(p.name)}">${safe(p.name)}</div><div class="product-category">${safe(p.category)} · ${p.inventory} in stock${merchant && isLow(p) ? ' · <b>Low stock</b>' : ''}</div><div class="product-price">${money(p.price)}</div>${merchant ? `<div class="product-actions"><button class="edit-product" data-product-id="${p.id}">Edit</button><button class="delete-product" data-product-id="${p.id}">Remove</button></div>` : ''}</div></article>`).join('') : `<div class="empty-products"><b>${filter ? 'No products match that search.' : 'Your shop is ready for its first product.'}</b>${filter ? 'Try another name or category.' : 'Add something you love to sell.'}</div>`;
}
function render() {
  if (!tenant) return;
  $('#store-name').textContent = tenant.name;
  const publicUrl = new URL('store.html', location.href); publicUrl.searchParams.set('slug', tenant.slug);
  $('#store-handle').textContent = tenant.slug;
  $('#banner-store-url').textContent = publicUrl.toString();
  $('.store-avatar').textContent = tenant.name.slice(0, 1).toUpperCase(); $('#preview-store-name').textContent = tenant.name;
  $('#product-count').textContent = productsTotal; $('#catalog-count').textContent = `${productsTotal} ${productsTotal === 1 ? 'product' : 'products'}`;
  renderProducts($('#overview-products'), products.slice(0, 4));
  renderProducts($('#catalog-products'), products, $('#product-search').value, true);
  $('#products-more').hidden = !productsNext;
  $('#sales-value').textContent = '—'; $('#orders-value').textContent = '—';
  $('#product-currency').textContent = tenant.currency || 'USD';
  $('#feed-url').textContent = `${API}/stores/${encodeURIComponent(tenant.slug)}/feeds/meta.csv`;
  const settings = $('#settings-form');
  $('#returns-settings').hidden = !tenant.returns_enabled;
  if (settings) for (const [key, value] of Object.entries({name:tenant.name, slug:tenant.slug, description:tenant.description, currency:tenant.currency || 'USD', shipping_fee:tenant.shipping_fee || 0, tax_rate:tenant.tax_rate || 0, cod_risk_threshold:tenant.cod_risk_threshold || 0, seo_title:tenant.seo_title || '', seo_description:tenant.seo_description || '', low_stock_threshold:tenant.low_stock_threshold || 0, retention_days:tenant.retention_days || 0, analytics_enabled:tenant.analytics_enabled === false ? 'off' : 'on', cart_reminders_enabled:tenant.cart_reminders_enabled === false ? 'off' : 'on', cart_reminder_message:tenant.cart_reminder_message || '', unconfirmed_cancel_hours:tenant.unconfirmed_cancel_hours || 0, return_window_days:tenant.return_window_days || 0, return_policy:tenant.return_policy || '', advance_mode:tenant.advance_payments_enabled ? tenant.advance_mode || 'off' : 'off', advance_value:tenant.advance_value || 0, advance_min_order_total:tenant.advance_min_order_total || 0, advance_payment_instructions:tenant.advance_payment_instructions || ''})) if (settings.elements[key]) settings.elements[key].value = value;
  if (settings) $('#advance-settings').hidden = !tenant.advance_payments_enabled;
  loadNotifications().catch(() => {});
  loadAnalytics().catch(() => {});
  $('#design-store-name').textContent = tenant.name;
  setDesign(tenant.template || 'botanical', tenant.palette || 'sage');
}
function setDesign(template, palette) {
  const preview = $('#design-preview');
  preview.dataset.template = template; preview.dataset.palette = palette;
  $$('.template-option').forEach(button => button.classList.toggle('selected', button.dataset.template === template));
  $$('.palette-option').forEach(button => button.classList.toggle('selected', button.dataset.palette === palette));
  const storefront = document.querySelector('.storefront-preview');
  if (storefront) { storefront.dataset.template = template; storefront.dataset.palette = palette; }
}
function showView(name) {
  $$('.view').forEach(view => view.classList.toggle('active', view.id === `${name}-view`));
  $$('.nav-item').forEach(item => item.classList.toggle('active', item.dataset.view === name));
  const labels = { overview: 'Overview', products: 'Products', orders: 'Orders', messages: 'Messages', store: 'My storefront', design: 'Store design', settings: 'Store settings' };
  $('#crumb-title').textContent = labels[name] || name;
  closeSidebar();
  if (name === 'orders') loadOrders().catch(error => showOrdersError(error.message));
  if (name === 'messages') loadConversations().catch(error => notify(error.message));
  if (name === 'settings') { loadTeam(); loadShipping(); loadDiscounts(); }
}
function closeSidebar() { document.body.classList.remove('sidebar-open'); $('#menu-toggle').setAttribute('aria-expanded', 'false'); }
async function reloadStores() {
  stores = await api('/stores');
  if (!stores.length) { $('#store-dialog').showModal(); return; }
  const preferred = sessionStorage.getItem('marketday:active-store');
  tenant = stores.find(store => store.slug === preferred) || stores[0];
  sessionStorage.setItem('marketday:active-store', tenant.slug);
  await loadProducts(); render();
  $('#settings-form').elements.custom_domain.value = tenant.custom_domain || '';
}
async function loadProducts(more = false) {
  if (!tenant || (more && !productsNext)) return;
  if (!more) { productsGen++; productsNext = null; $('#products-more').hidden = true; resetOrders(); }
  const slug = tenant.slug, gen = productsGen;
  const page = await api(`/stores/${encodeURIComponent(slug)}/products${more ? `?before_id=${productsNext}` : ''}`);
  if (tenant?.slug !== slug || gen !== productsGen) return; // store switched or list reloaded mid-request
  products = more ? products.concat(page.items) : page.items; productsNext = page.next_before_id; productsTotal = page.total;
}
function resetOrders() {
  ordersGen++; orders = []; ordersNext = null; $('#orders-more').hidden = true; $('#orders-list').innerHTML = '';
  if (tenant && $('#orders-view').classList.contains('active')) loadOrders().catch(error => showOrdersError(error.message));
}
async function loadMore(button, load) {
  if (button.disabled) return;
  button.disabled = true;
  try { await load(); } catch (error) { notify(error.message); } finally { button.disabled = false; }
}
// The confirm call needs the session of the account that asked for the link, so a link opened
// while signed out waits here until sign-in. Returns null when there is no link to confirm.
// The token travels in the fragment, which browsers never send to a server; links mailed earlier carry it in the query.
const emailLinkToken = () => new URLSearchParams(location.hash.slice(1)).get('verify_email') || new URLSearchParams(location.search).get('verify_email');
async function confirmEmailLink() {
  const verifyToken = emailLinkToken();
  if (!verifyToken || !token) return null;
  try {
    await api('/auth/email-verification/confirm', {method:'POST', body:JSON.stringify({token:verifyToken})});
    notify('Email verified.');
    return true;
  } catch (error) { notify(error.message); return false; }
  finally { history.replaceState({}, '', location.pathname); }
}
async function afterAuth(session) {
  token = session.token; sessionStorage.setItem(TOKEN_KEY, token);
  $('#owner-email').textContent = session.user.email;
  $('#auth-dialog').close();
  const linkResult = await confirmEmailLink();
  if (linkResult) session.user.email_verified = true;
  await reloadStores();
  if (!session.user.email_verified) api('/auth/email-verification/request', {method:'POST'}).catch(() => {});
  if (linkResult !== null) return; // keep the link's outcome as the visible message
  if (!session.user.email_verified) notify('Check your email to verify this merchant account.');
  if (tenant) notify('You are signed in.');
}
async function logout(message = true) {
  const oldToken = token; token = ''; sessionStorage.removeItem(TOKEN_KEY); sessionStorage.removeItem('marketday:active-store'); tenant = null; products = []; productsNext = null; productsTotal = 0; orders = []; ordersNext = null; notifications = []; conversations = []; activeConversationId = null; editingProductId = null; productsGen++; ordersGen++;
  $('#products-more').hidden = true; $('#orders-more').hidden = true; $('#orders-list').innerHTML = ''; $('#reviews-panel').hidden = true; $('#returns-panel').hidden = true; $('#catalog-products').innerHTML = ''; $('#overview-products').innerHTML = ''; $('#conversation-list').innerHTML = ''; $('#chat-log').innerHTML = ''; $('#unread-messages').textContent = '';
  if (oldToken) fetch(`${API}/auth/logout`, { method: 'POST', headers: { Authorization: `Bearer ${oldToken}` } }).catch(() => {});
  if (message) notify('You have signed out.');
  if ($('#auth-dialog') && !$('#auth-dialog').open) $('#auth-dialog').showModal();
}
function setAuthMode(mode) {
  authMode = mode; $('#auth-heading').textContent = mode === 'login' ? 'Welcome back' : 'Create your account';
  $('#auth-intro').textContent = mode === 'login' ? 'Sign in to manage your storefront.' : 'Use an email address you can access. Your password needs at least 10 characters.';
  $('#auth-submit').textContent = mode === 'login' ? 'Sign in' : 'Create account';
  $('#auth-toggle').textContent = mode === 'login' ? 'Create a merchant account' : 'I already have an account';
  $('#forgot-password').hidden = mode !== 'login';
  $('input[name="password"]', $('#auth-form')).autocomplete = mode === 'login' ? 'current-password' : 'new-password';
}
async function choosePhoto(file) {
  if (!file) return;
  if (!['image/jpeg','image/png','image/webp'].includes(file.type)) { notify('Choose a JPEG, PNG, or WebP image.'); return; }
  const image = new Image(); const reader = new FileReader();
  reader.onload = () => { image.onload = async () => {
    const scale = Math.min(1, 760 / Math.max(image.width, image.height));
    const canvas = document.createElement('canvas'); canvas.width = Math.round(image.width * scale); canvas.height = Math.round(image.height * scale);
    canvas.getContext('2d').drawImage(image, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', .72));
    if (!blob) { notify('Could not prepare this image.'); return; }
    if (pendingImagePreview) URL.revokeObjectURL(pendingImagePreview);
    pendingImage = blob; imageRemoved = false; pendingImagePreview = URL.createObjectURL(blob);
    $('#image-preview').innerHTML = `<img src="${pendingImagePreview}" alt="Selected product preview" />`;
    $('#photo-remove').hidden = false;
  }; image.src = reader.result; };
  reader.readAsDataURL(file);
}
async function uploadProductPhoto(blob) {
  const ticket = await api(`/stores/${encodeURIComponent(tenant.slug)}/media/upload-url`, { method: 'POST', body: JSON.stringify({ content_type: blob.type, size: blob.size }) });
  const url = ticket.upload_url.startsWith('http') ? ticket.upload_url : `${API}${ticket.upload_url}`;
  const response = await fetch(url, { method: ticket.upload_method, headers: ticket.upload_headers, body: blob });
  if (!response.ok) throw new Error('Photo upload failed. Check your connection and try again.');
  return ticket.key;
}
async function startProductCamera() {
  const dialog = $('#camera-dialog');
  if (!dialog.open) dialog.showModal();
  $('#camera-help').textContent = 'Starting camera…'; $('#camera-capture').disabled = true;
  try {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error('Camera capture is unavailable in this browser.');
    const stream = await navigator.mediaDevices.getUserMedia({ audio: false, video: { facingMode: { ideal: 'environment' } } });
    if (!dialog.open || cameraStream) { stream.getTracks().forEach(track => track.stop()); return; } // closed while the permission prompt was up
    cameraStream = stream;
    $('#product-camera-video').srcObject = cameraStream;
    await $('#product-camera-video').play();
    $('#camera-help').textContent = 'Center the product in view, then take the photo.'; $('#camera-capture').disabled = false;
  } catch (error) {
    $('#camera-help').textContent = error.name === 'NotAllowedError' ? 'Camera access was blocked. Allow access or use Choose photo.' : error.message || 'Could not start the camera. Use Choose photo instead.';
    notify($('#camera-help').textContent);
  }
}
function stopProductCamera() {
  cameraStream?.getTracks().forEach(track => track.stop()); cameraStream = null;
  $('#product-camera-video').srcObject = null; $('#camera-capture').disabled = true;
}
async function captureProductPhoto() {
  const video = $('#product-camera-video');
  if (!cameraStream || !video.videoWidth) return;
  const scale = Math.min(1, 1280 / Math.max(video.videoWidth, video.videoHeight));
  const canvas = document.createElement('canvas'); canvas.width = Math.round(video.videoWidth * scale); canvas.height = Math.round(video.videoHeight * scale);
  canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
  const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', .82));
  if (!blob) return notify('Could not capture this photo.');
  stopProductCamera(); $('#camera-dialog').close();
  await choosePhoto(new File([blob], 'product-photo.jpg', { type: 'image/jpeg' }));
}
function populateCategories(selected = '') {
  const options = [...new Set(['Home & living', 'Accessories', 'Clothing', 'Art & prints', 'Other', ...(tenant?.categories || []), ...products.map(p => p.category)])];
  if (selected && !options.includes(selected)) options.push(selected);
  $('#product-category').innerHTML = options.map(category => `<option value="${safe(category)}">${safe(category)}</option>`).join('');
  if (selected) $('#product-category').value = selected;
}
function openProduct(product = null) {
  if (pendingImagePreview) URL.revokeObjectURL(pendingImagePreview);
  pendingImage = null; pendingImagePreview = ''; imageRemoved = false; editingProductId = product?.id || null; $('#product-form').reset(); populateCategories(product?.category || 'Other');
  $('#product-dialog-title').textContent = product ? 'Edit product' : 'Add a product';
  $('#stock-history').hidden = true;
  if (product) api(`/stores/${encodeURIComponent(tenant.slug)}/products/${product.id}/inventory-log`).then(rows => {
    if (editingProductId !== product.id || !rows.length) return;
    const variantName = id => (product.variants || []).find(v => v.id === id)?.name;
    $('#stock-history').innerHTML = `<b>Stock history</b><ul>${rows.map(r => `<li>${safe(new Date(r.created_at).toLocaleString())} · ${safe(r.reason)} ${safe(r.change > 0 ? `+${r.change}` : r.change)} → ${safe(r.quantity)}${r.variant_id ? ` · ${safe(variantName(r.variant_id) || 'Removed option')}` : ''} · ${safe(r.actor_email || (r.reason === 'cancel' ? 'Auto-cancel (unconfirmed)' : 'Shopper'))}${r.order_number ? ` · #${safe(r.order_number)}` : ''}</li>`).join('')}</ul>`;
    $('#stock-history').hidden = false;
  }).catch(() => {});
  if (product) { for (const key of ['name','price','category','description','inventory','low_stock_threshold']) $('#product-form').elements[key].value = product[key] ?? ''; $('#product-form').elements.variants.value = (product.variants || []).map(v => [v.name, v.sku || '', v.price ?? '', v.inventory].join(' | ')).join('\n'); $('#image-preview').innerHTML = product.image_url ? `<img src="${safe(product.image_url)}" alt="Current product photo" />` : `<span>${product.image_import_error ? `Photo link could not be imported: ${safe(product.image_import_error)}. Upload a photo instead.` : product.pending_image_url ? 'Photo is being fetched from its image link.' : 'No product photo'}</span>`; $('#photo-remove').hidden = !product.image_url; }
  else { $('#product-form').elements.variants.value = ''; $('#image-preview').innerHTML = '<span>Image preview</span>'; $('#photo-remove').hidden = true; }
  $('#product-dialog').showModal();
}
function showCall(type) {
  if (!activeConversationId) return notify('Select a customer conversation before starting a call.');
  callId = crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  resetRecordingConsent(); pendingCandidates = [];
  const dialog = $('#call-dialog'); $('#call-title').textContent = type === 'video' ? 'Video call (beta)' : 'Audio call (beta)';
  $('#local-video').classList.remove('show'); $('#call-placeholder').style.display = 'grid'; $('#call-status').textContent = 'Ready to connect · tap to join';
  $('#recording-note').textContent = ''; $('#record-call').disabled = true; $('#record-call').classList.remove('recording'); $('#record-call span').textContent = 'Start recording';
  dialog.dataset.type = type; dialog.dataset.role = 'offer'; dialog._incomingOffer = null; dialog.showModal();
}
function answerIncomingCall(call) {
  if (handledCalls.has(call.call_id) || !activeConversationId) return;
  handledCalls.add(call.call_id);
  callId = call.call_id;
  resetRecordingConsent(); pendingCandidates = [];
  const dialog = $('#call-dialog'); dialog.dataset.type = call.media || 'video'; dialog.dataset.role = 'answer';
  dialog._incomingOffer = call.description;
  $('#call-title').textContent = call.media === 'audio' ? 'Incoming audio call' : 'Incoming video call';
  $('#call-status').textContent = 'Customer is calling. Tap the stage to answer.';
  $('#record-call').disabled = true; $('#recording-note').textContent = '';
  dialog.showModal();
}
let joiningCall = null;
// Pressed means the device is live, so a screen reader hears the same state the button colour shows.
function syncCallToggles() {
  for (const [selector, track] of [['#toggle-mic', mediaStream?.getAudioTracks()[0]], ['#toggle-camera', mediaStream?.getVideoTracks()[0]]]) {
    $(selector).classList.toggle('off', Boolean(track) && !track.enabled);
    $(selector).setAttribute('aria-pressed', String(Boolean(track?.enabled)));
  }
}
async function joinCall() {
  if (!callId || mediaStream || joiningCall === callId) return; // no callId: this call has already ended
  const joined = joiningCall = callId, ended = () => callId !== joined;
  try {
    const videoCall = $('#call-dialog').dataset.type === 'video';
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: videoCall ? { facingMode: 'user' } : false });
    if (ended()) { stream.getTracks().forEach(track => track.stop()); return; } // hung up while the permission prompt was up
    mediaStream = stream; syncCallToggles();
    $('#local-video').srcObject = mediaStream;
    if (videoCall) $('#local-video').classList.add('show');
    $('#call-placeholder').style.display = 'none'; $('#call-status').textContent = 'Connecting to customer…';
    if (!activeConversationId || !callId) throw new Error('Select a customer conversation before calling.');
    const iceServers = await callIceServers();
    if (ended()) return;
    callPeer = new RTCPeerConnection({iceServers});
    mediaStream.getTracks().forEach(track => callPeer.addTrack(track, mediaStream));
    callPeer.ontrack = event => { const remote = $('#remote-video'); remote.srcObject = event.streams[0]; remote.hidden = false; remote.classList.add('show'); $('#call-status').textContent = 'Connected'; };
    callPeer.onicecandidate = event => { if (event.candidate) sendCallSignal({type:'ice', candidate:event.candidate.toJSON()}).catch(() => {}); };
    if ($('#call-dialog').dataset.role === 'answer') {
      await setRemote($('#call-dialog')._incomingOffer);
      const answer = await callPeer.createAnswer(); await callPeer.setLocalDescription(answer);
      await sendCallSignal({type:'answer', description:callPeer.localDescription.toJSON()});
    } else {
      const offer = await callPeer.createOffer(); await callPeer.setLocalDescription(offer);
      await sendCallSignal({type:'offer', description:callPeer.localDescription.toJSON(), media:$('#call-dialog').dataset.type});
    }
    if (ended()) return;
    startCallSignalPolling();
    $('#record-call').disabled = false;
  } catch (error) {
    if (ended()) return;
    releaseCallMedia(); // so tapping the stage again retries instead of doing nothing
    $('#call-status').textContent = error.name === 'NotAllowedError' ? 'Permission was not granted' : 'Could not connect'; notify(error.name === 'NotAllowedError' ? 'Allow camera or microphone access to join.' : error.message || 'Could not connect the call.');
  } finally { if (joiningCall === joined) joiningCall = null; }
}
function sendCallSignal(payload) { return api(`/stores/${encodeURIComponent(tenant.slug)}/conversations/${activeConversationId}/calls/${callId}/signals`, {method:'POST', body:JSON.stringify(payload)}); }
function startCallSignalPolling() {
  clearInterval(callSignalTimer); callSignalCursor = 0;
  let polling = false; // a slow response must not overlap the next tick and handle the same signals twice
  callSignalTimer = setInterval(async () => {
    if (!callPeer || !callId || polling) return;
    polling = true;
    const polled = callId;
    try {
      const signals = await api(`/stores/${encodeURIComponent(tenant.slug)}/conversations/${activeConversationId}/calls/${callId}/signals?after_id=${callSignalCursor}`);
      for (const signal of signals) {
        if (callId !== polled) return;
        callSignalCursor = Math.max(callSignalCursor, signal.id);
        const payload = signal.payload;
        if (payload.type === 'answer' && callPeer.signalingState === 'have-local-offer') await setRemote(payload.description);
        if (payload.type === 'ice' && payload.candidate) await addCandidate(payload.candidate);
        if (payload.type === 'recording_request') {
          const agreed = confirm('The other participant requests permission to record their local camera and microphone. Allow recording?');
          await sendCallSignal({type:agreed?'recording_accept':'recording_decline'});
        }
        if (payload.type === 'recording_accept') { remoteRecordingConsent = true; recordingConsentPending = false; $('#recording-note').textContent = 'The other participant agreed. Confirm your local consent, then start recording.'; }
        if (payload.type === 'recording_decline') { remoteRecordingConsent = false; recordingConsentPending = false; $('#recording-note').textContent = 'The other participant declined recording.'; }
        if (payload.type === 'recording_started') $('#recording-note').textContent = 'The other participant is recording their local camera and microphone.';
        if (payload.type === 'recording_stopped') $('#recording-note').textContent = 'The other participant stopped recording.';
        if (payload.type === 'bye') { closeCall(); $('#call-status').textContent = 'The customer ended the call.'; }
      }
    } catch { if (callId === polled) $('#call-status').textContent = 'Connection interrupted. Retrying…'; }
    finally { polling = false; }
  }, 1500);
}
function stopRecording(download = true) {
  if (!recorder || recorder.state === 'inactive') return;
  if (callId && callPeer) sendCallSignal({type:'recording_stopped'}).catch(() => {});
  recorder.onstop = () => {
    const blob = new Blob(recordingChunks, { type: recorder.mimeType || 'video/webm' });
    if (download && blob.size) { const url = URL.createObjectURL(blob); const link = document.createElement('a'); link.href = url; link.download = `marketday-call-${Date.now()}.webm`; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000); $('#recording-note').textContent = 'Saved on this device. Only your local camera and microphone are included.'; }
    recordingChunks = []; $('#record-call').classList.remove('recording'); $('#record-call span').textContent = 'Start recording';
  };
  recorder.stop();
}
function closeCall() { if (recorder?.state === 'recording') stopRecording(); if (callId && callPeer) sendCallSignal({type:'bye'}).catch(() => {}); callId = null; resetRecordingConsent(); $('#record-call').disabled = true; releaseCallMedia(); }
function releaseCallMedia() { clearInterval(callSignalTimer); callSignalTimer = null; pendingCandidates = []; callPeer?.close(); callPeer = null; mediaStream?.getTracks().forEach(track => track.stop()); mediaStream = null; syncCallToggles(); $('#local-video').srcObject = null; $('#local-video').classList.remove('show'); $('#call-placeholder').style.display = 'grid'; $('#remote-video').srcObject = null; $('#remote-video').hidden = true; $('#remote-video').classList.remove('show'); }
async function loadAnalytics() {
  if (!tenant) return;
  const params = new URLSearchParams();
  if ($('#analytics-start').value) params.set('start_date', $('#analytics-start').value);
  if ($('#analytics-end').value) params.set('end_date', $('#analytics-end').value);
  const data = await api(`/stores/${encodeURIComponent(tenant.slug)}/analytics${params.size ? `?${params}` : ''}`);
  $('#sales-value').textContent = money(data.net_sales);
  const salesNote = $('.stat-card:nth-child(1) .stat-note');
  if (salesNote) salesNote.textContent = data.refunded_order_count ? `${money(data.gross_sales)} completed − ${money(data.refunded_sales)} refunded (${data.refunded_order_count} order${data.refunded_order_count === 1 ? '' : 's'})` : 'Completed orders, nothing refunded';
  $('#orders-value').textContent = String(data.order_count);
  const orderNote = $('.stat-card:nth-child(2) .stat-note');
  if (orderNote) orderNote.textContent = `${data.completed_order_count} completed · ${data.returned_to_origin_count} returned by courier${data.returned_to_origin_count ? ` (${Math.round(data.returned_to_origin_rate * 100)}%)` : ''} · ${data.top_products.length} products sold`;
  const daily = data.daily_sales.length ? data.daily_sales.map(row => `<div class="notification-item"><b>${safe(row.date)}</b><span>${money(row.sales)}</span></div>`).join('') : '<p class="field-hint">No completed sales in this date range.</p>';
  const top = data.top_products.length ? data.top_products.map(row => `<div class="notification-item"><b>${safe(row.name)}</b><span>${row.units_sold} sold · ${money(row.sales)}</span></div>`).join('') : '<p class="field-hint">No best-selling products in this date range.</p>';
  const f = data.funnel, steps = [['Store views', f.store_views], ['Product views', f.product_views], ['Cart adds', f.cart_adds], ['Checkout starts', f.checkout_starts], ['Orders', f.checkout_completes]];
  const funnel = steps.map(([label, n], i) => `<div class="notification-item"><b>${label}</b><span>${n}${i ? ` · ${steps[i - 1][1] ? `${Math.round(n / steps[i - 1][1] * 100)}%` : '—'} of previous` : ''}</span></div>`).join('')
    + `<p class="field-hint">Store views to orders: ${(f.store_conversion_rate * 100).toFixed(1)}% · bag to orders: ${(f.cart_conversion_rate * 100).toFixed(1)}% · ${f.searches} search${f.searches === 1 ? '' : 'es'}</p>`
    + (data.analytics_enabled ? '' : '<p class="field-hint">Analytics collection is off in store settings, so no new steps are being recorded.</p>');
  const viewed = data.top_viewed_products.length ? data.top_viewed_products.map(row => `<div class="notification-item"><b>${safe(row.name)}</b><span>${row.views} view${row.views === 1 ? '' : 's'}</span></div>`).join('') : '<p class="field-hint">No product views in this date range.</p>';
  $('#analytics-breakdown').innerHTML = `<div class="form-row analytics-columns"><div><h3>Shopper funnel</h3>${funnel}</div><div><h3>Daily sales after refunds</h3>${daily}</div><div><h3>Top products</h3>${top}</div><div><h3>Most viewed products</h3>${viewed}</div></div>`;
}
const stars = n => '★'.repeat(Math.round(n)) + '☆'.repeat(5 - Math.round(n));
// Needs manage_messages, which some staff roles lack: a 404 simply hides the panel.
async function loadReviews() {
  const slug = tenant?.slug; if (!slug) return;
  try {
    // All statuses, not just pending: a reply is usually written after the review is already published.
    const page = await api(`/stores/${encodeURIComponent(slug)}/reviews?status=all`);
    if (tenant?.slug !== slug) return;
    $('#reviews-list').innerHTML = page.items.length ? page.items.map(r => `<article class="order-row"><div><b>${stars(r.rating)} ${safe(r.product_name)}</b><small>${safe(r.display_name)} · order #${safe(r.order_number)} · ${new Date(r.created_at).toLocaleString()} · ${safe(r.status)}</small>${r.title ? `<small><b>${safe(r.title)}</b></small>` : ''}<small>${safe(r.text)}</small><form class="reply-form" data-review-id="${r.id}"><label>Your public reply<textarea name="text" maxlength="1000" rows="2">${safe(r.reply)}</textarea></label><button class="button secondary" type="submit">${r.reply ? 'Update reply' : 'Reply publicly'}</button><small role="status"></small></form></div>${r.status === 'approved' ? '' : `<button class="button secondary" data-review-id="${r.id}" data-review-status="approved">Approve</button>`}${r.status === 'rejected' ? '' : `<button class="button secondary" data-review-id="${r.id}" data-review-status="rejected">Reject</button>`}</article>`).join('') : '<p class="field-hint">No customer reviews yet.</p>';
    $('#reviews-panel').hidden = false;
  } catch { $('#reviews-panel').hidden = true; }
}
const returnReasons = {damaged:'Arrived damaged', wrong_item:'Wrong item sent', not_as_described:'Not as described', no_longer_needed:'No longer needed', other:'Other'};
async function loadReturns() {
  const slug = tenant?.slug; if (!slug) return;
  try {
    const page = await api(`/stores/${encodeURIComponent(slug)}/returns?status=all`);
    if (tenant?.slug !== slug) return;
    $('#returns-list').innerHTML = page.items.length ? page.items.map(r => `<article class="order-row"><div><b>Order #${safe(r.order_number)} · ${safe(returnReasons[r.reason] || r.reason)}</b><small>${safe(r.buyer_name)} · ${money(r.total)} · ${new Date(r.created_at).toLocaleString()} · ${safe(r.status)}${r.refund_status === 'none' ? '' : ` · refund ${safe(r.refund_status)}`}${r.restocked ? ' · stock returned' : ''}</small>${r.notes ? `<small>${safe(r.notes)}</small>` : ''}<form class="return-form" data-return-id="${r.id}"><label>Note for the buyer<textarea name="resolution" maxlength="500" rows="2">${safe(r.resolution)}</textarea></label>${r.status === 'requested' ? '<label style="display:flex;gap:8px;align-items:center"><input type="checkbox" name="restock" style="width:auto" /> Put the items back in stock</label>' : ''}<small role="status"></small></form></div><div>${r.status === 'requested' ? '<button class="button secondary" data-return-action="approved">Approve</button> <button class="button secondary" data-return-action="rejected">Reject</button>' : ''}${r.status === 'approved' && r.refund_status === 'none' ? '<button class="button secondary" data-return-action="refund-pending">Refund owed</button>' : ''}${r.status === 'approved' && r.refund_status === 'pending' ? '<button class="button secondary" data-return-action="refunded">Mark refunded</button>' : ''}</div></article>`).join('') : '<p class="field-hint">No return requests yet.</p>';
    // Returns are off in 1.0: show the panel only while old requests are still left to resolve.
    $('#returns-panel').hidden = !tenant.returns_enabled && !page.items.length;
  } catch { $('#returns-panel').hidden = true; }
}
$('#returns-list').addEventListener('click', async event => {
  const button = event.target.closest('[data-return-action]'); if (!button || !tenant) return;
  const form = button.closest('.order-row').querySelector('.return-form'), data = new FormData(form), action = button.dataset.returnAction;
  const body = {resolution:String(data.get('resolution')).trim(), restock:data.get('restock') === 'on'};
  if (action.startsWith('refund')) body.refund_status = action === 'refunded' ? 'refunded' : 'pending';
  else body.status = action;
  button.disabled = true;
  try { await api(`/stores/${encodeURIComponent(tenant.slug)}/returns/${form.dataset.returnId}`, {method:'PATCH', body:JSON.stringify(body)}); notify('Return updated. The buyer has been emailed.'); await loadReturns(); }
  catch (error) { button.disabled = false; form.querySelector('small[role="status"]').textContent = error.message; }
});
// Owner-only (manage_team): a 404 for staff simply hides the panel.
async function loadTeam() {
  const slug = tenant?.slug; if (!slug) return;
  try {
    const rows = await api(`/stores/${encodeURIComponent(slug)}/team`);
    if (tenant?.slug !== slug) return;
    $('#team-list').innerHTML = rows.length ? rows.map(m => `<article class="order-row"><div><b>${safe(m.email)}</b><small>${safe(m.role)} · ${m.active ? 'active' : 'invited, not signed up and verified yet'}</small></div><button class="button secondary" data-member-id="${m.id}" data-member-email="${safe(m.email)}">Remove</button></article>`).join('') : '<p class="field-hint">No staff yet.</p>';
    $('#team-panel').hidden = false;
  } catch { $('#team-panel').hidden = true; }
}
// --- Shipping zones and promotions (owner-only: the API 404s for staff, which hides the panels) ---
const storePath = path => `/stores/${encodeURIComponent(tenant.slug)}${path}`;
const cells = line => line.split('|').map(cell => cell.trim());
const blankToNull = value => (value === '' || value == null ? null : value);
function ruleText(rule) { return [rule.country, rule.region, rule.city].filter(Boolean).join(' | '); }
function methodText(m) { return [m.name, m.fee, m.free_over ?? '', m.estimate, m.cod_allowed ? '' : 'no'].join(' | ').replace(/( \| )+$/, ''); }
function parseZoneForm(form) {
  const rules = form.get('rules').split('\n').map(cells).filter(row => row[0]).map(([country, region, city]) => ({country: country.toUpperCase(), region: region || null, city: city || null}));
  const methods = form.get('methods').split('\n').map(cells).filter(row => row[0]).map(([name, fee, freeOver, estimate, cod]) => ({name, fee: Number(fee || 0), free_over: blankToNull(freeOver) === null ? null : Number(freeOver), estimate: estimate || '', cod_allowed: !/^(no|n|false)$/i.test(cod || '')}));
  return {name: form.get('name'), rules, methods};
}
function resetZoneForm() { const form = $('#zone-form'); form.reset(); form.elements.id.value = ''; $('#zone-submit').textContent = 'Add zone'; $('#zone-cancel').hidden = true; $('#zone-error').textContent = ''; }
let shippingZones = [];
async function loadShipping() {
  const slug = tenant?.slug; if (!slug) return;
  try {
    const data = await api(storePath('/shipping'));
    if (tenant?.slug !== slug) return;
    shippingZones = data.zones;
    $('#shipping-empty').hidden = data.zones.length > 0 || Boolean(data.pickup);
    $('#shipping-zones').innerHTML = data.zones.map(z => `<article class="order-row"><div><b>${safe(z.name)}</b><small>${z.rules.map(r => safe(ruleText(r))).join(' · ')}</small><small>${z.methods.map(m => `${safe(m.name)} ${money(m.fee)}${m.free_over != null ? ` (free from ${money(m.free_over)})` : ''}${m.estimate ? ` · ${safe(m.estimate)}` : ''}${m.cod_allowed ? '' : ' · online payment only'}`).join('<br>')}</small></div><span><button type="button" class="button secondary" data-zone-edit="${z.id}" aria-label="Edit zone ${safe(z.name)}">Edit</button> <button type="button" class="button secondary" data-zone-delete="${z.id}" data-zone-name="${safe(z.name)}" aria-label="Delete zone ${safe(z.name)}">Delete</button></span></article>`).join('');
    const pickup = $('#pickup-form');
    if (data.pickup) { pickup.elements.name.value = data.pickup.name; pickup.elements.fee.value = data.pickup.fee; pickup.elements.instructions.value = data.pickup.instructions; }
    $('#pickup-remove').hidden = !data.pickup; $('#pickup-submit').textContent = data.pickup ? 'Save pickup' : 'Offer pickup';
    $('#shipping-panel').hidden = false;
  } catch { $('#shipping-panel').hidden = true; }
}
const localInput = iso => { if (!iso) return ''; const d = new Date(iso); return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16); };
const kindLabel = c => c.kind === 'percent' ? `${c.value}% off` : c.kind === 'fixed' ? `${money(c.value)} off` : 'Free delivery';
let discountCodes = [];
async function loadDiscounts() {
  const slug = tenant?.slug; if (!slug) return;
  try {
    const data = await api(storePath('/discounts'));
    if (tenant?.slug !== slug) return;
    discountCodes = data.codes;
    $('#promotions-empty').hidden = data.codes.length > 0;
    $('#discount-list').innerHTML = data.codes.map(c => `<article class="order-row"><div><b>${safe(c.code)}</b> <small>${kindLabel(c)}${c.min_subtotal ? ` · from ${money(c.min_subtotal)}` : ''}${c.categories.length ? ` · ${c.categories.map(safe).join(', ')} only` : ''}${c.ends_at ? ` · ends ${new Date(c.ends_at).toLocaleString()}` : ''}</small><small>${c.active ? 'Active' : 'Off'} · used ${c.uses}${c.max_uses ? ` of ${c.max_uses}` : ''} · ${money(c.discount_given)} given</small></div><span><button type="button" class="button secondary" data-code-edit="${c.id}" aria-label="Edit code ${safe(c.code)}">Edit</button> <button type="button" class="button secondary" data-code-delete="${c.id}" data-code-name="${safe(c.code)}" aria-label="Delete code ${safe(c.code)}">Delete</button></span></article>`).join('');
    $('#promotions-panel').hidden = false;
  } catch { $('#promotions-panel').hidden = true; }
}
function resetDiscountForm() { const form = $('#discount-form'); form.reset(); form.elements.id.value = ''; $('#discount-submit').textContent = 'Add code'; $('#discount-cancel').hidden = true; $('#discount-error').textContent = ''; }
async function loadOrders(more = false) {
  if (!tenant || (more && !ordersNext)) return;
  if (!more) { ordersGen++; loadReviews(); loadReturns(); }
  const slug = tenant.slug, gen = ordersGen;
  const page = await api(`/stores/${encodeURIComponent(slug)}/orders${more ? `?before_id=${ordersNext}` : ''}`);
  if (tenant?.slug !== slug || gen !== ordersGen) return; // store switched or list reloaded mid-request
  orders = more ? orders.concat(page.items) : page.items; ordersNext = page.next_before_id;
  $('#order-count').textContent = page.total; $('#orders-more').hidden = !ordersNext;
  $('#orders-list').innerHTML = orders.length ? orders.map(order => `<article class="order-row"><div><b>#${safe(order.order_number)} · ${safe(order.buyer_name)}</b><small>${safe(order.buyer_email)} · ${safe(order.buyer_phone)} · ${new Date(order.created_at).toLocaleString()}</small><small>${order.items.map(i => `${safe(i.name)} × ${i.quantity}`).join(', ')}</small>${order.shipping_method ? `<small>Delivery: ${safe(order.shipping_method)}${order.shipping_zone ? ` (${safe(order.shipping_zone)})` : ''}</small>` : ''}${order.address ? `<small>Ship to: ${safe([order.address, order.city, [order.region, order.postal_code].filter(Boolean).join(' '), order.country].filter(Boolean).join(', '))}</small>` : ''}${order.cod_risk?.refused || order.cod_risk?.cancelled ? `<small class="form-error">This number at your shop: ${order.cod_risk.refused} refused by courier, ${order.cod_risk.cancelled} cancelled</small>` : ''}<form class="order-tracking-form" data-tracking-for="${safe(order.order_number)}"><input name="courier" maxlength="60" placeholder="Courier (e.g. TCS)" value="${safe(order.courier || '')}"><input name="tracking_number" maxlength="80" placeholder="Tracking number" value="${safe(order.tracking_number || '')}"><button type="submit">Save tracking</button></form>${order.advance_due > 0 ? `<small>Advance ${money(order.advance_due)} · ${order.awaiting_advance ? 'Awaiting advance' : safe(order.payment_status)}</small>` : ''}</div><strong>${money(order.total)}</strong><select data-order-number="${safe(order.order_number)}">${['unconfirmed','pending','confirmed','packed','shipped','completed','cancelled','returned_to_origin'].filter(s => !['unconfirmed','pending','returned_to_origin'].includes(s) || order.status === s).map(s => `<option value="${s}" ${order.status === s ? 'selected' : ''}>${s === 'unconfirmed' ? 'Awaiting confirmation' : s === 'returned_to_origin' ? 'Returned by courier' : s[0].toUpperCase()+s.slice(1)}</option>`).join('')}</select><select data-payment-order="${safe(order.order_number)}" aria-label="Payment" ${order.payment_status === 'cancelled' || ['cancelled','returned_to_origin'].includes(order.status) ? 'disabled' : ''}>${[['pending','Payment pending'],['partially_paid','Advance received'],['paid','Paid'],...(order.payment_status === 'cancelled' ? [['cancelled','Payment cancelled']] : [])].map(([value, label]) => `<option value="${value}" ${order.payment_status === value ? 'selected' : ''}>${label}</option>`).join('')}</select>${order.status === 'unconfirmed' ? `<div class="order-confirm-actions">${order.whatsapp_url ? `<a class="button secondary" href="${safe(order.whatsapp_url)}" target="_blank" rel="noopener">Confirm on WhatsApp</a>` : ''}<button class="button primary" type="button" data-order-action="confirmed" data-action-order="${safe(order.order_number)}">Confirm</button><button class="button secondary" type="button" data-order-action="cancelled" data-action-order="${safe(order.order_number)}">Reject</button></div>` : ''}${order.status === 'shipped' && !['fulfillment','support'].includes(tenant.role) ? `<div class="order-confirm-actions"><button class="button secondary" type="button" data-order-action="returned_to_origin" data-action-order="${safe(order.order_number)}">Returned by courier</button></div>` : ''}</article>`).join('') : '<div class="empty-products"><b>No orders yet.</b>Orders customers place in your storefront appear here.</div>';
}
async function loadConversations() {
  if (!tenant) return;
  const slug = tenant.slug, rows = await api(`/stores/${encodeURIComponent(slug)}/conversations`);
  if (tenant?.slug !== slug) return;
  showConversations(rows);
  if (activeConversationId && conversations.some(row => row.id === activeConversationId)) await loadConversationMessages();
  else if (conversations.length) await selectConversation(conversations[0].id);
}
let conversationListHtml = '';
function showConversations(rows) {
  conversations = rows;
  const unreadTotal = conversations.reduce((sum, item) => sum + Number(item.unread_count || 0), 0);
  $('#unread-messages').textContent = unreadTotal ? String(unreadTotal) : '';
  const html = conversations.length ? conversations.map(row => `<button type="button" class="conversation ${row.id === activeConversationId ? 'active' : ''}" data-conversation-id="${row.id}"><span class="conversation-avatar apricot">${safe(row.customer_name.slice(0,2).toUpperCase())}</span><span><b>${safe(row.customer_name)}</b><small>${safe(row.last_message || `Order ${row.order_id}`)}</small></span>${row.unread_count ? `<em>${row.unread_count}</em>` : ''}</button>`).join('') : '<div class="empty-convo-hint">No customer conversations yet. Customers can contact you after placing an order.</div>';
  // Redrawn only on a change, so the regular check does not take focus or a half-made click away.
  if (html !== conversationListHtml || !$('#conversation-list').children.length) $('#conversation-list').innerHTML = conversationListHtml = html;
}
async function ringIncomingCall() {
  const row = conversations.find(item => item.incoming_call && !handledCalls.has(item.incoming_call.call_id));
  if (!row) return;
  const { call_id, media } = row.incoming_call, slug = tenant.slug;
  if (!confirm(`Incoming ${media} call from ${row.customer_name}. Answer now?`)) { handledCalls.add(call_id); return; } // declined, so the check does not ask again
  const call = (await api(`/stores/${encodeURIComponent(slug)}/conversations/${row.id}/calls`)).find(item => item.call_id === call_id);
  if (tenant?.slug !== slug || $('#call-dialog').open) return;
  if (!call) { handledCalls.add(call_id); return notify('That call has already ended.'); }
  activeConversationId = row.id; // before the view opens, so it shows this chat
  showView('messages');
  await selectConversation(row.id);
  if (activeConversationId === row.id && !$('#call-dialog').open) answerIncomingCall(call);
}
// Looks at every chat, whichever view is open: the unread badge, the list, and calls waiting for an answer.
let checkingInbox = false, inboxTick = 0, inboxDenied = '';
async function checkInbox() {
  if (!token || !tenant || checkingInbox || inboxDenied === tenant.slug || $('#call-dialog').open) return;
  const messagesOpen = $('#messages-view').classList.contains('active');
  if (inboxTick++ % 2 && !messagesOpen) return; // half as often away from the chats
  const slug = tenant.slug;
  checkingInbox = true;
  try {
    const rows = await api(`/stores/${encodeURIComponent(slug)}/conversations`);
    if (tenant?.slug !== slug || $('#call-dialog').open) return;
    const open = rows.find(row => row.id === activeConversationId);
    // Reading a chat marks it read, so only the one on screen is loaded.
    if (messagesOpen && $('#messages-view').classList.contains('active') && open?.unread_count) { await loadConversationMessages(); open.unread_count = 0; }
    if (tenant?.slug !== slug) return;
    showConversations(rows);
    await ringIncomingCall();
  } catch (error) {
    if (error.status === 404) inboxDenied = slug; // this role cannot see customer messages
  } finally { checkingInbox = false; }
}
async function selectConversation(id) {
  activeConversationId = Number(id);
  const row = conversations.find(item => item.id === activeConversationId);
  if (!row) return;
  $('#chat-customer').textContent = row.customer_name;
  $('#chat-context').textContent = `${row.customer_email} · Order #${row.order_id}`;
  $('#chat-avatar').textContent = row.customer_name.slice(0,2).toUpperCase();
  $('#message-input').disabled = false; $('#send-message').disabled = false;
  $('#chat-video').disabled = false; $('#chat-audio').disabled = false;
  $('#conversation-list').querySelectorAll('[data-conversation-id]').forEach(el => el.classList.toggle('active', Number(el.dataset.conversationId) === activeConversationId));
  await loadConversationMessages();
}
async function loadConversationMessages() {
  if (!activeConversationId || !tenant) return;
  const rows = await api(`/stores/${encodeURIComponent(tenant.slug)}/conversations/${activeConversationId}/messages`);
  $('#chat-log').innerHTML = rows.map(row => `<div class="bubble ${row.sender === 'merchant' ? 'seller' : 'customer'}">${safe(row.body)}</div><small class="message-time">${new Date(row.created_at).toLocaleString()}</small>`).join('') || '<div class="empty-convo-hint">Send a reply to continue this conversation.</div>';
  $('#chat-log').scrollTop = $('#chat-log').scrollHeight;
}
async function exportCsv(path, filename) {
  const headers = token ? { Authorization: `Bearer ${token}` } : {};
  const response = await fetch(`${API}${path}`, { headers });
  if (!response.ok) throw new Error('Could not create the CSV export.');
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a'); link.href = url; link.download = filename; link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
function showOrdersError(message) { $('#orders-list').innerHTML = `<div class="empty-products"><b>Could not load orders.</b>${safe(message)}</div>`; }
async function loadNotifications() {
  if (!tenant) return;
  notifications = await api(`/stores/${encodeURIComponent(tenant.slug)}/notifications`);
  const unread = notifications.filter(item => !item.is_read).length;
  $('#notification-count').classList.toggle('has-unread', unread > 0);
  $('#notification-count').textContent = unread ? String(unread) : '';
}
function showNotifications() {
  const rows = notifications.length ? notifications.map(item => `<article class="notification-item ${item.is_read ? '' : 'unread'}"><b>${safe(item.title)}</b><p>${safe(item.body)}</p><small>${new Date(item.created_at).toLocaleString()}</small></article>`).join('') : '<div class="empty-products"><b>You are all caught up.</b>New order and order status updates will appear here.</div>';
  const dialog = $('#notifications-dialog'); $('#notifications-list').innerHTML = rows;
  dialog.showModal();
  api(`/stores/${encodeURIComponent(tenant.slug)}/notifications/read`, {method:'PATCH'}).then(loadNotifications).catch(() => {});
}

$$('.nav-item').forEach(item => item.addEventListener('click', () => showView(item.dataset.view)));
$$('[data-nav]').forEach(item => item.addEventListener('click', () => showView(item.dataset.nav)));
$('#inbox-btn').addEventListener('click', () => showView('messages'));
$('#menu-toggle').addEventListener('click', () => { const open = !document.body.classList.contains('sidebar-open'); document.body.classList.toggle('sidebar-open', open); $('#menu-toggle').setAttribute('aria-expanded', String(open)); });
$('#sidebar-scrim').addEventListener('click', closeSidebar);
$$('.template-option').forEach(button => button.addEventListener('click', () => setDesign(button.dataset.template, $('#design-preview').dataset.palette || 'sage')));
$$('.palette-option').forEach(button => button.addEventListener('click', () => setDesign($('#design-preview').dataset.template || 'botanical', button.dataset.palette)));
$('#save-design').addEventListener('click', async () => {
  if (!tenant) return;
  const template = $('#design-preview').dataset.template || 'botanical';
  const palette = $('#design-preview').dataset.palette || 'sage';
  const button = $('#save-design'); button.disabled = true; button.textContent = 'Saving…';
  try { tenant = await api(`/stores/${encodeURIComponent(tenant.slug)}/design`, { method: 'PATCH', body: JSON.stringify({ template, palette }) }); setDesign(template, palette); notify('Store design saved and published.'); }
  catch (error) { notify(error.message); }
  finally { button.disabled = false; button.textContent = 'Save design'; }
});
$('#store-switcher').addEventListener('click', async () => {
  try {
    if (stores.length > 1) { const i = stores.findIndex(store => store.slug === tenant.slug); tenant = stores[(i + 1) % stores.length]; conversations = []; activeConversationId = null; }
    else { $('#store-dialog').showModal(); return; }
    sessionStorage.setItem('marketday:active-store', tenant.slug); await loadProducts(); render(); notify(`Switched to ${tenant.name}`);
  } catch (error) { notify(error.message); }
});
$('#auth-toggle').addEventListener('click', () => setAuthMode(authMode === 'login' ? 'register' : 'login'));
$('#forgot-password').addEventListener('click', async () => {
  const email = $('#auth-form [name="email"]').value.trim();
  if (!email) { $('#auth-error').textContent = 'Enter your email address first.'; return; }
  try {
    await api('/auth/password-reset/request', { method: 'POST', body: JSON.stringify({ email }) });
    $('#auth-error').textContent = 'If an account exists for that email, a reset link will be sent.';
  } catch (error) { $('#auth-error').textContent = error.message; }
});
$('#auth-form').addEventListener('submit', async event => {
  event.preventDefault(); $('#auth-error').textContent = '';
  const form = new FormData(event.currentTarget); const body = { email: form.get('email'), password: form.get('password') };
  try { const session = await api(authMode === 'login' ? '/auth/login' : '/auth/register', { method: 'POST', body: JSON.stringify(body) }); await afterAuth(session); $('#owner-email').textContent = body.email; }
  catch (error) { $('#auth-error').textContent = error.message; }
});
$('#store-form').addEventListener('submit', async event => {
  event.preventDefault(); $('#store-error').textContent = '';
  const form = new FormData(event.currentTarget); const body = { name: form.get('name'), slug: form.get('slug'), description: form.get('description') };
  try { const created = await api('/stores', { method: 'POST', body: JSON.stringify(body) }); $('#store-dialog').close(); stores.push(created); tenant = created; sessionStorage.setItem('marketday:active-store', tenant.slug); await loadProducts(); render(); notify('Your store is ready.'); }
  catch (error) { $('#store-error').textContent = error.message; }
});
$('#store-form [name="name"]').addEventListener('input', event => { const slug = $('#store-form [name="slug"]'); if (!slug.dataset.edited) slug.value = event.target.value.toLowerCase().trim().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, ''); });
$('#store-form [name="slug"]').addEventListener('input', event => { event.target.dataset.edited = 'true'; event.target.value = event.target.value.toLowerCase().replace(/[^a-z0-9-]/g, '').replace(/--+/g, '-'); });

$('#settings-form').addEventListener('submit', async event => {
  event.preventDefault(); const form = new FormData(event.currentTarget); const error = $('#settings-error'); error.textContent = '';
  try {
    tenant = await api(`/stores/${encodeURIComponent(tenant.slug)}/settings`, {method:'PATCH', body:JSON.stringify({name:form.get('name'), slug:form.get('slug'), description:form.get('description'), currency:form.get('currency'), shipping_fee:Number(form.get('shipping_fee')), tax_rate:Number(form.get('tax_rate')), ...(tenant.advance_payments_enabled ? {cod_risk_threshold:Number(form.get('cod_risk_threshold') || 0)} : {}), seo_title:form.get('seo_title'), seo_description:form.get('seo_description'), low_stock_threshold:Number(form.get('low_stock_threshold') || 0), retention_days:Number(form.get('retention_days') || 0), analytics_enabled:form.get('analytics_enabled') !== 'off', cart_reminders_enabled:form.get('cart_reminders_enabled') !== 'off', cart_reminder_message:form.get('cart_reminder_message') || '', unconfirmed_cancel_hours:Number(form.get('unconfirmed_cancel_hours') || 0), return_window_days:Number(form.get('return_window_days') || 0), return_policy:form.get('return_policy'), advance_mode:form.get('advance_mode'), advance_value:Number(form.get('advance_value') || 0), advance_min_order_total:Number(form.get('advance_min_order_total') || 0), advance_payment_instructions:form.get('advance_payment_instructions')})});
    stores = stores.map(s => s.id === tenant.id ? tenant : s); sessionStorage.setItem('marketday:active-store', tenant.slug); render(); notify('Store settings saved.');
  } catch (err) { error.textContent = err.message; }
});
$('#settings-form [name="slug"]').addEventListener('input', event => { event.target.value = event.target.value.toLowerCase().replace(/[^a-z0-9-]/g, '').replace(/--+/g, '-'); });

$('#add-product-open').addEventListener('click', () => openProduct()); $('#products-add').addEventListener('click', () => openProduct()); $('#store-add').addEventListener('click', () => openProduct());
$$('[data-open-add]').forEach(button => button.addEventListener('click', () => openProduct()));
$$('[data-close]').forEach(button => button.addEventListener('click', () => $(`#${button.dataset.close}`).close()));
$('#photo-file').addEventListener('change', event => { const file = event.target.files[0]; event.target.value = ''; choosePhoto(file); }); $('#photo-camera').addEventListener('change', event => { const file = event.target.files[0]; event.target.value = ''; choosePhoto(file); });
$('#photo-remove').addEventListener('click', () => { if (pendingImagePreview) URL.revokeObjectURL(pendingImagePreview); pendingImage = null; pendingImagePreview = ''; imageRemoved = true; $('#image-preview').innerHTML = '<span>Photo will be removed when you save.</span>'; $('#photo-remove').hidden = true; });
$('#product-form').addEventListener('submit', async event => {
  event.preventDefault(); const form = new FormData(event.currentTarget);
  try {
    const existing = editingProductId ? products.find(p => p.id === editingProductId) : null;
    const image_key = pendingImage ? await uploadProductPhoto(pendingImage) : (imageRemoved ? null : (existing?.image_key || null));
    const variants = form.get('variants').split(/\r?\n/).map(line => line.trim()).filter(Boolean).map(line => {
      const [name, sku = '', price = '', inventory = '0'] = line.split('|').map(value => value.trim());
      const stock = Number(inventory);
      if (!name || !Number.isInteger(stock) || stock < 0) throw new Error('Each option needs a name and a whole-number stock quantity.');
      const priceOverride = price ? Number(price) : null;
      if (price && (!Number.isFinite(priceOverride) || priceOverride <= 0)) throw new Error('Option prices must be greater than zero.');
      return { name, sku: sku || null, price: priceOverride, inventory: stock };
    });
    const body = { name: form.get('name'), price: Number(form.get('price')), category: form.get('category'), description: form.get('description'), inventory: Number(form.get('inventory') || 0), low_stock_threshold: form.get('low_stock_threshold') === '' ? null : Number(form.get('low_stock_threshold')), image_key, published: products.find(item => item.id === editingProductId)?.published ?? true, variants };
    const product = await api(`/stores/${encodeURIComponent(tenant.slug)}/products${editingProductId ? `/${editingProductId}` : ''}`, { method: editingProductId ? 'PUT' : 'POST', body: JSON.stringify(body) });
    if (editingProductId) products = products.map(item => item.id === product.id ? product : item); else { products.unshift(product); productsTotal++; }
    render(); $('#product-dialog').close(); notify(editingProductId ? 'Product updated.' : 'Product saved and published.'); editingProductId = null;
  }
  catch (error) { notify(error.message); }
});
$('#catalog-products').addEventListener('click', async event => { const edit = event.target.closest('.edit-product'); if (edit) { const product = products.find(p => String(p.id) === edit.dataset.productId); if (product) openProduct(product); return; } const button = event.target.closest('.delete-product'); if (!button || !confirm('Remove this product from your store?')) return; try { await api(`/stores/${encodeURIComponent(tenant.slug)}/products/${button.dataset.productId}`, { method: 'DELETE' }); products = products.filter(p => String(p.id) !== button.dataset.productId); productsTotal--; render(); notify('Product removed.'); } catch (error) { notify(error.message); } });
$('#add-category').addEventListener('click', () => { const input = $('#new-category'); const value = input.value.trim(); if (!value) return; populateCategories(value); $('#product-category').value = value; input.value = ''; });
$('#camera-open').addEventListener('click', startProductCamera);
$('#camera-capture').addEventListener('click', () => captureProductPhoto().catch(error => notify(error.message)));
$('#camera-cancel').addEventListener('click', () => { stopProductCamera(); $('#camera-dialog').close(); });
$('#camera-close').addEventListener('click', () => { stopProductCamera(); $('#camera-dialog').close(); });
$('#camera-dialog').addEventListener('cancel', stopProductCamera);
// ponytail: search/category filter only covers loaded pages; add a server-side `q` param if merchants outgrow 50 products per page.
$('#product-search').addEventListener('input', () => renderProducts($('#catalog-products'), products, $('#product-search').value, true));
$('#products-more').addEventListener('click', event => loadMore(event.currentTarget, async () => { await loadProducts(true); renderProducts($('#catalog-products'), products, $('#product-search').value, true); $('#products-more').hidden = !productsNext; }));
$('#refresh-orders').addEventListener('click', () => loadOrders().catch(error => showOrdersError(error.message)));
$('#orders-more').addEventListener('click', event => loadMore(event.currentTarget, () => loadOrders(true)));
$('#reviews-list').addEventListener('click', async event => {
  // data-review-status, not data-review-id: the reply form carries the id too and must not match here.
  const button = event.target.closest('[data-review-status]'); if (!button || !tenant) return;
  button.disabled = true;
  try { await api(`/stores/${encodeURIComponent(tenant.slug)}/reviews/${button.dataset.reviewId}?status=${button.dataset.reviewStatus}`, {method:'PATCH'}); notify(button.dataset.reviewStatus === 'approved' ? 'Review published.' : 'Review rejected.'); await loadReviews(); }
  catch (error) { button.disabled = false; notify(error.message); }
});
$('#reviews-list').addEventListener('submit', async event => {
  const form = event.target.closest('.reply-form'); if (!form || !tenant) return;
  event.preventDefault();
  const button = form.querySelector('button'), text = String(new FormData(form).get('text')).trim();
  button.disabled = true;
  try { await api(`/stores/${encodeURIComponent(tenant.slug)}/reviews/${form.dataset.reviewId}/reply`, {method:'PUT', body:JSON.stringify({text})}); notify(text ? 'Reply published.' : 'Reply removed.'); await loadReviews(); }
  catch (error) { button.disabled = false; form.querySelector('small[role="status"]').textContent = error.message; }
});
$('#team-form').addEventListener('submit', async event => {
  event.preventDefault(); if (!tenant) return;
  const el = event.currentTarget, form = new FormData(el);
  try { await api(`/stores/${encodeURIComponent(tenant.slug)}/team`, {method:'POST', body:JSON.stringify({email:form.get('email').trim().toLowerCase(), role:form.get('role')})}); el.reset(); notify('Team member saved and emailed.'); await loadTeam(); }
  catch (error) { notify(error.message); }
});
$('#team-list').addEventListener('click', async event => {
  const button = event.target.closest('[data-member-id]'); if (!button || !tenant) return;
  if (!confirm(`Remove ${button.dataset.memberEmail} from this store?`)) return;
  button.disabled = true;
  try { await api(`/stores/${encodeURIComponent(tenant.slug)}/team/${button.dataset.memberId}`, {method:'DELETE'}); notify('Team member removed.'); await loadTeam(); }
  catch (error) { button.disabled = false; notify(error.message); }
});
$('#zone-form').addEventListener('submit', async event => {
  event.preventDefault(); if (!tenant) return;
  const el = event.currentTarget, form = new FormData(el), id = form.get('id');
  try { await api(storePath(id ? `/shipping/zones/${id}` : '/shipping/zones'), {method: id ? 'PUT' : 'POST', body: JSON.stringify(parseZoneForm(form))}); resetZoneForm(); notify('Shipping zone saved.'); await loadShipping(); }
  catch (error) { $('#zone-error').textContent = error.message; }
});
$('#zone-cancel').addEventListener('click', resetZoneForm);
$('#shipping-zones').addEventListener('click', async event => {
  const edit = event.target.closest('[data-zone-edit]'), remove = event.target.closest('[data-zone-delete]');
  if (edit) {
    const zone = shippingZones.find(z => z.id === Number(edit.dataset.zoneEdit)), form = $('#zone-form');
    form.elements.id.value = zone.id; form.elements.name.value = zone.name;
    form.elements.rules.value = zone.rules.map(ruleText).join('\n'); form.elements.methods.value = zone.methods.map(methodText).join('\n');
    $('#zone-submit').textContent = 'Save zone'; $('#zone-cancel').hidden = false; form.elements.name.focus();
  }
  if (remove && confirm(`Delete the zone ${remove.dataset.zoneName}? Addresses in it can no longer check out unless another zone covers them.`)) {
    try { await api(storePath(`/shipping/zones/${remove.dataset.zoneDelete}`), {method: 'DELETE'}); notify('Zone deleted.'); await loadShipping(); $('#zone-form').elements.name.focus(); }  // the clicked button is gone; keep keyboard focus in the panel
    catch (error) { notify(error.message); }
  }
});
$('#pickup-form').addEventListener('submit', async event => {
  event.preventDefault(); if (!tenant) return;
  const form = new FormData(event.currentTarget);
  try { await api(storePath('/shipping/pickup'), {method: 'PUT', body: JSON.stringify({name: form.get('name'), fee: Number(form.get('fee') || 0), instructions: form.get('instructions')})}); $('#pickup-error').textContent = ''; notify('Pickup saved.'); await loadShipping(); }
  catch (error) { $('#pickup-error').textContent = error.message; }
});
$('#pickup-remove').addEventListener('click', async () => {
  try { await api(storePath('/shipping/pickup'), {method: 'DELETE'}); notify('Pickup turned off.'); await loadShipping(); $('#pickup-submit').focus(); }
  catch (error) { notify(error.message); }
});
$('#shipping-test-form').addEventListener('submit', async event => {
  event.preventDefault(); if (!tenant) return;
  const form = new FormData(event.currentTarget), address = Object.fromEntries(['country', 'region', 'city'].map(f => [f, String(form.get(f)).trim() || null]));
  if (address.country) address.country = address.country.toUpperCase();
  const out = $('#shipping-test-result');
  try {
    const quote = await api(storePath('/shipping/quote'), {method: 'POST', body: JSON.stringify(address)});
    out.textContent = !quote.configured ? `No zones yet: this address pays the flat fee of ${money(quote.flat_fee)}.`
      : `${quote.zone ? `Zone: ${quote.zone}.` : 'No zone matches this address.'} ${quote.methods.length ? `Buyers can choose: ${quote.methods.map(m => `${m.name} (${money(m.fee)})`).join(', ')}.` : 'Buyers here cannot check out.'}`;
  } catch (error) { out.textContent = error.message; }
});
$('#discount-form').addEventListener('submit', async event => {
  event.preventDefault(); if (!tenant) return;
  const el = event.currentTarget, form = new FormData(el), id = form.get('id');
  const when = name => (form.get(name) ? new Date(form.get(name)).toISOString() : null);  // datetime-local is the merchant's local time
  const body = {code: form.get('code').trim(), kind: form.get('kind'), value: Number(form.get('value') || 0), min_subtotal: Number(form.get('min_subtotal') || 0),
    starts_at: when('starts_at'), ends_at: when('ends_at'), max_uses: form.get('max_uses') ? Number(form.get('max_uses')) : null,
    per_buyer_limit: form.get('per_buyer_limit') ? Number(form.get('per_buyer_limit')) : null, active: el.elements.active.checked,
    categories: form.get('categories').split(',').map(c => c.trim()).filter(Boolean),
    product_ids: id ? (discountCodes.find(c => c.id === Number(id))?.product_ids || []) : []};
  try { await api(storePath(id ? `/discounts/${id}` : '/discounts'), {method: id ? 'PUT' : 'POST', body: JSON.stringify(body)}); resetDiscountForm(); notify('Discount code saved.'); await loadDiscounts(); }
  catch (error) { $('#discount-error').textContent = error.message; }
});
$('#discount-cancel').addEventListener('click', resetDiscountForm);
$('#discount-list').addEventListener('click', async event => {
  const edit = event.target.closest('[data-code-edit]'), remove = event.target.closest('[data-code-delete]');
  if (edit) {
    const c = discountCodes.find(row => row.id === Number(edit.dataset.codeEdit)), form = $('#discount-form');
    for (const key of ['id', 'code', 'kind', 'value', 'min_subtotal']) form.elements[key].value = c[key];
    form.elements.starts_at.value = localInput(c.starts_at); form.elements.ends_at.value = localInput(c.ends_at);
    form.elements.max_uses.value = c.max_uses ?? ''; form.elements.per_buyer_limit.value = c.per_buyer_limit ?? '';
    form.elements.categories.value = c.categories.join(', '); form.elements.active.checked = c.active;
    $('#discount-submit').textContent = 'Save code'; $('#discount-cancel').hidden = false; form.elements.code.focus();
  }
  if (remove && confirm(`Delete the code ${remove.dataset.codeName}?`)) {
    try { await api(storePath(`/discounts/${remove.dataset.codeDelete}`), {method: 'DELETE'}); notify('Code deleted.'); await loadDiscounts(); $('#discount-form').elements.code.focus(); }
    catch (error) { notify(error.message); }
  }
});
$('#orders-list').addEventListener('change', async event => {
  const payment = event.target.closest('[data-payment-order]');
  if (payment) { try { await api(`/stores/${encodeURIComponent(tenant.slug)}/orders/${encodeURIComponent(payment.dataset.paymentOrder)}?payment_status=${encodeURIComponent(payment.value)}`, { method: 'PATCH' }); notify('Payment status updated.'); } catch (error) { notify(error.message); } await loadOrders().catch(() => {}); return; }
  const select = event.target.closest('[data-order-number]'); if (!select) return; try { await api(`/stores/${encodeURIComponent(tenant.slug)}/orders/${encodeURIComponent(select.dataset.orderNumber)}?status=${encodeURIComponent(select.value)}`, { method: 'PATCH' }); await loadNotifications(); notify('Order status updated.'); } catch (error) { notify(error.message); } await loadOrders().catch(() => {}); });
$('#orders-list').addEventListener('submit', async event => { const form = event.target.closest('[data-tracking-for]'); if (!form) return; event.preventDefault(); try { await api(`/stores/${encodeURIComponent(tenant.slug)}/orders/${encodeURIComponent(form.dataset.trackingFor)}?${new URLSearchParams(new FormData(form))}`, { method: 'PATCH' }); notify('Tracking saved.'); } catch (error) { notify(error.message); } });
$('#orders-list').addEventListener('click', async event => { const button = event.target.closest('[data-order-action]'); if (!button) return; const status = button.dataset.orderAction; if (status === 'cancelled' && !confirm('Reject this order? It will be cancelled and its stock returned.')) return; if (status === 'returned_to_origin' && !confirm('Mark this parcel as refused / returned by the courier? Its stock will be put back and it will not count as a sale.')) return; button.disabled = true; try { await api(`/stores/${encodeURIComponent(tenant.slug)}/orders/${encodeURIComponent(button.dataset.actionOrder)}?status=${encodeURIComponent(status)}`, { method: 'PATCH' }); notify(status === 'confirmed' ? 'Order confirmed.' : status === 'returned_to_origin' ? 'Parcel marked returned and restocked.' : 'Order rejected and restocked.'); await loadOrders(); await loadNotifications(); } catch (error) { button.disabled = false; notify(error.message); } });
$('#visit-store').addEventListener('click', () => { if (!tenant) return; window.open(`store.html?slug=${encodeURIComponent(tenant.slug)}`, '_blank', 'noopener'); });
$('#shop-products').addEventListener('click', () => $('#storefront-products').scrollIntoView({ behavior: 'smooth' }));
$('#copy-url').addEventListener('click', async () => { const url = new URL('store.html', location.href); url.searchParams.set('slug', tenant.slug); try { await navigator.clipboard.writeText(url.toString()); notify('Store link copied.'); } catch { notify(url.toString()); } });
$('#copy-feed').addEventListener('click', async () => { const url = $('#feed-url').textContent; try { await navigator.clipboard.writeText(url); notify('Feed link copied.'); } catch { notify(url); } });
$('#storefront-products').addEventListener('click', event => { if (event.target.closest('.product-card')) notify('Open the public storefront to place an order.'); });
$('#help-btn').addEventListener('click', () => notify('Help center is coming soon.')); $('#edit-story').addEventListener('click', () => notify('Store story editing is coming soon.'));
$('#profile-menu').addEventListener('click', () => { if (confirm('Sign out of your merchant account?')) logout(); });
$('#notifications-btn').addEventListener('click', () => loadNotifications().then(showNotifications).catch(error => notify(error.message)));
$('#notifications-close').addEventListener('click', () => $('#notifications-dialog').close());

$('#analytics-apply').addEventListener('click', () => loadAnalytics().catch(error => notify(error.message)));
$('#analytics-export').addEventListener('click', () => {
  const params = new URLSearchParams(); if ($('#analytics-start').value) params.set('start_date',$('#analytics-start').value); if ($('#analytics-end').value) params.set('end_date',$('#analytics-end').value);
  const suffix = params.size ? `?${params}` : '';
  exportCsv(`/stores/${encodeURIComponent(tenant.slug)}/exports/orders.csv${suffix}`, `${tenant.slug}-orders.csv`).catch(error => notify(error.message));
});

$('#products-export').addEventListener('click', () => exportCsv(`/stores/${encodeURIComponent(tenant.slug)}/exports/products.csv`, `${tenant.slug}-products.csv`).catch(error => notify(error.message)));
$('#orders-export').addEventListener('click', () => exportCsv(`/stores/${encodeURIComponent(tenant.slug)}/exports/orders.csv`, `${tenant.slug}-orders.csv`).catch(error => notify(error.message)));
$('#retention-preview').addEventListener('click', () => {
  // Reads the box, not the saved setting, so a period can be checked before it starts deleting.
  const days = Number($('#settings-form').elements.retention_days.value);
  if (!(days >= 1)) { notify('Enter the number of days to keep first.'); return; }
  exportCsv(`/stores/${encodeURIComponent(tenant.slug)}/retention/preview.csv?retention_days=${Math.floor(days)}`, `${tenant.slug}-retention-preview.csv`).catch(error => notify(error.message));
});
$('#products-import').addEventListener('change', async event => {
  const file = event.target.files[0]; event.target.value = ''; if (!file) return;
  try {
    const response = await fetch(`${API}/stores/${encodeURIComponent(tenant.slug)}/products/import.csv`, {method:'POST', headers:{Authorization:`Bearer ${token}`, 'Content-Type':'text/csv'}, body:file});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || 'CSV import failed.');
    await loadProducts(); render(); notify(`${data.imported} products imported.${data.pending_images?.length ? ' Photos from image links are fetched in the background.' : ''}`);
  } catch(error) { notify(error.message); }
});

$('#claim-domain').addEventListener('click', async () => {
  try { const data = await api(`/stores/${encodeURIComponent(tenant.slug)}/domain`, {method:'POST', body:JSON.stringify({domain:$('#settings-form').elements.custom_domain.value})}); if (data.verified) { $('#domain-status').textContent = `${data.domain} is already verified.`; return; } $('#domain-status').textContent = `Add TXT ${data.txt_record}.${data.domain} = ${data.verification_token}. Then choose Verify domain.`; notify('Verification record created.'); }
  catch(error) { $('#domain-status').textContent = error.message; }
});
$('#verify-domain').addEventListener('click', async () => {
  try { const data = await api(`/stores/${encodeURIComponent(tenant.slug)}/domain/verify`, {method:'POST'}); $('#domain-status').textContent = `${data.domain} is verified. Point it to your Cloudflare Pages project.`; tenant.custom_domain = data.domain; }
  catch(error) { $('#domain-status').textContent = error.message; }
});
$('#remove-domain').addEventListener('click', async () => {
  try { await api(`/stores/${encodeURIComponent(tenant.slug)}/domain`, {method:'DELETE'}); tenant.custom_domain = ''; $('#settings-form').elements.custom_domain.value = ''; $('#domain-status').textContent = 'Custom domain removed.'; }
  catch(error) { $('#domain-status').textContent = error.message; }
});

$('#conversation-list').addEventListener('click', event => { const button = event.target.closest('[data-conversation-id]'); if (button) selectConversation(button.dataset.conversationId).catch(error => notify(error.message)); });
$('#refresh-conversations').addEventListener('click', () => loadConversations().catch(error => notify(error.message)));
$('#send-message').addEventListener('click', async () => { const input = $('#message-input'); const value = input.value.trim(); if (!value || !activeConversationId) return; try { await api(`/stores/${encodeURIComponent(tenant.slug)}/conversations/${activeConversationId}/messages`, {method:'POST', body:JSON.stringify({body:value})}); input.value = ''; await loadConversationMessages(); await loadConversations(); } catch(error) { notify(error.message); } });
$('#message-input').addEventListener('keydown', event => { if (event.key === 'Enter') $('#send-message').click(); });
$('#chat-video').addEventListener('click', () => showCall('video')); $('#chat-audio').addEventListener('click', () => showCall('audio'));
$('#call-dialog').addEventListener('cancel', closeCall); $('#close-call').addEventListener('click', () => { closeCall(); $('#call-dialog').close(); });
$('#call-stage').addEventListener('click', event => { if (event.target.id !== 'local-video' && !mediaStream) joinCall(); });
$('#toggle-mic').addEventListener('click', () => { const track = mediaStream?.getAudioTracks()[0]; if (!track) return joinCall(); track.enabled = !track.enabled; syncCallToggles(); });
$('#toggle-camera').addEventListener('click', () => { const track = mediaStream?.getVideoTracks()[0]; if (!track) return joinCall(); track.enabled = !track.enabled; syncCallToggles(); });
$('#record-call').addEventListener('click', async () => { if (!mediaStream) return notify('Join the call before starting a recording.'); if (recorder?.state === 'recording') return stopRecording(); if (!$('#record-consent').checked) return notify('Confirm your consent before recording.'); if (!remoteRecordingConsent) { if (!recordingConsentPending) { await sendCallSignal({type:'recording_request'}); recordingConsentPending=true; $('#recording-note').textContent='Waiting for the other participant to agree…'; } return; } if (!window.MediaRecorder) return notify('Call recording is not supported in this browser.'); try { const mimeType = ['video/webm;codecs=vp9,opus','video/webm;codecs=vp8,opus','video/webm'].find(type => MediaRecorder.isTypeSupported(type)); recorder = new MediaRecorder(mediaStream, mimeType ? { mimeType } : undefined); recordingChunks = []; recorder.ondataavailable = e => { if (e.data.size) recordingChunks.push(e.data); }; recorder.start(500); sendCallSignal({type:'recording_started'}).catch(()=>{}); $('#record-call').classList.add('recording'); $('#record-call span').textContent = 'Stop recording'; $('#recording-note').textContent = 'Recording your local camera and microphone.'; } catch { notify('The browser could not start the recording.'); } });
$('#end-call').addEventListener('click', () => { closeCall(); $('#call-dialog').close(); notify('Call ended.'); });

setInterval(checkInbox, 2500);
addEventListener('hashchange', () => { if (emailLinkToken()) location.reload(); }); // a link opened in a tab already here

(async function start() {
  setAuthMode('login');
  if (!token && emailLinkToken()) notify('Sign in to finish verifying your email.');
  const host = location.hostname.toLowerCase();
  const localHost = host === 'localhost' || host === '127.0.0.1' || host.endsWith('.pages.dev');
  if (location.pathname === '/' && !localHost) {
    try {
      const response = await fetch(`${API}/domains/resolve?host=${encodeURIComponent(host)}`);
      if (response.ok) { location.replace('/store.html'); return; }
    } catch {}
  }
  if (!token) { $('#auth-dialog').showModal(); return; }
  try { const user = await api('/auth/me'); $('#owner-email').textContent = user.email; await confirmEmailLink(); await reloadStores(); if (tenant) await loadOrders().catch(() => {}); }
  catch (error) {
    if (!$('#auth-dialog').open) $('#auth-dialog').showModal();
    if (!error.message.includes('Sign in')) $('#auth-error').textContent = error.message;
    if (emailLinkToken()) notify('Sign in to finish verifying your email.');
  }
})();

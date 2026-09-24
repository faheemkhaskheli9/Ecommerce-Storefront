const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const API = window.API_BASE_URL || 'http://127.0.0.1:8000';
const TOKEN_KEY = 'marketday:session-token';
let token = sessionStorage.getItem(TOKEN_KEY) || '';
let stores = [];
let tenant = null;
let products = [];
let editingProduct = null;
let pendingImage = null;
let pendingImagePreview = '';
let mediaStream = null;
let webcamStream = null;
let recorder = null;
let recordingChunks = [];
let recordingUrl = '';
let toastTimer;
let authMode = 'login';

function notify(message) {
  const toast = $('#toast'); toast.textContent = message; toast.classList.add('show');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => toast.classList.remove('show'), 2600);
}
function safe(value) { const el = document.createElement('span'); el.textContent = value ?? ''; return el.innerHTML; }
function money(value, currency = tenant?.currency || 'USD') { return new Intl.NumberFormat(currency === 'PKR' ? 'en-PK' : 'en-US', { style: 'currency', currency, minimumFractionDigits: 2 }).format(Number(value) || 0); }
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
    throw new Error(data.detail || 'Something went wrong. Please try again.');
  }
  return data;
}
function renderProducts(container, items, filter = '', merchant = false, canEdit = false) {
  const matches = items.filter(p => `${p.name} ${p.category}`.toLowerCase().includes(filter.toLowerCase()));
  container.innerHTML = matches.length ? matches.map(p => `<article class="product-card"><div class="product-image">${p.image_url ? `<img src="${safe(p.image_url)}" alt="${safe(p.name)}" />` : `<div class="product-art art-tote"><span class="art-object"></span></div>`}</div><div class="product-details"><div class="product-name" title="${safe(p.name)}">${safe(p.name)}</div><div class="product-category">${safe(p.category)} · ${p.inventory} in stock</div><div class="product-price">${money(p.price)}</div>${canEdit ? `<div class="product-actions"><button class="edit-product" data-edit-product="${p.id}">Edit</button>${merchant ? `<button class="delete-product" data-product-id="${p.id}">Remove</button>` : ''}</div>` : ''}</div></article>`).join('') : `<div class="empty-products"><b>${filter ? 'No products match that search.' : 'Your shop is ready for its first product.'}</b>${filter ? 'Try another name or category.' : 'Add something you love to sell.'}</div>`;
}
function render() {
  if (!tenant) return;
  $('#store-name').textContent = tenant.name;
  $('#store-currency').value = tenant.currency || 'USD';
  $('#price-label').childNodes[0].textContent = `Price (${tenant.currency || 'USD'})`;
  const categories = [...new Set(products.map(p => p.category).filter(Boolean))];
  $('#category-options').innerHTML = [...new Set(['Home & living','Accessories','Clothing','Art & prints','Other',...categories])].map(c => `<option value="${safe(c)}"></option>`).join('');
  const publicUrl = new URL('store.html', location.href); publicUrl.searchParams.set('slug', tenant.slug);
  $('#store-handle').textContent = tenant.slug;
  $('#banner-store-url').textContent = publicUrl.toString();
  $('.store-avatar').textContent = tenant.name.slice(0, 1).toUpperCase(); $('#preview-store-name').textContent = tenant.name;
  $('#product-count').textContent = products.length; $('#catalog-count').textContent = `${products.length} ${products.length === 1 ? 'product' : 'products'}`;
  renderProducts($('#overview-products'), products.slice(0, 4), '', false, true);
  renderProducts($('#catalog-products'), products, $('#product-search').value, true, true);
  $('#sales-value').textContent = money(0);
}
function showView(name) {
  $$('.view').forEach(view => view.classList.toggle('active', view.id === `${name}-view`));
  $$('.nav-item').forEach(item => item.classList.toggle('active', item.dataset.view === name));
  const labels = { overview: 'Overview', products: 'Products', orders: 'Orders', messages: 'Messages', store: 'My storefront' };
  $('#crumb-title').textContent = labels[name] || name;
  if (name === 'orders') loadOrders().catch(error => showOrdersError(error.message));
}
async function reloadStores() {
  stores = await api('/stores');
  if (!stores.length) { $('#store-dialog').showModal(); return; }
  const preferred = sessionStorage.getItem('marketday:active-store');
  tenant = stores.find(store => store.slug === preferred) || stores[0];
  sessionStorage.setItem('marketday:active-store', tenant.slug);
  await loadProducts(); render();
}
async function loadProducts() {
  products = await api(`/stores/${encodeURIComponent(tenant.slug)}/products`);
}
async function afterAuth(session) {
  token = session.token; sessionStorage.setItem(TOKEN_KEY, token);
  $('#owner-email').textContent = session.user.email;
  $('#auth-dialog').close();
  await reloadStores();
  if (tenant) notify('You are signed in.');
}
async function logout(message = true) {
  const oldToken = token; token = ''; sessionStorage.removeItem(TOKEN_KEY); sessionStorage.removeItem('marketday:active-store'); tenant = null; products = [];
  if (oldToken) fetch(`${API}/auth/logout`, { method: 'POST', headers: { Authorization: `Bearer ${oldToken}` } }).catch(() => {});
  if (message) notify('You have signed out.');
  if ($('#auth-dialog') && !$('#auth-dialog').open) $('#auth-dialog').showModal();
}
function setAuthMode(mode) {
  authMode = mode; $('#auth-heading').textContent = mode === 'login' ? 'Welcome back' : 'Create your account';
  $('#auth-intro').textContent = mode === 'login' ? 'Sign in to manage your storefront.' : 'Use an email address you can access. Your password needs at least 10 characters.';
  $('#auth-submit').textContent = mode === 'login' ? 'Sign in' : 'Create account';
  $('#auth-toggle').textContent = mode === 'login' ? 'Create a merchant account' : 'I already have an account';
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
    setPendingImage(blob);
  }; image.src = reader.result; };
  reader.readAsDataURL(file);
}
function setPendingImage(blob) {
  if (pendingImagePreview) URL.revokeObjectURL(pendingImagePreview);
  pendingImage = blob; pendingImagePreview = URL.createObjectURL(blob);
  $('#image-preview').innerHTML = `<img src="${pendingImagePreview}" alt="Selected product preview" />`;
}
async function openWebcam() {
  $('#webcam-error').textContent = 'Requesting camera access…'; $('#webcam-capture').disabled = true;
  $('#webcam-dialog').showModal();
  try {
    webcamStream = await navigator.mediaDevices.getUserMedia({ video: { width: { ideal: 1280 }, height: { ideal: 720 } }, audio: false });
    $('#webcam-video').srcObject = webcamStream; $('#webcam-error').textContent = ''; $('#webcam-capture').disabled = false;
  } catch (error) {
    $('#webcam-error').textContent = error.name === 'NotAllowedError' ? 'Camera permission was denied. Allow camera access in your browser settings and try again.' : 'Could not start the webcam. Check that a camera is connected and that this page uses HTTPS or localhost.';
  }
}
function closeWebcam() {
  webcamStream?.getTracks().forEach(track => track.stop()); webcamStream = null;
  $('#webcam-video').srcObject = null;
  if ($('#webcam-dialog').open) $('#webcam-dialog').close();
}
async function captureWebcamPhoto() {
  const video = $('#webcam-video'); if (!video.videoWidth) return notify('Wait for the camera preview to start.');
  const scale = Math.min(1, 760 / Math.max(video.videoWidth, video.videoHeight));
  const canvas = document.createElement('canvas'); canvas.width = Math.round(video.videoWidth * scale); canvas.height = Math.round(video.videoHeight * scale);
  canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
  const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', .72));
  if (!blob) return notify('Could not capture this photo.');
  setPendingImage(blob); closeWebcam(); notify('Webcam photo added to the product.');
}
async function uploadProductPhoto(blob) {
  const ticket = await api(`/stores/${encodeURIComponent(tenant.slug)}/media/upload-url`, { method: 'POST', body: JSON.stringify({ content_type: blob.type, size: blob.size }) });
  const url = ticket.upload_url.startsWith('http') ? ticket.upload_url : `${API}${ticket.upload_url}`;
  const response = await fetch(url, { method: ticket.upload_method, headers: ticket.upload_headers, body: blob });
  if (!response.ok) throw new Error('Photo upload failed. Check your connection and try again.');
  return ticket.key;
}
function openProduct(product = null) {
  if (pendingImagePreview) URL.revokeObjectURL(pendingImagePreview);
  pendingImage = null; pendingImagePreview = ''; editingProduct = product; $('#product-form').reset();
  const form = $('#product-form');
  $('#product-dialog-title').textContent = product ? 'Edit product' : 'Add a product';
  $('button[type="submit"]', form).textContent = product ? 'Save changes' : 'Save product';
  $('#image-preview').innerHTML = product?.image_url ? `<img src="${safe(product.image_url)}" alt="Current product photo" />` : '<span>Image preview</span>';
  if (product) {
    form.elements.name.value = product.name; form.elements.price.value = product.price;
    form.elements.category.value = product.category || 'Other'; form.elements.inventory.value = product.inventory;
    form.elements.description.value = product.description || '';
  }
  $('#product-dialog').showModal();
}
function showCall(type) {
  const dialog = $('#call-dialog'); $('#call-title').textContent = type === 'video' ? 'Video call preview' : 'Audio call preview';
  $('#local-video').classList.remove('show'); $('#call-placeholder').style.display = 'grid'; $('#call-status').textContent = 'Ready to connect · tap to join';
  $('#recording-note').textContent = ''; $('#record-call').disabled = true; $('#record-call').classList.remove('recording'); $('#record-call span').textContent = 'Start recording';
  dialog.dataset.type = type; dialog.showModal();
}
async function joinCall() {
  if (mediaStream) return;
  try {
    const videoCall = $('#call-dialog').dataset.type === 'video';
    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true, video: videoCall ? { facingMode: 'user' } : false });
    $('#local-video').srcObject = mediaStream;
    if (videoCall) $('#local-video').classList.add('show');
    $('#call-placeholder').style.display = 'none'; $('#call-status').textContent = 'Local preview only — no other caller is connected';
    $('#record-call').disabled = false;
  } catch (error) { $('#call-status').textContent = error.name === 'NotAllowedError' ? 'Permission was not granted' : 'Could not start device'; notify(error.name === 'NotAllowedError' ? 'Allow camera or microphone access to join.' : 'This browser could not start the requested device.'); }
}
function stopRecording(download = true) {
  if (!recorder || recorder.state === 'inactive') return;
  recorder.onstop = () => {
    const blob = new Blob(recordingChunks, { type: recorder.mimeType || 'video/webm' });
    if (download && blob.size) { const url = URL.createObjectURL(blob); const link = document.createElement('a'); link.href = url; link.download = `marketday-call-${Date.now()}.webm`; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000); $('#recording-note').textContent = 'Saved on this device. Get consent from every participant before recording.'; }
    recordingChunks = []; $('#record-call').classList.remove('recording'); $('#record-call span').textContent = 'Start recording';
  };
  recorder.stop();
}
function closeCall() { if (recorder?.state === 'recording') stopRecording(); mediaStream?.getTracks().forEach(track => track.stop()); mediaStream = null; $('#local-video').srcObject = null; }
async function loadOrders() {
  const orders = await api(`/stores/${encodeURIComponent(tenant.slug)}/orders`);
  $('#order-count').textContent = orders.length; $('#orders-value').textContent = orders.length;
  $('#orders-list').innerHTML = orders.length ? orders.map(order => `<article class="order-row"><div><b>#${safe(order.order_number)} · ${safe(order.buyer_name)}</b><small>${safe(order.buyer_email)} · ${new Date(order.created_at).toLocaleString()}</small><small>${order.items.map(i => `${safe(i.name)} × ${i.quantity}`).join(', ')}</small></div><strong>${money(order.total)}</strong><select data-order-number="${safe(order.order_number)}"><option value="pending" ${order.status === 'pending' ? 'selected' : ''}>Pending</option>${['confirmed','packed','shipped','completed','cancelled'].map(s => `<option value="${s}" ${order.status === s ? 'selected' : ''}>${s[0].toUpperCase()+s.slice(1)}</option>`).join('')}</select></article>`).join('') : '<div class="empty-products"><b>No orders yet.</b>Orders customers place in your storefront appear here.</div>';
}
function showOrdersError(message) { $('#orders-list').innerHTML = `<div class="empty-products"><b>Could not load orders.</b>${safe(message)}</div>`; }

$$('.nav-item').forEach(item => item.addEventListener('click', () => showView(item.dataset.view)));
$$('[data-nav]').forEach(item => item.addEventListener('click', () => showView(item.dataset.nav)));
$('#inbox-btn').addEventListener('click', () => showView('messages'));
$('#store-switcher').addEventListener('click', async () => {
  try {
    if (stores.length > 1) { const i = stores.findIndex(store => store.slug === tenant.slug); tenant = stores[(i + 1) % stores.length]; }
    else { $('#store-dialog').showModal(); return; }
    sessionStorage.setItem('marketday:active-store', tenant.slug); await loadProducts(); render(); notify(`Switched to ${tenant.name}`);
  } catch (error) { notify(error.message); }
});
$('#store-currency').addEventListener('change', async event => {
  if (!tenant) return;
  const previous = tenant.currency || 'USD'; const chosen = event.target.value;
  event.target.disabled = true;
  try { tenant = await api(`/stores/${encodeURIComponent(tenant.slug)}`, { method: 'PATCH', body: JSON.stringify({ currency: chosen }) }); await loadProducts(); render(); notify(`Store currency changed to ${chosen}.`); }
  catch (error) { event.target.value = previous; notify(error.message); }
  finally { event.target.disabled = false; }
});
$('#edit-store-open').addEventListener('click', () => {
  if (!tenant) return;
  const form = $('#store-edit-form'); form.elements.name.value = tenant.name;
  form.elements.slug.value = tenant.slug; form.elements.description.value = tenant.description || '';
  form.elements.currency.value = tenant.currency || 'USD'; $('#store-edit-error').textContent = '';
  $('#store-edit-dialog').showModal();
});
$('#store-edit-form [name="slug"]').addEventListener('input', event => {
  event.target.value = event.target.value.toLowerCase().trim().replace(/[^a-z0-9-]/g, '').replace(/--+/g, '-');
});
$('#store-edit-form').addEventListener('submit', async event => {
  event.preventDefault(); if (!tenant) return;
  const form = new FormData(event.currentTarget);
  const body = { name: form.get('name'), slug: form.get('slug'), description: form.get('description'), currency: form.get('currency') };
  const oldSlug = tenant.slug;
  try {
    const updated = await api(`/stores/${encodeURIComponent(oldSlug)}`, { method: 'PATCH', body: JSON.stringify(body) });
    tenant = updated; stores = stores.map(store => store.slug === oldSlug ? updated : store);
    sessionStorage.setItem('marketday:active-store', updated.slug); await loadProducts(); render();
    $('#store-edit-dialog').close(); notify('Store details saved.');
  } catch (error) { $('#store-edit-error').textContent = error.message; }
});
$('#auth-toggle').addEventListener('click', () => setAuthMode(authMode === 'login' ? 'register' : 'login'));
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

$('#add-product-open').addEventListener('click', openProduct); $('#products-add').addEventListener('click', openProduct); $('#store-add').addEventListener('click', openProduct);
$$('[data-open-add]').forEach(button => button.addEventListener('click', openProduct));
$$('[data-close]').forEach(button => button.addEventListener('click', () => $(`#${button.dataset.close}`).close()));
$('#photo-file').addEventListener('change', event => choosePhoto(event.target.files[0]));
$('#webcam-open').addEventListener('click', openWebcam);
$('#webcam-close').addEventListener('click', closeWebcam); $('#webcam-cancel').addEventListener('click', closeWebcam);
$('#webcam-dialog').addEventListener('cancel', closeWebcam); $('#webcam-dialog').addEventListener('close', () => { webcamStream?.getTracks().forEach(track => track.stop()); webcamStream = null; $('#webcam-video').srcObject = null; });
$('#webcam-capture').addEventListener('click', () => captureWebcamPhoto().catch(() => notify('Could not capture this photo.')));
$('#product-form').addEventListener('submit', async event => {
  event.preventDefault(); const form = new FormData(event.currentTarget);
  try {
    const body = { name: form.get('name'), price: Number(form.get('price')), category: form.get('category'), description: form.get('description'), inventory: Number(form.get('inventory') || 0), published: true };
    if (pendingImage) body.image_key = await uploadProductPhoto(pendingImage);
    else if (!editingProduct) body.image_key = null;
    const path = `/stores/${encodeURIComponent(tenant.slug)}/products${editingProduct ? `/${editingProduct.id}` : ''}`;
    const product = await api(path, { method: editingProduct ? 'PUT' : 'POST', body: JSON.stringify(body) });
    if (editingProduct) products = products.map(item => item.id === product.id ? product : item); else products.unshift(product);
    render(); $('#product-dialog').close(); editingProduct = null; notify('Product saved.');
  }
  catch (error) { notify(error.message); }
});
async function handleProductActions(event) {
  const edit = event.target.closest('[data-edit-product]');
  if (edit) { const product = products.find(item => String(item.id) === edit.dataset.editProduct); if (product) openProduct(product); return; }
  const remove = event.target.closest('.delete-product');
  if (!remove || !confirm('Remove this product from your store?')) return;
  try { await api(`/stores/${encodeURIComponent(tenant.slug)}/products/${remove.dataset.productId}`, { method: 'DELETE' }); products = products.filter(p => String(p.id) !== remove.dataset.productId); render(); notify('Product removed.'); }
  catch (error) { notify(error.message); }
}
$('#catalog-products').addEventListener('click', handleProductActions);
$('#overview-products').addEventListener('click', handleProductActions);
$('#product-search').addEventListener('input', () => renderProducts($('#catalog-products'), products, $('#product-search').value, true, true));
$('#refresh-orders').addEventListener('click', () => loadOrders().catch(error => showOrdersError(error.message)));
$('#orders-list').addEventListener('change', async event => { const select = event.target.closest('[data-order-number]'); if (!select) return; try { await api(`/stores/${encodeURIComponent(tenant.slug)}/orders/${encodeURIComponent(select.dataset.orderNumber)}?status=${encodeURIComponent(select.value)}`, { method: 'PATCH' }); notify('Order status updated.'); } catch (error) { notify(error.message); } });
$('#visit-store').addEventListener('click', () => { if (!tenant) return; window.open(`store.html?slug=${encodeURIComponent(tenant.slug)}`, '_blank', 'noopener'); });
$('#shop-products').addEventListener('click', () => $('#storefront-products').scrollIntoView({ behavior: 'smooth' }));
$('#copy-url').addEventListener('click', async () => { const url = new URL('store.html', location.href); url.searchParams.set('slug', tenant.slug); try { await navigator.clipboard.writeText(url.toString()); notify('Store link copied.'); } catch { notify(url.toString()); } });
$('#storefront-products').addEventListener('click', event => { if (event.target.closest('.product-card')) notify('Open the public storefront to place an order.'); });
$('#help-btn').addEventListener('click', () => notify('Help center is coming soon.')); $('#edit-story').addEventListener('click', () => notify('Store story editing is coming soon.'));
$('#profile-menu').addEventListener('click', () => { if (confirm('Sign out of your merchant account?')) logout(); });

$('#send-message').addEventListener('click', () => { const input = $('#message-input'); const value = input.value.trim(); if (!value) return; const bubble = document.createElement('div'); bubble.className = 'bubble seller'; bubble.textContent = value; $('#chat-log').append(bubble); input.value = ''; $('#chat-log').scrollTop = $('#chat-log').scrollHeight; });
$('#message-input').addEventListener('keydown', event => { if (event.key === 'Enter') $('#send-message').click(); });
$('#attach-photo').addEventListener('click', () => $('#chat-photo').click());
$('#chat-photo').addEventListener('change', event => { const file = event.target.files[0]; if (!file) return; const reader = new FileReader(); reader.onload = () => { const bubble = document.createElement('div'); bubble.className = 'bubble seller'; bubble.innerHTML = `<img src="${reader.result}" alt="Photo attachment" style="display:block;max-width:180px;max-height:130px;border-radius:5px" />`; $('#chat-log').append(bubble); }; reader.readAsDataURL(file); event.target.value = ''; });
$('#chat-video').addEventListener('click', () => showCall('video')); $('#chat-audio').addEventListener('click', () => showCall('audio'));
$('#call-dialog').addEventListener('cancel', closeCall); $('#close-call').addEventListener('click', () => { closeCall(); $('#call-dialog').close(); });
$('#call-stage').addEventListener('click', event => { if (event.target.id !== 'local-video' && !mediaStream) joinCall(); });
$('#toggle-mic').addEventListener('click', () => { const track = mediaStream?.getAudioTracks()[0]; if (!track) return joinCall(); track.enabled = !track.enabled; $('#toggle-mic').classList.toggle('off', !track.enabled); });
$('#toggle-camera').addEventListener('click', () => { const track = mediaStream?.getVideoTracks()[0]; if (!track) return joinCall(); track.enabled = !track.enabled; $('#toggle-camera').classList.toggle('off', !track.enabled); });
$('#record-call').addEventListener('click', () => { if (!mediaStream) return joinCall(); if (recorder?.state === 'recording') return stopRecording(); if (!window.MediaRecorder) return notify('Call recording is not supported in this browser.'); try { const mimeType = ['video/webm;codecs=vp9,opus','video/webm;codecs=vp8,opus','video/webm'].find(type => MediaRecorder.isTypeSupported(type)); recorder = new MediaRecorder(mediaStream, mimeType ? { mimeType } : undefined); recordingChunks = []; recorder.ondataavailable = e => { if (e.data.size) recordingChunks.push(e.data); }; recorder.start(500); $('#record-call').classList.add('recording'); $('#record-call span').textContent = 'Stop recording'; $('#recording-note').textContent = 'Recording is on. Make sure every participant has agreed.'; } catch { notify('The browser could not start recording.'); } });
$('#end-call').addEventListener('click', () => { closeCall(); $('#call-dialog').close(); notify('Call ended.'); });

(async function start() {
  setAuthMode('login');
  if (!token) { $('#auth-dialog').showModal(); return; }
  try { const user = await api('/auth/me'); $('#owner-email').textContent = user.email; await reloadStores(); if (tenant) await loadOrders().catch(() => {}); }
  catch (error) { if (!$('#auth-dialog').open) $('#auth-dialog').showModal(); if (!error.message.includes('Sign in')) $('#auth-error').textContent = error.message; }
})();

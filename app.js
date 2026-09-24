const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const API = window.API_BASE_URL || 'http://127.0.0.1:8000';
const TOKEN_KEY = 'marketday:session-token';
let token = sessionStorage.getItem(TOKEN_KEY) || '';
let stores = [];
let tenant = null;
let products = [];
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
const money = value => new Intl.NumberFormat(undefined, { style: 'currency', currency: tenant?.currency || 'USD', maximumFractionDigits: 2 }).format(Number(value || 0));

function notify(message) {
  const toast = $('#toast'); toast.textContent = message; toast.classList.add('show');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => toast.classList.remove('show'), 2600);
}
function safe(value) { const el = document.createElement('span'); el.textContent = value ?? ''; return el.innerHTML; }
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
function renderProducts(container, items, filter = '', merchant = false) {
  const matches = items.filter(p => `${p.name} ${p.category}`.toLowerCase().includes(filter.toLowerCase()));
  container.innerHTML = matches.length ? matches.map(p => `<article class="product-card"><div class="product-image">${p.image_url ? `<img src="${safe(p.image_url)}" alt="${safe(p.name)}" />` : `<div class="product-art art-tote"><span class="art-object"></span></div>`}</div><div class="product-details"><div class="product-name" title="${safe(p.name)}">${safe(p.name)}</div><div class="product-category">${safe(p.category)} · ${p.inventory} in stock</div><div class="product-price">${money(p.price)}</div>${merchant ? `<div class="product-actions"><button class="edit-product" data-product-id="${p.id}">Edit</button><button class="delete-product" data-product-id="${p.id}">Remove</button></div>` : ''}</div></article>`).join('') : `<div class="empty-products"><b>${filter ? 'No products match that search.' : 'Your shop is ready for its first product.'}</b>${filter ? 'Try another name or category.' : 'Add something you love to sell.'}</div>`;
}
function render() {
  if (!tenant) return;
  $('#store-name').textContent = tenant.name;
  const publicUrl = new URL('store.html', location.href); publicUrl.searchParams.set('slug', tenant.slug);
  $('#store-handle').textContent = tenant.slug;
  $('#banner-store-url').textContent = publicUrl.toString();
  $('.store-avatar').textContent = tenant.name.slice(0, 1).toUpperCase(); $('#preview-store-name').textContent = tenant.name;
  $('#product-count').textContent = products.length; $('#catalog-count').textContent = `${products.length} ${products.length === 1 ? 'product' : 'products'}`;
  renderProducts($('#overview-products'), products.slice(0, 4));
  renderProducts($('#catalog-products'), products, $('#product-search').value, true);
  $('#sales-value').textContent = '—';
  $('#product-currency').textContent = tenant.currency || 'USD';
  const settings = $('#settings-form');
  if (settings) for (const [key, value] of Object.entries({name:tenant.name, slug:tenant.slug, description:tenant.description, currency:tenant.currency || 'USD', shipping_fee:tenant.shipping_fee || 0, tax_rate:tenant.tax_rate || 0, discount_code:tenant.discount_code || '', discount_percent:tenant.discount_percent || 0, seo_title:tenant.seo_title || '', seo_description:tenant.seo_description || ''})) settings.elements[key].value = value;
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
}
function closeSidebar() { document.body.classList.remove('sidebar-open'); $('#menu-toggle').setAttribute('aria-expanded', 'false'); }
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
  dialog.showModal(); $('#camera-help').textContent = 'Starting camera…'; $('#camera-capture').disabled = true;
  try {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error('Camera capture is unavailable in this browser.');
    cameraStream = await navigator.mediaDevices.getUserMedia({ audio: false, video: { facingMode: { ideal: 'environment' } } });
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
  if (product) { for (const key of ['name','price','category','description','inventory']) $('#product-form').elements[key].value = product[key]; $('#product-form').elements.variants.value = (product.variants || []).map(v => [v.name, v.sku || '', v.price ?? '', v.inventory].join(' | ')).join('\\n'); $('#image-preview').innerHTML = product.image_url ? `<img src="${safe(product.image_url)}" alt="Current product photo" />` : '<span>No product photo</span>'; $('#photo-remove').hidden = !product.image_url; }
  else { $('#product-form').elements.variants.value = ''; $('#image-preview').innerHTML = '<span>Image preview</span>'; $('#photo-remove').hidden = true; }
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
async function loadAnalytics() {
  if (!tenant) return;
  const data = await api(`/stores/${encodeURIComponent(tenant.slug)}/analytics`);
  $('#sales-value').textContent = money(data.gross_sales);
  $('#orders-value').textContent = String(data.order_count);
  const orderNote = $('.stat-card:nth-child(2) .stat-note');
  if (orderNote) orderNote.textContent = `${data.completed_order_count} completed · ${data.top_products.length} products sold`;
}
async function loadOrders() {
  const orders = await api(`/stores/${encodeURIComponent(tenant.slug)}/orders`);
  $('#order-count').textContent = orders.length; $('#orders-value').textContent = orders.length;
  $('#orders-list').innerHTML = orders.length ? orders.map(order => `<article class="order-row"><div><b>#${safe(order.order_number)} · ${safe(order.buyer_name)}</b><small>${safe(order.buyer_email)} · ${new Date(order.created_at).toLocaleString()}</small><small>${order.items.map(i => `${safe(i.name)} × ${i.quantity}`).join(', ')}</small></div><strong>${money(order.total)}</strong><select data-order-number="${safe(order.order_number)}"><option value="pending" ${order.status === 'pending' ? 'selected' : ''}>Pending</option>${['confirmed','packed','shipped','completed','cancelled'].map(s => `<option value="${s}" ${order.status === s ? 'selected' : ''}>${s[0].toUpperCase()+s.slice(1)}</option>`).join('')}</select></article>`).join('') : '<div class="empty-products"><b>No orders yet.</b>Orders customers place in your storefront appear here.</div>';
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
    if (stores.length > 1) { const i = stores.findIndex(store => store.slug === tenant.slug); tenant = stores[(i + 1) % stores.length]; }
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
    tenant = await api(`/stores/${encodeURIComponent(tenant.slug)}/settings`, {method:'PATCH', body:JSON.stringify({name:form.get('name'), slug:form.get('slug'), description:form.get('description'), currency:form.get('currency'), shipping_fee:Number(form.get('shipping_fee')), tax_rate:Number(form.get('tax_rate')), discount_code:form.get('discount_code').trim() || null, discount_percent:Number(form.get('discount_percent')), seo_title:form.get('seo_title'), seo_description:form.get('seo_description')})});
    stores = stores.map(s => s.id === tenant.id ? tenant : s); sessionStorage.setItem('marketday:active-store', tenant.slug); render(); notify('Store settings saved.');
  } catch (err) { error.textContent = err.message; }
});
$('#settings-form [name="slug"]').addEventListener('input', event => { event.target.value = event.target.value.toLowerCase().replace(/[^a-z0-9-]/g, '').replace(/--+/g, '-'); });

$('#add-product-open').addEventListener('click', openProduct); $('#products-add').addEventListener('click', openProduct); $('#store-add').addEventListener('click', openProduct);
$$('[data-open-add]').forEach(button => button.addEventListener('click', openProduct));
$$('[data-close]').forEach(button => button.addEventListener('click', () => $(`#${button.dataset.close}`).close()));
$('#photo-file').addEventListener('change', event => { const file = event.target.files[0]; event.target.value = ''; choosePhoto(file); }); $('#photo-camera').addEventListener('change', event => { const file = event.target.files[0]; event.target.value = ''; choosePhoto(file); });
$('#photo-remove').addEventListener('click', () => { if (pendingImagePreview) URL.revokeObjectURL(pendingImagePreview); pendingImage = null; pendingImagePreview = ''; imageRemoved = true; $('#image-preview').innerHTML = '<span>Photo will be removed when you save.</span>'; $('#photo-remove').hidden = true; });
$('#product-form').addEventListener('submit', async event => {
  event.preventDefault(); const form = new FormData(event.currentTarget);
  try {
    const existing = editingProductId ? products.find(p => p.id === editingProductId) : null;
    const image_key = pendingImage ? await uploadProductPhoto(pendingImage) : (imageRemoved ? null : (existing?.image_key || null));
    const variants = form.get('variants').split(/\\r?\\n/).map(line => line.trim()).filter(Boolean).map(line => {
      const [name, sku = '', price = '', inventory = '0'] = line.split('|').map(value => value.trim());
      const stock = Number(inventory);
      if (!name || !Number.isInteger(stock) || stock < 0) throw new Error('Each option needs a name and a whole-number stock quantity.');
      const priceOverride = price ? Number(price) : null;
      if (price && (!Number.isFinite(priceOverride) || priceOverride <= 0)) throw new Error('Option prices must be greater than zero.');
      return { name, sku: sku || null, price: priceOverride, inventory: stock };
    });
    const body = { name: form.get('name'), price: Number(form.get('price')), category: form.get('category'), description: form.get('description'), inventory: Number(form.get('inventory') || 0), image_key, published: true, variants };
    const product = await api(`/stores/${encodeURIComponent(tenant.slug)}/products${editingProductId ? `/${editingProductId}` : ''}`, { method: editingProductId ? 'PUT' : 'POST', body: JSON.stringify(body) });
    if (editingProductId) products = products.map(item => item.id === product.id ? product : item); else products.unshift(product);
    render(); $('#product-dialog').close(); notify(editingProductId ? 'Product updated.' : 'Product saved and published.'); editingProductId = null;
  }
  catch (error) { notify(error.message); }
});
$('#catalog-products').addEventListener('click', async event => { const edit = event.target.closest('.edit-product'); if (edit) { const product = products.find(p => String(p.id) === edit.dataset.productId); if (product) openProduct(product); return; } const button = event.target.closest('.delete-product'); if (!button || !confirm('Remove this product from your store?')) return; try { await api(`/stores/${encodeURIComponent(tenant.slug)}/products/${button.dataset.productId}`, { method: 'DELETE' }); products = products.filter(p => String(p.id) !== button.dataset.productId); render(); notify('Product removed.'); } catch (error) { notify(error.message); } });
$('#add-category').addEventListener('click', () => { const input = $('#new-category'); const value = input.value.trim(); if (!value) return; populateCategories(value); $('#product-category').value = value; input.value = ''; });
$('#camera-open').addEventListener('click', startProductCamera);
$('#camera-capture').addEventListener('click', () => captureProductPhoto().catch(error => notify(error.message)));
$('#camera-cancel').addEventListener('click', () => { stopProductCamera(); $('#camera-dialog').close(); });
$('#camera-close').addEventListener('click', () => { stopProductCamera(); $('#camera-dialog').close(); });
$('#camera-dialog').addEventListener('cancel', stopProductCamera);
$('#product-search').addEventListener('input', () => renderProducts($('#catalog-products'), products, $('#product-search').value, true));
$('#refresh-orders').addEventListener('click', () => loadOrders().catch(error => showOrdersError(error.message)));
$('#orders-list').addEventListener('change', async event => { const select = event.target.closest('[data-order-number]'); if (!select) return; try { await api(`/stores/${encodeURIComponent(tenant.slug)}/orders/${encodeURIComponent(select.dataset.orderNumber)}?status=${encodeURIComponent(select.value)}`, { method: 'PATCH' }); await loadNotifications(); notify('Order status updated.'); } catch (error) { notify(error.message); } });
$('#visit-store').addEventListener('click', () => { if (!tenant) return; window.open(`store.html?slug=${encodeURIComponent(tenant.slug)}`, '_blank', 'noopener'); });
$('#shop-products').addEventListener('click', () => $('#storefront-products').scrollIntoView({ behavior: 'smooth' }));
$('#copy-url').addEventListener('click', async () => { const url = new URL('store.html', location.href); url.searchParams.set('slug', tenant.slug); try { await navigator.clipboard.writeText(url.toString()); notify('Store link copied.'); } catch { notify(url.toString()); } });
$('#storefront-products').addEventListener('click', event => { if (event.target.closest('.product-card')) notify('Open the public storefront to place an order.'); });
$('#help-btn').addEventListener('click', () => notify('Help center is coming soon.')); $('#edit-story').addEventListener('click', () => notify('Store story editing is coming soon.'));
$('#profile-menu').addEventListener('click', () => { if (confirm('Sign out of your merchant account?')) logout(); });
$('#notifications-btn').addEventListener('click', () => loadNotifications().then(showNotifications).catch(error => notify(error.message)));
$('#notifications-close').addEventListener('click', () => $('#notifications-dialog').close());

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

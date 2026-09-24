const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const tenantKey = 'marketday:tenants';
const activeKey = 'marketday:active-tenant';
const starterProducts = [
  { id: 'tote', name: 'Everyday linen tote', price: 28, category: 'Accessories', description: 'A roomy, sturdy everyday tote made from natural linen.', art: 'tote' },
  { id: 'candle', name: 'Sunday morning candle', price: 22, category: 'Home & living', description: 'A warm, gentle scent for slow mornings.', art: 'candle' },
  { id: 'prints', name: 'Little garden prints', price: 18, category: 'Art & prints', description: 'A set of cheerful botanical prints for your walls.', art: 'prints' },
  { id: 'mug', name: 'Soft sage ceramic mug', price: 24, category: 'Home & living', description: 'Hand-finished ceramic for your favorite drink.', art: 'mug' }
];
let tenants = JSON.parse(localStorage.getItem(tenantKey) || 'null') || [
  { id: 'sunday-goods', name: 'Sunday Goods', handle: 'sunday-goods', products: starterProducts, messages: [] },
  { id: 'little-studio', name: 'Little Studio', handle: 'little-studio', products: [], messages: [] }
];
let activeTenantId = localStorage.getItem(activeKey) || tenants[0].id;
let tenant = tenants.find(item => item.id === activeTenantId) || tenants[0];
let pendingImage = '';
let mediaStream = null;
let recorder = null;
let recordingChunks = [];
let recordingUrl = '';
let toastTimer;

function save() {
  try { localStorage.setItem(tenantKey, JSON.stringify(tenants)); localStorage.setItem(activeKey, tenant.id); }
  catch { notify('Storage is full. Try a smaller product photo.'); }
}
function slugify(value) { return value.toLowerCase().trim().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'my-store'; }
function notify(message) {
  const toast = $('#toast'); toast.textContent = message; toast.classList.add('show');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => toast.classList.remove('show'), 2500);
}
function safe(value) { const el = document.createElement('span'); el.textContent = value ?? ''; return el.innerHTML; }
function setTenant(next) { tenant = next; activeTenantId = next.id; save(); render(); }
function render() {
  $('#store-name').textContent = tenant.name; $('#store-handle').textContent = `${tenant.handle}.marketday`;
  $('.store-avatar').textContent = tenant.name.slice(0, 1).toUpperCase();
  $('#preview-store-name').textContent = tenant.name;
  $('#product-count').textContent = tenant.products.length;
  $('#catalog-count').textContent = `${tenant.products.length} ${tenant.products.length === 1 ? 'product' : 'products'}`;
  $('#storefront-product-count').textContent = `${tenant.products.length} ${tenant.products.length === 1 ? 'piece' : 'pieces'}`;
  renderProducts($('#overview-products'), tenant.products.slice(0, 4));
  renderProducts($('#catalog-products'), tenant.products, $('#product-search').value);
  renderProducts($('#storefront-products'), tenant.products);
  $('#sales-value').textContent = '$0.00'; $('#orders-value').textContent = '0';
}
function renderProducts(container, products, filter = '') {
  const matches = products.filter(p => `${p.name} ${p.category}`.toLowerCase().includes(filter.toLowerCase()));
  container.innerHTML = matches.length ? matches.map(p => `
    <article class="product-card"><div class="product-image">${p.image ? `<img src="${p.image}" alt="${safe(p.name)}" />` : `<div class="product-art art-${safe(p.art || 'tote')}"><span class="art-object"></span></div>`}</div>
      <div class="product-details"><div class="product-name" title="${safe(p.name)}">${safe(p.name)}</div><div class="product-category">${safe(p.category)}</div><div class="product-price">$${Number(p.price).toFixed(2)}</div></div></article>`).join('') : `<div class="empty-products"><b>${filter ? 'No products match that search.' : 'Your shop is ready for its first product.'}</b>${filter ? 'Try another name or category.' : 'Add something you love to sell.'}</div>`;
}
function showView(name) {
  $$('.view').forEach(view => view.classList.toggle('active', view.id === `${name}-view`));
  $$('.nav-item').forEach(item => item.classList.toggle('active', item.dataset.view === name));
  const labels = { overview: 'Overview', products: 'Products', messages: 'Messages', store: 'My storefront' };
  $('#crumb-title').textContent = labels[name] || name;
}
function choosePhoto(file) {
  if (!file) return;
  if (!file.type.startsWith('image/')) { notify('Choose an image file.'); return; }
  const reader = new FileReader();
  reader.onload = () => {
    const image = new Image(); image.onload = () => {
      const scale = Math.min(1, 1100 / Math.max(image.width, image.height));
      const canvas = document.createElement('canvas'); canvas.width = Math.round(image.width * scale); canvas.height = Math.round(image.height * scale);
      canvas.getContext('2d').drawImage(image, 0, 0, canvas.width, canvas.height);
      pendingImage = canvas.toDataURL('image/jpeg', .78);
      $('#image-preview').innerHTML = `<img src="${pendingImage}" alt="Selected product preview" />`;
    };
    image.src = reader.result;
  };
  reader.readAsDataURL(file);
}
function showCall(type) {
  const dialog = $('#call-dialog'); $('#call-title').textContent = type === 'video' ? 'Video call' : 'Audio call';
  $('#local-video').classList.remove('show'); $('#call-placeholder').style.display = 'grid';
  $('#call-status').textContent = 'Ready to connect'; $('#recording-note').textContent = '';
  $('#record-call').disabled = true; $('#record-call').classList.remove('recording'); $('#record-call span').textContent = 'Start recording';
  dialog.dataset.type = type; dialog.showModal();
}
async function joinCall() {
  if (mediaStream) return;
  const videoCall = $('#call-dialog').dataset.type === 'video';
  try {
    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true, video: videoCall ? { facingMode: 'user' } : false });
    const video = $('#local-video'); video.srcObject = mediaStream;
    if (videoCall) video.classList.add('show');
    $('#call-placeholder').style.display = 'none';
    $('#call-status').textContent = videoCall ? 'Camera and microphone on · local preview' : 'Microphone on · local preview';
    $('#record-call').disabled = false;
    notify('Your device is ready. This demo does not connect another caller yet.');
  } catch (error) {
    $('#call-status').textContent = error.name === 'NotAllowedError' ? 'Permission was not granted' : 'Could not start device';
    notify(error.name === 'NotAllowedError' ? 'Allow camera or microphone access in your browser to join.' : 'This browser could not start the requested device.');
  }
}
function stopRecording(download = true) {
  if (!recorder || recorder.state === 'inactive') return;
  recorder.onstop = () => {
    if (recordingUrl) URL.revokeObjectURL(recordingUrl);
    const blob = new Blob(recordingChunks, { type: recorder.mimeType || 'video/webm' });
    recordingUrl = URL.createObjectURL(blob);
    if (download && blob.size) {
      const link = document.createElement('a'); link.href = recordingUrl;
      link.download = `marketday-call-${new Date().toISOString().replace(/[:.]/g, '-')}.webm`;
      link.click(); $('#recording-note').textContent = 'Recording downloaded to this device. Please handle it with the participants’ consent.';
    }
    recordingChunks = []; $('#record-call').classList.remove('recording'); $('#record-call span').textContent = 'Start recording';
  };
  recorder.stop();
}
function closeCall() {
  if (recorder?.state === 'recording') stopRecording(true);
  mediaStream?.getTracks().forEach(track => track.stop()); mediaStream = null;
  $('#local-video').srcObject = null;
  if (recordingUrl) { URL.revokeObjectURL(recordingUrl); recordingUrl = ''; }
}

$$('.nav-item').forEach(item => item.addEventListener('click', () => showView(item.dataset.view)));
$$('[data-nav]').forEach(item => item.addEventListener('click', () => showView(item.dataset.nav)));
$('#inbox-btn').addEventListener('click', () => showView('messages'));
$('#store-switcher').addEventListener('click', () => {
  if (tenants.length < 2) { notify('Add another shop from the store switcher soon.'); return; }
  const current = tenants.indexOf(tenant); setTenant(tenants[(current + 1) % tenants.length]);
  notify(`Switched to ${tenant.name}`);
});
function openProduct() { pendingImage = ''; $('#product-form').reset(); $('#image-preview').innerHTML = '<span>Image preview</span>'; $('#product-dialog').showModal(); }
$('#add-product-open').addEventListener('click', openProduct); $('#products-add').addEventListener('click', openProduct); $('#store-add').addEventListener('click', openProduct);
$$('[data-open-add]').forEach(btn => btn.addEventListener('click', openProduct));
$$('[data-close]').forEach(btn => btn.addEventListener('click', () => $(`#${btn.dataset.close}`).close()));
$('#photo-file').addEventListener('change', event => choosePhoto(event.target.files[0]));
$('#photo-camera').addEventListener('change', event => choosePhoto(event.target.files[0]));
$('#product-form').addEventListener('submit', event => {
  event.preventDefault(); const data = new FormData(event.currentTarget);
  tenant.products.unshift({ id: crypto.randomUUID?.() || String(Date.now()), name: data.get('name').trim(), price: Number(data.get('price')), category: data.get('category'), description: data.get('description').trim(), art: 'tote', ...(pendingImage && { image: pendingImage }) });
  save(); render(); $('#product-dialog').close(); notify('Product added to your storefront.');
});
$('#product-search').addEventListener('input', () => renderProducts($('#catalog-products'), tenant.products, $('#product-search').value));
$('#visit-store').addEventListener('click', () => showView('store')); $('#shop-products').addEventListener('click', () => $('#storefront-products').scrollIntoView({ behavior: 'smooth' }));
$('#copy-url').addEventListener('click', async () => { try { await navigator.clipboard.writeText(`https://${tenant.handle}.marketday.store`); notify('Store link copied.'); } catch { notify(`${tenant.handle}.marketday.store`); } });
$('#storefront-products').addEventListener('click', event => { if (event.target.closest('.product-card')) notify('Checkout will be added in the next MVP phase.'); });
$('#help-btn').addEventListener('click', () => notify('Help center is coming soon.'));
$('#edit-story').addEventListener('click', () => notify('Store story editing is coming soon.'));

function appendMessage(text, image = '') {
  const log = $('#chat-log'); const bubble = document.createElement('div'); bubble.className = 'bubble seller';
  if (image) { const img = document.createElement('img'); img.src = image; img.alt = 'Photo attachment'; img.style.cssText = 'display:block;max-width:180px;max-height:130px;border-radius:5px'; bubble.append(img); }
  if (text) bubble.append(document.createTextNode(text));
  log.append(bubble); const time = document.createElement('small'); time.className = 'message-time right'; time.textContent = `${new Date().toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })} · Sent`; log.append(time); log.scrollTop = log.scrollHeight;
}
function sendMessage() { const input = $('#message-input'); const value = input.value.trim(); if (!value) return; appendMessage(value); tenant.messages.push({ text: value, at: Date.now() }); save(); input.value = ''; }
$('#send-message').addEventListener('click', sendMessage); $('#message-input').addEventListener('keydown', event => { if (event.key === 'Enter') sendMessage(); });
$('#attach-photo').addEventListener('click', () => $('#chat-photo').click());
$('#chat-photo').addEventListener('change', event => { if (!event.target.files[0]) return; const reader = new FileReader(); reader.onload = () => appendMessage('', reader.result); reader.readAsDataURL(event.target.files[0]); event.target.value = ''; });
$('#chat-video').addEventListener('click', () => showCall('video')); $('#chat-audio').addEventListener('click', () => showCall('audio'));
$('#call-dialog').addEventListener('click', event => { if (event.target === event.currentTarget) { closeCall(); event.currentTarget.close(); } });
$('#call-dialog').addEventListener('cancel', closeCall); $('#close-call').addEventListener('click', () => { closeCall(); $('#call-dialog').close(); });
$('#call-placeholder').addEventListener('click', joinCall);
$('#call-stage').addEventListener('click', event => { if (event.target.id !== 'local-video' && !mediaStream) joinCall(); });
$('#toggle-mic').addEventListener('click', () => { const track = mediaStream?.getAudioTracks()[0]; if (!track) return joinCall(); track.enabled = !track.enabled; $('#toggle-mic').classList.toggle('off', !track.enabled); notify(track.enabled ? 'Microphone on.' : 'Microphone muted.'); });
$('#toggle-camera').addEventListener('click', () => { const track = mediaStream?.getVideoTracks()[0]; if (!track) return joinCall(); track.enabled = !track.enabled; $('#toggle-camera').classList.toggle('off', !track.enabled); notify(track.enabled ? 'Camera on.' : 'Camera off.'); });
$('#record-call').addEventListener('click', () => {
  if (!mediaStream) return joinCall();
  if (recorder?.state === 'recording') { stopRecording(true); return; }
  if (!window.MediaRecorder) { notify('Call recording is not supported in this browser.'); return; }
  try {
    const mimeType = ['video/webm;codecs=vp9,opus', 'video/webm;codecs=vp8,opus', 'video/webm'].find(type => MediaRecorder.isTypeSupported(type));
    recorder = new MediaRecorder(mediaStream, mimeType ? { mimeType } : undefined); recordingChunks = [];
    recorder.ondataavailable = event => { if (event.data.size) recordingChunks.push(event.data); };
    recorder.start(500); $('#record-call').classList.add('recording'); $('#record-call span').textContent = 'Stop recording';
    $('#recording-note').textContent = 'Recording is on. Make sure everyone on the call has agreed.';
  } catch { notify('The browser could not start recording.'); }
});
$('#end-call').addEventListener('click', () => { closeCall(); $('#call-dialog').close(); notify('Call ended.'); });

render();

// Platform operator console. Every view here is served by /admin/* and logged server-side.
const $ = selector => document.querySelector(selector);
const API = window.API_BASE_URL || 'http://127.0.0.1:8000';
const TOKEN_KEY = 'marketday:admin-token';
let token = sessionStorage.getItem(TOKEN_KEY) || '';

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (token) headers.set('Authorization', `Bearer ${token}`);
  if (options.body) headers.set('Content-Type', 'application/json');
  let response;
  try { response = await fetch(`${API}${path}`, { ...options, headers }); }
  catch { throw new Error('Could not reach the API.'); }
  const data = response.status === 204 ? null : await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = data && data.detail;
    throw new Error(Array.isArray(detail) ? (detail[0] && detail[0].msg) || 'Check the form.' : detail || 'Something went wrong.');
  }
  return data;
}

function fail(error) { const box = $('#error'); box.textContent = error.message || String(error); box.hidden = false; }
function clearError() { $('#error').hidden = true; }
const run = handler => () => { clearError(); Promise.resolve().then(handler).catch(fail); };

// Built with textContent throughout: tenant-supplied names and report text never become markup.
function element(tag, text, attrs = {}) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  return node;
}

function table(columns, rows, cells) {
  if (!rows.length) return element('p', 'Nothing to show.', { class: 'muted' });
  const node = document.createElement('table');
  const head = node.insertRow();
  columns.forEach(column => head.appendChild(element('th', column)));
  rows.forEach(row => {
    const tr = node.insertRow();
    cells(row).forEach(value => {
      const td = tr.insertCell();
      if (value instanceof Node) td.appendChild(value); else td.textContent = value === null || value === undefined ? '' : String(value);
    });
  });
  return node;
}

function flag(on, onLabel, offLabel) {
  return element('span', on ? onLabel : offLabel, { class: on ? 'tag off' : 'tag' });
}

function fill(target, ...nodes) {
  const box = $(target);
  box.replaceChildren(...nodes);
  return box;
}

function button(label, className, onClick) {
  const node = element('button', label, { class: className });
  node.addEventListener('click', run(onClick));
  return node;
}

function showSignedIn(email) {
  $('#who').textContent = email;
  $('#sign-in').hidden = true;
  $('#console').hidden = false;
  $('#sign-out').hidden = false;
}

async function signIn() {
  const result = await api('/auth/login', { method: 'POST', body: JSON.stringify({ email: $('#email').value.trim(), password: $('#password').value }) });
  token = result.token;
  $('#password').value = '';
  try { await api('/admin/diagnostics'); }  // 404 here means the account is not a platform operator
  catch (error) { token = ''; throw error; }
  sessionStorage.setItem(TOKEN_KEY, token);
  showSignedIn(result.user.email);
  await Promise.all([loadReports(), loadDiagnostics()]);
}

function signOut() {
  token = '';
  sessionStorage.removeItem(TOKEN_KEY);
  location.reload();
}

async function search() {
  const query = $('#query').value.trim();
  if (query.length < 2) throw new Error('Type at least two characters.');
  const found = await api(`/admin/search?q=${encodeURIComponent(query)}`);
  fill('#results',
    element('h3', 'Stores'),
    table(['Store', 'Slug', 'Owner', 'Domain', 'State', ''], found.stores, store => [
      store.name, store.slug, store.owner_email, store.custom_domain || '—',
      flag(store.suspended, 'suspended', 'active'),
      button('Open', 'ghost', () => loadStore(store.slug)),
    ]),
    element('h3', 'Accounts'),
    table(['Email', 'Verified', 'State', ''], found.accounts, account => [
      account.email, account.email_verified ? 'yes' : 'no', flag(account.suspended, 'suspended', 'active'),
      button(account.suspended ? 'Reactivate' : 'Suspend', account.suspended ? 'ghost' : 'danger',
        () => setSuspension(`/admin/accounts/${account.id}/suspension`, !account.suspended, `account ${account.email}`)),
    ]),
    element('h3', 'Orders'),
    table(['Order', 'Store', 'Status', 'Payment', 'Total', 'Buyer', 'Placed'], found.orders, order => [
      order.order_number, order.store_slug, order.status, order.payment_status,
      `${order.total} ${order.currency}`, order.buyer_email, order.created_at.slice(0, 16).replace('T', ' '),
    ]));
}

// Opens a form dialog and resolves to true when it was submitted, false when it was cancelled or dismissed with Escape.
function ask(selector) {
  const dialog = $(selector);
  dialog.returnValue = '';
  dialog.querySelector('[data-cancel]').onclick = () => dialog.close();
  return new Promise(resolve => {
    dialog.addEventListener('close', () => resolve(dialog.returnValue === 'ok'), { once: true });
    dialog.showModal();
  });
}

// Re-authentication: the operator re-enters their own password for every suspend/reactivate.
async function setSuspension(path, suspended, label) {
  const action = suspended ? 'Suspend' : 'Reactivate', reasonInput = $('#suspension-reason'), passwordInput = $('#suspension-password');
  $('#suspension-title').textContent = `${action} ${label}`;
  $('#suspension-submit').textContent = action;
  $('#suspension-submit').className = suspended ? 'danger' : '';
  $('#suspension-reason-field').hidden = !suspended;
  reasonInput.required = suspended;
  reasonInput.value = passwordInput.value = '';
  const confirmed = await ask('#suspension-dialog');
  const reason = reasonInput.value.trim(), password = passwordInput.value;
  passwordInput.value = ''; // never left in the page
  if (!confirmed) return;
  await api(path, { method: 'POST', body: JSON.stringify({ suspended, reason, password }) });
  await Promise.all([$('#query').value.trim().length < 2 ? null : search(), loadDiagnostics()]);
}

async function loadStore(slug) {
  const store = await api(`/admin/stores/${encodeURIComponent(slug)}`);
  const counts = store.counts;
  fill('#store-detail',
    element('h3', `${store.name} (${store.slug})`),
    table(['Owner', 'Domain', 'Verified', 'Products', 'Orders', 'Accounts', 'Open reports', 'Failed emails', 'State'], [store], row => [
      row.owner_email, row.custom_domain || '—', row.domain_verified ? 'yes' : 'no',
      counts.products, counts.orders, counts.customers, counts.open_reports, row.failed_emails,
      flag(row.suspended, `suspended: ${row.suspension_reason}`, 'active'),
    ]),
    element('h4', 'Team'),
    table(['Email', 'Role'], store.team, member => [member.email, member.role]),
    button(store.suspended ? 'Reactivate store' : 'Suspend store', store.suspended ? 'ghost' : 'danger',
      async () => { await setSuspension(`/admin/stores/${store.slug}/suspension`, !store.suspended, `store ${store.slug}`); await loadStore(store.slug); }));
}

async function loadReports() {
  const reports = await api(`/admin/reports?status=${encodeURIComponent($('#report-status').value)}`);
  fill('#reports', table(['Store', 'Product', 'Reason', 'Details', 'Reporter', 'Status', 'Resolution', ''], reports, report => [
    report.store_slug, report.product_id || '—', report.reason, report.details, report.reporter_email || '—',
    report.status, report.resolution || '—',
    button(report.status === 'open' ? 'Resolve' : 'Update', 'ghost', () => resolveReport(report)),
  ]));
}

async function resolveReport(report) {
  const statusInput = $('#report-new-status'), resolutionInput = $('#report-resolution');
  const needResolution = () => { resolutionInput.required = statusInput.value !== 'reviewing'; };
  statusInput.value = 'resolved';
  statusInput.onchange = needResolution;
  resolutionInput.value = report.resolution || '';
  needResolution();
  if (!await ask('#report-dialog')) return;
  const status = statusInput.value, resolution = resolutionInput.value.trim();
  await api(`/admin/reports/${report.id}`, { method: 'PATCH', body: JSON.stringify({ status, resolution }) });
  await Promise.all([loadReports(), loadDiagnostics()]);
}

async function loadDiagnostics() {
  const data = await api('/admin/diagnostics');
  const age = data.email_oldest_pending_minutes;
  const totals = [['Background worker', data.worker], ['Worker last seen (UTC)', data.worker_seen_at ? data.worker_seen_at.slice(0, 19).replace('T', ' ') : 'never'],
    ['Pending emails', data.email_pending], ['Oldest pending email', age === null ? '—' : `${age} min`], ['Failed emails', data.email_failed], ['Stuck pending emails', data.email_stuck_pending],
    ['Open reports', data.open_reports], ['Suspended stores', data.suspended_stores], ['Suspended accounts', data.suspended_accounts]];
  fill('#diagnostics',
    table(['Signal', 'Value'], totals, row => row),
    element('h4', 'Domains awaiting verification'),
    table(['Store', 'Domain'], data.unverified_domains, row => [row.slug, row.custom_domain]),
    element('h4', 'Recent delivery failures'),
    table(['Store', 'Subject', 'Recipient', 'Attempts', 'Last error'], data.recent_failures, row =>
      [row.store_slug || '—', row.subject, row.recipient, row.attempts, row.last_error]));
}

async function loadAudit() {
  const logs = await api('/admin/audit-logs');
  fill('#audit', table(['When', 'Operator', 'Action', 'Target'], logs, row =>
    [row.created_at.slice(0, 19).replace('T', ' '), row.actor_email, row.action, `${row.resource_type} ${row.resource_id}`]));
}

$('#sign-in-button').addEventListener('click', run(signIn));
$('#password').addEventListener('keydown', event => { if (event.key === 'Enter') run(signIn)(); });
$('#sign-out').addEventListener('click', signOut);
$('#search-button').addEventListener('click', run(search));
$('#query').addEventListener('keydown', event => { if (event.key === 'Enter') run(search)(); });
$('#reports-button').addEventListener('click', run(loadReports));
$('#report-status').addEventListener('change', run(loadReports));
$('#diagnostics-button').addEventListener('click', run(loadDiagnostics));
$('#audit-button').addEventListener('click', run(loadAudit));

if (token) {
  api('/auth/me').then(user => { showSignedIn(user.email); return Promise.all([loadReports(), loadDiagnostics()]); })
    .catch(() => { token = ''; sessionStorage.removeItem(TOKEN_KEY); });
}

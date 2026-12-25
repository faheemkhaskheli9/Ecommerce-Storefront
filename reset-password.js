// A separate file because the site's content security policy blocks inline scripts.
// The token travels in the fragment, which browsers never send to a server; links mailed earlier carry it in the query.
const resetToken = () => new URLSearchParams(location.hash.slice(1)).get('token') || new URLSearchParams(location.search).get('token');
const form = document.querySelector('#reset-form');
const message = document.querySelector('#reset-message');
form.addEventListener('submit', async event => {
  event.preventDefault();
  message.textContent = '';
  const data = new FormData(form);
  const password = data.get('password');
  if (password !== data.get('confirm')) { message.textContent = 'Passwords do not match.'; return; }
  const button = form.querySelector('button');
  button.disabled = true;
  try {
    const response = await fetch(`${window.API_BASE_URL}/auth/password-reset/confirm`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: resetToken(), new_password: password })
    });
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error((typeof body.detail === 'string' && body.detail) || 'This link is invalid or expired. Request a new one.');
    }
    form.hidden = true;
    history.replaceState({}, '', location.pathname);
    message.textContent = 'Password updated. You can now sign in with your new password.';
  } catch (error) { message.textContent = error.message; button.disabled = false; }
});

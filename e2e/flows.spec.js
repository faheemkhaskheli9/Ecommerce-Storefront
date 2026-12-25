const { test, expect } = require('playwright/test');

const API = 'http://127.0.0.1:8000', PASSWORD = 'correct-horse-30';
const buyer = { name: 'Ada Buyer', email: 'ada@example.com', phone: '555-0100' };

async function call(request, path, { data, token, method = 'POST' } = {}) {
  const response = await request.fetch(API + path, { method, data, headers: token ? { Authorization: `Bearer ${token}` } : {} });
  expect(response.ok(), `${method} ${path}: ${response.status()} ${await response.text()}`).toBeTruthy();
  return response.json();
}

async function openShop(request, slug, products) {
  const { token } = await call(request, '/auth/register', { data: { email: `${slug}@example.com`, password: PASSWORD } });
  await call(request, '/stores', { token, data: { name: 'Corner Shop', slug, description: 'Everyday goods.' } });
  for (const product of products) await call(request, `/stores/${slug}/products`, { token, data: { description: 'Well made.', inventory: 9, ...product } });
  return token;
}

const card = (page, name) => page.locator('.product-card', { hasText: name });

// Fills in and sends the checkout form of the open bag, and returns the order number.
async function checkOut(page) {
  await page.click('#bag-open');
  const form = page.locator('#checkout-form');
  await form.locator('[name=buyer_name]').fill(buyer.name);
  await form.locator('[name=buyer_email]').fill(buyer.email);
  await form.locator('[name=buyer_phone]').fill(buyer.phone);
  await form.locator('[name=delivery_address]').fill('1 Long Street, Townsville');
  await form.locator('button[type=submit]').click();
  await expect(page.locator('#confirmation-dialog')).toBeVisible();
  const [, number] = (await page.textContent('#confirmation-message')).match(/Order (\S+)/);
  await page.click('#confirmation-close');
  return number;
}

async function track(page, number) {
  const form = page.locator('#tracking-form');
  await form.locator('[name=order_number]').fill(number);
  await form.locator('[name=email]').fill(buyer.email);
  await form.locator('[name=phone]').fill(buyer.phone);
  await form.locator('button[type=submit]').click();
  await expect(page.locator('#tracking-result')).toContainText(number);
}

test.beforeEach(({ page }) => {
  page.on('dialog', dialog => dialog.accept());
  page.on('pageerror', error => { throw error; });
});

test('a buyer finds a product, orders it and tracks the order', async ({ page, request }) => {
  await openShop(request, 'buyer-flow', [
    { name: 'Blue mug', price: 5, category: 'Kitchen' },
    { name: 'Green mug', price: 25, category: 'Kitchen' },
    { name: 'Desk lamp', price: 40, category: 'Home' },
  ]);
  await page.goto('/store.html?slug=buyer-flow');
  await expect(page.locator('.product-card')).toHaveCount(3);
  await page.fill('#shop-search', 'mug');
  await expect(page.locator('.product-card')).toHaveCount(2);
  await page.fill('#shop-max-price', '10');
  await expect(page.locator('.product-card')).toHaveCount(1);
  await page.fill('#shop-search', '');
  await page.fill('#shop-max-price', '');
  await page.selectOption('#shop-category', 'Home');
  await expect(page.locator('.product-card')).toHaveCount(1);
  await expect(card(page, 'Desk lamp')).toBeVisible();
  await card(page, 'Desk lamp').locator('[data-add]').click();
  await expect(page.locator('#bag-count')).toHaveText('1');

  await track(page, await checkOut(page));
  await expect(page.locator('#tracking-result')).toContainText('$40.00');
  await expect(page.locator('#bag-count')).toHaveText('0');
});

test('a merchant opens a shop, adds a product and handles an order', async ({ page, browser }) => {
  await page.goto('/index.html');
  await page.click('#auth-toggle');
  await page.fill('#auth-form [name=email]', 'merchant-flow@example.com');
  await page.fill('#auth-form [name=password]', PASSWORD);
  await page.click('#auth-submit');
  await page.fill('#store-form [name=name]', 'Merchant Shop');
  await page.fill('#store-form [name=slug]', 'merchant-flow');
  await page.fill('#store-form [name=description]', 'Opened from the dashboard.');
  await page.click('#store-form button[type=submit]');

  await page.click('.nav-item[data-view=products]');
  await page.click('#products-add');
  const form = page.locator('#product-form');
  await expect(page.locator('#product-dialog-title')).toHaveText('Add a product');
  await expect(form.locator('[name=category]')).toHaveValue('Other');
  await form.locator('[name=name]').fill('Oak shelf');
  await form.locator('[name=price]').fill('60');
  await form.locator('[name=inventory]').fill('3');
  await form.locator('[name=description]').fill('Solid oak.');
  await form.locator('button[type=submit]').click();
  await expect(page.locator('#catalog-products')).toContainText('Oak shelf');

  const shopper = await (await browser.newContext()).newPage();
  await shopper.goto('/store.html?slug=merchant-flow');
  await card(shopper, 'Oak shelf').locator('[data-add]').click();
  const number = await checkOut(shopper);

  await page.click('.nav-item[data-view=orders]');
  await page.click('#refresh-orders');
  const row = page.locator('#orders-list .order-row', { hasText: number });
  await expect(row).toContainText(buyer.name);
  await row.locator('select[data-order-number]').selectOption('confirmed');
  await expect(page.locator('#toast')).toContainText(/status updated|confirmed/i);
  await track(shopper, number);
  await expect(shopper.locator('#tracking-result')).toContainText(/confirmed/i);
});

test('a buyer cancels an order and its stock comes back', async ({ page, request }) => {
  await openShop(request, 'cancel-flow', [{ name: 'Last vase', price: 30, category: 'Home', inventory: 1 }]);
  await page.goto('/store.html?slug=cancel-flow');
  await card(page, 'Last vase').locator('[data-add]').click();
  const number = await checkOut(page);
  await page.reload();
  await expect(card(page, 'Last vase').locator('[data-add]')).toBeDisabled();

  await track(page, number);
  await page.locator('.cancel-form [name=reason]').fill('Ordered by mistake');
  await page.locator('.cancel-form button').click();
  await expect(page.locator('#tracking-result')).toContainText('has been cancelled');
  await page.reload();
  await expect(card(page, 'Last vase').locator('[data-add]')).toBeEnabled();
  await track(page, number);
  await expect(page.locator('#tracking-result')).toContainText(/cancelled/i);
});

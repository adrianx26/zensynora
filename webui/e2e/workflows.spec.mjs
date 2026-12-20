import { expect, test } from '@playwright/test';

const channel = { id: 'general', name: 'general', kind: 'channel', members: ['default'], reply_mode: 'lead' };

test('chat, admin unlock and update confirmation use the expected contracts', async ({ page }) => {
  const updates = [], sent = [];
  page.on('pageerror', error => console.error(error));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    return url.hostname === '127.0.0.1' ? route.continue() : route.abort();
  });
  await page.route('**/api/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    let body = {};
    let status = 200;
    if (path === '/api/agents') body = { agents: [] };
    else if (path === '/api/channels') body = { channels: [channel] };
    else if (path === '/api/channels/general/messages') body = { channel, messages: [] };
    else if (path === '/api/ws-ticket') body = { ticket: 'smoke-ticket' };
    else if (path === '/api/system/health') body = { knowledge: { ok: true }, channels: {}, tools: 0 };
    else if (path === '/api/medic/proposals') body = { proposals: [] };
    else if (path === '/api/rules') body = { pending: 0 };
    else if (path === '/api/settings') {
      if (request.headers()['x-api-key'] !== 'smoke-key') {
        status = 403;
        body = { detail: 'Admin key required' };
      } else {
        body = { config: {}, secrets_set: [], secret_paths: [], providers: [], config_file: 'config.json', config_file_exists: true };
      }
    } else if (path === '/api/update/status') {
      body = { managed: true, running_version: '1.0', installed_version: '1.0', latest_version: '1.1',
        update_available: true, update_running: false, releases: ['old', 'current'], history: [] };
    } else if (path === '/api/update/start') {
      updates.push({ headers: request.headers(), body: request.postDataJSON() });
    }
    await route.fulfill({ status, json: body });
  });
  await page.routeWebSocket('**/ws/channels/**', ws => {
    ws.onMessage(message => {
      const event = JSON.parse(String(message));
      sent.push(event);
      if (event.type === 'message') {
        ws.send(JSON.stringify({ type: 'message', message: { id: 1, channel_id: 'general',
          role: 'user', sender: 'you', text: event.text, meta: {}, created: Date.now() / 1000 } }));
      }
    });
    ws.send(JSON.stringify({ type: 'hello', channel, busy: false }));
  });
  await page.goto('/');
  const message = page.getByPlaceholder(/Message #general/);
  await message.fill('Hello smoke');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => sent).toContainEqual({ type: 'message', text: 'Hello smoke' });
  await expect(page.getByText('Hello smoke')).toBeVisible();

  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Admin key required' })).toBeVisible();
  await page.getByPlaceholder('Admin API key').fill('smoke-key');
  await page.getByPlaceholder('Admin API key').press('Enter');
  await expect(page.getByRole('heading', { name: 'Admin key required' })).toHaveCount(0);

  await page.getByRole('button', { name: 'Updates', exact: true }).click();
  await expect(page.getByText('Version 1.1 is available.')).toBeVisible();
  page.once('dialog', dialog => dialog.accept());
  await page.getByRole('button', { name: 'Update to 1.1' }).click();
  await expect.poll(() => updates.length).toBe(1);
  expect(updates[0].headers['x-api-key']).toBe('smoke-key');
  expect(updates[0].body).toMatchObject({ ref: 'main', force: false, app_backup: 'full' });
});

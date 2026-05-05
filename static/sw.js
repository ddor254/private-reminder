// Service worker:
//   • caches static assets (so the PWA installable + offline-shell)
//   • handles 'push' events → shows native OS notification
//   • handles 'notificationclick' → focuses or opens the PWA window

const CACHE = 'reminders-v9';
const SW_VERSION = 'v9';
const STATIC_ASSETS = [
  '/static/manifest.webmanifest',
  '/static/icon-180.png',
  '/static/icon-192.png',
  '/static/icon-512.png',
  '/static/favicon.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE).then((c) => c.addAll(STATIC_ASSETS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  const url = new URL(req.url);

  // Only cache same-origin static assets. Everything else (HTML, API) hits network.
  if (req.method !== 'GET' || !url.pathname.startsWith('/static/')) return;

  event.respondWith(
    caches.match(req).then((hit) => {
      if (hit) return hit;
      return fetch(req).then((res) => {
        if (res.ok) {
          const clone = res.clone();
          caches.open(CACHE).then((c) => c.put(req, clone));
        }
        return res;
      });
    })
  );
});

// ---------- Web Push ----------
self.addEventListener('push', (event) => {
  let data = { title: '🔔 תזכורת', body: '' };
  if (event.data) {
    try { data = Object.assign(data, event.data.json()); }
    catch (_) { data.body = event.data.text(); }
  }
  // Use a unique tag per reminder so multiple notifications don't collapse
  // into one (which would lose the snooze/done buttons of earlier ones).
  const tag = data.reminder_id ? `reminder-${data.reminder_id}` : 'reminder';
  // Single action button only. Samsung Chrome has a bug where with 2 action
  // buttons, both fire the LAST action ID regardless of which was tapped.
  // Snooze is the more useful one from a notification — "done" is one tap
  // away in the app (open by tapping the notification body, then ✓).
  const actions = data.reminder_id ? [
    { action: 'snooze', title: '⏰ דחה 5 דקות' },
  ] : [];
  const options = {
    body: data.body || '',
    icon: '/static/icon-192.png',
    badge: '/static/icon-192.png',
    vibrate: [200, 100, 200],
    dir: 'rtl',
    lang: 'he',
    tag,
    renotify: true,
    requireInteraction: false,
    actions,
    data: { url: '/', reminder_id: data.reminder_id || null },
  };
  event.waitUntil(self.registration.showNotification(data.title, options));
});

self.addEventListener('notificationclick', (event) => {
  const action = event.action;
  const data = event.notification.data || {};
  const reminderId = data.reminder_id;
  console.log('[sw] notificationclick action=', JSON.stringify(action),
              'reminder_id=', reminderId);
  event.notification.close();

  // Helper: only show a notification on FAILURE. Success is silent — the user
  // already tapped the action knowing what it would do.
  const finish = (kind, resp, err) => {
    if (resp && resp.ok && !err) return;  // success → no extra notification
    const body = err
      ? `${kind}: שגיאת רשת — ${err.message || err}`
      : `${kind}: HTTP ${resp ? resp.status : 'unknown'}`;
    return self.registration.showNotification('שגיאה', {
      body,
      icon: '/static/icon-192.png',
      badge: '/static/icon-192.png',
      tag: `${kind}-error-${reminderId}-${Date.now()}`,
      dir: 'rtl', lang: 'he',
      requireInteraction: true,
    });
  };

  // ---- Action buttons ----
  if (action === 'snooze' && reminderId) {
    event.waitUntil(
      fetch(`/api/reminders/${reminderId}/snooze?minutes=5`, {
        method: 'POST',
        credentials: 'include',
      })
        .then(resp => finish('snooze', resp))
        .catch(err => finish('snooze', null, err))
    );
    return;
  }

  if (action === 'done' && reminderId) {
    event.waitUntil(
      fetch(`/api/reminders/${reminderId}`, {
        method: 'DELETE',
        credentials: 'include',
      })
        .then(resp => finish('done', resp))
        .catch(err => finish('done', null, err))
    );
    return;
  }

  // ---- Body click → focus or open the PWA ----
  const targetUrl = data.url || '/';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((winClients) => {
      for (const client of winClients) {
        if ('focus' in client) {
          client.navigate(targetUrl).catch(() => {});
          return client.focus();
        }
      }
      if (self.clients.openWindow) return self.clients.openWindow(targetUrl);
    })
  );
});

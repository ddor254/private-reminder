# Hebrew Voice Reminders

Tap the mic on your phone, say a reminder in Hebrew, get it as a push notification or WhatsApp message at the right time.

```
🎤 phone  →  Whisper (he)  →  GPT-4o-mini (clean text + parse time + recipient)
                                      ↓
                              APScheduler (sqlite)
                                      ↓
                  ┌─────────────────────┼─────────────────────┐
              🔔 Web Push        💬 WhatsApp (bridge)    🎤 voice note (bridge)
```

## Channels

| Chip | Delivery | Cost | Setup |
|---|---|---|---|
| 🔔 התראה | Native Android/iOS push notification (PWA) | Free | One-time tap "Allow notifications" |
| 💬 WhatsApp | Local Node bridge → your WhatsApp Web session → recipient | Free | Scan QR once, session persists |
| 🎤 קולית | Hebrew TTS audio file → WhatsApp voice message via the same bridge | Free | macOS Carmit voice (or edge-tts fallback) |

No Twilio. No SMS gateways. No 24-hour message windows. Everything runs on your Mac.

## Prerequisites

- macOS with Python 3.10+ (`python3 --version`)
- Node.js (`brew install node`) — for the WhatsApp bridge
- An **OpenAI API key** — https://platform.openai.com/api-keys

## 1. Configure

```bash
cd ~/PROJECTS/reminder
cp .env.example .env
# open .env and fill in:
#   OPENAI_API_KEY
#   PHONE_DOR=+972XXXXXXXXX           ← your phone (E.164, drop leading 0)
#   PHONE_SHIMRIT=+972XXXXXXXXX       ← Shimrit's phone (or remove this line)
#   APP_PASSWORD=...                  ← if exposing publicly via ngrok
```

## 2. Run

You need three things running. Open three terminals:

```bash
# Terminal 1 — Flask app
cd ~/PROJECTS/reminder && ./run.sh

# Terminal 2 — WhatsApp bridge (scan the QR on first run)
~/PROJECTS/reminder/whatsapp-bridge/start.sh

# Terminal 3 — public tunnel (ngrok or your Cloudflare Tunnel)
ngrok http 5005
```

Then open the ngrok URL on your phone, log in (if APP_PASSWORD set), tap the 🔔 chip → Allow notifications, install the PWA from Chrome's menu, you're done.

> If a `.venv/` folder shipped inside this project (Linux artifact from when the project was generated), `run.sh` will detect it's wrong-arch and rebuild automatically. Or you can just `rm -rf .venv __pycache__` first.

It prints two URLs — one for the Mac, one for your phone (same WiFi).

```
   On this Mac:  https://localhost:5005
   On your phone (same WiFi):  https://192.168.1.42:5005
```

## 4. Open on your phone

1. Open the `https://192.168.x.x:5005` URL in Safari/Chrome on your phone.
2. **Important:** the browser warns *"Not Private"* — that's the self-signed cert. Tap **Advanced → visit anyway**. (Mic only works over HTTPS, that's why we self-sign.)
3. Tap the mic. Allow microphone access.
4. Say something like: *"תזכיר לי להתקשר לאמא של אביב ב-18:00"*.
5. Tap mic again to stop. You'll see the cleaned reminder + scheduled time.
6. At 18:00 the WhatsApp message arrives.

> Tip: tap the **בדיקת WhatsApp** button (top-right) once to verify the Twilio side is working before recording anything.

## How it understands time

The LLM gets the current time, your timezone, and the raw transcription, then returns ISO 8601. You can say:

- `ב-18:00` → today 18:00 (or tomorrow if it's already past)
- `מחר ב-9 בבוקר`
- `בעוד שעה וחצי`
- `ביום ראשון בערב`

If the time can't be parsed it'll show an error with the raw transcription so you can re-record.

## Persistence

Reminders are stored in `reminders.db` (SQLite). You can stop and restart the server — pending jobs survive.

## Channels: Push / WhatsApp / SMS / Voice call

### 🔔 Web Push notifications (recommended)

Native Android (and iOS-PWA) notification at the scheduled time. Free, no third-party service, no expiring sessions, no opt-in dance with WhatsApp.

**Setup (one-time per device):**

1. Open the app on your phone — install it as a PWA if you haven't (Chrome ⋮ → "Install app").
2. Tap the **🔔 התראה** chip above the mic.
3. Browser asks: *"Allow תזכורות to send notifications?"* — tap **Allow**.
4. Done. The chip stays selected and acts as your default channel.

**On iOS:** push is supported on iOS 16.4+ but **only inside an installed PWA** — you must Add to Home Screen first via Safari's Share menu, then open it from the home screen, then tap Allow.

**Each user (Dor / Shimrit) needs to register independently** — the subscription is tied to the device + the active user toggle. So if Shimrit installs the app on her phone, she taps the Shimrit toggle then the 🔔 chip; her device is now registered to receive Shimrit's reminders.

### 💬 WhatsApp via local bridge (whatsapp-web.js) — recommended

Free, no sandbox limits, no 24-hour message window. A small Node service in `whatsapp-bridge/` connects to WhatsApp Web on your behalf using a saved session — same as if you'd opened web.whatsapp.com on your Mac.

**Setup (one-time, ~3 minutes):**

1. **Install Node.js** if you don't have it: `brew install node`
2. **Start the bridge** in a third terminal:
   ```bash
   ~/PROJECTS/reminder/whatsapp-bridge/start.sh
   ```
   First run will `npm install` whatsapp-web.js (~30s) and then print a QR code.
3. **Scan the QR** with your phone: WhatsApp → Settings → Linked Devices → **Link a Device**.
4. The bridge prints `[wa-bridge] ✓ ready — logged in as +972…` once connected.
5. The session is saved under `whatsapp-bridge/session/`. Future restarts skip the QR.

While the bridge is running, the **💬 WhatsApp** chip in the app routes through it instead of Twilio. Server log shows:
```
[wa-bridge] sent: {'ok': True, 'id': '...'}
```

**Caveats:**
- The bridge must stay running (the Node process). If it dies, WhatsApp sends fail with a clear error message — push notifications keep working independently.
- WhatsApp Web sessions can expire after several weeks of inactivity — if so, just rerun `start.sh` and rescan the QR.
- Technically against WhatsApp's ToS but not enforced for personal-volume use (a few messages a day; risk is essentially zero).
- You can send to any phone in your contacts — no opt-in dance.
- **Sending to your own number** lands in WhatsApp's "Message Yourself" chat with no notification. Use 🔔 התראה (push) for self-reminders; use 💬 WhatsApp for sending to Shimrit (or anyone else).

### The reminder prefix

Every outgoing message is prepended with `REMINDER_PREFIX` (default `🔔 תזכורת: `). So saying *"קנה חלב"* becomes a WhatsApp / SMS that reads:

> 🔔 תזכורת: קנה חלב

Set `REMINDER_PREFIX=` (empty) in `.env` to disable.

### "I don't want to say 'remind me'"

You don't have to. Any phrase you speak — even one that doesn't sound like a reminder request — becomes the reminder body verbatim (with light cleanup). E.g. *"פגישה עם דני מחר ב-10"* schedules a reminder for tomorrow 10:00 with body *"פגישה עם דני"*.

### Hebrew voice notes (🎤 קולית chip)

Generates Hebrew TTS audio locally and sends it as a WhatsApp voice/audio message — same cost as a regular WhatsApp message, no Twilio Voice charges.

**Setup:**

1. **Install the Carmit voice** (preferred — true local TTS):
   *System Settings → Accessibility → Spoken Content → System Voice → Manage Voices → scroll to Hebrew → Carmit (Premium recommended) → Download.*
2. *(Optional fallback)* If Carmit isn't installed, the server falls back to **edge-tts** (free, cloud-based, very natural Hebrew). It's already in `requirements.txt` and gets installed by `./run.sh`.
3. The chip needs Twilio to be able to fetch the audio file. The server **auto-detects your running ngrok tunnel** by querying `http://localhost:4040`. If you're using something else (Cloudflare Tunnel, a fixed domain), set `PUBLIC_BASE_URL` in `.env`.

**How it works:** TTS file lives at `static/audio/{uuid}.m4a`, gets a public URL via your ngrok hostname, Twilio fetches it and forwards as a WhatsApp media message. Files older than 24h are auto-cleaned each time you record.

### Add to Google Calendar

Every scheduled reminder shows a **📅 ליומן** button (in the green panel right after recording, and on each pending row in the list). Tap it → Google Calendar opens in a new tab/app with the event title, date, and time pre-filled. Tap *Save* in Google Calendar — done. No OAuth, no setup, works for any Google account.

## Going public via ngrok (so it works on cellular too)

By default the app is only reachable from your home WiFi. If you want to use it from anywhere, expose it through an ngrok tunnel.

### One-time setup

1. **Install ngrok**
   ```bash
   brew install ngrok
   ```
2. **Sign up** (free) at https://dashboard.ngrok.com/signup and grab your authtoken from https://dashboard.ngrok.com/get-started/your-authtoken.
3. **Save the token**:
   ```bash
   ngrok config add-authtoken <YOUR_TOKEN>
   ```
4. **Set a password** in `.env` — *do not skip this*, the URL is public:
   ```
   APP_PASSWORD=something-only-you-know
   ```
5. **Switch the app to plain HTTP** in `.env` (ngrok handles the public TLS):
   ```
   HTTPS=0
   ```

### Each session

In one terminal:
```bash
cd ~/PROJECTS/reminder
./run.sh
```

In a second terminal:
```bash
ngrok http 5005
```

ngrok prints something like:
```
Forwarding   https://abcd-1234.ngrok-free.app -> http://localhost:5005
```

Open that `https://…ngrok-free.app` URL on your phone. You'll see the login screen, enter your `APP_PASSWORD`, and you're in. Bookmark it on your phone home screen.

### Caveats

- **Free-tier URL changes on every restart.** If that's annoying: the paid plan ($8/mo) gives you a fixed subdomain.
- **Mac must stay awake** (System Settings → Battery → "Prevent automatic sleeping when display is off").
- The first visit may show ngrok's interstitial "Visit Site" warning page — tap through, it's a one-time thing per browser.
- Your audio + reminders pass through ngrok's relay. For more privacy, consider Cloudflare Tunnel or a self-hosted VPN.

### Switching back to local-WiFi-only mode

```
HTTPS=1   # back on
```
…and stop ngrok. The app is once again only reachable from your home network.

## Install as an app on your phone (PWA)

The app ships with a manifest, icons, and a service worker. Once you open it over real HTTPS (i.e. via the ngrok URL), you can install it to your home screen and it'll launch in its own standalone window with no browser chrome — looks and feels like a native app.

### Android (Chrome)

1. Open the ngrok URL in Chrome.
2. Log in.
3. After a few seconds, a green **התקן** button appears top-right. Tap it. (If it doesn't show, open Chrome's menu ⋮ → **Install app** / **Add to Home screen** — same effect.)
4. Confirm the install dialog.
5. The app icon appears on your home screen. Tapping it opens a fullscreen window — no URL bar, no Chrome chrome. Mic still works.

### iOS (Safari)

1. Open the ngrok URL in **Safari** (not Chrome — Chrome on iOS uses Apple's WebKit but doesn't expose Add-to-Home-Screen well).
2. Log in.
3. Tap the **Share** button (square with arrow).
4. Scroll down → **Add to Home Screen** → **Add**.

### URL stability — important

The installed PWA bookmarks the *exact URL* it was installed from. If your ngrok URL changes (free-tier restart), the app icon will lead to a dead address. Options:

- Pay ngrok $8/mo for a fixed subdomain → icon works forever.
- Use Cloudflare Tunnel with your own domain (free, more setup).
- Use Tailscale Funnel for a free stable `*.ts.net` URL (requires Tailscale on phone).
- Or just remove + re-add the home-screen shortcut whenever you restart the tunnel (annoying but free).

## Adding it to your Mac as a launch-on-boot service (optional)

If you want it always running, drop this in `~/Library/LaunchAgents/com.you.reminders.plist`, edit the paths, then `launchctl load …`. Or just run `./run.sh` in a Terminal tab when you need it.

## File map

```
reminder-app/
├── server.py              # Flask + APScheduler + Whisper + GPT + Twilio
├── templates/index.html   # The mic page (Hebrew RTL)
├── requirements.txt
├── .env.example
├── run.sh                 # creates venv, installs deps, prints URLs, starts server
└── reminders.db           # created on first run
```

## Troubleshooting

| Symptom | Likely fix |
|---|---|
| "לא ניתן לגשת למיקרופון" on phone | You're on `http://`, not `https://`. Reload over HTTPS. |
| Twilio test button → 401 | Wrong SID/Auth Token in `.env`. |
| Twilio test button → 21408 / 63007 | You haven't joined the sandbox from your phone yet. Send `join …` to the sandbox number. |
| Whisper returns English-looking gibberish | Too much background noise, or `language="he"` wasn't sent — confirm `server.py` passes `language="he"` (it does). |
| Time always parsed as wrong timezone | Confirm `TIMEZONE` in `.env` is correct (e.g. `Asia/Jerusalem`). |
| Phone can't reach the IP | Mac firewall. *System Settings → Network → Firewall* — allow Python, or temporarily disable. |

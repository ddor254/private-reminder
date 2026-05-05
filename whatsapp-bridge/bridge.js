// Tiny HTTP bridge: Flask POSTs here -> we send via WhatsApp Web protocol.
// Persists the WhatsApp Web session under ./session/ so you only scan QR once.

const { Client, LocalAuth, MessageMedia } = require('whatsapp-web.js');
const qrcode = require('qrcode-terminal');
const express = require('express');
const path = require('path');
const fs = require('fs');

const PORT = parseInt(process.env.WA_PORT || '3000', 10);

const client = new Client({
  authStrategy: new LocalAuth({
    clientId: 'reminders',
    dataPath: path.join(__dirname, 'session'),
  }),
  puppeteer: {
    headless: true,
    args: ['--no-sandbox', '--disable-setuid-sandbox'],
  },
});

let isReady = false;
let lastQr = null;

client.on('qr', (qr) => {
  lastQr = qr;
  console.log('\n[wa-bridge] Scan this QR with WhatsApp on your phone:');
  console.log('  Open WhatsApp -> Settings -> Linked Devices -> Link a Device');
  qrcode.generate(qr, { small: true });
});

client.on('ready', () => {
  isReady = true;
  lastQr = null;
  const me = client.info && client.info.wid && client.info.wid.user;
  console.log(`[wa-bridge] ✓ ready — logged in as +${me || '(unknown)'}`);
});

client.on('auth_failure', (msg) => {
  isReady = false;
  console.error('[wa-bridge] auth failure:', msg);
});

client.on('disconnected', (reason) => {
  isReady = false;
  console.warn('[wa-bridge] disconnected:', reason);
  // whatsapp-web.js handles reconnection automatically; if it doesn't,
  // restarting this process re-initializes from the saved session.
});

client.initialize().catch((e) => {
  console.error('[wa-bridge] failed to initialize:', e);
  process.exit(1);
});

// ---- HTTP API ----
const app = express();
app.use(express.json({ limit: '64kb' }));

app.get('/status', (req, res) => {
  res.json({ ready: isReady, has_qr: !!lastQr });
});

app.post('/send', async (req, res) => {
  if (!isReady) {
    return res.status(503).json({ error: 'WhatsApp client not ready (still scanning QR or reconnecting)' });
  }
  const { phone, message, media_path } = req.body || {};
  if (!phone) return res.status(400).json({ error: 'phone is required' });
  if (!message && !media_path) {
    return res.status(400).json({ error: 'either message or media_path is required' });
  }
  const digits = String(phone).replace(/[^\d]/g, '');
  if (!digits) return res.status(400).json({ error: 'phone has no digits' });
  const chatId = `${digits}@c.us`;

  try {
    let sent;
    if (media_path) {
      if (!fs.existsSync(media_path)) {
        return res.status(400).json({ error: `media file not found: ${media_path}` });
      }
      const media = MessageMedia.fromFilePath(media_path);
      // sendAudioAsVoice makes audio attachments render as voice notes
      // (with the play/waveform UI) instead of generic file attachments.
      const opts = { sendAudioAsVoice: true };
      if (message) opts.caption = message;
      sent = await client.sendMessage(chatId, media, opts);
      console.log(`[wa-bridge] sent media to +${digits} (${path.basename(media_path)})`);
    } else {
      sent = await client.sendMessage(chatId, message);
      console.log(`[wa-bridge] sent text to +${digits} (${message.length} chars)`);
    }
    return res.json({ ok: true, id: sent.id._serialized });
  } catch (e) {
    console.error(`[wa-bridge] send failed to +${digits}:`, e.message);
    return res.status(500).json({ error: e.message });
  }
});

app.listen(PORT, '127.0.0.1', () => {
  console.log(`[wa-bridge] listening on http://127.0.0.1:${PORT}`);
  console.log(`[wa-bridge] waiting for WhatsApp Web client to initialize...`);
});

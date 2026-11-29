/**
 * Local Self-Hosted WhatsApp Web Gateway
 * For Sutawane Classes Management Software ERP
 * 100% Free, Zero Cloud API, Runs Locally on Windows/Linux
 */

const express = require('express');
const { Client, LocalAuth, MessageMedia } = require('whatsapp-web.js');
const qrcode = require('qrcode');
const qrcodeTerminal = require('qrcode-terminal');
const path = require('path');
const fs = require('fs');

const app = express();
const PORT = process.env.PORT || 3000;
const BIND_HOST = process.env.BIND_HOST || '127.0.0.1';
const ALLOWED_ORIGIN = process.env.ALLOWED_ORIGIN || 'http://127.0.0.1:8000';
const BRIDGE_AUTH_TOKEN = (process.env.WHATSAPP_BRIDGE_TOKEN || '').trim();
const INIT_WATCHDOG_MS = parseInt(process.env.WHATSAPP_INIT_TIMEOUT_MS || '45000', 10);

app.use(express.json({ limit: '25mb' }));
app.use(express.urlencoded({ extended: true, limit: '25mb' }));

// CORS headers restricted to configured origin for Django server-to-bridge access
app.use((req, res, next) => {
    const reqOrigin = req.headers.origin;
    const allowedOrigins = ALLOWED_ORIGIN.split(',').map(o => o.trim()).filter(Boolean);
    if (reqOrigin && allowedOrigins.includes(reqOrigin)) {
        res.header('Access-Control-Allow-Origin', reqOrigin);
        res.header('Vary', 'Origin');
    }
    res.header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
    res.header('Access-Control-Allow-Headers', 'Origin, X-Requested-With, Content-Type, Accept, Authorization, X-Bridge-Token');
    if (req.method === 'OPTIONS') return res.sendStatus(200);
    next();
});

// Optional shared secret authentication when WHATSAPP_BRIDGE_TOKEN is configured
app.use((req, res, next) => {
    if (!BRIDGE_AUTH_TOKEN) return next();
    const headerToken = (req.headers['x-bridge-token'] || '').toString().trim();
    const authHeader = (req.headers.authorization || '').toString().trim();
    const bearerToken = authHeader.startsWith('Bearer ') ? authHeader.slice(7).trim() : '';
    const provided = headerToken || bearerToken;
    if (!provided || provided !== BRIDGE_AUTH_TOKEN) {
        return res.status(403).json({ success: false, error: 'Forbidden: invalid or missing bridge token' });
    }
    next();
});

const wwebjsAuthDir = process.env.WWEBJS_DATA_PATH || path.join(__dirname, '.wwebjs_auth');
const wwebjsCacheDir = process.env.WWEBJS_CACHE_PATH || path.join(__dirname, '.wwebjs_cache');

// Bridge State
let bridgeState = {
    status: 'INITIALIZING', // INITIALIZING | QR_READY | AUTHENTICATING | READY | DISCONNECTED
    qrString: null,
    qrDataUrl: null,
    connectedPhone: null,
    connectedName: null,
    loadingPercent: null,
    loadingMessage: null,
    waState: null,
    initializingSince: Date.now(),
    stalled: false,
    hasSavedSession: false,
    lastActive: new Date().toISOString(),
    error: null
};

// Auto-detect Linux Chromium / Chrome binaries
function getChromiumExecutablePath() {
    if (process.env.PUPPETEER_EXECUTABLE_PATH && fs.existsSync(process.env.PUPPETEER_EXECUTABLE_PATH)) {
        return process.env.PUPPETEER_EXECUTABLE_PATH;
    }
    if (process.platform === 'linux') {
        const candidatePaths = [
            '/usr/bin/google-chrome-stable',
            '/usr/bin/google-chrome',
            '/usr/bin/chromium-browser',
            '/usr/bin/chromium',
            '/snap/bin/chromium',
            '/usr/bin/brave-browser'
        ];
        for (const candidate of candidatePaths) {
            try {
                if (fs.existsSync(candidate)) {
                    return candidate;
                }
            } catch (e) {}
        }
    }
    return undefined;
}

const detectedChromium = getChromiumExecutablePath();
if (detectedChromium) {
    console.log(`[WhatsApp Bridge] Detected Chromium at: ${detectedChromium}`);
}

function buildPuppeteerConfig() {
    const args = [
        '--no-sandbox',
        '--disable-setuid-sandbox',
        '--disable-dev-shm-usage',
        '--disable-accelerated-2d-canvas',
        '--no-first-run',
        '--disable-gpu'
    ];
    if (process.platform === 'linux') {
        args.push('--no-zygote');
    }
    const cfg = {
        headless: true,
        args
    };
    if (detectedChromium) {
        cfg.executablePath = detectedChromium;
    }
    return cfg;
}

function hasSavedAuthSession(authDir) {
    try {
        const idxPath = path.join(authDir, 'session', 'Default', 'IndexedDB');
        if (!fs.existsSync(idxPath)) return false;
        const entries = fs.readdirSync(idxPath);
        return entries.some(name => name.includes('whatsapp'));
    } catch (e) {
        return false;
    }
}

function removeStaleChromeLocks(authDir) {
    try {
        if (!fs.existsSync(authDir)) return;
        const lockNames = ['SingletonLock', 'SingletonCookie', 'SingletonSocket', 'lockfile', 'DevToolsActivePort'];
        const entries = fs.readdirSync(authDir, { withFileTypes: true });
        for (const entry of entries) {
            if (!entry.isDirectory() || !entry.name.startsWith('session')) continue;
            const sessionDir = path.join(authDir, entry.name);
            for (const lockName of lockNames) {
                const target = path.join(sessionDir, lockName);
                try {
                    if (fs.existsSync(target)) {
                        fs.rmSync(target, { force: true });
                    }
                } catch (e) {}
            }
        }
    } catch (e) {
        console.warn('[WhatsApp Bridge] Lock cleanup warning:', e.message);
    }
}

function clearTransientChromeCaches(authDir) {
    try {
        const defaultDir = path.join(authDir, 'session', 'Default');
        if (!fs.existsSync(defaultDir)) return;
        const cacheSubdirs = ['Service Worker', 'Cache', 'Code Cache', 'GPUCache'];
        for (const sub of cacheSubdirs) {
            const target = path.join(defaultDir, sub);
            try {
                if (fs.existsSync(target)) {
                    fs.rmSync(target, { recursive: true, force: true, maxRetries: 5, retryDelay: 150 });
                }
            } catch (e) {
                console.warn(`[WhatsApp Bridge] Cache cleanup skip (${sub}):`, e.message);
            }
        }
        console.log('[WhatsApp Bridge] Cleared transient Chromium ServiceWorker/HTTP caches while preserving session.');
    } catch (e) {
        console.warn('[WhatsApp Bridge] Transient cache cleanup warning:', e.message);
    }
}

let activeClient = null;
let activeGen = 0;
let initWatchdogTimer = null;
let reconnectTimer = null;
let autoRecoveredOnce = false;
let lifecycleChain = Promise.resolve();

function clearTimers() {
    if (initWatchdogTimer) {
        clearTimeout(initWatchdogTimer);
        initWatchdogTimer = null;
    }
    if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
    }
}

async function destroyClientSafely(clientInstance) {
    if (!clientInstance) return;
    let proc = null;
    try {
        proc = clientInstance.pupBrowser && typeof clientInstance.pupBrowser.process === 'function'
            ? clientInstance.pupBrowser.process()
            : null;
    } catch (e) {}

    try {
        await Promise.race([
            clientInstance.destroy().catch(() => {}),
            new Promise(resolve => setTimeout(resolve, 4000))
        ]);
    } catch (e) {}

    if (proc && !proc.killed) {
        try {
            proc.kill('SIGKILL');
        } catch (e) {}
    }
}

function attachClientListeners(clientInstance, gen) {
    clientInstance.on('loading_screen', (percent, message) => {
        if (gen !== activeGen) return;
        bridgeState.loadingPercent = typeof percent === 'number' ? percent : parseInt(percent, 10) || null;
        bridgeState.loadingMessage = message || 'Loading WhatsApp Web...';
        bridgeState.stalled = false;
        if (bridgeState.status === 'DISCONNECTED') {
            bridgeState.status = 'INITIALIZING';
        }
    });

    clientInstance.on('qr', async (qr) => {
        if (gen !== activeGen) return;
        clearTimeout(initWatchdogTimer);
        initWatchdogTimer = null;
        autoRecoveredOnce = false;

        bridgeState.status = 'QR_READY';
        bridgeState.qrString = qr;
        bridgeState.error = null;
        bridgeState.stalled = false;
        bridgeState.loadingPercent = null;
        bridgeState.loadingMessage = 'Scan QR code to link WhatsApp';
        bridgeState.hasSavedSession = false;

        try {
            bridgeState.qrDataUrl = await qrcode.toDataURL(qr, { width: 300, margin: 2 });
        } catch (err) {
            console.error('[WhatsApp Bridge] Failed to generate QR data URL:', err);
        }

        console.log('\n============================================================');
        console.log(' [WhatsApp Bridge] QR CODE RECEIVED: Scan with WhatsApp phone');
        console.log(' Open WhatsApp on phone -> Settings -> Linked Devices -> Link a Device');
        console.log('============================================================\n');
        qrcodeTerminal.generate(qr, { small: true });
    });

    clientInstance.on('authenticated', () => {
        if (gen !== activeGen) return;
        bridgeState.status = 'AUTHENTICATING';
        bridgeState.qrString = null;
        bridgeState.qrDataUrl = null;
        bridgeState.error = null;
        bridgeState.stalled = false;
        bridgeState.loadingMessage = 'Authenticated! Syncing chats...';
        console.log('[WhatsApp Bridge] Session authenticated, syncing...');
    });

    clientInstance.on('change_state', (state) => {
        if (gen !== activeGen) return;
        bridgeState.waState = state;
        if (state === 'CONFLICT') {
            console.log('[WhatsApp Bridge] Session open on another tab/device (CONFLICT); taking over...');
        }
    });

    clientInstance.on('ready', () => {
        if (gen !== activeGen) return;
        clearTimers();
        autoRecoveredOnce = false;

        bridgeState.status = 'READY';
        bridgeState.qrString = null;
        bridgeState.qrDataUrl = null;
        bridgeState.error = null;
        bridgeState.stalled = false;
        bridgeState.loadingPercent = 100;
        bridgeState.loadingMessage = 'Connected';
        bridgeState.hasSavedSession = true;
        bridgeState.lastActive = new Date().toISOString();

        const info = clientInstance.info;
        if (info) {
            bridgeState.connectedPhone = info.wid ? info.wid.user : null;
            bridgeState.connectedName = info.pushname || 'Sutawane Classes Admin';
        }

        console.log('\n============================================================');
        console.log(' ✅ [WhatsApp Bridge] READY & CONNECTED TO LOCAL WHATSAPP!');
        console.log(` Connected Account: ${bridgeState.connectedName} (${bridgeState.connectedPhone})`);
        console.log('============================================================\n');
    });

    clientInstance.on('disconnected', (reason) => {
        if (gen !== activeGen) return;
        clearTimers();
        bridgeState.status = 'DISCONNECTED';
        bridgeState.qrString = null;
        bridgeState.qrDataUrl = null;
        bridgeState.connectedPhone = null;
        bridgeState.connectedName = null;
        bridgeState.error = reason || 'Disconnected from WhatsApp';
        console.warn(`[WhatsApp Bridge] Disconnected (${bridgeState.error}). Scheduling recovery...`);

        const shouldWipe = String(reason || '').toUpperCase().includes('LOGOUT');
        reconnectTimer = setTimeout(() => {
            if (gen !== activeGen) return;
            queueClientRestart({ wipeAuth: shouldWipe, reason: `Disconnected: ${reason}` }).catch(() => {});
        }, 4000);
    });

    clientInstance.on('auth_failure', (msg) => {
        if (gen !== activeGen) return;
        clearTimers();
        bridgeState.status = 'DISCONNECTED';
        bridgeState.qrString = null;
        bridgeState.qrDataUrl = null;
        bridgeState.error = msg || 'WhatsApp authentication failed';
        console.error('[WhatsApp Bridge] Auth failure:', bridgeState.error);
    });
}

function scheduleInitWatchdog(gen) {
    if (initWatchdogTimer) clearTimeout(initWatchdogTimer);
    initWatchdogTimer = setTimeout(() => {
        if (gen !== activeGen) return;
        if (bridgeState.status !== 'INITIALIZING') return;

        if (!autoRecoveredOnce && bridgeState.hasSavedSession) {
            autoRecoveredOnce = true;
            console.warn('[WhatsApp Bridge] Initialization stalled >45s on saved session. Clearing transient caches & retrying...');
            queueClientRestart({
                wipeAuth: false,
                clearTransientCaches: true,
                reason: 'Watchdog cache recovery after stalled initialization'
            }).catch(() => {});
            return;
        }

        bridgeState.stalled = true;
        bridgeState.error = bridgeState.hasSavedSession
            ? 'Session restore is taking longer than expected. Click "Reset Session & Fresh QR" if you want to link again.'
            : 'QR engine initialization is taking longer than expected. Please check network/firewall access to web.whatsapp.com or click Reset.';
        console.warn('[WhatsApp Bridge] Watchdog notice:', bridgeState.error);
    }, INIT_WATCHDOG_MS);
}

async function performClientRestart({ wipeAuth = false, clearTransientCaches = false, gracefulLogout = false, reason = '' } = {}) {
    clearTimers();
    const myGen = ++activeGen;
    const prevClient = activeClient;
    activeClient = null;

    bridgeState.status = 'INITIALIZING';
    bridgeState.qrString = null;
    bridgeState.qrDataUrl = null;
    bridgeState.connectedPhone = null;
    bridgeState.connectedName = null;
    bridgeState.loadingPercent = null;
    bridgeState.loadingMessage = wipeAuth ? 'Wiping previous session & launching fresh QR engine...' : 'Starting WhatsApp Web engine...';
    bridgeState.waState = null;
    bridgeState.initializingSince = Date.now();
    bridgeState.stalled = false;
    bridgeState.error = null;

    if (reason) {
        console.log(`[WhatsApp Bridge] Lifecycle transition: ${reason}`);
    }

    if (prevClient) {
        if (gracefulLogout) {
            try {
                await Promise.race([
                    prevClient.logout().catch(() => {}),
                    new Promise(resolve => setTimeout(resolve, 2500))
                ]);
            } catch (e) {}
        }
        await destroyClientSafely(prevClient);
    }

    if (wipeAuth) {
        autoRecoveredOnce = false;
        try {
            if (fs.existsSync(wwebjsAuthDir)) {
                fs.rmSync(wwebjsAuthDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 250 });
                console.log(`[WhatsApp Bridge] Deleted session directory: ${wwebjsAuthDir}`);
            }
        } catch (e) {
            console.warn('[WhatsApp Bridge] Could not completely delete session directory:', e.message);
        }
    } else {
        removeStaleChromeLocks(wwebjsAuthDir);
        if (clearTransientCaches) {
            clearTransientChromeCaches(wwebjsAuthDir);
        }
    }

    bridgeState.hasSavedSession = hasSavedAuthSession(wwebjsAuthDir);

    const newClient = new Client({
        authStrategy: new LocalAuth({
            dataPath: wwebjsAuthDir
        }),
        webVersionCache: {
            type: 'local',
            path: wwebjsCacheDir
        },
        takeoverOnConflict: true,
        takeoverTimeoutMs: 5000,
        puppeteer: buildPuppeteerConfig()
    });

    activeClient = newClient;
    attachClientListeners(newClient, myGen);
    scheduleInitWatchdog(myGen);

    newClient.initialize().then(() => {
        if (myGen !== activeGen) return;
        try {
            if (newClient.pupBrowser) {
                newClient.pupBrowser.once('disconnected', () => {
                    if (myGen !== activeGen) return;
                    if (bridgeState.status !== 'DISCONNECTED') {
                        console.warn('[WhatsApp Bridge] Chromium browser exited unexpectedly.');
                        bridgeState.status = 'DISCONNECTED';
                        bridgeState.qrDataUrl = null;
                        bridgeState.qrString = null;
                        bridgeState.error = 'Headless Chromium process closed unexpectedly.';
                    }
                });
            }
        } catch (e) {}
    }).catch((err) => {
        if (myGen !== activeGen) return;
        clearTimers();
        console.error('❌ Failed to initialize WhatsApp Web client:', err);
        bridgeState.status = 'DISCONNECTED';
        bridgeState.qrDataUrl = null;
        bridgeState.qrString = null;
        bridgeState.stalled = true;
        bridgeState.error = err && err.message ? err.message : String(err);
    });
}

function queueClientRestart(options = {}) {
    lifecycleChain = lifecycleChain
        .then(() => performClientRestart(options))
        .catch(err => console.error('[WhatsApp Bridge] Lifecycle error:', err));
    return lifecycleChain;
}

function buildDiagnosticsPayload() {
    const initSec = bridgeState.status === 'INITIALIZING' && bridgeState.initializingSince
        ? Math.max(0, Math.round((Date.now() - bridgeState.initializingSince) / 1000))
        : 0;
    return {
        loadingPercent: bridgeState.loadingPercent,
        loadingMessage: bridgeState.loadingMessage,
        waState: bridgeState.waState,
        initializingSeconds: initSec,
        stalled: bridgeState.stalled,
        hasSavedSession: bridgeState.hasSavedSession
    };
}

// -------------------------------------------------------------
// REST API Endpoints
// -------------------------------------------------------------

// 1. Health / Status Check
app.get('/health', (req, res) => {
    res.json({
        success: true,
        bridge: 'Sutawane Classes WhatsApp Local Gateway',
        status: bridgeState.status,
        isReady: bridgeState.status === 'READY',
        connectedPhone: bridgeState.connectedPhone,
        connectedName: bridgeState.connectedName,
        platform: process.platform,
        chromiumPath: detectedChromium || 'bundled',
        qrAvailable: Boolean(bridgeState.qrDataUrl),
        qrDataUrl: bridgeState.qrDataUrl || null,
        error: bridgeState.error,
        ...buildDiagnosticsPayload(),
        timestamp: new Date().toISOString()
    });
});

app.get('/status', (req, res) => {
    res.json({
        success: true,
        status: bridgeState.status,
        isReady: bridgeState.status === 'READY',
        connectedPhone: bridgeState.connectedPhone,
        connectedName: bridgeState.connectedName,
        qrAvailable: Boolean(bridgeState.qrDataUrl),
        qrDataUrl: bridgeState.qrDataUrl || null,
        error: bridgeState.error,
        ...buildDiagnosticsPayload(),
        timestamp: new Date().toISOString()
    });
});

// 2. View QR Code (HTML or JSON)
app.get('/qr', (req, res) => {
    const wantsJson = req.query.json === 'true' || req.headers.accept?.includes('application/json');

    if (wantsJson) {
        return res.json({
            success: true,
            status: bridgeState.status,
            isReady: bridgeState.status === 'READY',
            connectedPhone: bridgeState.connectedPhone,
            connectedName: bridgeState.connectedName,
            qrString: bridgeState.qrString,
            qrDataUrl: bridgeState.qrDataUrl,
            error: bridgeState.error,
            ...buildDiagnosticsPayload()
        });
    }

    if (bridgeState.status === 'READY') {
        return res.send(`
            <!DOCTYPE html>
            <html>
            <head>
                <title>WhatsApp Bridge Connected</title>
                <meta name="viewport" content="width=device-width, initial-scale=1">
                <style>
                    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; background: #f0fdf4; }
                    .card { background: white; border-radius: 16px; padding: 32px; box-shadow: 0 10px 25px rgba(0,0,0,0.08); text-align: center; max-width: 400px; }
                    .badge { display: inline-block; padding: 6px 14px; background: #dcfce7; color: #166534; font-weight: bold; border-radius: 9999px; font-size: 13px; margin-bottom: 12px; }
                    h2 { margin: 8px 0; color: #0f172a; }
                    p { color: #64748b; font-size: 14px; margin: 6px 0; }
                </style>
            </head>
            <body>
                <div class="card">
                    <div class="badge">● ONLINE & ACTIVE</div>
                    <h2>WhatsApp Connected</h2>
                    <p>Linked Device: <strong>${bridgeState.connectedName || 'Sutawane Classes'}</strong></p>
                    <p>Phone: <strong>+${bridgeState.connectedPhone || ''}</strong></p>
                    <p style="margin-top: 16px; font-size: 12px; color: #94a3b8;">You can now send automated student receipts and reminders directly from the software without API charges.</p>
                </div>
            </body>
            </html>
        `);
    }

    if (bridgeState.qrDataUrl) {
        return res.send(`
            <!DOCTYPE html>
            <html>
            <head>
                <title>Scan WhatsApp QR Code</title>
                <meta name="viewport" content="width=device-width, initial-scale=1">
                <meta http-equiv="refresh" content="5">
                <style>
                    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; background: #f8fafc; }
                    .card { background: white; border-radius: 16px; padding: 32px; box-shadow: 0 10px 25px rgba(0,0,0,0.08); text-align: center; max-width: 420px; }
                    .qr-box { padding: 12px; background: #ffffff; border: 2px dashed #cbd5e1; border-radius: 12px; display: inline-block; margin: 16px 0; }
                    h2 { margin: 8px 0; color: #0f172a; font-size: 20px; }
                    p { color: #64748b; font-size: 13px; line-height: 1.5; margin: 6px 0; }
                    ol { text-align: left; font-size: 12px; color: #475569; padding-left: 20px; margin: 16px 0; }
                    li { margin-bottom: 6px; }
                    .pulse { display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: #22c55e; margin-right: 6px; animation: pulse 1.5s infinite; }
                    @keyframes pulse { 0% { opacity: 0.4; } 50% { opacity: 1; } 100% { opacity: 0.4; } }
                </style>
            </head>
            <body>
                <div class="card">
                    <span style="font-size: 11px; font-weight: 700; color: #3b82f6; text-transform: uppercase;"><span class="pulse"></span>Waiting for Phone Scan</span>
                    <h2>Link Institute WhatsApp</h2>
                    <p>Scan this QR code with your phone to link your WhatsApp directly to Sutawane Classes ERP:</p>
                    <div class="qr-box">
                        <img src="${bridgeState.qrDataUrl}" alt="WhatsApp QR Code" style="width: 260px; height: 260px; display: block;" />
                    </div>
                    <ol>
                        <li>Open WhatsApp on your phone</li>
                        <li>Tap <strong>Settings</strong> or <strong>Menu (⋮)</strong></li>
                        <li>Tap <strong>Linked Devices</strong> &rarr; <strong>Link a Device</strong></li>
                        <li>Point your phone camera at this screen</li>
                    </ol>
                    <p style="font-size: 11px; color: #94a3b8;">This page refreshes automatically once connected.</p>
                </div>
            </body>
            </html>
        `);
    }

    const diag = buildDiagnosticsPayload();
    const safeStatusMsg = bridgeState.error || bridgeState.loadingMessage || 'Generating QR code, please wait a moment. (Auto-refreshing...)';
    return res.status(503).send(`
        <!DOCTYPE html>
        <html>
        <head>
            <title>Initializing Bridge</title>
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <meta http-equiv="refresh" content="3">
            <style>
                body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; background: #f8fafc; }
                .card { background: white; padding: 28px; border-radius: 14px; text-align: center; box-shadow: 0 4px 16px rgba(0,0,0,0.06); max-width: 420px; }
                .meta { font-size: 12px; color: #64748b; margin-top: 8px; }
            </style>
        </head>
        <body>
            <div class="card">
                <h3>WhatsApp Bridge (${bridgeState.status})</h3>
                <p>${String(safeStatusMsg).replace(/[<>&"]/g, '')}</p>
                <p class="meta">Elapsed: ${diag.initializingSeconds}s${diag.loadingPercent !== null ? ` • Progress: ${diag.loadingPercent}%` : ''}</p>
            </div>
        </body>
        </html>
    `);
});

// 3. Send Message API (Text and Optional Media / PDF)
app.post('/send', async (req, res) => {
    try {
        if (bridgeState.status !== 'READY' || !activeClient) {
            return res.status(503).json({
                success: false,
                error: `WhatsApp Bridge is not ready (Current Status: ${bridgeState.status}). Please link your phone via /qr first.`
            });
        }

        const { to, phone, recipient, message, text, file_base64, filename, mimetype } = req.body;
        const targetNumber = to || phone || recipient;
        const msgText = message || text || '';

        if (!targetNumber) {
            return res.status(400).json({ success: false, error: 'Recipient phone number is required.' });
        }

        // Format chatId (e.g. "919876543210@c.us")
        let cleanNumber = String(targetNumber).replace(/\D/g, '');
        if (cleanNumber.length === 10) cleanNumber = '91' + cleanNumber;
        const chatId = cleanNumber.includes('@c.us') ? cleanNumber : `${cleanNumber}@c.us`;

        let sendResult;

        if (file_base64) {
            const media = new MessageMedia(
                mimetype || 'application/pdf',
                file_base64,
                filename || 'document.pdf'
            );
            sendResult = await activeClient.sendMessage(chatId, media, { caption: msgText });
        } else {
            sendResult = await activeClient.sendMessage(chatId, msgText);
        }

        bridgeState.lastActive = new Date().toISOString();
        return res.json({
            success: true,
            status: 'SENT',
            messageId: sendResult?.id?._serialized || (sendResult?.id ? String(sendResult.id) : ('msg_' + Date.now())),
            recipient: cleanNumber,
            timestamp: new Date().toISOString()
        });

    } catch (err) {
        console.error('[WhatsApp Bridge] Error sending message:', err);
        return res.status(500).json({
            success: false,
            status: 'FAILED',
            error: err.message || String(err)
        });
    }
});

// 4. Logout / Disconnect Device & Hard Reset Session
app.post(['/logout', '/unlink', '/reset'], async (req, res) => {
    try {
        console.log('[WhatsApp Bridge] Received unlink/reset command...');
        queueClientRestart({
            wipeAuth: true,
            gracefulLogout: bridgeState.status === 'READY',
            reason: 'User triggered session unlink/reset'
        });

        return res.json({
            success: true,
            status: 'INITIALIZING',
            message: 'WhatsApp session unlinked and wiped. Generating brand-new QR code...'
        });
    } catch (err) {
        console.error('[WhatsApp Bridge] Unlink error:', err);
        return res.status(500).json({ success: false, error: err.message || String(err) });
    }
});

// 5. Restart Bridge
app.post('/restart', async (req, res) => {
    try {
        queueClientRestart({
            wipeAuth: false,
            clearTransientCaches: true,
            reason: 'Manual bridge restart requested'
        });
        return res.json({ success: true, status: 'INITIALIZING', message: 'Bridge restart triggered cleanly.' });
    } catch (err) {
        return res.status(500).json({ success: false, error: err.message });
    }
});

// Start Express HTTP Server (loopback only by default; override BIND_HOST if explicitly required)
app.listen(PORT, BIND_HOST, () => {
    console.log(`\n============================================================`);
    console.log(` 🚀 [WhatsApp Gateway] HTTP Server running on http://${BIND_HOST}:${PORT}`);
    console.log(` Health: http://${BIND_HOST}:${PORT}/health`);
    console.log(` QR Code: http://${BIND_HOST}:${PORT}/qr`);
    console.log(` Send API: POST http://${BIND_HOST}:${PORT}/send`);
    console.log(`============================================================\n`);

    queueClientRestart({ wipeAuth: false, clearTransientCaches: true, reason: 'Initial gateway startup' });
});

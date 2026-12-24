/* Diagnostics, silent unless asked for with ?debug in the address or
   ezyDebug=1 in local storage. These ran on every interim update, two or
   three to a word, and a console holds on to everything it is given for as
   long as the page stays open, which in a service is hours. */
const trace = (function () {
    try {
        if (/[?&]debug\b/.test(location.search) || localStorage.getItem('ezyDebug') === '1') {
            return console.log.bind(console);
        }
    } catch (e) { /* storage blocked: stay quiet */ }
    return function () {};
})();

let SERVER_URL = '';
let socket = null;
let authToken = null;
let translations = [];
let selectedItem = null;
let isRecording = false;
let recognition = null;
let recognitionLanguage = 'en-US';
let autoRestartEnabled = true;
let restartTimeout = null;
let finalTranscript = '';
let recognitionAttempts = 0;
const MAX_SILENT_TIME = 15000;
let lastSpeechTimestamp = Date.now();
let currentTempId = null;     // Temporary ID for linking interim->final (per utterance)

/* ===================================
   Toast helper (additive, mirrors user.js)
   =================================== */
const ADMIN_MAX_TOASTS = 4;

// PatternFly icons for the markup this file builds as strings. The paths are
// in the page once, as <symbol>s in the sprite render_admin.py emits; this only
// points at them. Never put an emoji here — the page is PatternFly 6.
function svgIcon(name, cls) {
    return '<svg class="pf-v6-svg' + (cls ? ' ' + cls : '') + '" aria-hidden="true"'
        + ' role="img" width="1em" height="1em" fill="currentColor">'
        + '<use href="#i-' + name + '"></use></svg>';
}
function showToast(message, type, duration) {
    type = type || 'info';
    duration = duration || 3000;
    const container = document.getElementById('toastContainer');
    if (!container) { trace('[toast]', type, message); return; }
    while (container.children.length >= ADMIN_MAX_TOASTS) container.firstChild.remove();

    // PatternFly's alert, in the toast alert group. The group is a <ul>, so
    // each alert is wrapped in the group's item.
    const ICONS = {
        info: 'info-circle', success: 'check-circle',
        warning: 'exclamation-triangle', danger: 'exclamation-circle',
    };
    const item = document.createElement('li');
    item.className = 'pf-v6-c-alert-group__item';

    // Each class written whole, so tools/patternfly/page_css.py sees it and
    // keeps its style in the page's stylesheet.
    const TYPES = {
        info: 'pf-m-info', success: 'pf-m-success', warning: 'pf-m-warning', danger: 'pf-m-danger',
    };
    const alert = document.createElement('div');
    alert.className = 'pf-v6-c-alert ' + (TYPES[type] || TYPES.info);
    alert.setAttribute('role', type === 'danger' ? 'alert' : 'status');

    const icon = document.createElement('div');
    icon.className = 'pf-v6-c-alert__icon';
    icon.innerHTML = svgIcon(ICONS[type] || ICONS.info);

    const title = document.createElement('p');
    title.className = 'pf-v6-c-alert__title';
    title.textContent = message;

    const action = document.createElement('div');
    action.className = 'pf-v6-c-alert__action';
    const close = document.createElement('button');
    close.className = 'pf-v6-c-button pf-m-plain';
    close.type = 'button';
    close.setAttribute('aria-label', 'Close alert');
    close.innerHTML = '<span class="pf-v6-c-button__icon">' + svgIcon('times') + '</span>';
    close.onclick = function () { leave(); };
    action.appendChild(close);

    alert.append(icon, title, action);
    item.appendChild(alert);
    container.appendChild(item);

    // PatternFly's toast group animates an item in from off-stage, and out to
    // it again. pf-m-offstage-right and pf-m-incoming are both states an item
    // starts in, not ones it moves to. This added pf-m-incoming as the item
    // arrived, which holds the first toast in the group at no height and no
    // opacity, so a message on its own was never seen at all; and the
    // off-stage class came off before the item had been laid out with it, so
    // there was nothing to animate from. Now it is laid out off-stage, then
    // released, and it leaves the same way whether it times out or is closed.
    item.classList.add('pf-m-offstage-right');
    void item.offsetHeight;
    item.classList.remove('pf-m-offstage-right');
    let gone = false;
    function leave() {
        if (gone) return;
        gone = true;
        item.classList.add('pf-m-outgoing');
        setTimeout(function () { item.remove(); }, 300);
    }
    setTimeout(leave, duration);
}

/* ===================================
   i18n lookup helper (with English fallback)
   =================================== */
function t(key, fallback) {
    try {
        const lang = window._displayLanguage || localStorage.getItem('displayLanguage') || 'en';
        const lib = window.sharedI18n || {};
        const langDict = lib[lang] || {};
        const enDict = lib.en || {};
        return langDict[key] || enDict[key] || fallback || key;
    } catch (e) {
        return fallback || key;
    }
}

let interimThrottleTimer = null;  // Throttle interim sends

// XSS Protection
function sanitizeInput(input) {
    if (typeof input !== 'string') return '';
    return input
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#x27;')
        .replace(/\//g, '&#x2F;')
        .trim();
}

function validateText(text, maxLength = 5000) {
    if (!text || typeof text !== 'string') {
        return { valid: false, error: 'Invalid input' };
    }

    const trimmed = text.trim();

    if (trimmed.length === 0) {
        return { valid: false, error: 'Text cannot be empty' };
    }

    if (trimmed.length > maxLength) {
        return { valid: false, error: `Text too long (max ${maxLength} characters)` };
    }

    const dangerousPatterns = [
        /<script/i,
        /javascript:/i,
        /on\w+\s*=/i,
        /<iframe/i,
        /<object/i,
        /<embed/i
    ];

    for (let pattern of dangerousPatterns) {
        if (pattern.test(trimmed)) {
            return { valid: false, error: 'Invalid characters detected' };
        }
    }

    return { valid: true, text: trimmed };
}

/* The sidebar is opened and closed by sidebar.js, which the settings page
   uses as well: it had a sidebar of its own and no way to open it. */

// The listener and the projection screen are served by the user server, so a
// relative address on this console resolves against the admin origin and finds
// nothing. The markup carries the path in data-user-path; this puts the user
// server in front of it, once that address is known.
function pointCrossServerLinks() {
    if (!SERVER_URL) return;
    const base = SERVER_URL.replace(/\/+$/, '');
    document.querySelectorAll('[data-user-path]').forEach(a => {
        a.href = base + a.dataset.userPath;
    });
}

function showAbout() {
    document.getElementById('aboutModal').classList.add('active');
}

function hideAbout(event) {
    if (!event || event.target.id === 'aboutModal' || event.target.classList.contains('about-close')) {
        document.getElementById('aboutModal').classList.remove('active');
    }
}

function showShortcuts() {
    const m = document.getElementById('shortcutsModal');
    if (m) m.classList.add('active');
}
function hideShortcuts(event) {
    if (event && event.target !== event.currentTarget) return;
    const m = document.getElementById('shortcutsModal');
    if (m) m.classList.remove('active');
}

/* ===================================
   Input / Export modals (replace prompt())
   =================================== */
let __inputModalCallback = null;
function showInputModal(opts) {
    opts = opts || {};
    const m = document.getElementById('inputModal');
    const titleEl = document.getElementById('inputModalTitle');
    const labelEl = document.getElementById('inputModalLabel');
    const fieldEl = document.getElementById('inputModalField');
    if (!m || !fieldEl) return;
    if (opts.title && titleEl) titleEl.textContent = opts.title;
    if (opts.label && labelEl) labelEl.textContent = opts.label;
    fieldEl.value = opts.value || '';
    __inputModalCallback = opts.onConfirm || null;
    m.classList.add('active');
    setTimeout(function () { try { fieldEl.focus(); } catch (e) {} }, 50);
}
function hideInputModal(event) {
    if (event && event.target !== event.currentTarget) return;
    const m = document.getElementById('inputModal');
    if (m) m.classList.remove('active');
    __inputModalCallback = null;
}
function __inputModalConfirm() {
    const fieldEl = document.getElementById('inputModalField');
    const val = fieldEl ? fieldEl.value : '';
    const cb = __inputModalCallback;
    hideInputModal();
    if (cb) cb(val);
}

function showExportModal() {
    const m = document.getElementById('exportModal');
    if (m) m.classList.add('active');
}
function hideExportModal(event) {
    if (event && event.target !== event.currentTarget) return;
    const m = document.getElementById('exportModal');
    if (m) m.classList.remove('active');
}
function __doExport(format) {
    hideExportModal();
    if (!format) return;
    // Ticked rows only, when the header's button asked; the whole service
    // otherwise. The server does the filtering so each format is written once.
    const subset = window.__exportSubset;
    window.__exportSubset = null;
    const ids = subset ? '&ids=' + subset.map(i => i.id).join(',') : '';
    const exportUrl = `${SERVER_URL}/api/export/${format}`
        + `?token=${encodeURIComponent(authToken)}`
        + `&room=${encodeURIComponent(window.CURRENT_ROOM_ID || 'main')}${ids}`;
    const link = document.createElement('a');
    link.href = exportUrl;
    link.target = '_blank';
    link.download = `transcriptions.${format}`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
}

function toggleTheme() {
    toggleThemeTo(updateThemeUI);
}

/* ── Check before starting ─────────────────────────────────────────────────
   Everything a service needs, tried in turn: the browser can recognise
   speech here, the microphone hears the speaker, the listener server is
   there, a line translates, and listeners can reach their page. Each row
   says what is wrong and what to do, so it can be run by whoever is on the
   desk, not only whoever set it up. */
function showPreflight() { document.getElementById('preflightModal').classList.add('active'); }
function hidePreflight(event) {
    if (event && event.target !== event.currentTarget) return;
    document.getElementById('preflightModal').classList.remove('active');
}

function pfRow(key, state, text) {
    const row = document.getElementById('pf-' + key);
    if (!row) return;
    row.className = 'preflight-row preflight-' + state;
    row.querySelector('.preflight-mark').textContent = { run: '…', ok: '✓', warn: '!', fail: '✗', wait: '' }[state];
    row.querySelector('.preflight-detail').textContent = text || '';
}

async function pfMicrophone() {
    if (isRecording) return ['ok', t('pfMicInUse', 'In use by the recording now.')];
    let stream;
    try {
        // The default microphone: it is the one speech recognition listens to,
        // whatever is chosen in the list.
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (e) {
        if (e.name === 'NotAllowedError') return ['fail', t('pfMicDenied', 'Not allowed: allow the microphone for this page (the icon in the address bar).')];
        if (e.name === 'NotFoundError') return ['fail', t('pfMicNone', 'No microphone found. Plug one in, or choose it as the system\'s input.')];
        return ['fail', e.message];
    }
    pfRow('mic', 'run', t('pfMicSpeak', 'Listening for three seconds: say a few words.'));
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const analyser = ctx.createAnalyser();
    ctx.createMediaStreamSource(stream).connect(analyser);
    const buf = new Float32Array(analyser.fftSize);
    let peak = 0;
    const until = Date.now() + 3000;
    while (Date.now() < until) {
        analyser.getFloatTimeDomainData(buf);
        let sum = 0;
        for (const v of buf) sum += v * v;
        peak = Math.max(peak, Math.sqrt(sum / buf.length));
        await new Promise(r => setTimeout(r, 100));
    }
    stream.getTracks().forEach(tr => tr.stop());
    ctx.close();
    if (peak < 0.01) return ['fail', t('pfMicSilent', 'Nothing heard. Is it the right microphone, and is it muted?')];
    if (peak < 0.03) return ['warn', t('pfMicQuiet', 'Very quiet. Move it closer, or turn up its input level.')];
    return ['ok', t('pfMicGood', 'Hearing you clearly.')];
}

async function runPreflight() {
    showPreflight();
    const again = document.getElementById('preflightAgain');
    if (again) again.disabled = true;
    ['speech', 'mic', 'server', 'translate', 'listeners'].forEach(k => pfRow(k, 'wait', ''));

    pfRow('speech', 'run');
    const canRecognise = 'SpeechRecognition' in window || 'webkitSpeechRecognition' in window;
    if (!window.isSecureContext) pfRow('speech', 'fail', t('pfSpeechInsecure', 'Not on this address: the microphone needs HTTPS, or the console opened on the server itself.'));
    else if (!canRecognise) pfRow('speech', 'fail', t('pfSpeechNone', 'This browser cannot recognise speech. Use Chrome or Edge.'));
    else pfRow('speech', 'ok', t('pfSpeechOk', 'Ready.'));

    pfRow('mic', 'run');
    const [micState, micText] = await pfMicrophone();
    pfRow('mic', micState, micText);

    pfRow('server', 'run');
    const serverUp = !!(socket && socket.connected);
    pfRow('server', serverUp ? 'ok' : 'fail', serverUp ? t('pfServerOk', 'Connected.')
        : t('pfServerDown', 'Not connected. Is it running? On the server: sudo ezyspeech status'));

    pfRow('translate', 'run');
    try {
        const spoken = recognitionLanguage.split('-')[0];
        const target = spoken === 'zh' ? 'en' : 'zh';
        const text = 'Good morning, and welcome. ' + new Date().toLocaleTimeString();
        const began = performance.now();
        const r = await fetch(SERVER_URL + '/api/translate', { method: 'POST',
            headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text, target_lang: target }) });
        const d = await r.json();
        const secs = ((performance.now() - began) / 1000).toFixed(1);
        const health = await fetch(SERVER_URL + '/api/health').then(x => x.json()).catch(() => ({}));
        if (!d.success || !d.translated || d.translated === text) {
            pfRow('translate', 'fail', t('pfTranslateFail', 'Nothing came back. Listeners\' phones will try for themselves; add another provider, such as DeepL, in Server configuration.'));
        } else if (health.translation === 'degraded') {
            pfRow('translate', 'warn', t('pfTranslateBackup', 'Works ({secs} s), through the backup provider: the first one is refusing.').replace('{secs}', secs));
        } else {
            pfRow('translate', 'ok', t('pfTranslateOk', 'Works: {secs} s. “{text}”').replace('{secs}', secs).replace('{text}', d.translated));
        }
    } catch (e) {
        pfRow('translate', 'fail', e.message);
    }

    pfRow('listeners', 'run');
    try {
        const h = await fetch(SERVER_URL + '/api/health').then(x => x.json());
        pfRow('listeners', 'ok', t('pfListenersOk', 'Reachable; {n} listening now.').replace('{n}', h.clients ?? 0));
    } catch (e) {
        pfRow('listeners', 'fail', t('pfListenersDown', 'Cannot be reached from here, so neither can listeners.'));
    }
    if (again) again.disabled = false;
}

/* How translation is going on the server, said above the hearing card only
   when it is not going well: what is wrong, what listeners get meanwhile,
   and what would help. */
let _lastHealth = null;

function showTranslationHealth(h) {
    _lastHealth = h;
    const box = document.getElementById('translationHealth');
    if (!box || !h) return;
    if (h.state === 'ok') { box.hidden = true; return; }
    const others = Object.keys(h.answered_by || {}).filter(p => p !== h.first).join(', ');
    const fill = s => s.replace('{tried}', h.tried).replace('{failed}', h.failed)
        .replace('{reason}', h.reason || '?').replace('{first}', h.first).replace('{used}', others || '?');
    const failing = h.state === 'failing';
    box.classList.toggle('pf-m-danger', failing);
    box.classList.toggle('pf-m-warning', !failing);
    document.getElementById('translationHealthTitle').textContent = failing
        ? t('trFailingTitle', 'Translation is failing on the server')
        : t('trDegradedTitle', 'The first translation provider is refusing');
    document.getElementById('translationHealthText').textContent = fill(failing
        ? t('trFailingText', 'Of the last {tried} lines, {failed} got no translation ({reason}). Listeners\' phones are translating for themselves, which is slower and may stop. In Server configuration, add another provider under Translation, such as DeepL.')
        : t('trDegradedText', '{first} is refusing ({reason}), and {used} is translating instead. Listeners will not notice.'));
    box.hidden = false;
}

// A newer release, named in the masthead: the console cannot update itself
// (the servers do not run as root), so the label says where to, and links to
// what changed.
async function checkForUpdate() {
    try {
        const r = await fetch('/api/update-info', { headers: { Authorization: 'Bearer ' + authToken } });
        if (!r.ok) return;
        const info = await r.json();
        if (!info.available) return;
        const badge = document.getElementById('updateBadge');
        const link = document.getElementById('updateBadgeLink');
        if (!badge || !link) return;
        const fill = s => s.replace('{version}', info.latest);
        document.getElementById('updateBadgeText').textContent = fill(t('updateAvailable', 'Update {version}'));
        link.title = fill(t('updateHow', '{version} is out. Update it from Cockpit, or on the server: sudo ezyspeech update'));
        if (info.url) link.href = info.url;
        badge.hidden = false;
    } catch (e) {
        // no answer is no news: the console works the same without it
    }
}

function updateThemeUI(theme) {
    // The sun and the moon are both in the button; the stylesheet shows the
    // one that matches the theme, so only the label changes here.
    const text = document.getElementById('themeText');
    if (text) {
        text.textContent = theme === 'dark'
            ? t('lightMode', 'Light Mode')
            : t('darkMode', 'Dark Mode');
    }
    // The masthead button names what it does, so it changes with the theme.
    const quick = document.getElementById('themeToggle');
    if (quick) {
        const label = theme === 'dark' ? t('lightMode', 'Light Mode') : t('darkMode', 'Dark Mode');
        quick.setAttribute('title', label);
        const words = document.getElementById('themeToggleText');
        if (words) words.textContent = label;
    }
}

function logout() {
    if (confirm('Are you sure you want to logout?')) {
        localStorage.removeItem('authToken');
        if (recognition && isRecording) {
            stopRecording();
        }
        if (socket) {
            socket.disconnect();
        }
        window.location.href = '/login';
    }
}

// Initialize on page load
document.addEventListener('DOMContentLoaded', async () => {
    // Apply saved theme
    const storedTheme = localStorage.getItem('theme') || 'light';
    paintTheme(storedTheme);
    updateThemeUI(storedTheme);

    // Load server config
    try {
        const response = await fetch('/api/config', {
            credentials: 'include',
            headers: {'Accept': 'application/json'}
        });
        const config = await response.json();

        // Prefer external URL if configured (for CF Tunnel or reverse proxy)
        if (config.mainServerUrl) {
            SERVER_URL = config.mainServerUrl;
        } else {
            // Fallback to building URL from protocol and port
            const protocol = config.mainServerProtocol || window.location.protocol.replace(':', '');
            SERVER_URL = `${protocol}://${window.location.hostname}:${config.mainServerPort}`;
        }

        trace('Main server URL:', SERVER_URL);
        pointCrossServerLinks();
    } catch (error) {
        console.error('Failed to load config:', error);
        SERVER_URL = `${window.location.protocol}//${window.location.hostname}:1915`;
        pointCrossServerLinks();
    }

    // Check authentication
    authToken = localStorage.getItem('authToken');
    if (!authToken) {
        window.location.href = '/login';
        return;
    }
    checkForUpdate();

    // Listen for display language changes
    const displayLangSelect = document.getElementById('displayLanguage');
    if (displayLangSelect) {
        displayLangSelect.addEventListener('change', () => {
            renderTranscriptions();
            updateRecordButton();
            updateSystemInfo();
        });
    }
    // What the console writes from script, written again in the new language
    // (the markup is i18n's): the theme button, the past services, and the
    // translation warning if one is showing.
    document.addEventListener('displaylanguagechange', () => {
        updateThemeUI(document.documentElement.classList.contains('pf-v6-theme-dark') ? 'dark' : 'light');
        renderServices();
        if (_lastHealth) showTranslationHealth(_lastHealth);
    });

    // Initialize app. The demo edition hears nothing: no microphone to ask for.
    if (document.documentElement.dataset.edition !== 'demo') loadAudioDevices();
    startSystemMonitor();
    connectWebSocket();
});

// Keyboard shortcuts
document.addEventListener('keydown', (e) => {
    const tag = (e.target && e.target.tagName) || '';
    const isText = tag === 'INPUT' || tag === 'TEXTAREA' || (e.target && e.target.isContentEditable);

    if (e.key === 'Escape') {
        hideAbout();
        hideShortcuts();
        hideInputModal();
        hideExportModal();
        closeMobileMenu();
        if (selectedItem) {
            cancelCorrection();
        }
        return;
    }

    // "?" opens shortcuts (allow even when select is focused; block only on text fields)
    if (e.key === '?' && !isText && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();
        showShortcuts();
        return;
    }

    if ((e.ctrlKey || e.metaKey) && e.key === 'r') {
        e.preventDefault();
        toggleRecording();
    }

    if ((e.ctrlKey || e.metaKey) && e.key === 's') {
        e.preventDefault();
        if (selectedItem) {
            saveCorrection();
        }
    }
});

function connectWebSocket() {
    trace('Connecting to WebSocket:', SERVER_URL);
    trace('Using token:', authToken ? 'Yes' : 'No');
    
    // Admin should use separate persistent client ID (distinct from user client)
    const adminClientIdKey = '_admin_client_id';
    let clientId = localStorage.getItem(adminClientIdKey);
    if (!clientId) {
        clientId = 'admin_' + Math.random().toString(36).substring(2, 15) + '_' + Date.now();
        localStorage.setItem(adminClientIdKey, clientId);
    }

    // Resolve target room: URL ?room= overrides localStorage; fall back to 'main'
    const urlParams = new URLSearchParams(window.location.search);
    const urlRoom = (urlParams.get('room') || '').trim();
    if (urlRoom && /^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$/.test(urlRoom)) {
        localStorage.setItem('_admin_room_id', urlRoom);
    }
    window.CURRENT_ROOM_ID = localStorage.getItem('_admin_room_id') || 'main';
    trace('Admin room scope:', window.CURRENT_ROOM_ID);

    socket = io(SERVER_URL, {
        transports: ['websocket', 'polling'],
        reconnection: true,
        reconnectionAttempts: 5,
        reconnectionDelay: 1000,
        query: {
            client_id: clientId,  // Send persistent client ID to server
            type: 'admin',  // Identify as admin client
            room: window.CURRENT_ROOM_ID
        }
    });

    socket.on('connect', () => {
        trace('WebSocket connected - SID:', socket.id);
        updateStatus(true);

        if (authToken) {
            trace('Sending admin_connect (room:', window.CURRENT_ROOM_ID, ')');
            socket.emit('admin_connect', {token: authToken, room: window.CURRENT_ROOM_ID});
        }
    });

    socket.on('translation_health', showTranslationHealth);

    socket.on('admin_connected', (response) => {
        trace('Admin connected response:', response);
        if (!response.success) {
            console.error('Admin connection rejected:', response.error);
            showToast('Session expired. Please login again.', 'danger');
            localStorage.removeItem('authToken');
            window.location.href = '/login';
        } else {
            if (response.room_id) {
                window.CURRENT_ROOM_ID = response.room_id;
                localStorage.setItem('_admin_room_id', response.room_id);
                updateRoomIndicator(response.room_id);
            }
            loadServices();
            fetchTranslationHistory();
        }
    });

    socket.on('room_switched', (response) => {
        if (response && response.success && response.room_id) {
            window.CURRENT_ROOM_ID = response.room_id;
            localStorage.setItem('_admin_room_id', response.room_id);
            updateRoomIndicator(response.room_id);
            showToast('Switched to room: ' + response.room_id, 'success');
            if (typeof refreshQrRoomDropdown === 'function') refreshQrRoomDropdown();
            updateSystemInfo();
        }
    });

    socket.on('clients_update', (data) => {
        // Live-update the room-scoped listener count in System Info
        if (data && data.room_id === (window.CURRENT_ROOM_ID || 'main')) {
            const el = document.getElementById('sys-clients');
            if (el) el.textContent = data.count ?? 0;
        }
    });

    socket.on('disconnect', () => {
        trace('Disconnected');
        updateStatus(false);
    });

    socket.on('connect_error', (error) => {
        console.error('Connection error:', error);
        updateStatus(false);
    });

    socket.on('error', (error) => {
        console.error('Socket error:', error);

        if (error.message && (error.message.includes('Unauthorized') || error.message.includes('Invalid token'))) {
            showToast('Session expired. Please login again.', 'danger');
            localStorage.removeItem('authToken');
            window.location.href = '/login';
        }
    });

    socket.on('history', (history) => {
        translations = history;
        renderTranscriptions();
    });

    socket.on('new_translation', (data) => {
        // Only process if not sent by this admin (server skips sender,
        // but handle edge cases like import from another admin)
        trace('Received translation:', data);
        const exists = translations.some(t => t.id === data.id);
        if (!exists) {
            translations.push(data);
            renderTranscriptions();
        }
    });

    // Confirmation that our transcription was stored with its server-assigned ID
    socket.on('transcription_confirmed', (data) => {
        trace('Transcription confirmed, id:', data.id);
        translations.push(data);
        renderTranscriptions();
    });

    socket.on('translation_corrected', (data) => {
        const index = translations.findIndex(t => t.id === data.id);
        if (index !== -1) {
            translations[index] = data;
            renderTranscriptions();
        }
    });

    socket.on('order_updated', (data) => {
        translations = data.translations;
        renderTranscriptions();
    });

    socket.on('history_cleared', () => {
        translations = [];
        renderTranscriptions();
        loadServices();
    });

    socket.on('items_deleted', (data) => {
        // Remove deleted items from translations array
        const idsToDelete = data.ids || [];
        translations = translations.filter(item => !idsToDelete.includes(item.id));
        renderTranscriptions();
    });
}

function updateStatus(connected) {
    const badge = document.getElementById('statusBadge');
    const icon = document.getElementById('statusBadgeIcon');
    // PatternFly's status label: the colour and the icon say the state
    // together, which is what its status variants are for. Short text, because
    // this sits in a masthead that has to fit a phone; the element's title
    // says which server it is.
    if (connected) {
        badge.className = 'pf-v6-c-label pf-m-success connection-badge online';
        badge.querySelector('.pf-v6-c-label__text').textContent = t('online', 'Online');
        if (icon) icon.innerHTML = svgIcon('check-circle');
    } else {
        badge.className = 'pf-v6-c-label pf-m-danger connection-badge offline';
        badge.querySelector('.pf-v6-c-label__text').textContent = t('offline', 'Offline');
        if (icon) icon.innerHTML = svgIcon('exclamation-circle');
    }
}

async function fetchTranslationHistory() {
    try {
        trace('Fetching translation history via HTTP...');
        const roomParam = window.CURRENT_ROOM_ID && window.CURRENT_ROOM_ID !== 'main'
            ? '?room=' + encodeURIComponent(window.CURRENT_ROOM_ID) : '';
        const response = await fetch(`${SERVER_URL}/api/history${roomParam}`, {
            credentials: 'include',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Accept': 'application/json'
            }
        });

        if (!response.ok) {
            console.warn(`Failed to fetch history: ${response.status}`);
            return;
        }

        const data = await response.json();
        if (data.success && Array.isArray(data.translations)) {
            translations = data.translations;
            trace(`Loaded ${data.count} transcriptions from server`);
            renderTranscriptions();
        }
    } catch (error) {
        console.error('Failed to fetch translation history:', error);
    }
}

async function loadAudioDevices() {
    const select = document.getElementById('deviceSelect');

    if (!('webkitSpeechRecognition' in window) && !('SpeechRecognition' in window)) {
        select.innerHTML = '<option>Not supported</option>';
        showToast('Web Speech API not supported! — Please use Chrome or Edge.', 'warning');
        return;
    }

    const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    recognition = new SpeechRecognition();

    recognition.continuous = true;
    recognition.interimResults = true;
    recognition.maxAlternatives = 1;

    try {
        const stream = await navigator.mediaDevices.getUserMedia({audio: true});
        const devices = await navigator.mediaDevices.enumerateDevices();
        const audioInputs = devices.filter(device => device.kind === 'audioinput');

        select.innerHTML = '<option>System Default</option>';
        stream.getTracks().forEach(track => track.stop());

        trace(`Speech Recognition initialized`);
        setupRecognitionHandlers();

    } catch (error) {
        console.error('Microphone access error:', error);
        select.innerHTML = '<option>Access denied</option>';
        showToast('Microphone access denied! — Please allow microphone access.', 'danger');
    }
}

function setupRecognitionHandlers() {
    if (!recognition) return;

    recognition.onstart = () => {
        trace('Speech recognition started');
        isRecording = true;
        updateRecordButton();
        updateInterimDisplay('Listening...', true);
        document.getElementById('autoRestartBadge').style.display = 'flex';
    };

    recognition.onend = () => {
        trace('Speech recognition ended');
        // A final result comes before this, and clears currentTempId; if it
        // is still set, the words sent as interim were let go of.
        abandonInterim();

        if (isRecording && autoRestartEnabled) {
            trace('Auto-restarting in 300ms...');
            clearTimeout(restartTimeout);
            restartTimeout = setTimeout(() => {
                if (isRecording) {
                    try {
                        recognition.start();
                        trace('Recognition restarted');
                    } catch (e) {
                        console.error('Restart failed:', e);
                        setTimeout(() => {
                            if (isRecording) {
                                try {
                                    recognition.start();
                                } catch (err) {
                                    console.error('Second restart failed:', err);
                                    isRecording = false;
                                    updateRecordButton();
                                    updateInterimDisplay('Error: Cannot restart', false);
                                }
                            }
                        }, 1000);
                    }
                }
            }, 300);
        } else {
            isRecording = false;
            currentTempId = null;
            updateRecordButton();
            updateInterimDisplay('Stopped', false);
            document.getElementById('autoRestartBadge').style.display = 'none';
        }
    };

    recognition.onerror = (event) => {
        console.error('Recognition error:', event.error);

        switch (event.error) {
            case 'no-speech':
                trace('No speech detected - will auto-restart');
                updateInterimDisplay('No speech detected...', true);
                break;

            case 'audio-capture':
                showToast('Cannot access microphone', 'danger');
                isRecording = false;
                updateRecordButton();
                updateInterimDisplay('Error: No microphone', false);
                document.getElementById('autoRestartBadge').style.display = 'none';
                break;

            case 'network':
                console.error('Network error - will retry');
                updateInterimDisplay('Network error, retrying...', true);
                break;

            case 'not-allowed':
                showToast('Microphone permission denied', 'danger');
                isRecording = false;
                updateRecordButton();
                updateInterimDisplay('Error: Permission denied', false);
                document.getElementById('autoRestartBadge').style.display = 'none';
                break;

            default:
                console.error('Unknown error:', event.error);
                updateInterimDisplay(`Error: ${event.error}`, true);
        }
    };

    recognition.onresult = (event) => {
        let interimTranscript = '';

        for (let i = event.resultIndex; i < event.results.length; i++) {
            const transcript = event.results[i][0].transcript;
            const confidence = event.results[i][0].confidence;

            if (event.results[i].isFinal) {
                trace(`SENDING FINAL: "${transcript}"`);
                // Send final with same temp_id so user-side replaces the interim card
                sendTranscription(transcript, confidence, true);
                currentTempId = null;  // Reset for next utterance
                updateInterimDisplay('Sent: ' + transcript.substring(0, 50) + '...', true);
                setTimeout(() => {
                    if (isRecording) {
                        updateInterimDisplay('Listening...', true);
                    }
                }, 500);
            } else {
                interimTranscript += transcript;
            }
        }

        if (interimTranscript.trim()) {
            // Generate temp_id for this utterance if not yet created
            if (!currentTempId) {
                currentTempId = 'rec_' + Date.now() + '_' + Math.random().toString(36).substr(2, 6);
            }
            // Throttle interim sends to max ~3/sec to avoid flooding
            if (!interimThrottleTimer) {
                sendTranscription(interimTranscript, 0.85, false);
                interimThrottleTimer = setTimeout(() => { interimThrottleTimer = null; }, 300);
            }
            updateInterimDisplay(interimTranscript, true);
        }
    };
}

/* The recogniser ended with words sent as interim and no final line for
   them (silence, a network blip, a restart). Listeners showing them are told
   to take them off; otherwise they stayed on every screen, untranslated. */
function abandonInterim() {
    if (!currentTempId) return;
    if (socket && socket.connected) socket.emit('cancel_interim', { temp_id: currentTempId });
    currentTempId = null;
}

function updateInterimDisplay(text, active) {
    const display = document.getElementById('interimDisplay');
    const textEl = document.getElementById('interimText');

    textEl.textContent = text;
    display.className = active ? 'interim-display active' : 'interim-display inactive';
}

function sendTranscription(text, confidence, isFinal = true) {
    if (!text || !socket || !socket.connected) {
        console.warn('Cannot send - no text or no connection');
        return;
    }

    const validation = validateText(text);
    if (!validation.valid) {
        console.error('Invalid input:', validation.error);
        updateInterimDisplay(validation.error, false);
        return;
    }

    const sanitizedText = validation.text;
    trace(`SENDING: "${sanitizedText}" (confidence: ${confidence}, final: ${isFinal})`);

    socket.emit('new_transcription', {
        text: sanitizedText,
        language: recognitionLanguage.split('-')[0],
        timestamp: new Date().toISOString(),
        confidence: confidence,
        is_final: isFinal,
        temp_id: currentTempId
    });

    if (isFinal) {
        updateInterimDisplay('Sent: ' + sanitizedText.substring(0, 50) + '...', true);
    }
}

function updateRecordButton() {
    const btn = document.getElementById('recordBtn');
    const langSelect = document.getElementById('sourceLangSelect');

    const shared = window.sharedI18n || {};
    const lang = window._displayLanguage || localStorage.getItem('displayLanguage') || (navigator.language || 'en').split('-')[0];

    const span = btn.querySelector('[data-i18n]') || btn;

    if (isRecording) {
        const text = (shared[lang] && shared[lang]['stopRecording']) || 'Stop Recording';
        span.textContent = text;
        btn.className = 'pf-v6-c-button pf-m-danger recording';
        btn.setAttribute('aria-pressed', 'true');
        langSelect.disabled = true;
    } else {
        const text = (shared[lang] && shared[lang]['startRecording']) || 'Start Recording';
        span.textContent = text;
        btn.className = 'pf-v6-c-button pf-m-primary';
        btn.setAttribute('aria-pressed', 'false');
        langSelect.disabled = false;
    }
}

async function toggleRecording() {
    if (!recognition) {
        showToast('Speech Recognition not initialized. Please refresh.', 'warning');
        return;
    }

    if (!isRecording) {
        isRecording = true;
        recognitionAttempts = 0;
        finalTranscript = '';
        recognition.lang = recognitionLanguage;
        updateRecordButton();

        try {
            recognition.start();
            lastSpeechTimestamp = Date.now();
            trace('Recognition started');
        } catch (error) {
            console.error('Start failed:', error);
            isRecording = false;
            updateRecordButton();
            showToast('Failed to start recording: ' + error.message, 'danger');
        }
    } else {
        stopRecording();
    }
}

function stopRecording() {
    trace('Stopping recording');
    isRecording = false;
    autoRestartEnabled = false;

    if (restartTimeout) {
        clearTimeout(restartTimeout);
        restartTimeout = null;
    }

    if (recognition) {
        recognition.stop();
    }

    updateRecordButton();
    document.getElementById('autoRestartBadge').style.display = 'none';

    setTimeout(() => {
        autoRestartEnabled = true;
    }, 1000);
}

function changeSourceLanguage() {
    if (isRecording) {
        showToast('Cannot change language while recording. Please stop recording first.', 'danger');
        const select = document.getElementById('sourceLangSelect');
        select.value = recognitionLanguage;
        return;
    }

    const select = document.getElementById('sourceLangSelect');
    const oldLang = recognitionLanguage;
    recognitionLanguage = select.value;
    trace(`Language: ${oldLang}${recognitionLanguage}`);
}

let draggedElement = null;
let draggedIndex = null;
let touchStartY = 0;
let touchElement = null;

/* ── ticked rows ──────────────────────────────────────────────────────────
   Ticking is for acting on several lines at once; clicking the row itself
   still opens the correction. Two gestures, because they do different things.

   Export and Delete live in the card header and are not there at all until
   something is ticked: a destructive button with no subject should not exist
   yet, and one that is always armed invites the accident. */
const bulkSelected = new Set();

function toggleRowSelected(id, on) {
    if (on) bulkSelected.add(id); else bulkSelected.delete(id);
    paintSelection();
}
window.toggleRowSelected = toggleRowSelected;

function toggleSelectAll(on) {
    bulkSelected.clear();
    if (on) translations.forEach(item => bulkSelected.add(item.id));
    renderTranscriptions();
}
window.toggleSelectAll = toggleSelectAll;

function paintSelection() {
    const bar = document.getElementById('selectionActions');
    const count = document.getElementById('selectionCount');
    if (!bar || !count) return;
    const n = bulkSelected.size;
    // Room for the actions is kept whether they are there or not, so ticking
    // the first line does not make the card taller. The attribute is cleared
    // as well: a template compiled before this changed still ships it, and a
    // server that has been up since then serves that markup with this script,
    // which would leave the actions hidden for good.
    bar.hidden = false;
    bar.classList.toggle('is-empty', n === 0);
    count.textContent = n
        ? t('selectedCount', '%n selected').replace('%n', String(n))
        : '';
    const all = document.getElementById('selectAllRows');
    if (all) {
        all.checked = n > 0 && n === translations.length;
        all.indeterminate = n > 0 && n < translations.length;
    }
}
window.paintSelection = paintSelection;

function selectedItems() {
    return translations.filter(item => bulkSelected.has(item.id));
}

function exportSelected() {
    const chosen = selectedItems();
    if (!chosen.length) return;
    exportData(chosen);
}
window.exportSelected = exportSelected;

function renderTranscriptions() {
    const list = document.getElementById('transcriptionsList');
    document.getElementById('itemCount').textContent = translations.length;

    // Define shared and lang at function scope for use throughout
    const shared = window.sharedI18n || {};
    const lang = window._displayLanguage || localStorage.getItem('displayLanguage') || (navigator.language || 'en').split('-')[0];

    if (translations.length === 0) {
        const noTrans = (shared[lang] && shared[lang]['noTranscriptionsYet']) || 'No transcriptions yet';
        const startHelp = (shared[lang] && shared[lang]['startRecordingHelp']) || 'Start recording to see transcriptions';
        // PatternFly's empty state, icon and all, is in the template as
        // #emptyStateTemplate rather than as a string here.
        list.replaceChildren();
        const tpl = document.getElementById('emptyStateTemplate');
        if (tpl) {
            const empty = tpl.content.cloneNode(true);
            empty.querySelector('.pf-v6-c-empty-state__title-text').textContent = noTrans;
            empty.querySelector('.pf-v6-c-empty-state__body').textContent = startHelp;
            list.appendChild(empty);
        }
        return;
    }

    // Display in reverse order (newest first)
    const reversed = [...translations].reverse();
    // PatternFly's grid table, as the design spec lays the console out: time,
    // what was recognised, and the correction that was made to it. The row
    // keeps .transcription-card because the drag handlers find rows by it.
    const correctLabel = (shared[lang] && shared[lang]['correct']) || 'Correct';
    list.innerHTML = reversed.map((item, index) => `
        <tr class="pf-v6-c-table__tr transcription-card ${selectedItem && selectedItem.id === item.id ? 'pf-m-selected selected' : ''}"
            role="row"
            draggable="true"
            data-id="${item.id}"
            data-index="${index}"
            onclick="selectItem(${item.id})"
            ondragstart="handleDragStart(event, ${index})"
            ondragend="handleDragEnd(event)"
            ondragover="handleDragOver(event)"
            ondrop="handleDrop(event, ${index})"
            ontouchstart="handleTouchStart(event, ${index})"
            ontouchmove="handleTouchMove(event)"
            ontouchend="handleTouchEnd(event)">
          <td class="pf-v6-c-table__check" role="cell">
            <input type="checkbox" aria-label="Select this line" data-select-id="${item.id}"
                   ${bulkSelected.has(item.id) ? 'checked' : ''}
                   onclick="event.stopPropagation();toggleRowSelected(${item.id}, this.checked)">
          </td>
          <td class="pf-v6-c-table__td table-drag" role="cell">
            <button class="pf-v6-c-button pf-m-plain drag-handle" type="button"
                    aria-label="Reorder this line"
                    onmousedown="event.stopPropagation()"
                    ontouchstart="event.stopPropagation()">${svgIcon('grip-vertical')}</button>
          </td>
          <td class="pf-v6-c-table__td card-time" role="cell" data-label="Time">${escapeHtml(item.timestamp)}</td>
          <td class="pf-v6-c-table__td card-text" role="cell" data-label="Recognised">${escapeHtml(item.original || item.corrected)}</td>
          <td class="pf-v6-c-table__td" role="cell" data-label="Correction">
            ${item.is_corrected
              ? `<span class="card-text">${escapeHtml(item.corrected)}</span>`
              : `<button class="pf-v6-c-button pf-m-inline pf-m-link" type="button" onclick="event.stopPropagation();selectItem(${item.id})"><span class="pf-v6-c-button__text">${correctLabel}</span></button>`}
          </td>
        </tr>
    `).join('');

    // A line that has gone cannot stay ticked.
    bulkSelected.forEach(id => {
        if (!translations.some(item => item.id === id)) bulkSelected.delete(id);
    });
    paintSelection();
}

function handleDragStart(event, index) {
    draggedElement = event.target;
    draggedIndex = index;
    event.target.classList.add('pf-m-dragging', 'dragging');
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/html', event.target.innerHTML);
}

function handleDragEnd(event) {
    event.target.classList.remove('pf-m-dragging', 'dragging');
    document.querySelectorAll('.transcription-card').forEach(card => {
        card.classList.remove('pf-m-drag-over', 'drag-over');
    });
}

function handleDragOver(event) {
    if (event.preventDefault) {
        event.preventDefault();
    }
    event.dataTransfer.dropEffect = 'move';

    const target = event.target.closest('.transcription-card');
    if (target && target !== draggedElement) {
        target.classList.add('pf-m-drag-over', 'drag-over');
    }

    return false;
}

function handleDrop(event, dropIndex) {
    if (event.stopPropagation) {
        event.stopPropagation();
    }

    event.target.closest('.transcription-card')?.classList.remove('pf-m-drag-over', 'drag-over');

    if (draggedIndex !== dropIndex) {
        reorderTranslations(draggedIndex, dropIndex);
    }

    return false;
}

function handleTouchStart(event, index) {
    if (!event.target.classList.contains('drag-handle')) {
        return;
    }

    event.preventDefault();
    touchElement = event.currentTarget;
    draggedIndex = index;
    touchStartY = event.touches[0].clientY;

    touchElement.classList.add('pf-m-dragging', 'dragging');
}

function handleTouchMove(event) {
    if (!touchElement) return;

    event.preventDefault();
    const touch = event.touches[0];
    const deltaY = touch.clientY - touchStartY;

    touchElement.style.transform = `translateY(${deltaY}px)`;
    touchElement.style.zIndex = '1000';

    const cards = document.querySelectorAll('.transcription-card');
    let targetIndex = -1;

    cards.forEach((card, idx) => {
        const rect = card.getBoundingClientRect();
        const cardMiddle = rect.top + rect.height / 2;

        if (touch.clientY < cardMiddle && idx > 0) {
            card.classList.add('pf-m-drag-over', 'drag-over');
            targetIndex = idx;
        } else {
            card.classList.remove('pf-m-drag-over', 'drag-over');
        }
    });
}

function handleTouchEnd(event) {
    if (!touchElement) return;

    event.preventDefault();

    touchElement.style.transform = '';
    touchElement.style.zIndex = '';
    touchElement.classList.remove('pf-m-dragging', 'dragging');

    const cards = document.querySelectorAll('.transcription-card');
    let dropIndex = -1;

    cards.forEach((card, idx) => {
        if (card.classList.contains('drag-over')) {
            dropIndex = idx;
            card.classList.remove('pf-m-drag-over', 'drag-over');
        }
    });

    if (dropIndex !== -1 && dropIndex !== draggedIndex) {
        reorderTranslations(draggedIndex, dropIndex);
    }

    touchElement = null;
    draggedIndex = null;
}

function reorderTranslations(fromIndex, toIndex) {
    const actualFromIndex = translations.length - 1 - fromIndex;
    const actualToIndex = translations.length - 1 - toIndex;

    const [removed] = translations.splice(actualFromIndex, 1);
    translations.splice(actualToIndex, 0, removed);

    socket.emit('update_order', {translations});

    renderTranscriptions();
}

function handleCheckboxClick(event, id) {
    event.stopPropagation();
    selectItem(id);
}

function selectItem(id) {
    const item = translations.find(t => t.id === id);
    if (!item) return;

    // Clicking the row that is already selected clears the selection. A row
    // that highlights on click and then will not let go reads as stuck.
    if (selectedItem && selectedItem.id === id) {
        clearSelection();
        return;
    }

    selectedItem = item;

    document.getElementById('originalText').value = item.original;
    document.getElementById('correctedText').value = item.corrected;

    renderTranscriptions();

    // Correcting is a dialog now, opened from the line it belongs to. A panel
    // held open beside the list spent most of its life empty.
    const dialog = document.getElementById('correctionModal');
    if (dialog) {
        dialog.classList.add('modal-overlay--open');
        setTimeout(() => document.getElementById('correctedText').focus(), 60);
    }
}

function clearSelection() {
    const dialog = document.getElementById('correctionModal');
    if (dialog) dialog.classList.remove('modal-overlay--open');
    selectedItem = null;
    const original = document.getElementById('originalText');
    const corrected = document.getElementById('correctedText');
    if (original) original.value = '';
    if (corrected) corrected.value = '';
    renderTranscriptions();
}

function addNewItem() {
    showInputModal({
        title: 'Add Transcription',
        label: 'Enter transcription text:',
        onConfirm: function (text) {
            if (!text) return;
            const validation = validateText(text);
            if (!validation.valid) {
                showToast(validation.error, 'danger');
                return;
            }
            // In the language the console is set to hear: it was sent as
            // "manual", which the listeners' header showed as the language.
            const heard = document.getElementById('sourceLangSelect');
            socket.emit('new_transcription', {
                text: validation.text,
                language: (heard && heard.value) || 'en-US'
            });
        }
    });
}

function editSelected() {
    if (!selectedItem) {
        showToast('Please select an item to edit', 'warning');
        return;
    }
    document.getElementById('correctedText').focus();
}

function deleteSelected() {
    // The button is not on screen unless something is ticked, so this is a
    // guard rather than a message anyone should ever see.
    const ids = [...bulkSelected];
    if (!ids.length) return;

    if (!confirm(t('confirmDelete', 'Delete %n line(s)?').replace('%n', String(ids.length)))) {
        return;
    }
    socket.emit('delete_items', { ids: ids });
    bulkSelected.clear();
    paintSelection();
}

function saveCorrection() {
    if (!selectedItem) {
        showToast('No item selected', 'warning');
        return;
    }

    const corrected = document.getElementById('correctedText').value.trim();

    const validation = validateText(corrected);
    if (!validation.valid) {
        showToast(validation.error, 'danger');
        return;
    }

    socket.emit('correct_translation', {
        id: selectedItem.id,
        corrected_text: validation.text
    });

    showToast('Correction saved and broadcasted to all clients!', 'success');

    setTimeout(() => {
        cancelCorrection();
    }, 500);
}

function cancelCorrection() {
    clearSelection();
}

function clearHistory() {
    if (!confirm(t('clearConfirm', 'Clear this service from the screens?\n\n'
        + 'Its transcript is kept under Past services, where it can be deleted.'))) return;
    socket.emit('clear_history');
}

/* ── Past services ─────────────────────────────────────────────────────────
   A second view of the console, at #past-services: each room's lines on a
   day, a card a month, with a link that opens that service's transcript on
   the listener server. Refreshed when the view is opened, when the console
   connects or clears, and every two minutes while it is open. */
let _services = [];
// The row's three actions, as icons: the page writes them once into
// #serviceIcons (render_admin.py), so the paths are PatternFly's own.
const _SVC_ICONS = {};
document.addEventListener('DOMContentLoaded', () => {
    const tpl = document.getElementById('serviceIcons');
    if (!tpl) return;
    tpl.content.querySelectorAll('[data-icon]').forEach(el => {
        _SVC_ICONS[el.dataset.icon] = '<span class="pf-v6-c-button__icon">' + el.innerHTML + '</span>';
    });
});

function _servicesShown() {
    return window.location.hash === '#past-services';
}

/* Which view the address names. The console's own places (#hearing,
   #transcript) are scrolled to once their view is showing, since the
   browser looked for them while it was hidden. */
function showView() {
    const services = _servicesShown();
    const consoleView = document.getElementById('viewConsole');
    const servicesView = document.getElementById('viewServices');
    if (!consoleView || !servicesView) return;
    consoleView.hidden = services;
    servicesView.hidden = !services;
    document.querySelectorAll('#sidebar .pf-v6-c-nav__link[data-view]').forEach(link => {
        const on = services ? link.dataset.view === 'services'
            : link.getAttribute('href') === (window.location.hash || '#hearing');
        link.classList.toggle('pf-m-current', on);
        if (on) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
    });
    if (services) {
        window.scrollTo(0, 0);
        loadServices();
    } else {
        const place = document.querySelector(window.location.hash || '#hearing');
        if (place && window.location.hash) requestAnimationFrame(() => place.scrollIntoView());
        if (place && window.markPlace) window.markPlace(place.id);
    }
}
window.addEventListener('hashchange', showView);
document.addEventListener('DOMContentLoaded', showView);

async function loadServices() {
    try {
        const data = await _adminFetch('/api/transcripts');
        _services = data.services || [];
    } catch (e) {
        console.warn('loadServices failed:', e);
        return;
    }
    renderServices();
}

function _serviceUrl(s) {
    return (SERVER_URL || window.location.origin) + s.path;
}

function _displayLang() {
    return window._displayLanguage || 'en';
}

function _serviceDate(day) {
    try {
        return new Date(day + 'T12:00:00').toLocaleDateString(_displayLang(), {
            weekday: 'short', month: 'short', day: 'numeric',
        });
    } catch (e) {
        return day;
    }
}

function _monthName(month) {
    try {
        return new Date(month + '-15T12:00:00').toLocaleDateString(_displayLang(), {
            year: 'numeric', month: 'long',
        });
    } catch (e) {
        return month;
    }
}

function _serviceRow(s, i) {
    const label = (key, text) => escapeHtml(t(key, text));
    return `
        <tr class="pf-v6-c-table__tr" role="row">
          <td class="pf-v6-c-table__td" role="cell" data-label="${label('svcDate', 'Date')}">${escapeHtml(_serviceDate(s.date))}</td>
          <td class="pf-v6-c-table__td" role="cell" data-label="${label('svcRoom', 'Room')}">${escapeHtml(s.room_name || s.room_id)}</td>
          <td class="pf-v6-c-table__td" role="cell" data-label="${label('svcTime', 'Time')}">${escapeHtml(s.first)}–${escapeHtml(s.last)}</td>
          <td class="pf-v6-c-table__td" role="cell" data-label="${label('svcLines', 'Lines')}">${s.lines}</td>
          <td class="pf-v6-c-table__td pf-v6-c-table__action pf-m-fit-content" role="cell">
            <div class="services-actions">
              <a class="pf-v6-c-button pf-m-plain" href="${escapeHtml(_serviceUrl(s))}" target="_blank" rel="noopener"
                 title="${label('svcOpen', 'Open')}" aria-label="${label('svcOpen', 'Open')}">${_SVC_ICONS.open || ''}</a>
              <button class="pf-v6-c-button pf-m-plain" type="button" onclick="copyServiceLink(${i})"
                      title="${label('svcCopyLink', 'Copy link')}" aria-label="${label('svcCopyLink', 'Copy link')}">${_SVC_ICONS.copy || ''}</button>
              <button class="pf-v6-c-button pf-m-plain pf-m-danger" type="button" onclick="deleteService(${i})"
                      title="${label('svcDelete', 'Delete')}" aria-label="${label('svcDelete', 'Delete')}">${_SVC_ICONS.trash || ''}</button>
            </div>
          </td>
        </tr>`;
}

function renderServices() {
    const months = document.getElementById('servicesMonths');
    if (!months) return;
    const empty = document.getElementById('servicesEmpty');
    const toolbar = document.getElementById('servicesToolbar');
    const rail = document.getElementById('servicesRail');
    const jump = document.getElementById('servicesJumpList');
    const subtitle = document.getElementById('servicesSubtitle');
    const roomSel = document.getElementById('servicesRoom');

    // The room filter, when there is more than one room to choose between.
    const rooms = [...new Map(_services.map(s => [s.room_id, s.room_name || s.room_id])).entries()];
    const chosen = roomSel && rooms.some(([id]) => id === roomSel.value) ? roomSel.value : '';
    if (roomSel) {
        roomSel.innerHTML = `<option value="">${escapeHtml(t('svcAllRooms', 'All rooms'))}</option>`
            + rooms.map(([id, name]) => `<option value="${escapeHtml(id)}"${id === chosen ? ' selected' : ''}>${escapeHtml(name)}</option>`).join('');
    }
    if (toolbar) toolbar.hidden = rooms.length < 2;

    const shown = _services.map((s, i) => [s, i]).filter(([s]) => !chosen || s.room_id === chosen);
    const lines = shown.reduce((n, [s]) => n + (s.lines || 0), 0);
    if (subtitle) {
        subtitle.textContent = shown.length
            ? t('svcSummary', '{services} services · {lines} lines')
                .replace('{services}', shown.length).replace('{lines}', lines)
            : '';
    }
    if (empty) empty.hidden = !!shown.length;

    // A card a month, newest first, as the list already is.
    const byMonth = new Map();
    shown.forEach(([s, i]) => {
        const m = s.date.slice(0, 7);
        if (!byMonth.has(m)) byMonth.set(m, []);
        byMonth.get(m).push([s, i]);
    });
    months.innerHTML = [...byMonth.entries()].map(([m, rows]) => `
        <div class="section">
          <div class="pf-v6-c-card" id="svc-${m}">
            <div class="pf-v6-c-card__title">
              <h2 class="pf-v6-c-card__title-text">${escapeHtml(_monthName(m))}
                <span class="pf-v6-c-badge pf-m-read">${rows.length}</span></h2>
            </div>
            <div class="pf-v6-c-card__body">
              <table class="pf-v6-c-table pf-m-compact pf-m-grid-md services-table" role="grid"
                     aria-label="${escapeHtml(_monthName(m))}">
                <thead class="pf-v6-c-table__thead">
                  <tr class="pf-v6-c-table__tr" role="row">
                    <th class="pf-v6-c-table__th" role="columnheader" scope="col">${escapeHtml(t('svcDate', 'Date'))}</th>
                    <th class="pf-v6-c-table__th" role="columnheader" scope="col">${escapeHtml(t('svcRoom', 'Room'))}</th>
                    <th class="pf-v6-c-table__th" role="columnheader" scope="col">${escapeHtml(t('svcTime', 'Time'))}</th>
                    <th class="pf-v6-c-table__th" role="columnheader" scope="col">${escapeHtml(t('svcLines', 'Lines'))}</th>
                    <td class="pf-v6-c-table__td" role="columnheader"></td>
                  </tr>
                </thead>
                <tbody class="pf-v6-c-table__tbody" role="rowgroup">${rows.map(([s, i]) => _serviceRow(s, i)).join('')}</tbody>
              </table>
            </div>
          </div>
        </div>`).join('');

    // The months, on the rail, as the console lists its cards. A button
    // rather than a link: the address names the view, not a month in it.
    if (rail) rail.hidden = byMonth.size < 2;
    if (jump) {
        jump.innerHTML = [...byMonth.keys()].map((m, k) => `
            <li class="pf-v6-c-jump-links__item${k === 0 ? ' pf-m-current' : ''}">
              <span class="pf-v6-c-jump-links__link"><button class="pf-v6-c-button pf-m-link" type="button"
                  onclick="jumpToMonth(this, 'svc-${m}')"><span class="pf-v6-c-button__text"><span
                  class="pf-v6-c-jump-links__link-text">${escapeHtml(_monthName(m))}</span></span></button></span></li>`).join('');
    }
}

function jumpToMonth(btn, id) {
    const card = document.getElementById(id);
    if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
    document.querySelectorAll('#servicesJumpList .pf-v6-c-jump-links__item')
        .forEach(li => li.classList.toggle('pf-m-current', li.contains(btn)));
}

async function copyServiceLink(i) {
    const s = _services[i];
    if (!s) return;
    const url = _serviceUrl(s);
    try {
        await navigator.clipboard.writeText(url);
        showToast(t('svcLinkCopied', 'Link copied'), 'success');
    } catch (e) {
        // A console opened over plain http has no clipboard API: the link is
        // offered to copy by hand instead.
        window.prompt(t('svcCopyThisLink', 'Copy this link'), url);
    }
}

async function deleteService(i) {
    const s = _services[i];
    if (!s) return;
    const what = `${s.room_name || s.room_id}, ${_serviceDate(s.date)}`;
    if (!confirm(t('svcDeleteConfirm', 'Delete the transcript of {service}?\n\n'
        + 'Its links stop working, and its lines leave the screens. This cannot be undone.')
        .replace('{service}', what))) return;
    try {
        await _adminFetch('/api/transcripts/' + encodeURIComponent(s.room_id) + '/'
            + encodeURIComponent(s.date), { method: 'DELETE' });
        showToast(t('svcDeleted', 'Transcript deleted'), 'success');
    } catch (e) {
        showToast(e.message, 'danger');
    }
    loadServices();
}

setInterval(() => { if (!document.hidden && authToken && _servicesShown()) loadServices(); }, 120000);

function exportData(subset) {
    // Called with nothing from the action list, meaning the whole transcript;
    // called with the ticked rows from the card header.
    const rows = subset && subset.length ? subset : translations;
    if (!rows.length) {
        showToast(t('nothingToExport', 'No data to export'), 'warning');
        return;
    }
    window.__exportSubset = subset && subset.length ? subset : null;
    showExportModal();
}

function handleImportFile(event) {
    const file = event.target.files[0];
    if (!file) return;

    // Validate file type
    if (!file.name.endsWith('.json')) {
        showToast('Please select a JSON file', 'danger');
        return;
    }

    const reader = new FileReader();
    reader.onload = (e) => {
        try {
            const content = e.target.result;
            const data = JSON.parse(content);
            
            // Validate data structure
            if (!data.translations || !Array.isArray(data.translations)) {
                showToast('Invalid JSON format. Expected {translations: []}', 'danger');
                return;
            }

            // Validate each translation object has required fields
            const requiredFields = ['id', 'original', 'corrected'];
            for (const item of data.translations) {
                for (const field of requiredFields) {
                    if (!(field in item)) {
                        showToast(`Missing required field: ${field}`, 'danger');
                        return;
                    }
                }
            }

            importTranslations(data.translations);
        } catch (error) {
            showToast(`Error parsing JSON: ${error.message}`, 'danger');
            console.error('JSON parse error:', error);
        }
    };
    reader.readAsText(file);

    // Reset file input
    event.target.value = '';
}

function importTranslations(translationsToImport) {
    if (translationsToImport.length === 0) {
        showToast('No translations to import', 'warning');
        return;
    }

    const confirmed = confirm(
        `Ready to import ${translationsToImport.length} translation(s).\n\n` +
        `This will add them to your transcriptions.\n\n` +
        `Continue?`
    );

    if (!confirmed) return;

    trace(`Importing ${translationsToImport.length} translations...`);

    // Show progress
    let imported = 0;
    let failed = 0;

    // Send each translation via socket
    for (const item of translationsToImport) {
        const validation = validateText(item.corrected);
        if (!validation.valid) {
            console.warn(`Skipping invalid translation: ${item.corrected}`);
            failed++;
            continue;
        }

        // Emit import event to server
        socket.emit('import_transcription', {
            id: item.id,
            original: item.original,
            corrected: item.corrected,
            timestamp: item.timestamp || new Date().toISOString(),
            is_corrected: item.is_corrected || true,
            language: item.language || 'imported',
            confidence: item.confidence || 0.95
        });

        imported++;
    }

    showToast(`Import completed! — ${imported} transcription(s) imported ${failed > 0 ? `${failed} skipped (validation failed)` : 'No errors'}`, 'danger');
    
    trace(`Import completed: ${imported}/${translationsToImport.length}`);
}

function startSystemMonitor() {
    updateSystemInfo();
    setInterval(updateSystemInfo, 2000);
    // Refresh analytics every 10 s
    refreshAnalytics();
    setInterval(refreshAnalytics, 10000);
}

async function updateSystemInfo() {
    try {
        const roomSuffix = '?room=' + encodeURIComponent(window.CURRENT_ROOM_ID || 'main');
        const response = await fetch(`${SERVER_URL}/api/health${roomSuffix}`, {
            method: 'GET',
            credentials: 'include',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Accept': 'application/json'
            }
        });
        const data = await response.json();

        const timestamp = new Date().toLocaleString('en-US', {
            month: '2-digit',
            day: '2-digit',
            year: 'numeric',
            hour: '2-digit',
            minute: '2-digit',
            second: '2-digit',
            hour12: false
        });

        // Counters
        const sysClients = document.getElementById('sys-clients');
        const sysTranscriptions = document.getElementById('sys-transcriptions');
        if (sysClients) sysClients.textContent = data.clients ?? 0;
        if (sysTranscriptions) sysTranscriptions.textContent = data.translations ?? 0;

        // Recording label
        const sysRecording = document.getElementById('sys-recording');
        if (sysRecording) {
            const shared = window.sharedI18n || {};
            const lang = window._displayLanguage || localStorage.getItem('displayLanguage') || (navigator.language || 'en').split('-')[0];
            const activeText = (shared[lang] && shared[lang]['active']) || 'Active';
            const stoppedText = (shared[lang] && shared[lang]['stopped']) || 'Stopped';
            if (isRecording) {
                sysRecording.className = 'pf-v6-c-label pf-m-green';
                sysRecording.innerHTML = `<span class="pf-v6-c-label__content"><span class="pf-v6-c-label__text">${activeText}</span></span>`;
            } else {
                sysRecording.className = 'pf-v6-c-label';
                sysRecording.innerHTML = `<span class="pf-v6-c-label__content"><span class="pf-v6-c-label__text">${stoppedText}</span></span>`;
            }
        }

        // Language label
        const sysLanguage = document.getElementById('sys-language');
        if (sysLanguage) {
            sysLanguage.innerHTML = `<span class="pf-v6-c-label__content"><span class="pf-v6-c-label__text mono">${escapeHtml(recognitionLanguage || 'en-US')}</span></span>`;
        }
    } catch (error) {
        console.error('Failed to fetch system info:', error);
    }
}

// ── Feature 2: Send Announcement ───────────────────────────────────────
function sendAnnouncement() {
    const textEl     = document.getElementById('announcementText');
    const durationEl = document.getElementById('announcementDuration');
    const typeEl     = document.getElementById('announcementType');
    if (!textEl || !socket) return;

    const text = textEl.value.trim();
    if (!text) {
        showToast('Please enter an announcement message.', 'warning');
        return;
    }

    socket.emit('send_announcement', {
        text:     text,
        duration: parseInt(durationEl?.value ?? '10000', 10),
        type:     typeEl?.value ?? 'info',
    });

    // Use a one-shot timeout to detect failure without capturing global errors
    const tid = setTimeout(() => {
        showToast('Announcement may not have reached the server.', 'warning');
    }, 5000);

    socket.once('announcement_sent', () => {
        clearTimeout(tid);
        showToast('Announcement sent to all viewers!', 'success', 3000);
        textEl.value = '';
    });
}

// ── Feature 9: Session Analytics ───────────────────────────────────────
async function refreshAnalytics() {
    if (!authToken) return;
    try {
        const res = await fetch(`${SERVER_URL}/api/analytics`, {
            method: 'GET',
            credentials: 'include',
            headers: { 'Authorization': `Bearer ${authToken}`, 'Accept': 'application/json' }
        });
        if (!res.ok) return;
        const d = await res.json();

        const set = (id, val) => {
            const el = document.getElementById(id);
            if (el) el.textContent = val ?? '—';
        };
        set('stat-duration',     d.duration_display);
        set('stat-peak',         d.peak_clients);
        set('stat-words',        d.total_words);
        set('stat-translations', d.total_transcriptions);
        set('stat-bible-refs',   d.total_bible_refs);

        // The database row count was a third way of saying the same number,
        // wearing a pill that made storage look like a status. What the card
        // says instead is when it last heard anything.
        const stamp = document.getElementById('statsUpdated');
        if (stamp) {
            stamp.textContent = new Date().toLocaleTimeString([], {
                hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
            });
        }
    } catch (err) {
        console.debug('Analytics fetch error:', err);
    }
}

// For text and for attribute values alike. The innerHTML trick it replaced
// left quotes as they were, so a value written into an attribute could close
// it; nothing that reaches one today can hold a quote, and now nothing can.
// The same as the listener page's (user/render.js).
function escapeHtml(text) {
    if (text === null || text === undefined) return '';
    return String(text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#x27;');
}

trace('EzySpeechTranslate Admin Panel Ready');
trace('Keyboard Shortcuts:');
trace('   Ctrl+R: Toggle recording');
trace('   Ctrl+S: Save correction');
trace('   Escape: Cancel selection');

// ── Bible Source Translation (admin) ─────────────────────────────────────────

/**
 * Load available translations from PrayerPulse via the user server proxy,
 * and populate the source translation selector with the current saved value.
 */
async function loadBibleSourceTranslation() {
    const sel = document.getElementById('adminBibleSourceSelect');
    const status = document.getElementById('adminBibleSaveStatus');
    if (!sel) return;

    try {
        // Fetch language list (proxied via user server)
        const langResp = await fetch(`${SERVER_URL}/api/bible/languages`);
        if (!langResp.ok) {
            sel.innerHTML = '<option value="">Bible detection not enabled</option>';
            return;
        }
        const langData = await langResp.json();

        // Fetch current saved value
        let currentSrc = 'KJV';
        try {
            const srcResp = await fetch(`${SERVER_URL}/api/bible/source-translation`);
            if (srcResp.ok) {
                const d = await srcResp.json();
                currentSrc = d.source_translation || 'KJV';
            }
        } catch (e) { /* use default */ }

        sel.innerHTML = '';
        langData.forEach(group => {
            const og = document.createElement('optgroup');
            og.label = group.language;
            (group.translations || []).forEach(t => {
                const o = document.createElement('option');
                o.value = t.short_name;
                o.textContent = `${t.short_name} — ${t.full_name}`;
                og.appendChild(o);
            });
            sel.appendChild(og);
        });

        sel.value = currentSrc;
        if (status) status.textContent = `Current: ${currentSrc}`;
    } catch (e) {
        if (sel) sel.innerHTML = '<option value="">Error loading translations</option>';
        console.warn('loadBibleSourceTranslation failed:', e);
    }
}

/**
 * Save the selected source translation to the user server (requires admin JWT).
 */
async function saveBibleSourceTranslation() {
    const sel = document.getElementById('adminBibleSourceSelect');
    const status = document.getElementById('adminBibleSaveStatus');
    if (!sel || !sel.value) return;

    const token = localStorage.getItem('adminToken') || sessionStorage.getItem('adminToken') || '';
    if (!token) {
        if (status) status.textContent = 'Not authenticated';
        return;
    }

    try {
        const resp = await fetch(`${SERVER_URL}/api/bible/source-translation`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${token}`,
            },
            body: JSON.stringify({ source_translation: sel.value }),
        });
        const data = await resp.json();
        if (resp.ok && data.updated) {
            if (status) status.textContent = `Saved: ${sel.value}`;
            showToast(`Bible source set to ${sel.value}`, 'success');
        } else {
            if (status) status.textContent = `${data.error || 'Failed'}`;
        }
    } catch (e) {
        if (status) status.textContent = 'Network error';
        console.warn('saveBibleSourceTranslation failed:', e);
    }
}

// Load Bible source translation after the admin panel initialises
// (SERVER_URL is set by initAdminPanel → we wait for DOMContentLoaded +
//  a short delay to ensure the server URL is resolved)
document.addEventListener('DOMContentLoaded', () => {
    setTimeout(() => loadBibleSourceTranslation(), 1500);
});

// ─── QR Code Generator ────────────────────────────────────────────────────────
let _qrInstance = null;

function generateQR() {
    const lang = document.getElementById('qrLangSelect').value;
    const roomSel = document.getElementById('qrRoomSelect');
    const roomChoice = roomSel ? roomSel.value : '';
    const effectiveRoom = roomChoice || (window.CURRENT_ROOM_ID || 'main');
    const base = (typeof SERVER_URL !== 'undefined' && SERVER_URL)
        ? SERVER_URL
        : `${window.location.protocol}//${window.location.hostname}:1915`;
    const params = new URLSearchParams();
    if (effectiveRoom && effectiveRoom !== 'main') params.set('room', effectiveRoom);
    if (lang) params.set('lang', lang);
    const qs = params.toString();
    const url = qs ? `${base}/?${qs}` : base + '/';

    const container = document.getElementById('qrCanvas');
    container.innerHTML = '';  // clear previous

    _qrInstance = new QRCode(container, {
        text: url,
        width: 220,
        height: 220,
        colorDark: '#000000',
        colorLight: '#ffffff',
        correctLevel: QRCode.CorrectLevel.M
    });

    document.getElementById('qrUrlLabel').textContent = url;
    document.getElementById('qrOutput').style.display = 'block';
}

function downloadQR() {
    const container = document.getElementById('qrCanvas');
    const img = container.querySelector('img');
    const canvas = container.querySelector('canvas');

    let dataUrl;
    if (canvas) {
        dataUrl = canvas.toDataURL('image/png');
    } else if (img) {
        // qrcodejs may render as <img> in some browsers — convert via canvas
        const c = document.createElement('canvas');
        c.width = img.naturalWidth || 220;
        c.height = img.naturalHeight || 220;
        c.getContext('2d').drawImage(img, 0, 0);
        dataUrl = c.toDataURL('image/png');
    } else {
        return;
    }

    const lang = document.getElementById('qrLangSelect').value || 'default';
    const roomSel = document.getElementById('qrRoomSelect');
    const room = (roomSel && roomSel.value) || (window.CURRENT_ROOM_ID || 'main');
    const a = document.createElement('a');
    a.href = dataUrl;
    a.download = `audience-qr-${room}-${lang}.png`;
    a.click();
}

// Populate the QR room dropdown from /api/rooms
async function refreshQrRoomDropdown() {
    const sel = document.getElementById('qrRoomSelect');
    if (!sel) return;
    try {
        const data = await _adminFetch('/api/rooms');
        const rooms = data.rooms || [];
        // Preserve selection
        const prev = sel.value;
        sel.innerHTML = '';
        const auto = document.createElement('option');
        auto.value = '';
        auto.textContent = '— Auto (current room: ' + (window.CURRENT_ROOM_ID || 'main') + ') —';
        sel.appendChild(auto);
        rooms.forEach(r => {
            const opt = document.createElement('option');
            opt.value = r.room_id;
            opt.textContent = (r.display_name || r.room_id) + ' (' + r.room_id + ')';
            sel.appendChild(opt);
        });
        sel.value = prev;
    } catch (e) {
        console.warn('refreshQrRoomDropdown failed:', e);
    }
}
window.refreshQrRoomDropdown = refreshQrRoomDropdown;
// Refresh whenever the user opens the QR section (cheap; user-initiated)
document.addEventListener('DOMContentLoaded', () => {
    setTimeout(() => { if (typeof refreshQrRoomDropdown === 'function') refreshQrRoomDropdown(); }, 1600);
});


// ═════════════════════════════════════════════════════════════════
// Multi-room & Glossary management
// ═════════════════════════════════════════════════════════════════

function updateRoomIndicator(roomId) {
    const el = document.getElementById('currentRoomLabel');
    if (el) el.textContent = roomId || 'main';
}

async function _adminFetch(url, opts = {}) {
    opts.headers = Object.assign(
        { 'Content-Type': 'application/json' },
        opts.headers || {},
        authToken ? { 'Authorization': 'Bearer ' + authToken } : {}
    );
    const resp = await fetch(url, opts);
    let data = {};
    try { data = await resp.json(); } catch (_) { /* noop */ }
    if (!resp.ok || data.success === false) {
        throw new Error(data.error || ('HTTP ' + resp.status));
    }
    return data;
}

async function loadRoomList() {
    try {
        const data = await _adminFetch('/api/rooms');
        return data.rooms || [];
    } catch (e) {
        console.warn('loadRoomList failed:', e);
        return [];
    }
}

async function createRoom() {
    const rid = (prompt('Room ID (letters, digits, _ or -):') || '').trim();
    if (!rid) return;
    if (!/^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$/.test(rid)) {
        showToast('Invalid room ID', 'danger');
        return;
    }
    const name = (prompt('Display name:', rid) || rid).trim();
    try {
        await _adminFetch('/api/rooms', {
            method: 'POST',
            body: JSON.stringify({ room_id: rid, display_name: name })
        });
        showToast('Room created: ' + rid, 'success');
        await refreshRoomDropdown();
        if (typeof refreshQrRoomDropdown === 'function') await refreshQrRoomDropdown();
    } catch (e) {
        showToast('Create failed: ' + e.message, 'danger');
    }
}

async function switchRoom(targetRoom) {
    if (!targetRoom) return;
    if (!socket || !socket.connected) {
        showToast('Not connected', 'warning');
        return;
    }
    socket.emit('admin_switch_room', { room: targetRoom });
}

async function deleteRoom(roomId) {
    if (!roomId || roomId === 'main') {
        showToast('Cannot delete default room', 'warning');
        return;
    }
    if (!confirm('Delete room "' + roomId + '"? This is a soft delete; messages remain in DB.')) return;
    try {
        await _adminFetch('/api/rooms/' + encodeURIComponent(roomId), { method: 'DELETE' });
        showToast('Room deleted', 'success');
        await refreshRoomDropdown();
        if (typeof refreshQrRoomDropdown === 'function') await refreshQrRoomDropdown();
    } catch (e) {
        showToast('Delete failed: ' + e.message, 'danger');
    }
}

async function refreshRoomDropdown() {
    const sel = document.getElementById('roomSelect');
    if (!sel) return;
    const rooms = await loadRoomList();
    sel.innerHTML = '';
    rooms.forEach(r => {
        const opt = document.createElement('option');
        opt.value = r.room_id;
        opt.textContent = (r.display_name || r.room_id) + ' (' + (r.listeners || 0) + ')';
        if (r.room_id === window.CURRENT_ROOM_ID) opt.selected = true;
        sel.appendChild(opt);
    });
}

// ── Glossary CRUD ────────────────────────────────────────────────
async function loadGlossary() {
    const roomParam = window.CURRENT_ROOM_ID && window.CURRENT_ROOM_ID !== 'main'
        ? '?room=' + encodeURIComponent(window.CURRENT_ROOM_ID)
        : '';
    try {
        const data = await _adminFetch('/api/glossary' + roomParam);
        return data.entries || [];
    } catch (e) {
        console.warn('loadGlossary failed:', e);
        return [];
    }
}

async function renderGlossaryTable() {
    const tbody = document.getElementById('glossaryTableBody');
    if (!tbody) return;
    const entries = await loadGlossary();
    tbody.innerHTML = '';
    if (!entries.length) {
        tbody.innerHTML = '<tr class="pf-v6-c-table__tr"><td class="pf-v6-c-table__td" colspan="6">No glossary entries</td></tr>';
        return;
    }
    entries.forEach(e => {
        // PatternFly styles rows and cells through :where(.pf-v6-c-table__tr),
        // so a bare <tr> built here would get no styling at all.
        const tr = document.createElement('tr');
        tr.className = 'pf-v6-c-table__tr';
        const scope = e.room_id ? e.room_id : '(global)';
        // The colour class written whole, as page_css.py needs it
        const flag = (name, colourClass) =>
            `<span class="pf-v6-c-label ${colourClass} pf-m-compact"><span class="pf-v6-c-label__content"><span class="pf-v6-c-label__text">${name}</span></span></span>`;
        tr.innerHTML = `
            <td class="pf-v6-c-table__td" data-label="Scope">${escapeHTML(scope)}</td>
            <td class="pf-v6-c-table__td" data-label="Source">${escapeHTML(e.source_term)}</td>
            <td class="pf-v6-c-table__td" data-label="Lang">${escapeHTML(e.target_lang)}</td>
            <td class="pf-v6-c-table__td" data-label="Translation">${escapeHTML(e.translation)}</td>
            <td class="pf-v6-c-table__td" data-label="Flags">${e.case_sensitive ? flag('Case sensitive', 'pf-m-blue') : ''} ${e.enabled ? '' : flag('Off', 'pf-m-grey')}</td>
            <td class="pf-v6-c-table__td pf-v6-c-table__action">
                <button class="pf-v6-c-button pf-m-plain" type="button" aria-label="Remove entry" data-id="${Number(e.id)}" onclick="removeGlossaryEntry(${Number(e.id)})">&times;</button>
            </td>
        `;
        tbody.appendChild(tr);
    });
}

function escapeHTML(s) {
    return String(s == null ? '' : s)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

async function addGlossaryEntry() {
    const src = (document.getElementById('glossarySource').value || '').trim();
    const lang = (document.getElementById('glossaryLang').value || '').trim();
    const tgt = (document.getElementById('glossaryTranslation').value || '').trim();
    const caseSensitive = document.getElementById('glossaryCaseSensitive').checked;
    const scope = document.getElementById('glossaryScope').value;  // '' = global, else room id
    if (!src || !lang || !tgt) {
        showToast('All fields required', 'warning');
        return;
    }
    try {
        await _adminFetch('/api/glossary', {
            method: 'POST',
            body: JSON.stringify({
                source_term: src, target_lang: lang, translation: tgt,
                case_sensitive: caseSensitive,
                room: scope || null,
            })
        });
        document.getElementById('glossarySource').value = '';
        document.getElementById('glossaryTranslation').value = '';
        showToast('Glossary entry added', 'success');
        await renderGlossaryTable();
    } catch (e) {
        showToast('Add failed: ' + e.message, 'danger');
    }
}

async function removeGlossaryEntry(id) {
    if (!confirm('Delete glossary entry?')) return;
    try {
        await _adminFetch('/api/glossary/' + id, { method: 'DELETE' });
        showToast('Deleted', 'success');
        await renderGlossaryTable();
    } catch (e) {
        showToast('Delete failed: ' + e.message, 'danger');
    }
}

// Expose handlers for inline onclick attributes
window.createRoom = createRoom;
window.deleteRoom = deleteRoom;
window.switchRoom = switchRoom;
window.refreshRoomDropdown = refreshRoomDropdown;
window.renderGlossaryTable = renderGlossaryTable;
window.addGlossaryEntry = addGlossaryEntry;
window.removeGlossaryEntry = removeGlossaryEntry;

// ──────────────────────────────────────────
// Recording lock (per-room) + Config editor
// ──────────────────────────────────────────

// Browser-side SHA-256 with SubtleCrypto + pure-JS fallback
async function _adminSha256Hex(str) {
    try {
        if (window.crypto && window.crypto.subtle) {
            const buf = new TextEncoder().encode(str);
            const hashBuf = await window.crypto.subtle.digest('SHA-256', buf);
            return Array.from(new Uint8Array(hashBuf))
                .map(b => b.toString(16).padStart(2, '0')).join('');
        }
    } catch (_) { /* fall through */ }
    // Pure-JS fallback
    function rr(n, x) { return (x >>> n) | (x << (32 - n)); }
    const K = [0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
        0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
        0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
        0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
        0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2];
    let H = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
    const bytes = new TextEncoder().encode(str);
    const len = bytes.length;
    const blocks = Math.ceil((len + 9) / 64);
    const padded = new Uint8Array(blocks * 64);
    padded.set(bytes);
    padded[len] = 0x80;
    const dv = new DataView(padded.buffer);
    dv.setUint32(padded.length - 4, (len * 8) & 0xffffffff, false);
    for (let i = 0; i < blocks; i++) {
        const W = new Array(64);
        for (let j = 0; j < 16; j++) W[j] = dv.getUint32(i * 64 + j * 4, false);
        for (let j = 16; j < 64; j++) {
            const s0 = rr(7,W[j-15]) ^ rr(18,W[j-15]) ^ (W[j-15]>>>3);
            const s1 = rr(17,W[j-2])  ^ rr(19,W[j-2])  ^ (W[j-2]>>>10);
            W[j] = (W[j-16] + s0 + W[j-7] + s1) >>> 0;
        }
        let [a,b,c,d,e,f,g,h] = H;
        for (let j = 0; j < 64; j++) {
            const S1 = rr(6,e)^rr(11,e)^rr(25,e);
            const ch = (e&f)^(~e&g);
            const t1 = (h+S1+ch+K[j]+W[j]) >>> 0;
            const S0 = rr(2,a)^rr(13,a)^rr(22,a);
            const maj = (a&b)^(a&c)^(b&c);
            const t2 = (S0+maj) >>> 0;
            h=g; g=f; f=e; e=(d+t1)>>>0; d=c; c=b; b=a; a=(t1+t2)>>>0;
        }
        H = H.map((v,idx)=>([a,b,c,d,e,f,g,h][idx]+v)>>>0);
    }
    return H.map(v => v.toString(16).padStart(8,'0')).join('');
}

// Returns the current room id (matches multi-room module helper).
function _currentRoomId() {
    return (typeof window !== 'undefined' && window.CURRENT_ROOM_ID) || 'main';
}

// Raw fetch variant — returns {ok, status, data} instead of throwing on 4xx.
async function _adminFetchRaw(url, opts = {}) {
    opts.headers = Object.assign(
        { 'Content-Type': 'application/json' },
        opts.headers || {},
        (typeof authToken !== 'undefined' && authToken) ? { 'Authorization': 'Bearer ' + authToken } : {}
    );
    const resp = await fetch(url, opts);
    let data = {};
    try { data = await resp.json(); } catch (_) { /* noop */ }
    return { ok: resp.ok, status: resp.status, data };
}

// Try to acquire the recording lock. If locked by another admin, open the
// takeover modal so the user can enter a password.
async function _tryAcquireRecording(force, passwordHash) {
    const body = { room: _currentRoomId() };
    if (force) body.force = true;
    if (passwordHash) body.password_hash = passwordHash;
    if (typeof socket !== 'undefined' && socket && socket.id) body.sid = socket.id;
    return await _adminFetchRaw('/api/recording/acquire', {
        method: 'POST',
        body: JSON.stringify(body),
    });
}

function _openRecordingLockModal(ownerName) {
    const modal = document.getElementById('recordingLockModal');
    if (!modal) return;
    const lbl = document.getElementById('recordingLockOwner');
    if (lbl) lbl.textContent = ownerName || 'Another admin';
    const pw = document.getElementById('recordingLockPassword');
    if (pw) { pw.value = ''; setTimeout(() => pw.focus(), 50); }
    modal.classList.add('modal-overlay--open');
}

async function confirmForceRecording() {
    const pw = document.getElementById('recordingLockPassword');
    const pwd = pw ? pw.value : '';
    if (!pwd) {
        if (typeof showToast === 'function') showToast('Enter admin password', 'warning');
        return;
    }
    let hash;
    try { hash = await _adminSha256Hex(pwd); }
    catch (e) {
        if (typeof showToast === 'function') showToast('Hash failed: ' + e.message, 'danger');
        return;
    }
    const res = await _tryAcquireRecording(true, hash);
    if (res.ok && res.data.success) {
        window.closeRecordingLock && window.closeRecordingLock();
        if (typeof showToast === 'function') showToast('Took over recording. Starting…', 'success');
        // Resume normal recording start
        await _startRecognitionAfterLock();
    } else if (res.status === 401) {
        if (typeof showToast === 'function') showToast('Wrong password', 'danger');
    } else {
        if (typeof showToast === 'function')
            showToast('Force-stop failed: ' + (res.data.error || res.status), 'danger');
    }
}
window.confirmForceRecording = confirmForceRecording;

// Actually start the SpeechRecognition session (after lock acquired).
async function _startRecognitionAfterLock() {
    if (typeof recognition === 'undefined' || !recognition) return;
    try {
        isRecording = true;
        if (typeof recognitionAttempts !== 'undefined') recognitionAttempts = 0;
        finalTranscript = '';
        recognition.lang = recognitionLanguage;
        updateRecordButton();
        recognition.start();
        if (typeof lastSpeechTimestamp !== 'undefined') lastSpeechTimestamp = Date.now();
        trace('Recognition started (lock acquired)');
    } catch (error) {
        console.error('Start failed:', error);
        isRecording = false;
        updateRecordButton();
        if (typeof showToast === 'function')
            showToast('Failed to start recording: ' + error.message, 'danger');
        // Release the server-side lock we just acquired
        _releaseRecording();
    }
}

async function _releaseRecording() {
    try {
        await _adminFetchRaw('/api/recording/release', {
            method: 'POST',
            body: JSON.stringify({ room: _currentRoomId() }),
        });
    } catch (_) { /* best-effort */ }
}

// Override toggleRecording with a lock-aware wrapper.
const _origToggleRecording = (typeof toggleRecording !== 'undefined') ? toggleRecording : null;
const _origStopRecording = (typeof stopRecording !== 'undefined') ? stopRecording : null;

window.toggleRecording = async function () {
    if (typeof recognition === 'undefined' || !recognition) {
        if (typeof showToast === 'function')
            showToast('Speech Recognition not initialized. Please refresh.', 'warning');
        return;
    }
    if (isRecording) {
        // Stop path — release lock first
        if (_origStopRecording) _origStopRecording();
        await _releaseRecording();
        return;
    }
    // Start path — try to acquire lock
    const res = await _tryAcquireRecording(false);
    if (res.ok && res.data.success) {
        await _startRecognitionAfterLock();
        return;
    }
    if (res.status === 423) {
        const ownerName = (res.data.owner && res.data.owner.username) || 'Another admin';
        _openRecordingLockModal(ownerName);
        return;
    }
    if (typeof showToast === 'function')
        showToast('Could not start recording: ' + (res.data.error || res.status), 'danger');
};

// Also wrap stopRecording so manual stop calls release the lock.
window.stopRecording = function () {
    if (_origStopRecording) _origStopRecording();
    _releaseRecording();
};

// Handle force-stopped notification (admin was kicked by another admin).
if (typeof socket !== 'undefined' && socket && socket.on) {
    socket.on('recording_force_stopped', function (data) {
        if (!data || data.room_id !== _currentRoomId()) return;
        if (isRecording && _origStopRecording) _origStopRecording();
        if (typeof showToast === 'function')
            showToast('Your recording was stopped by ' + (data.by || 'another admin'), 'warning');
    });
}

// ── Config editor ────────────────────────────────────────────────────
function _jwtUsername() {
    try {
        const payload = JSON.parse(atob(
            authToken.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')
        ));
        return payload.username || 'admin';
    } catch (_) { return 'admin'; }
}

async function confirmConfigPassword() {
    const inp = document.getElementById('configPasswordInput');
    const pwd = inp ? inp.value : '';
    if (!pwd) {
        if (typeof showToast === 'function') showToast('Enter password', 'warning');
        return;
    }
    let hash;
    try { hash = await _adminSha256Hex(pwd); }
    catch (e) {
        if (typeof showToast === 'function') showToast('Hash failed: ' + e.message, 'danger');
        return;
    }
    try {
        const resp = await fetch('/api/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username: _jwtUsername(), password_hash: hash }),
        });
        if (resp.ok) {
            window.closeConfigPasswordGate && window.closeConfigPasswordGate();
            window.location.href = '/config';
        } else {
            if (typeof showToast === 'function') showToast('Wrong password', 'danger');
            if (inp) { inp.value = ''; inp.focus(); }
        }
    } catch (e) {
        if (typeof showToast === 'function') showToast('Request failed: ' + e.message, 'danger');
    }
}
window.confirmConfigPassword = confirmConfigPassword;
/* ── Printed cards ─────────────────────────────────────────────────────────
   The QR code above, on a card to cut out and leave on the tables or pin up:
   the church's name, what it is, three steps, the address. Two to an A4
   sheet. Printed from this page; while it prints, only the sheet shows. */
function rememberQRCardName(value) {
    try { localStorage.setItem('qrCardName', value); } catch (e) { /* fine */ }
}

document.addEventListener('DOMContentLoaded', () => {
    const field = document.getElementById('qrCardName');
    if (!field) return;
    try { field.value = localStorage.getItem('qrCardName') || ''; } catch (e) { /* fine */ }
});

function printQRCards() {
    const label = document.getElementById('qrUrlLabel');
    if (!label || !label.textContent) generateQR();
    const url = document.getElementById('qrUrlLabel').textContent;
    const name = (document.getElementById('qrCardName') || {}).value || '';
    const sheet = document.getElementById('qrPrintSheet');
    const card = () => `
        <section class="qr-card">
          ${name ? `<p class="qr-card-name">${escapeHtml(name)}</p>` : ''}
          <h1 class="qr-card-title">${escapeHtml(t('qrc_title', 'Live translation'))}</h1>
          <div class="qr-card-code"></div>
          <ol class="qr-card-steps">
            <li>${escapeHtml(t('qrc_step1', 'Scan this with your phone camera.'))}</li>
            <li>${escapeHtml(t('qrc_step2', 'Choose the language you read.'))}</li>
            <li>${escapeHtml(t('qrc_step3', 'No app and no sign-in needed.'))}</li>
          </ol>
          <p class="qr-card-url">${escapeHtml(url)}</p>
        </section>`;
    sheet.innerHTML = card() + card();
    // Drawn at print size, not scaled up from the 220px one on screen.
    sheet.querySelectorAll('.qr-card-code').forEach(box => {
        new QRCode(box, { text: url, width: 512, height: 512, colorDark: '#000000',
                          colorLight: '#ffffff', correctLevel: QRCode.CorrectLevel.M });
    });
    const done = () => {
        document.documentElement.classList.remove('printing-qr');
        window.removeEventListener('afterprint', done);
    };
    window.addEventListener('afterprint', done);
    document.documentElement.classList.add('printing-qr');
    // qrcodejs draws into a canvas and then an <img>; give it the frame.
    setTimeout(() => window.print(), 150);
}

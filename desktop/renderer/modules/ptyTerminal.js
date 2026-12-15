/**
 * HarnessMesh — Interactive PTY Terminal UI
 *
 * Connects the Terminal drawer to the backend PTY bridge:
 *   POST   /api/pty/sessions             -> { session_id, cwd?, shell?, ... }
 *   WS     /api/pty/ws/{session_id}      -> send {type:'input', data} | {type:'resize', cols, rows}
 *                                          receive {type:'output', data}
 *   DELETE /api/pty/sessions/{id}
 *
 * Rendering:
 *   - Uses xterm.js when `window.Terminal` is available (zero extra npm installs:
 *     we optionally lazy-load a vendored ./vendor/xterm.bundle.js if it exists).
 *   - Otherwise a clean built-in ANSI-safe fallback terminal with a transcript,
 *     command input, Ctrl+C interrupt, Clear, Reconnect and a backend badge.
 *
 * Cleanup: the WebSocket is closed and the PTY session is deleted on panel close
 * and on page unload.
 */

const ANSI_COLOR_CLASSES = {
    30: 'pty-fg-black', 31: 'pty-fg-red', 32: 'pty-fg-green', 33: 'pty-fg-yellow',
    34: 'pty-fg-blue', 35: 'pty-fg-magenta', 36: 'pty-fg-cyan', 37: 'pty-fg-white',
    90: 'pty-fg-bright-black', 91: 'pty-fg-bright-red', 92: 'pty-fg-bright-green', 93: 'pty-fg-bright-yellow',
    94: 'pty-fg-bright-blue', 95: 'pty-fg-bright-magenta', 96: 'pty-fg-bright-cyan', 97: 'pty-fg-bright-white',
    40: 'pty-bg-black', 41: 'pty-bg-red', 42: 'pty-bg-green', 43: 'pty-bg-yellow',
    44: 'pty-bg-blue', 45: 'pty-bg-magenta', 46: 'pty-bg-cyan', 47: 'pty-bg-white',
    100: 'pty-bg-bright-black', 101: 'pty-bg-bright-red', 102: 'pty-bg-bright-green', 103: 'pty-bg-bright-yellow',
    104: 'pty-bg-bright-blue', 105: 'pty-bg-bright-magenta', 106: 'pty-bg-bright-cyan', 107: 'pty-bg-bright-white'
};

const MAX_FALLBACK_CHARS = 200000;

function escapeHtml(text) {
    return String(text == null ? '' : text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

/**
 * Convert a chunk containing ANSI escape sequences to ANSI-safe HTML.
 * Non-SGR escape sequences (cursor moves, erase, OSC, etc.) are stripped so
 * nothing unsafe can reach the DOM. State persists across chunks via `carry`.
 */
export function ansiToHtml(text, carry = { fg: null, bg: null, bold: false, classes: [] }) {
    const src = String(text == null ? '' : text);
    let out = '';
    let i = 0;
    const classes = carry.classes || [];
    let bold = !!carry.bold;
    const removeWhere = (pred) => {
        for (let k = classes.length - 1; k >= 0; k--) {
            if (pred(classes[k])) classes.splice(k, 1);
        }
    };

    const spanOpen = () => (classes.length ? `<span class="${classes.join(' ')}">` : '<span>');
    let open = false;
    const closeIfOpen = () => { if (open) { out += '</span>'; open = false; } };

    const applyCodes = (codes) => {
        if (!codes.length) codes = [0];
        codes.forEach(code => {
            const n = Number(code);
            if (!Number.isFinite(n) || n === 0) {
                carry.fg = null; carry.bg = null; bold = false; classes.length = 0;
            } else if (n === 1) {
                bold = true; if (!classes.includes('pty-bold')) classes.push('pty-bold');
            } else if (n === 2) {
                if (!classes.includes('pty-dim')) classes.push('pty-dim');
            } else if (n === 3) {
                if (!classes.includes('pty-italic')) classes.push('pty-italic');
            } else if (n === 4) {
                if (!classes.includes('pty-underline')) classes.push('pty-underline');
            } else if (n === 7) {
                if (!classes.includes('pty-reverse')) classes.push('pty-reverse');
            } else if (n === 22) {
                bold = false;
                removeWhere(c => c === 'pty-bold' || c === 'pty-dim');
            } else if (n === 23) {
                removeWhere(c => c === 'pty-italic');
            } else if (n === 24) {
                removeWhere(c => c === 'pty-underline');
            } else if (n === 27) {
                removeWhere(c => c === 'pty-reverse');
            } else if (ANSI_COLOR_CLASSES[n]) {
                const cls = ANSI_COLOR_CLASSES[n];
                const isBg = cls.startsWith('pty-bg-');
                removeWhere(c => isBg ? c.startsWith('pty-bg-') : c.startsWith('pty-fg-'));
                classes.push(cls);
                if (isBg) carry.bg = cls; else carry.fg = cls;
            }
        });
        carry.bold = bold;
    };

    let buf = '';
    const flush = () => {
        if (!buf) return;
        closeIfOpen();
        if (classes.length || bold) { open = true; out += spanOpen(); }
        out += escapeHtml(buf);
        buf = '';
    };

    while (i < src.length) {
        const ch = src[i];
        if (ch === '\x1b') {
            const next = src[i + 1];
            if (next === '[') {
                // CSI sequence: ESC [ params final
                let j = i + 2;
                while (j < src.length && /[0-9;?]/.test(src[j])) j++;
                if (j >= src.length) break; // incomplete — drop tail
                const final = src[j];
                const params = src.slice(i + 2, j);
                if (final === 'm') {
                    flush();
                    applyCodes(params.split(';').filter(p => p !== '' && !p.startsWith('?')));
                } else if (final === 'K') {
                    // Erase in line — ignore
                } else if (final === 'J') {
                    // Erase in display — ignore
                }
                // Other CSI (cursor movements, etc.) are silently ignored.
                i = j + 1;
                continue;
            }
            if (next === ']') {
                // OSC sequence: terminated by BEL or ST (ESC \)
                let j = i + 2;
                while (j < src.length && src[j] !== '\x07' && !(src[j] === '\x1b' && src[j + 1] === '\\')) j++;
                i = j < src.length ? (src[j] === '\x07' ? j + 1 : j + 2) : src.length;
                continue;
            }
            if (next === '(' || next === ')') { i += 3; continue; }
            i += 2;
            continue;
        }
        if (ch === '\r') {
            // Keep CR out of buffered text; treat CRLF as newline, bare CR ignored
            if (src[i + 1] === '\n') { buf += '\n'; i += 2; continue; }
            i += 1; continue;
        }
        if (ch === '\b') {
            // Backspace: drop last char of current buffer (approximate)
            buf = buf.slice(0, -1);
            i++; continue;
        }
        if (ch === '\x07' || ch === '\x00') { i++; continue; }
        buf += ch;
        i++;
    }
    flush();
    closeIfOpen();
    return out;
}

let ctx = {
    apiRequest: null,
    showToast: () => {},
    getTarget: () => 'repo',
    getWsBase: () => null
};
let els = {};
let bound = false;

let session = null;        // { id, ws, kind: 'xterm' | 'fallback', backend }
let xterm = null;
let fitAddon = null;
let fallbackState = null;  // { buffer: string, carry: object, history: [], historyIndex: -1 }
let resizeObserver = null;
let resizeTimer = null;
let reconnectAttempts = 0;
let manualClose = false;
let status = 'closed';     // closed | connecting | open | error | exited

function setBadge(text, kind = 'neutral') {
    const badge = document.getElementById('ptyBackendBadge');
    if (!badge) return;
    badge.textContent = text;
    badge.dataset.kind = kind;
    badge.className = `pty-badge pty-badge-${kind}`;
}

function connectStatusText() {
    switch (status) {
        case 'connecting': return 'Connecting…';
        case 'open': return 'Connected';
        case 'error': return 'Disconnected';
        case 'exited': return 'Session exited';
        default: return 'Idle';
    }
}

function updateControls() {
    const connected = status === 'open';
    const reconnectBtn = document.getElementById('ptyReconnectBtn');
    const input = document.getElementById('ptyFallbackInput');
    if (reconnectBtn) reconnectBtn.disabled = status === 'connecting';
    if (input) {
        input.disabled = false; // still allow typing (will attempt reconnect on submit)
        input.placeholder = connected
            ? 'Type a command and press Enter (Ctrl+C interrupts)…'
            : `${connectStatusText()} — press Enter or Reconnect to start a PTY`;
    }
    const dot = document.getElementById('ptyStatusDot');
    if (dot) dot.dataset.status = status;
}

function computeWsUrl(sessionId) {
    let base = null;
    try { base = typeof ctx.getWsBase === 'function' ? ctx.getWsBase() : null; } catch (e) { base = null; }
    if (!base) {
        if (window.harnessConfig && window.harnessConfig.wsUrl) base = window.harnessConfig.wsUrl;
        else if (window.location && /^https?:/.test(window.location.protocol)) base = window.location.origin.replace(/^http/, 'ws') + '/ws/events';
        else base = 'ws://127.0.0.1:8765/ws/events';
    }
    try {
        const u = new URL(base, window.location?.href || 'http://127.0.0.1:8765');
        u.pathname = `/api/pty/ws/${encodeURIComponent(sessionId)}`;
        u.search = '';
        return u.toString();
    } catch (e) {
        const root = String(base).replace(/\/ws\/.*$/, '').replace(/\/+$/, '');
        return `${root}/api/pty/ws/${encodeURIComponent(sessionId)}`;
    }
}

// ==========================================
// Rendering backends
// ==========================================

function scrollFallback() {
    const out = document.getElementById('ptyFallbackScreen');
    if (out) out.scrollTop = out.scrollHeight;
}

function appendFallbackRaw(raw) {
    if (!fallbackState) fallbackState = { buffer: '', carry: { classes: [], bold: false }, history: [], historyIndex: -1 };
    let text = String(raw == null ? '' : raw);
    // Normalize CRLF / CR to LF for the line-based transcript.
    text = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
    // Handle backspace sequences from the PTY line editor.
    while (text.includes('\b')) {
        text = text.replace(/[^\n]\b/g, '').replace(/\b/g, '');
    }
    fallbackState.buffer += text;
    if (fallbackState.buffer.length > MAX_FALLBACK_CHARS) {
        fallbackState.buffer = fallbackState.buffer.slice(-MAX_FALLBACK_CHARS);
    }
    const out = document.getElementById('ptyFallbackScreen');
    if (!out) return;
    out.innerHTML = ansiToHtml(fallbackState.buffer, fallbackState.carry) + '<span class="pty-cursor"></span>';
    scrollFallback();
}

function clearFallback() {
    if (fallbackState) {
        fallbackState.buffer = '';
        fallbackState.carry = { classes: [], bold: false };
    }
    const out = document.getElementById('ptyFallbackScreen');
    if (out) out.innerHTML = '';
}

function renderChunk(raw) {
    if (session && session.kind === 'xterm' && xterm) {
        try { xterm.write(String(raw == null ? '' : raw)); return; } catch (e) { /* fall back below */ }
    }
    appendFallbackRaw(raw);
}

function ensureXterm(container) {
    if (!window.Terminal) return false;
    try {
        if (!xterm) {
            const Ctor = window.Terminal;
            xterm = new Ctor({
                cursorBlink: true,
                convertEol: true,
                fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
                fontSize: 13,
                theme: { background: '#141414', foreground: '#e5e5e5', cursor: '#e5e5e5' }
            });
            if (window.FitAddon && window.FitAddon.FitAddon) {
                fitAddon = new window.FitAddon.FitAddon();
                xterm.loadAddon(fitAddon);
            }
            if (typeof xterm.onData === 'function') {
                xterm.onData(data => sendInput(data));
            }
            if (typeof xterm.onResize === 'function') {
                xterm.onResize(({ cols, rows }) => sendResize(cols, rows));
            }
            if (container.dataset.xtermMounted !== '1') {
                container.innerHTML = '';
                xterm.open(container);
                container.dataset.xtermMounted = '1';
            }
        }
        return true;
    } catch (e) {
        console.warn('[HarnessMesh] xterm.js failed to initialise, using fallback terminal:', e);
        xterm = null;
        return false;
    }
}

function fitXterm() {
    if (fitAddon) {
        try { fitAddon.fit(); } catch (e) { /* ignore */ }
    }
    if (session && session.kind === 'xterm') sendResize();
}

function terminalDimensions() {
    if (session && session.kind === 'xterm' && xterm) {
        return { cols: xterm.cols || 80, rows: xterm.rows || 24 };
    }
    const screen = document.getElementById('ptyFallbackScreen');
    if (screen) {
        const cols = Math.max(40, Math.floor((screen.clientWidth || 640) / 7.8));
        const rows = Math.max(10, Math.floor((screen.clientHeight || 300) / 17));
        return { cols, rows };
    }
    return { cols: 80, rows: 24 };
}

// ==========================================
// WS transport
// ==========================================

function wsSend(obj) {
    if (!session || !session.ws) return false;
    if (session.ws.readyState !== WebSocket.OPEN) return false;
    try { session.ws.send(JSON.stringify(obj)); return true; } catch (e) { return false; }
}

function sendInput(data) {
    if (data == null) return false;
    return wsSend({ type: 'input', data: String(data) });
}

function sendResize(cols, rows) {
    const dims = (cols && rows) ? { cols, rows } : terminalDimensions();
    return wsSend({ type: 'resize', cols: dims.cols, rows: dims.rows });
}

async function deleteSession(sessionId) {
    if (!sessionId) return;
    try {
        if (typeof ctx.apiRequest === 'function') {
            // Fire-and-forget; apiRequest may reject when the session already exited.
            await ctx.apiRequest(`/api/pty/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' });
        } else if (window.fetch) {
            const base = (window.harnessConfig && window.harnessConfig.apiBase) || '';
            fetch(`${base}/api/pty/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' }).catch(() => {});
        }
    } catch (e) { /* best-effort cleanup */ }
}

/** Close WS + DELETE the current PTY session without UI side effects. */
export function closeSession() {
    manualClose = true;
    const cur = session;
    if (!cur) return;
    session = null;
    try {
        if (cur.ws) {
            cur.ws.onopen = null;
            cur.ws.onmessage = null;
            cur.ws.onerror = null;
            cur.ws.onclose = null;
            if (cur.ws.readyState === WebSocket.OPEN || cur.ws.readyState === WebSocket.CONNECTING) {
                cur.ws.close(1000, 'client closing');
            }
        }
    } catch (e) { /* ignore */ }
    deleteSession(cur.id);
}

/** Open a PTY session and attach its WebSocket. */
export async function connect() {
    closeSession();
    manualClose = false;
    status = 'connecting';
    setBadge('PTY · connecting…', 'pending');
    updateControls();

    const backendLabel = `PTY · ${ctx.getTarget ? ctx.getTarget() || 'repo' : 'repo'}`;

    let created = null;
    try {
        if (typeof ctx.apiRequest !== 'function') throw new Error('API client unavailable');
        const target = typeof ctx.getTarget === 'function' ? ctx.getTarget() : 'repo';
        const state = ctx.getState ? ctx.getState() : {};
        const activeTaskId = state && state.activeTask ? state.activeTask.id : null;
        const body = {};
        if (target && target !== 'repo') {
            const agent = (state.agents || []).find(a => a && a.id === target);
            if (agent && agent.workdir) {
                body.cwd = agent.workdir;
                body.agent_id = agent.id;
            }
        }
        if (activeTaskId) body.task_id = activeTaskId;
        created = await ctx.apiRequest('/api/pty/sessions', { method: 'POST', body });
    } catch (err) {
        if (manualClose) return null;
        status = 'error';
        setBadge('PTY unavailable', 'error');
        updateControls();
        renderChunk(`\r\n[PTY unavailable: ${err && err.message ? err.message : err}]\r\n`);
        return null;
    }

    if (manualClose) {
        // Panel was closed while the POST was in flight — clean up immediately.
        const id = created && (created.session_id || created.id || created.pty_id);
        if (id) deleteSession(id);
        return null;
    }

    const id = created && (created.session_id || created.id || created.pty_id);
    if (!id) {
        status = 'error';
        setBadge('PTY error', 'error');
        updateControls();
        renderChunk('\r\n[PTY error: server did not return a session_id]\r\n');
        return null;
    }

    const container = document.getElementById('ptyXtermContainer');
    const kind = (container && ensureXterm(container)) ? 'xterm' : 'fallback';
    const fallbackWrap = document.getElementById('ptyFallbackWrap');
    if (fallbackWrap) fallbackWrap.hidden = kind !== 'fallback';
    if (container) container.hidden = kind !== 'xterm';
    setBadge(`${backendLabel} · ${kind === 'xterm' ? 'xterm.js' : 'built-in ANSI'}`, 'pending');

    const ws = new WebSocket(computeWsUrl(id));
    session = { id, ws, kind, backend: created };
    if (kind === 'xterm' && typeof xterm.clear === 'function') xterm.clear();

    ws.onopen = () => {
        if (session && session.ws !== ws) return;
        status = 'open';
        reconnectAttempts = 0;
        setBadge(`${backendLabel} · ${kind === 'xterm' ? 'xterm.js' : 'built-in ANSI'}`, 'ok');
        updateControls();
        setTimeout(fitXterm, 30);
    };
    ws.onmessage = (ev) => {
        if (session && session.ws !== ws) return;
        let msg = null;
        try { msg = JSON.parse(ev.data); } catch (e) { msg = null; }
        if (msg && typeof msg === 'object') {
            if (msg.type === 'output' && typeof msg.data === 'string') {
                renderChunk(msg.data);
            } else if (msg.type === 'exit' || msg.type === 'closed') {
                status = 'exited';
                setBadge(`${backendLabel} · exited`, 'warn');
                updateControls();
                renderChunk(`\r\n[Process ${msg.exit_code !== undefined ? `exited with code ${msg.exit_code}` : 'exited'}]\r\n`);
            } else if (msg.type === 'error' && msg.message) {
                renderChunk(`\r\n[PTY error: ${msg.message}]\r\n`);
            }
        } else if (typeof ev.data === 'string') {
            renderChunk(ev.data);
        }
    };
    ws.onerror = () => {
        if (session && session.ws !== ws) return;
        if (status === 'connecting') status = 'error';
        setBadge(`${backendLabel} · connection error`, 'error');
        updateControls();
    };
    ws.onclose = () => {
        if (session && session.ws !== ws) return;
        if (manualClose) return;
        const wasOpen = status === 'open';
        if (status !== 'exited') status = 'error';
        setBadge(`${backendLabel} · ${status === 'exited' ? 'exited' : 'disconnected'}`, status === 'exited' ? 'warn' : 'error');
        updateControls();
        if (wasOpen) renderChunk('\r\n[Disconnected — click Reconnect to start a new PTY session]\r\n');
    };
    return id;
}

// ==========================================
// Fallback terminal interaction
// ==========================================

function fallbackEnsureHistory() {
    if (!fallbackState) fallbackState = { buffer: '', carry: { classes: [], bold: false }, history: [], historyIndex: -1 };
}

function fallbackSubmit() {
    const input = document.getElementById('ptyFallbackInput');
    if (!input) return;
    const cmd = input.value;
    input.value = '';
    if (fallbackState) { fallbackState.historyIndex = fallbackState.history.length; }
    if (!session || status !== 'open') {
        // Not connected: connect first, then send the queued command once open.
        const queued = cmd;
        connect().then(() => {
            if (queued && session && status === 'open') {
                sendInput(queued + '\r');
            } else if (queued) {
                appendFallbackRaw(`$ ${queued}\n`);
            }
        });
        return;
    }
    if (cmd.length) {
        fallbackEnsureHistory();
        if (fallbackState.history[fallbackState.history.length - 1] !== cmd) fallbackState.history.push(cmd);
        if (fallbackState.history.length > 200) fallbackState.history.shift();
        fallbackState.historyIndex = fallbackState.history.length;
    }
    sendInput(cmd + '\r');
}

/** Send Ctrl+C (ETX) to interrupt the running foreground process. */
export function interrupt() {
    if (session && status === 'open') {
        sendInput('\x03');
        if (session.kind === 'xterm' && xterm && typeof xterm.focus === 'function') {
            try { xterm.focus(); } catch (e) { /* ignore */ }
        }
    } else {
        renderChunk('^C\r\n');
    }
}

export function clear() {
    if (session && session.kind === 'xterm' && xterm && typeof xterm.clear === 'function') {
        try { xterm.clear(); return; } catch (e) { /* fall through */ }
    }
    clearFallback();
}

export async function reconnect() {
    reconnectAttempts++;
    setBadge('PTY · reconnecting…', 'pending');
    return connect();
}

// ==========================================
// DOM wiring
// ==========================================

function bindOnce() {
    if (bound) return;

    const input = document.getElementById('ptyFallbackInput');
    if (input) {
        input.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                fallbackSubmit();
            } else if (e.key === 'c' && e.ctrlKey) {
                e.preventDefault();
                interrupt();
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                fallbackEnsureHistory();
                if (fallbackState.history.length > 0) {
                    if (fallbackState.historyIndex > 0) fallbackState.historyIndex--;
                    else if (fallbackState.historyIndex < 0) fallbackState.historyIndex = fallbackState.history.length - 1;
                    const idx = Math.min(fallbackState.historyIndex, fallbackState.history.length - 1);
                    input.value = fallbackState.history[idx] || '';
                }
            } else if (e.key === 'ArrowDown') {
                e.preventDefault();
                fallbackEnsureHistory();
                if (fallbackState.historyIndex < fallbackState.history.length - 1) {
                    fallbackState.historyIndex++;
                    input.value = fallbackState.history[fallbackState.historyIndex] || '';
                } else {
                    fallbackState.historyIndex = fallbackState.history.length;
                    input.value = '';
                }
            }
        });
    }

    const sendBtn = document.getElementById('ptyFallbackSendBtn');
    if (sendBtn) sendBtn.addEventListener('click', () => { fallbackSubmit(); if (input) input.focus(); });

    const ctrlCBtn = document.getElementById('ptyCtrlCBtn');
    if (ctrlCBtn) ctrlCBtn.addEventListener('click', (e) => { e.preventDefault(); interrupt(); });

    const clearBtn = document.getElementById('ptyClearBtn');
    if (clearBtn) clearBtn.addEventListener('click', (e) => { e.preventDefault(); clear(); });

    const reconnectBtn = document.getElementById('ptyReconnectBtn');
    if (reconnectBtn) reconnectBtn.addEventListener('click', (e) => { e.preventDefault(); reconnect(); });

    // Ctrl+C in the main terminal input field also interrupts.
    if (input) {
        input.addEventListener('keyup', (e) => { if (e.key === 'c' && e.ctrlKey) interrupt(); });
    }

    const container = document.getElementById('ptyXtermContainer');
    if (container && typeof ResizeObserver !== 'undefined') {
        resizeObserver = new ResizeObserver(() => {
            if (!ctx.isOpen || !ctx.isOpen()) return;
            clearTimeout(resizeTimer);
            resizeTimer = setTimeout(() => { if (ctx.isOpen && ctx.isOpen()) fitXterm(); }, 120);
        });
        resizeObserver.observe(container);
    }

    window.addEventListener('beforeunload', () => { closeSession(); });
    window.addEventListener('pagehide', () => { closeSession(); });
    bound = true;
}

/**
 * Shared DOM markup snippet injected once by app.js when the drawer is opened.
 */
export const PTY_TERMINAL_MARKUP = `
    <div class="pty-toolbar">
        <span class="pty-status"><span class="pty-status-dot" id="ptyStatusDot" data-status="closed"></span><span class="pty-backend-badge" id="ptyBackendBadge">PTY · idle</span></span>
        <span class="pty-actions">
            <button type="button" class="pty-btn" id="ptyCtrlCBtn" title="Send Ctrl+C to interrupt">Ctrl+C</button>
            <button type="button" class="pty-btn" id="ptyClearBtn" title="Clear terminal">Clear</button>
            <button type="button" class="pty-btn" id="ptyReconnectBtn" title="Reconnect PTY session">Reconnect</button>
        </span>
    </div>
    <div class="pty-xterm" id="ptyXtermContainer" hidden></div>
    <div class="pty-fallback" id="ptyFallbackWrap">
        <div class="pty-fallback-screen" id="ptyFallbackScreen" role="log" aria-live="polite"></div>
        <div class="pty-fallback-input-row">
            <span class="pty-fallback-prompt" aria-hidden="true">$</span>
            <input type="text" class="pty-fallback-input" id="ptyFallbackInput" placeholder="Type a command and press Enter (Ctrl+C interrupts)…" autocomplete="off" spellcheck="false" aria-label="PTY command input">
            <button type="button" class="pty-btn pty-btn-primary" id="ptyFallbackSendBtn">Send</button>
        </div>
    </div>
`;

export function initPtyTerminal(options = {}) {
    ctx = {
        apiRequest: options.apiRequest || null,
        showToast: options.showToast || (() => {}),
        getTarget: options.getTarget || (() => 'repo'),
        getState: options.getState || (() => ({})),
        getWsBase: options.getWsBase || null,
        isOpen: options.isOpen || (() => false)
    };
    bindOnce();
    return {
        connect,
        close: () => { closeSession(); status = 'closed'; setBadge('PTY · idle', 'neutral'); updateControls(); },
        reconnect,
        clear,
        interrupt,
        isConnected: () => status === 'open',
    };
}

export default {
    initPtyTerminal,
    connect,
    closeSession,
    reconnect,
    clear,
    interrupt,
    ansiToHtml,
    PTY_TERMINAL_MARKUP
};

/**
 * HarnessMesh — Preferences module
 * Theme (Dark / Light / System) + Density (Compact / Comfortable) persisted in localStorage.
 * Also toggles the Activity Bar collapsed-sidebar override class.
 */

const STORAGE_KEY = 'harness_prefs_v1';

const DEFAULTS = {
    theme: 'dark',      // 'dark' | 'light' | 'system'
    density: 'comfortable' // 'compact' | 'comfortable'
};

const ALLOWED_THEMES = new Set(['dark', 'light', 'system']);
const ALLOWED_DENSITIES = new Set(['compact', 'comfortable']);

let prefs = { ...DEFAULTS };
let mediaQuery = null;
let mediaListener = null;
const listeners = new Set();

function safeRead() {
    try {
        const raw = localStorage.getItem(STORAGE_KEY);
        if (!raw) return { ...DEFAULTS };
        const parsed = JSON.parse(raw);
        return {
            theme: ALLOWED_THEMES.has(parsed?.theme) ? parsed.theme : DEFAULTS.theme,
            density: ALLOWED_DENSITIES.has(parsed?.density) ? parsed.density : DEFAULTS.density
        };
    } catch (e) {
        return { ...DEFAULTS };
    }
}

function safeWrite(next) {
    try {
        localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    } catch (e) {
        // localStorage unavailable — keep in-memory state
    }
}

function resolveTheme(theme) {
    if (theme === 'system') {
        try {
            return window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
        } catch (e) {
            return 'dark';
        }
    }
    return theme === 'light' ? 'light' : 'dark';
}

function applyToDom() {
    const root = document.documentElement;
    const resolved = resolveTheme(prefs.theme);
    root.dataset.theme = resolved;
    root.dataset.themePreference = prefs.theme;
    root.dataset.density = prefs.density;
    root.classList.toggle('theme-light', resolved === 'light');
    root.classList.toggle('theme-dark', resolved === 'dark');
    root.classList.toggle('density-compact', prefs.density === 'compact');

    // Activity bar + sidebar collapse are mutually exclusive so the rail is always visible.
    const app = document.querySelector('.app');
    if (app) app.classList.toggle('activity-collapsed', prefs.density === 'compact');

    // Containers with fixed heights should follow the status bar height.
    const statusBar = document.getElementById('statusBar');
    if (statusBar) {
        root.style.setProperty('--statusbar-height', '26px');
    }

    // Update theme-color meta for titlebar overlay (good hygiene on Windows)
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', resolved === 'light' ? '#f3f3f3' : '#1c1c1c');
}

function notify() {
    listeners.forEach((fn) => {
        try { fn({ ...prefs }); } catch (e) { /* listener errors must not break prefs */ }
    });
}

function refreshSystemListener() {
    if (mediaQuery) {
        mediaQuery.removeEventListener('change', mediaListener);
        mediaQuery = null;
    }
    if (prefs.theme === 'system' && window.matchMedia) {
        mediaQuery = window.matchMedia('(prefers-color-scheme: light)');
        mediaListener = () => {
            applyToDom();
            notify();
        };
        mediaQuery.addEventListener('change', mediaListener);
    }
}

export function initPreferences() {
    prefs = safeRead();
    applyToDom();
    refreshSystemListener();
    return { ...prefs };
}

export function getPreferences() {
    return { ...prefs };
}

export function setTheme(theme) {
    if (!ALLOWED_THEMES.has(theme)) return { ...prefs };
    prefs = { ...prefs, theme };
    safeWrite(prefs);
    refreshSystemListener();
    applyToDom();
    notify();
    return { ...prefs };
}

export function setDensity(density) {
    if (!ALLOWED_DENSITIES.has(density)) return { ...prefs };
    prefs = { ...prefs, density };
    safeWrite(prefs);
    applyToDom();
    notify();
    return { ...prefs };
}

export function onPreferencesChange(handler) {
    if (typeof handler !== 'function') return () => {};
    listeners.add(handler);
    return () => listeners.delete(handler);
}

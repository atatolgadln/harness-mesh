/**
 * HarnessMesh — Keyboard Shortcuts Modal
 * Opened via "?" button in the titlebar, Ctrl+/, or "?" key (when not typing).
 */

export const SHORTCUTS = [
    {
        group: 'General',
        items: [
            { keys: ['Ctrl', 'K'], label: 'Open command palette' },
            { keys: ['?'], label: 'Show keyboard shortcuts' },
            { keys: ['Ctrl', '/'], label: 'Show keyboard shortcuts' },
            { keys: ['Esc'], label: 'Close modal / popup, or stop working agent' }
        ]
    },
    {
        group: 'Layout & Navigation',
        items: [
            { keys: ['Ctrl', 'B'], label: 'Toggle sidebar' },
            { keys: ['Ctrl', 'D'], label: 'Toggle diff drawer' },
            { keys: ['Ctrl', '`'], label: 'Toggle terminal drawer' },
            { keys: ['Ctrl', 'W'], label: 'Open Workflows & Arena' },
            { keys: ['Ctrl', 'Shift', 'A'], label: 'Open Analytics & Export' },
            { keys: ['Ctrl', 'Shift', 'P'], label: 'Toggle scratchpad Edit / Preview' }
        ]
    },
    {
        group: 'Session & Messaging',
        items: [
            { keys: ['Enter'], label: 'Send message' },
            { keys: ['Shift', 'Enter'], label: 'New line in message' },
            { keys: ['↑'], label: 'Previous prompt in history' },
            { keys: ['↓'], label: 'Next prompt in history' },
            { keys: ['Ctrl', 'L'], label: 'Quote selected text from a message' },
            { keys: ['Ctrl', 'Shift', 'C'], label: 'Compact context' },
            { keys: ['Ctrl', 'Shift', 'F'], label: 'Fork this session' }
        ]
    },
    {
        group: 'Input Autocomplete',
        items: [
            { keys: ['@'], label: 'Mention an agent' },
            { keys: ['/'], label: 'Slash command' },
            { keys: ['@file:'], label: 'Reference workspace files' },
            { keys: ['Tab'], label: 'Accept autocomplete suggestion' }
        ]
    }
];

let overlay = null;
let searchInput = null;
let listEl = null;
let openState = false;
let lastFocused = null;
let onOpenCallback = null;
let onCloseCallback = null;

function escapeHtml(text) {
    return String(text == null ? '' : text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function ensureDom() {
    if (overlay) return;
    overlay = document.createElement('div');
    overlay.className = 'modal-overlay';
    overlay.id = 'shortcutsModal';
    overlay.hidden = true;
    overlay.innerHTML = `
        <div class="modal modal-lg shortcuts-modal" role="dialog" aria-modal="true" aria-labelledby="shortcutsModalTitle">
            <div class="modal-header">
                <h3 class="modal-title" id="shortcutsModalTitle">Keyboard Shortcuts</h3>
                <button class="modal-close" id="shortcutsModalClose" aria-label="Close shortcuts modal">
                    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                        <line x1="18" y1="6" x2="6" y2="18"></line>
                        <line x1="6" y1="6" x2="18" y2="18"></line>
                    </svg>
                </button>
            </div>
            <div class="modal-body">
                <div class="shortcuts-search-wrap">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                        <circle cx="11" cy="11" r="7"></circle>
                        <line x1="21" y1="21" x2="16.65" y2="16.65"></line>
                    </svg>
                    <input type="search" id="shortcutsSearch" class="shortcuts-search" placeholder="Filter shortcuts…" autocomplete="off" spellcheck="false" aria-label="Filter shortcuts">
                </div>
                <div class="shortcuts-list" id="shortcutsList" role="list"></div>
            </div>
            <div class="modal-footer">
                <span class="shortcuts-footer-hint">Tip: press <kbd>?</kbd> anytime to reopen</span>
                <button class="btn btn-primary" id="shortcutsModalDone">Done</button>
            </div>
        </div>
    `;
    document.body.appendChild(overlay);
    searchInput = overlay.querySelector('#shortcutsSearch');
    listEl = overlay.querySelector('#shortcutsList');

    overlay.addEventListener('click', (e) => {
        if (e.target === overlay) closeShortcutsModal();
    });
    overlay.querySelector('#shortcutsModalClose').addEventListener('click', closeShortcutsModal);
    overlay.querySelector('#shortcutsModalDone').addEventListener('click', closeShortcutsModal);
    searchInput.addEventListener('input', () => renderList(searchInput.value));
    searchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            e.stopPropagation();
            closeShortcutsModal();
        }
    });
}

function renderList(query = '') {
    if (!listEl) return;
    const q = String(query || '').trim().toLowerCase();
    let html = '';
    let matchCount = 0;

    SHORTCUTS.forEach(group => {
        const items = group.items.filter(it => {
            if (!q) return true;
            return it.label.toLowerCase().includes(q) || it.keys.join(' ').toLowerCase().includes(q);
        });
        if (items.length === 0) return;
        matchCount += items.length;
        html += `<div class="shortcuts-group" role="group" aria-label="${escapeHtml(group.group)}">`;
        html += `<div class="shortcuts-group-title">${escapeHtml(group.group)}</div>`;
        items.forEach(it => {
            const keysHtml = it.keys
                .map(k => `<kbd class="shortcut-kbd">${escapeHtml(k)}</kbd>`)
                .join('<span class="shortcut-plus" aria-hidden="true">+</span>');
            html += `
                <div class="shortcut-row" role="listitem">
                    <span class="shortcut-label">${escapeHtml(it.label)}</span>
                    <span class="shortcut-keys">${keysHtml}</span>
                </div>
            `;
        });
        html += `</div>`;
    });

    if (matchCount === 0) {
        html = `<div class="shortcuts-empty">No shortcuts match “${escapeHtml(query)}”</div>`;
    }
    listEl.innerHTML = html;
}

export function initShortcutsModal(options = {}) {
    ensureDom();
    onOpenCallback = options.onOpen || null;
    onCloseCallback = options.onClose || null;
    renderList('');

    const btn = document.getElementById('shortcutsBtn');
    if (btn) {
        btn.addEventListener('click', () => openShortcutsModal());
    }
    return { open: openShortcutsModal, close: closeShortcutsModal };
}

export function isShortcutsModalOpen() {
    return openState;
}

export function openShortcutsModal() {
    ensureDom();
    if (openState) return;
    lastFocused = document.activeElement;
    openState = true;
    overlay.hidden = false;
    requestAnimationFrame(() => overlay.classList.add('visible'));
    if (searchInput) {
        searchInput.value = '';
        renderList('');
        setTimeout(() => { try { searchInput.focus(); } catch (e) {} }, 30);
    }
    if (typeof onOpenCallback === 'function') onOpenCallback();
}

export function closeShortcutsModal() {
    if (!overlay || !openState) return;
    openState = false;
    overlay.classList.remove('visible');
    overlay.hidden = true;
    if (lastFocused && typeof lastFocused.focus === 'function') {
        try { lastFocused.focus(); } catch (e) {}
    }
    lastFocused = null;
    if (typeof onCloseCallback === 'function') onCloseCallback();
}

/**
 * HarnessMesh — Hooks Settings Modal
 * Backed by GET /api/hooks and PUT /api/hooks (allow / ask / deny tool permissions
 * plus lifecycle hooks). Designed to gracefully handle multiple payload shapes
 * from the backend:
 *   {
 *     permissions: { "tool": "allow" | "ask" | "deny" } | [{tool, decision}],
 *     rules: [{ tool, decision, path_pattern }],
 *     allow: [...], ask: [...], deny: [...],
 *     lifecycle: { PreToolUse: [...], PostToolUse: [...], ... }  (or array of {event, matcher, command})
 *   }
 */

const PERMISSION_DECISIONS = ['ask', 'allow', 'deny'];

export const LIFECYCLE_EVENTS = [
    {
        key: 'PreToolUse',
        title: 'PreToolUse',
        hint: 'Runs before a tool call. Exit code ≠ 0 blocks the tool.'
    },
    {
        key: 'PostToolUse',
        title: 'PostToolUse',
        hint: 'Runs after a tool completes (output / file paths available).'
    },
    {
        key: 'UserPromptSubmit',
        title: 'UserPromptSubmit',
        hint: 'Runs when a prompt is submitted, before the agent sees it.'
    },
    {
        key: 'SessionStart',
        title: 'SessionStart',
        hint: 'Runs once when a session / task begins.'
    },
    {
        key: 'SessionEnd',
        title: 'SessionEnd',
        hint: 'Runs when a session ends or is stopped.'
    },
    {
        key: 'Stop',
        title: 'Stop',
        hint: 'Runs when an agent finishes its turn.'
    }
];

let overlay = null;
let bodyEl = null;
let footerStatusEl = null;
let getApi = null;
let showToast = () => {};
let onSaved = null;

let isOpen = false;
let loading = false;
let saving = false;
let draft = {
    // tool -> 'ask' | 'allow' | 'deny'
    permissions: {},
    // { PreToolUse: [{ matcher, command }], ... }
    lifecycle: {},
    // optional path rules
    rules: []
};
let hasRulesSection = false;
let lastFocused = null;

function escapeHtml(text) {
    return String(text == null ? '' : text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

/**
 * Extract the `.harness/hooks.json` payload out of a GET /api/hooks response:
 *   { hooks: { EventName: [{ command, matcher }] }, permissions: { allow: [], ask: [], deny: [] } }
 * The lifecycle event map lives under `hooks`; permissions live under `permissions`
 * (NOT under `hooks`), so the top-level object must be preserved.
 */
function extractHookConfig(raw) {
    if (!raw || typeof raw !== 'object') return {};
    // Legacy/nested shape: { hooks: { hooks: {...}, permissions: {...} } }
    if (raw.hooks && typeof raw.hooks === 'object' && !Array.isArray(raw.hooks)) {
        const inner = raw.hooks;
        const looksLikeConfig = (inner.hooks && typeof inner.hooks === 'object' && !Array.isArray(inner.hooks))
            || inner.permissions !== undefined
            || inner.tool_permissions !== undefined
            || inner.lifecycle !== undefined
            || inner.lifecycle_hooks !== undefined
            || inner.rules !== undefined
            || inner.allow !== undefined || inner.ask !== undefined || inner.deny !== undefined;
        if (looksLikeConfig) return inner;
    }
    return raw;
}

function normalizeHookSettings(raw) {
    const src = raw && typeof raw === 'object' ? (raw.settings && typeof raw.settings === 'object' ? raw.settings : raw) : {};
    const permissions = {};
    const lifecycle = {};
    const rules = [];

    // --- permissions: canonical {allow:[], ask:[], deny:[]}, legacy object map, or rules array
    const permSrc = src.permissions || src.tool_permissions || null;
    if (permSrc && typeof permSrc === 'object' && !Array.isArray(permSrc)) {
        Object.entries(permSrc).forEach(([key, val]) => {
            if (PERMISSION_DECISIONS.includes(key) && Array.isArray(val)) {
                // Canonical backend shape: permissions: { allow: [rules...], ask: [...], deny: [...] }
                val.forEach(entry => {
                    const tool = typeof entry === 'string' ? entry : (entry && (entry.tool || entry.name));
                    if (!tool) return;
                    if (entry && typeof entry === 'object' && (entry.path_pattern || entry.path)) {
                        rules.push({ tool, decision: key, path_pattern: entry.path_pattern || entry.path || '' });
                    }
                    if (!permissions[tool]) permissions[tool] = key;
                });
                return;
            }
            // Legacy shape: permissions: { toolName: 'allow' | 'ask' | 'deny' }
            const decision = typeof val === 'string' ? val : (val && (val.decision || val.action));
            if (PERMISSION_DECISIONS.includes(decision)) permissions[key] = decision;
        });
    }

    ['allow', 'ask', 'deny'].forEach(listKey => {
        const arr = src[listKey];
        if (Array.isArray(arr)) {
            arr.forEach(entry => {
                const tool = typeof entry === 'string' ? entry : (entry && (entry.tool || entry.name));
                if (tool && !permissions[tool]) permissions[tool] = listKey;
            });
        }
    });

    const ruleArr = Array.isArray(src.rules) ? src.rules : [];
    ruleArr.forEach(rule => {
        if (!rule || typeof rule !== 'object') return;
        const tool = rule.tool || rule.name;
        const decision = rule.decision || rule.action;
        if (!tool || !PERMISSION_DECISIONS.includes(decision)) return;
        if (rule.path_pattern || rule.path) {
            rules.push({ tool, decision, path_pattern: rule.path_pattern || rule.path || '' });
            if (!permissions[tool]) permissions[tool] = decision;
        } else if (!permissions[tool]) {
            permissions[tool] = decision;
        }
    });

    // Also scan permissions array form [{tool, decision}]
    if (Array.isArray(permSrc)) {
        permSrc.forEach(entry => {
            if (!entry || typeof entry !== 'object') return;
            const tool = entry.tool || entry.name;
            const decision = entry.decision || entry.action;
            if (tool && PERMISSION_DECISIONS.includes(decision) && !permissions[tool]) {
                permissions[tool] = decision;
            }
        });
    }

    // --- lifecycle hooks: object map or array of {event, matcher, command}
    const lifeSrc = src.lifecycle || src.lifecycle_hooks || src.hooks || null;
    if (Array.isArray(lifeSrc)) {
        lifeSrc.forEach(h => {
            if (!h || typeof h !== 'object') return;
            const evt = h.event || h.hook || h.type;
            if (!evt) return;
            const cmd = typeof h === 'string' ? h : (h.command || h.cmd || '');
            if (cmd) {
                const key = String(evt).toLowerCase();
                (lifecycle[key] = lifecycle[key] || []).push({ matcher: h.matcher || '', command: cmd });
            }
        });
    } else if (lifeSrc && typeof lifeSrc === 'object') {
        Object.entries(lifeSrc).forEach(([evt, entries]) => {
            const list = Array.isArray(entries) ? entries : (entries ? [entries] : []);
            const norm = list.map(e => {
                if (typeof e === 'string') return { matcher: '', command: e };
                if (e && typeof e === 'object') return { matcher: e.matcher || '', command: e.command || e.cmd || '' };
                return null;
            }).filter(e => e && e.command);
            if (norm.length) lifecycle[String(evt).toLowerCase()] = norm;
        });
    }

    return { permissions, lifecycle, rules };
}

/**
 * Build the exact PUT /api/hooks request schema:
 *   {
 *     hooks: { EventName: [{ command, matcher }] },
 *     permissions: { allow: [rule, ...], ask: [...], deny: [...] }
 * }
 * Pydantic HooksConfigRequest rejects any other shape (422).
 */
function serializeHookSettings() {
    const permissions = { allow: [], ask: [], deny: [] };
    Object.entries(draft.permissions).forEach(([tool, decision]) => {
        if (!PERMISSION_DECISIONS.includes(decision) || !tool) return;
        permissions[decision].push(String(tool));
    });

    // Include saved path rules as rule strings (e.g. "Tool(path_pattern)") under their decision list.
    (Array.isArray(draft.rules) ? draft.rules : []).forEach(rule => {
        if (!rule || !rule.tool) return;
        const decision = PERMISSION_DECISIONS.includes(rule.decision) ? rule.decision : 'ask';
        const pattern = rule.path_pattern || '*';
        const ruleStr = `${rule.tool}(${pattern})`;
        if (!permissions[decision].includes(ruleStr)) permissions[decision].push(ruleStr);
    });

    const hooks = {};
    // Emit every known lifecycle event (empty or filled), plus any extra events on the draft.
    const seenEvents = new Set();
    LIFECYCLE_EVENTS.forEach(({ key }) => {
        seenEvents.add(key);
        const entries = (draft.lifecycle[key] || draft.lifecycle[String(key).toLowerCase()] || [])
            .filter(e => e && String(e.command || '').trim());
        hooks[key] = entries.map(e => ({
            matcher: String(e.matcher || '').trim() || '*',
            command: String(e.command || '').trim()
        }));
    });
    Object.keys(draft.lifecycle || {}).forEach(evt => {
        if (seenEvents.has(evt)) return;
        // Avoid emitting both the lowercase alias and the canonical key
        const canonical = LIFECYCLE_EVENTS.find(e => String(e.key).toLowerCase() === String(evt).toLowerCase());
        if (canonical && seenEvents.has(canonical.key)) return;
        const entries = (draft.lifecycle[evt] || []).filter(e => e && String(e.command || '').trim());
        if (!entries.length) return;
        hooks[evt] = entries.map(e => ({
            matcher: String(e.matcher || '').trim() || '*',
            command: String(e.command || '').trim()
        }));
    });

    return { hooks, permissions };
}

function allToolNames() {
    const set = new Set(Object.keys(draft.permissions));
    draft.rules.forEach(r => { if (r.tool) set.add(r.tool); });
    return [...set].sort((a, b) => a.localeCompare(b));
}

function renderBody() {
    if (!bodyEl) return;
    const tools = allToolNames();

    let toolsHtml = '';
    if (tools.length === 0) {
        toolsHtml = `<div class="hooks-empty">No tool permissions configured yet. Use the dropdown to add a rule.</div>`;
    } else {
        toolsHtml = tools.map(tool => {
            const decision = draft.permissions[tool] || 'ask';
            const seg = PERMISSION_DECISIONS.map(d => {
                const label = d === 'ask' ? 'Ask' : d === 'allow' ? 'Allow' : 'Deny';
                const checked = decision === d ? 'checked' : '';
                return `
                    <label class="decision-opt decision-${d}${checked ? ' is-selected' : ''}">
                        <input type="radio" name="hook-perm-${escapeHtml(tool)}" value="${d}" data-hook-tool="${escapeHtml(tool)}" ${checked}>
                        <span>${label}</span>
                    </label>
                `;
            }).join('');
            return `
                <div class="hook-tool-row" data-tool="${escapeHtml(tool)}">
                    <span class="hook-tool-name" title="${escapeHtml(tool)}">${escapeHtml(tool)}</span>
                    <div class="hook-decision-group" role="radiogroup" aria-label="Permission for ${escapeHtml(tool)}">${seg}</div>
                    <button type="button" class="hook-tool-remove" data-remove-tool="${escapeHtml(tool)}" title="Remove rule" aria-label="Remove ${escapeHtml(tool)} rule">×</button>
                </div>
            `;
        }).join('');
    }

    const rulesHtml = draft.rules.length ? `
        <div class="hooks-subsection">
            <h4 class="hooks-section-title">Path Rules <span class="hooks-count">${draft.rules.length}</span></h4>
            <div class="hook-rules-list">
                ${draft.rules.map((r, idx) => `
                    <div class="hook-rule-row">
                        <span class="hook-rule-tool">${escapeHtml(r.tool)}</span>
                        <code class="hook-rule-path" title="${escapeHtml(r.path_pattern)}">${escapeHtml(r.path_pattern)}</code>
                        <span class="hook-decision-pill decision-${escapeHtml(r.decision)}">${escapeHtml(r.decision)}</span>
                        <button type="button" class="hook-tool-remove" data-remove-rule="${idx}" title="Remove path rule" aria-label="Remove path rule">×</button>
                    </div>
                `).join('')}
            </div>
        </div>
    ` : '';

    const lifecycleHtml = LIFECYCLE_EVENTS.map(ev => {
        const entries = (draft.lifecycle[String(ev.key).toLowerCase()] || draft.lifecycle[ev.key] || []);
        const rows = entries.map((e, idx) => `
            <div class="hook-life-row">
                <input type="text" class="modal-input hook-life-matcher" placeholder="Matcher (regex, optional)" value="${escapeHtml(e.matcher || '')}" data-life-event="${escapeHtml(ev.key)}" data-life-index="${idx}" data-life-field="matcher" aria-label="${escapeHtml(ev.key)} matcher">
                <input type="text" class="modal-input hook-life-command" placeholder="Shell command…" value="${escapeHtml(e.command || '')}" data-life-event="${escapeHtml(ev.key)}" data-life-index="${idx}" data-life-field="command" aria-label="${escapeHtml(ev.key)} command">
                <button type="button" class="hook-tool-remove" data-life-remove="${escapeHtml(ev.key)}" data-life-index="${idx}" title="Remove hook" aria-label="Remove ${escapeHtml(ev.key)} hook">×</button>
            </div>
        `).join('');
        return `
            <div class="hook-life-block" data-life-block="${escapeHtml(ev.key)}">
                <div class="hook-life-head">
                    <div class="hook-life-title-wrap">
                        <span class="hook-life-title">${escapeHtml(ev.title)}</span>
                        <span class="hook-life-hint">${escapeHtml(ev.hint)}</span>
                    </div>
                    <button type="button" class="btn btn-secondary btn-xs hook-life-add" data-life-add="${escapeHtml(ev.key)}">+ Add</button>
                </div>
                <div class="hook-life-rows">${rows || '<div class="hooks-empty">No hooks configured.</div>'}</div>
            </div>
        `;
    }).join('');

    bodyEl.innerHTML = `
        <section class="hooks-section">
            <h4 class="hooks-section-title">Tool Permissions</h4>
            <p class="hooks-section-desc">Control whether a tool runs automatically (<strong>Allow</strong>), prompts for approval (<strong>Ask</strong>), or is blocked (<strong>Deny</strong>).</p>
            <div class="hook-tools-list" id="hooksToolsList">${toolsHtml}</div>
            <div class="hook-add-row">
                <input type="text" class="modal-input hook-add-tool-input" id="hooksAddToolInput" placeholder="Tool name (e.g. run_command, read_file)" autocomplete="off" spellcheck="false">
                <button type="button" class="btn btn-secondary btn-sm" id="hooksAddToolBtn">Add Tool</button>
            </div>
            <div class="hook-quick-add">
                <span class="hook-quick-add-label">Quick add:</span>
                <div class="hook-quick-add-pills" id="hooksQuickAddPills"></div>
            </div>
        </section>
        ${rulesHtml}
        <section class="hooks-section">
            <h4 class="hooks-section-title">Lifecycle Hooks</h4>
            <p class="hooks-section-desc">Shell commands that run at specific harness lifecycle events.</p>
            <div class="hooks-lifecycle-list">${lifecycleHtml}</div>
        </section>
    `;
    renderQuickAddPills();
}

function ensureDom() {
    if (overlay) return;
    overlay = document.createElement('div');
    overlay.className = 'modal-overlay';
    overlay.id = 'hooksModal';
    overlay.hidden = true;
    overlay.innerHTML = `
        <div class="modal modal-lg hooks-modal" role="dialog" aria-modal="true" aria-labelledby="hooksModalTitle">
            <div class="modal-header">
                <h3 class="modal-title" id="hooksModalTitle">Hooks &amp; Permissions</h3>
                <button class="modal-close" id="hooksModalClose" aria-label="Close hooks modal">
                    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                        <line x1="18" y1="6" x2="6" y2="18"></line>
                        <line x1="6" y1="6" x2="18" y2="18"></line>
                    </svg>
                </button>
            </div>
            <div class="modal-body">
                <div class="hooks-status" id="hooksStatus" hidden></div>
                <div id="hooksBody"><div class="hooks-loading">Loading hooks…</div></div>
            </div>
            <div class="modal-footer">
                <span class="hooks-footer-status" id="hooksFooterStatus"></span>
                <button class="btn btn-secondary" id="hooksResetBtn" title="Reset all permissions to Ask">Reset to Ask</button>
                <button class="btn btn-secondary" id="hooksModalCancel">Cancel</button>
                <button class="btn btn-primary" id="hooksSaveBtn">Save Hooks</button>
            </div>
        </div>
    `;
    document.body.appendChild(overlay);
    bodyEl = overlay.querySelector('#hooksBody');
    footerStatusEl = overlay.querySelector('#hooksFooterStatus');

    overlay.addEventListener('click', (e) => {
        if (e.target === overlay) closeHooksModal();
    });
    overlay.querySelector('#hooksModalClose').addEventListener('click', closeHooksModal);
    overlay.querySelector('#hooksModalCancel').addEventListener('click', closeHooksModal);
    overlay.querySelector('#hooksSaveBtn').addEventListener('click', saveHooksModal);
    overlay.querySelector('#hooksResetBtn').addEventListener('click', () => {
        Object.keys(draft.permissions).forEach(k => { draft.permissions[k] = 'ask'; });
        renderBody();
    });

    // Delegated events inside the body
    bodyEl.addEventListener('change', (e) => {
        const target = e.target;
        if (target.matches && target.matches('input[type="radio"][data-hook-tool]')) {
            const tool = target.dataset.hookTool;
            draft.permissions[tool] = target.value;
            const row = target.closest('.hook-tool-row');
            if (row) {
                row.querySelectorAll('.decision-opt').forEach(opt => {
                    const input = opt.querySelector('input');
                    opt.classList.toggle('is-selected', input && input.checked);
                });
            }
        }
    });

    bodyEl.addEventListener('input', (e) => {
        const target = e.target;
        if (!target.dataset || !target.dataset.lifeEvent) return;
        const evt = target.dataset.lifeEvent;
        const idx = parseInt(target.dataset.lifeIndex, 10);
        const field = target.dataset.lifeField;
        const list = draft.lifecycle[evt.toLowerCase()] || draft.lifecycle[evt] || [];
        if (list[idx]) {
            list[idx][field] = target.value;
            delete draft.lifecycle[evt];
            draft.lifecycle[evt.toLowerCase()] = list;
        }
    });

    bodyEl.addEventListener('click', (e) => {
        const target = e.target;

        const removeTool = target.closest('[data-remove-tool]');
        if (removeTool) {
            delete draft.permissions[removeTool.dataset.removeTool];
            renderBody();
            return;
        }

        const removeRule = target.closest('[data-remove-rule]');
        if (removeRule) {
            const idx = parseInt(removeRule.dataset.removeRule, 10);
            if (!isNaN(idx)) draft.rules.splice(idx, 1);
            renderBody();
            return;
        }

        const lifeAdd = target.closest('[data-life-add]');
        if (lifeAdd) {
            const evt = lifeAdd.dataset.lifeAdd;
            const key = evt.toLowerCase();
            if (!draft.lifecycle[key] && draft.lifecycle[evt]) draft.lifecycle[key] = draft.lifecycle[evt];
            if (evt !== key) delete draft.lifecycle[evt];
            draft.lifecycle[key] = draft.lifecycle[key] || [];
            draft.lifecycle[key].push({ matcher: '', command: '' });
            renderBody();
            const block = bodyEl.querySelector(`[data-life-block="${evt}"]`);
            const inputs = block ? block.querySelectorAll('.hook-life-command') : [];
            if (inputs.length) inputs[inputs.length - 1].focus();
            return;
        }

        const lifeRemove = target.closest('[data-life-remove]');
        if (lifeRemove) {
            const evt = lifeRemove.dataset.lifeRemove;
            const idx = parseInt(lifeRemove.dataset.lifeIndex, 10);
            const key = evt.toLowerCase();
            const list = draft.lifecycle[key] || // fallback
                draft.lifecycle[evt] || [];
            if (!isNaN(idx) && list[idx]) {
                list.splice(idx, 1);
                delete draft.lifecycle[evt];
                draft.lifecycle[key] = list;
            }
            renderBody();
            return;
        }

        const quickAdd = target.closest('[data-quick-tool]');
        if (quickAdd) {
            const tool = quickAdd.dataset.quickTool;
            if (tool && !draft.permissions[tool]) draft.permissions[tool] = 'ask';
            renderBody();
            return;
        }

        if (target.id === 'hooksAddToolBtn') {
            const customInput = bodyEl.querySelector('#hooksAddToolInput');
            const tool = customInput ? customInput.value.trim() : '';
            if (!tool) {
                showToast('Enter a tool name first', 'warning');
                return;
            }
            if (!draft.permissions[tool]) draft.permissions[tool] = 'ask';
            renderBody();
            return;
        }
    });
}

function renderQuickAddPills() {
    const wrap = bodyEl && bodyEl.querySelector('#hooksQuickAddPills');
    if (!wrap) return;
    const common = ['run_command', 'read_file', 'write_file', 'edit_file', 'delete_file'];
    const existing = new Set(Object.keys(draft.permissions));
    wrap.innerHTML = common.map(t => {
        const exists = existing.has(t);
        return `<button type="button" class="hook-quick-pill${exists ? ' added' : ''}" data-quick-tool="${escapeHtml(t)}" ${exists ? 'disabled' : ''}>${exists ? '✓ ' : '+ '}${escapeHtml(t)}</button>`;
    }).join('');
}

export function initHooksModal(options = {}) {
    ensureDom();
    getApi = options.apiRequest || null;
    showToast = options.showToast || showToast;
    onSaved = options.onSaved || null;

    const btn = document.getElementById('hooksBtn');
    if (btn) {
        btn.addEventListener('click', () => openHooksModal());
    }
    return { open: openHooksModal, close: closeHooksModal };
}

export function isHooksModalOpen() {
    return isOpen;
}

export async function openHooksModal() {
    ensureDom();
    if (isOpen) return;
    lastFocused = document.activeElement;
    isOpen = true;
    overlay.hidden = false;
    requestAnimationFrame(() => overlay.classList.add('visible'));

    loading = true;
    if (bodyEl) bodyEl.innerHTML = '<div class="hooks-loading">Loading hooks…</div>';

    try {
        let data = {};
        if (typeof getApi === 'function') {
            data = await getApi('/api/hooks', { method: 'GET' });
            // Keep the top-level payload — `permissions` lives alongside `hooks`,
            // so extracting `data.hooks` here would discard `data.permissions`.
            data = extractHookConfig(data);
        }
        const norm = normalizeHookSettings(data);
        draft = {
            permissions: norm.permissions,
            lifecycle: norm.lifecycle,
            rules: norm.rules
        };
    } catch (err) {
        console.warn('[HarnessMesh] Failed to load hooks:', err);
        draft = { permissions: {}, lifecycle: {}, rules: [] };
        showToast(`Could not load hooks: ${err.message || err}`, 'warning');
    } finally {
        loading = false;
        renderBody();
        if (footerStatusEl) footerStatusEl.textContent = '';
    }
}

export async function saveHooksModal() {
    if (saving) return;
    saving = true;
    const saveBtn = overlay && overlay.querySelector('#hooksSaveBtn');
    if (saveBtn) {
        saveBtn.disabled = true;
        saveBtn.textContent = 'Saving…';
    }
    try {
        const payload = serializeHookSettings();
        if (typeof getApi === 'function') {
            await getApi('/api/hooks', { method: 'PUT', body: payload });
        }
        showToast('Hooks saved', 'success');
        if (typeof onSaved === 'function') onSaved(payload);
        closeHooksModal();
    } catch (err) {
        console.error('[HarnessMesh] Failed to save hooks:', err);
        if (footerStatusEl) {
            footerStatusEl.textContent = `Save failed: ${err.message || err}`;
            footerStatusEl.classList.add('error');
        }
        showToast(`Failed to save hooks: ${err.message || err}`, 'error');
    } finally {
        saving = false;
        if (saveBtn) {
            saveBtn.disabled = false;
            saveBtn.textContent = 'Save Hooks';
        }
    }
}

export function closeHooksModal() {
    if (!overlay || !isOpen) return;
    isOpen = false;
    overlay.classList.remove('visible');
    overlay.hidden = true;
    if (footerStatusEl) footerStatusEl.classList.remove('error');
    if (lastFocused && typeof lastFocused.focus === 'function') {
        try { lastFocused.focus(); } catch (e) {}
    }
    lastFocused = null;
}

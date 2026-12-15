/**
 * HarnessMesh — Phase D2: Live Context Fidelity Meter + One-Click Compact + Memory
 *
 * Fetches GET /api/tasks/{task_id}/context on state load, message arrival and
 * task switch (gracefully degrading when the endpoint is empty/unavailable —
 * the footer meter falls back to /analyticstotals and a local message estimate).
 *
 * Renders under every agent card in the sidebar:
 *   Bağlam: %X  [progress bar]   [⚡ Compact + Memory]  (button appears >= 75%)
 * Bar transitions: green -> amber (>=75%) -> red (>=90%).
 *
 * One-click "Compact + Memory" calls:
 *   POST /api/tasks/{task_id}/compact  with  { save_to_memory: true }
 * then refreshes state & the context meter and shows a toast.
 *
 * All text inserted as HTML is escaped with escapeHtml().
 */

const MSG_ARRIVAL_REFRESH_DELAY_MS = 500;

let ctx = {
    apiRequest: null,
    showToast: () => {},
    getState: () => ({}),
    getActiveTaskId: () => null,
    onAfterCompact: async () => {},
    getEscapeHtml: null,
};

/** Latest normalized context payload for the active task. */
let currentContext = {
    taskId: null,
    overallPct: 0,
    limit: 200000,
    tokens: 0,
    agents: {},          // agentId -> { pct, tokens, limit, model }
    hasServerData: false,
};

const inflight = new Map();   // taskId -> Promise
const compacting = new Set(); // taskIds currently compacting
let refreshTimer = null;
let pendingRefresh = false;

function escapeHtmlDefault(text) {
    return String(text == null ? '' : text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function esc(text) {
    const fn = ctx.getEscapeHtml && ctx.getEscapeHtml();
    if (typeof fn === 'function') {
        try { return fn(text); } catch (e) { /* fall through */ }
    }
    return escapeHtmlDefault(text);
}

function num(v, fallback = 0) {
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
}

/** Clamp a percentage to 0..100 and round to integer. */
function clampPct(p) {
    return Math.min(100, Math.max(0, Math.round(num(p, 0))));
}

/**
 * Severity level for a context percentage.
 * green (<75%) -> amber (>=75%) -> red (>=90%)
 */
export function contextLevel(pct) {
    const p = num(pct, 0);
    if (p >= 90) return 'danger';
    if (p >= 75) return 'warning';
    return 'ok';
}

export function formatTokens(tokens) {
    const n = num(tokens, 0);
    if (n >= 1000000) return `${(n / 1000000).toFixed(1)}M`;
    if (n >= 1000) return `${(n / 1000).toFixed(1)}K`;
    return String(Math.round(n));
}

/**
 * Normalize the /api/tasks/{id}/context payload (which may be empty or vary
 * slightly in shape) into our view model. Returns null when there is no task.
 */
export function normalizeContextPayload(taskId, raw, fallbackLimit = 200000) {
    if (!taskId) return null;
    const data = raw && typeof raw === 'object' ? raw : {};
    const agentsIn = data.agents || data.per_agent || {};
    const hasServerData = Object.keys(data).length > 0 && (
        data.limit !== undefined || data.context_limit !== undefined || data.limit_tokens !== undefined ||
        data.pct !== undefined || data.percentage !== undefined ||
        data.overall !== undefined || data.tokens !== undefined ||
        data.used_tokens !== undefined || Object.keys(agentsIn).length > 0
    );

    const hasTopLimit = (data.limit !== undefined || data.context_limit !== undefined ||
        data.context_window !== undefined || data.window !== undefined || data.limit_tokens !== undefined);
    const hasTopTokens = (data.tokens !== undefined || data.used_tokens !== undefined ||
        data.total_tokens !== undefined || data.used !== undefined);

    const agents = {};
    const entries = Array.isArray(agentsIn)
        ? agentsIn.map(a => [a && (a.agent_id || a.id), a])
        : Object.entries(agentsIn);
    let sumTokens = 0;
    let sumLimit = 0;
    let sawAgentLimit = false;
    entries.forEach(([agentId, a]) => {
        if (!agentId || !a || typeof a !== 'object') return;
        const aLimitRaw = a.limit ?? a.context_limit ?? a.limit_tokens;
        if (aLimitRaw !== undefined && num(aLimitRaw, 0) > 0) {
            sawAgentLimit = true;
            sumLimit += num(aLimitRaw, 0);
        }
        const aTokens = num(a.tokens ?? a.used_tokens ?? a.total_tokens ?? 0, 0);
        sumTokens += aTokens;
        // Per-agent limit when omitted is resolved after we know the task-level limit.
        agents[String(agentId)] = { raw: a, aLimitRaw, aTokens };
    });

    const limitRaw = data.limit ?? data.context_limit ?? data.context_window ?? data.window ?? data.limit_tokens;
    const explicitLimit = limitRaw !== undefined && Number.isFinite(Number(limitRaw)) && Number(limitRaw) > 0;
    // When top-level limit is omitted, derive it from the sum of agent limits.
    const limit = explicitLimit
        ? Number(limitRaw)
        : (sawAgentLimit && sumLimit > 0
            ? sumLimit
            : (num(limitRaw, fallbackLimit) > 0 ? num(limitRaw, fallbackLimit) : fallbackLimit));

    const rawTopTokens = data.tokens ?? data.used_tokens ?? data.total_tokens ?? data.used;
    const topTokensValid = rawTopTokens !== undefined && rawTopTokens !== null && rawTopTokens !== ''
        && Number.isFinite(Number(rawTopTokens));
    // When top-level tokens are omitted, sum agent used tokens (sumTokens is 0 if none).
    const tokens = topTokensValid ? Number(rawTopTokens) : sumTokens;

    Object.keys(agents).forEach(agentId => {
        const { raw: a, aLimitRaw, aTokens } = agents[agentId];
        const aLimit = (aLimitRaw !== undefined && num(aLimitRaw, 0) > 0)
            ? num(aLimitRaw, limit)
            : limit;
        const aPct = (a.pct !== undefined || a.percentage !== undefined)
            ? clampPct(a.pct ?? a.percentage)
            : (aLimit > 0 ? clampPct((aTokens / aLimit) * 100) : 0);
        agents[agentId] = {
            pct: aPct,
            tokens: aTokens,
            limit: aLimit,
            model: a.model || '',
        };
    });

    let overallPct;
    if (data.overall_pct !== undefined || data.pct !== undefined || data.percentage !== undefined) {
        overallPct = clampPct(data.overall_pct ?? data.pct ?? data.percentage);
    } else {
        overallPct = limit > 0 ? clampPct((tokens / limit) * 100) : 0;
    }

    return { taskId, overallPct, limit, tokens, agents, hasServerData };
}

/** Local estimate used as a graceful fallback when the backend payload is empty. */
async function buildLocalFallback(taskId, fallbackLimit = 200000) {
    let tokens = 0;
    try {
        const analytics = await ctx.apiRequest(`/api/tasks/${encodeURIComponent(taskId)}/analytics`);
        if (num(analytics?.totals?.total_tokens) > 0) tokens = num(analytics.totals.total_tokens);
    } catch (e) { /* ignore — analytics may not exist for this task */ }
    if (tokens === 0) {
        try {
            const msgData = await ctx.apiRequest(`/api/tasks/${encodeURIComponent(taskId)}/messages`);
            const msgs = Array.isArray(msgData) ? msgData : (msgData?.messages || []);
            let chars = 0;
            msgs.forEach(m => {
                chars += String(m?.content || '').length;
                if (m?.usage) {
                    chars += (num(m.usage.input_tokens) + num(m.usage.output_tokens)) * 4;
                }
            });
            tokens = Math.ceil(chars / 4);
        } catch (e) { /* keep zero */ }
    }
    const limit = num(fallbackLimit, 200000) > 0 ? num(fallbackLimit, 200000) : 200000;
    return {
        taskId,
        overallPct: clampPct((tokens / limit) * 100),
        limit,
        tokens,
        agents: {},
        hasServerData: false,
    };
}

/**
 * Fetch context for a task. Deduplicates in-flight requests and always falls
 * back to a local estimate so the meter never breaks.
 */
export async function fetchContext(taskId, options = {}) {
    if (!taskId) return null;
    if (ctx.getEscapeHtml) { /* no-op: esc already captured */ }
    if (!options.force && inflight.has(taskId)) return inflight.get(taskId);

    const state = ctx.getState() || {};
    const fallbackLimit = num(state.contextLimit, 200000) || 200000;

    const p = (async () => {
        let normalized = null;
        try {
            const raw = await ctx.apiRequest(`/api/tasks/${encodeURIComponent(taskId)}/context`);
            normalized = normalizeContextPayload(taskId, raw, fallbackLimit);
        } catch (e) {
            // Endpoint may not exist / task has no context yet — degrade gracefully.
            normalized = null;
        }
        if (!normalized || !normalized.hasServerData) {
            const fallback = await buildLocalFallback(taskId, fallbackLimit);
            // Keep any agent breakdown the server did provide.
            if (normalized && Object.keys(normalized.agents).length > 0) {
                fallback.agents = normalized.agents;
            }
            normalized = fallback;
        }
        if (state.activeTask?.id === taskId) {
            currentContext = normalized;
        }
        return normalized;
    })();

    inflight.set(taskId, p);
    try {
        return await p;
    } finally {
        inflight.delete(taskId);
    }
}

/** Debounced refresh — coalesces rapid message arrivals. */
export function scheduleContextRefresh(taskId) {
    pendingRefresh = true;
    if (refreshTimer) clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => {
        refreshTimer = null;
        if (!pendingRefresh) return;
        pendingRefresh = false;
        refreshContext(taskId || ctx.getActiveTaskId()).catch(() => {});
    }, MSG_ARRIVAL_REFRESH_DELAY_MS);
}

/** Immediate refresh: fetch context, update footer meter + sidebar agent bars. */
export async function refreshContext(taskId) {
    const targetId = taskId || ctx.getActiveTaskId();
    if (!targetId) {
        currentContext = { taskId: null, overallPct: 0, limit: num(ctx.getState()?.contextLimit, 200000) || 200000, tokens: 0, agents: {}, hasServerData: false };
        syncOverallMeter();
        paintAgentContext();
        return null;
    }
    let data = null;
    try {
        data = await fetchContext(targetId);
    } catch (e) {
        data = null;
    }
    // Ignore stale responses from a previous task
    if (ctx.getActiveTaskId() !== targetId) return data;
    if (data) {
        // Keep in sync with footer state so existing handlers read the right values.
        const state = ctx.getState();
        if (state && state.activeTask?.id === targetId) {
            state.contextTokens = data.tokens;
            state.contextLimit = data.limit;
        }
        syncOverallMeter();
    }
    paintAgentContext();
    return data;
}

/** Update the existing footer context meter (DOM in index.html). */
function syncOverallMeter() {
    const fill = document.getElementById('contextMeterFill');
    const text = document.getElementById('contextMeterText');
    const meter = document.getElementById('contextMeter');
    if (!fill && !text) return;
    const pct = clampPct(currentContext.overallPct);
    const level = contextLevel(pct);
    if (fill) {
        fill.style.width = `${pct}%`;
        fill.classList.remove('ok', 'warning', 'danger');
        fill.classList.add(level);
        fill.dataset.level = level;
    }
    if (text) {
        text.textContent = `${formatTokens(currentContext.tokens)} / ${formatTokens(currentContext.limit)} · ${pct}%`;
    }
    if (meter) {
        meter.title = `Context: ${num(currentContext.tokens).toLocaleString()} / ${num(currentContext.limit).toLocaleString()} tokens (${pct}%)`;
        meter.dataset.level = level;
    }
    const compactBtn = document.getElementById('compactBtn');
    if (compactBtn) {
        if (pct >= 75) compactBtn.classList.add('compact-hot');
        else compactBtn.classList.remove('compact-hot');
    }
}

/** Percentage model shown under an agent card in the sidebar. */
function getAgentContextView(agent) {
    const agentId = agent?.id;
    const fromServer = agentId ? currentContext.agents[agentId] : null;
    if (fromServer) {
        return {
            pct: clampPct(fromServer.pct),
            tokens: num(fromServer.tokens),
            estimated: false,
        };
    }
    // Fallback: derive from per-agent usage recorded in state.agentUsage
    const state = ctx.getState() || {};
    const usage = agentId ? state.agentUsage?.[agentId] : null;
    const limit = num(currentContext.limit, num(state.contextLimit, 200000)) || 200000;
    const tokens = num(usage?.tokens);
    return {
        pct: limit > 0 ? clampPct((tokens / limit) * 100) : 0,
        tokens,
        estimated: true,
    };
}

/** Build the slim context row HTML that sits under an agent card. */
export function buildAgentContextHtml(agent) {
    const view = getAgentContextView(agent);
    const level = contextLevel(view.pct);
    const agentIdEsc = esc(agent?.id || '');
    const tooltip = view.estimated
        ? `Estimated context usage: ${formatTokens(view.tokens)} / ${formatTokens(currentContext.limit)} tokens (${view.pct}%)`
        : `Context usage: ${formatTokens(view.tokens)} / ${formatTokens(currentContext.limit)} tokens (${view.pct}%)`;
    const hotClass = view.pct >= 75 ? ' is-hot' : '';
    const compactLabel = 'Compact + Memory';
    const compactTitle = 'One-click: compact this session and save the summary to memory';
    return `
        <div class="agent-context-row level-${level}${hotClass}" data-agent-id="${agentIdEsc}" data-pct="${view.pct}" data-level="${level}" title="${esc(tooltip)}">
            <div class="agent-context-head">
                <span class="agent-context-label">Bağlam: %${view.pct}</span>
                <span class="agent-context-pct">${view.pct}%</span>
                <button type="button" class="agent-context-compact-btn" data-compact-agent="${agentIdEsc}" title="${esc(compactTitle)}" aria-label="${esc(compactLabel)} for ${esc(agent?.name || agent?.id || 'agent')}">
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" aria-hidden="true">
                        <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
                        <polyline points="7 10 12 15 17 10"></polyline>
                        <line x1="12" y1="15" x2="12" y2="3"></line>
                    </svg>
                    <span>Compact + Memory</span>
                </button>
            </div>
            <div class="agent-context-track" role="progressbar" aria-label="Context usage for ${esc(agent?.name || agent?.id || 'agent')}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${view.pct}">
                <span class="agent-context-fill" style="width:${view.pct}%"></span>
            </div>
        </div>
    `;
}

/**
 * Inject (or update) the context row under every agent card in the sidebar
 * roster. Idempotent — safe to call after any roster re-render or refresh.
 */
export function paintAgentContext() {
    const roster = document.getElementById('agentRoster');
    if (!roster) return;
    const items = roster.querySelectorAll('.agent-item[data-agent-id]');
    items.forEach(item => {
        const agentId = item.dataset.agentId;
        if (!agentId) return;
        const state = ctx.getState() || {};
        const agents = Array.isArray(state.agents) ? state.agents : [];
        const agent = agents.find(a => a && a.id === agentId) || { id: agentId, name: agentId };
        item.querySelectorAll('.agent-context-row').forEach(el => el.remove());
        item.insertAdjacentHTML('beforeend', buildAgentContextHtml(agent));
    });
}

/**
 * Ensure the compact icon button exists in the footer as an always-accessible
 * compact trigger (the footer's #compactBtn is the canonical control; we just
 * make sure it is wired and visible even when the DOM ships without it).
 */
function ensureFooterCompactButton() {
    const footerRight = document.querySelector('.chat-footer-right');
    if (!footerRight) return;
    if (!footerRight.querySelector('#compactBtn')) {
        const btn = document.createElement('button');
        btn.className = 'chat-footer-btn';
        btn.id = 'compactBtn';
        btn.type = 'button';
        btn.title = 'Compact Context (Ctrl+Shift+C)';
        btn.setAttribute('aria-label', 'Compact context');
        btn.innerHTML = `
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
                <polyline points="7 10 12 15 17 10"></polyline>
                <line x1="12" y1="15" x2="12" y2="3"></line>
            </svg>
            <span>Compact</span>
        `;
        footerRight.appendChild(btn);
    }
}

/**
 * One-click "Compact + Memory":
 * POST /api/tasks/{task_id}/compact  { save_to_memory: true }
 * then refresh state & the context meter and show a toast.
 */
export async function compactAndSaveMemory(agentId) {
    const taskId = ctx.getActiveTaskId();
    if (!taskId) {
        ctx.showToast('No active session to compact', 'warning');
        return null;
    }
    if (compacting.has(taskId)) return null;
    compacting.add(taskId);

    const btn = document.getElementById('compactBtn');
    if (btn) btn.disabled = true;
    document.querySelectorAll('.agent-context-compact-btn').forEach(b => {
        if (agentId && b.dataset.compactAgent !== agentId) return;
        b.disabled = true;
        b.classList.add('busy');
    });

    try {
        const result = await ctx.apiRequest(`/api/tasks/${encodeURIComponent(taskId)}/compact`, {
            method: 'POST',
            body: { save_to_memory: true },
        });
        const saved = num(
            result?.estimated_tokens_saved ?? result?.tokens_saved ?? result?.saved_tokens,
            0
        );
        const savedNote = saved > 0 ? ` · ~${formatTokens(saved)} tokens saved` : '';
        const agentNote = agentId ? ` (@${agentId})` : '';
        ctx.showToast(`Compact + Memory${agentNote}: context compacted & saved${savedNote}`, 'success');

        // Refresh app state, then the meter — order matters so activeTask/usage stay fresh.
        try { await ctx.onAfterCompact(taskId); } catch (e) { /* best-effort */ }
        await refreshContext(taskId);
        return result;
    } catch (err) {
        ctx.showToast(`Compact + Memory failed: ${err?.message || err}`, 'error');
        return null;
    } finally {
        compacting.delete(taskId);
        if (btn) btn.disabled = false;
        document.querySelectorAll('.agent-context-compact-btn').forEach(b => {
            b.disabled = false;
            b.classList.remove('busy');
        });
    }
}

/**
 * Wire delegated clicks for the per-agent "Compact + Memory" buttons.
 * Called once from initContextMeter.
 */
function wireRosterClicks() {
    const roster = document.getElementById('agentRoster');
    if (!roster || roster.dataset.ctxBound === '1') return;
    roster.dataset.ctxBound = '1';
    roster.addEventListener('click', (e) => {
        const btn = e.target.closest('.agent-context-compact-btn');
        if (!btn) return;
        e.preventDefault();
        e.stopPropagation();
        compactAndSaveMemory(btn.dataset.compactAgent || null);
    });
}

/**
 * Initialize Phase D2 module.
 *
 * @param {object} options
 * @param {Function} options.apiRequest     REST helper (path, opts) => Promise<json>
 * @param {Function} options.showToast      (msg, type) => void
 * @param {Function} options.getState       () => app state object
 * @param {Function} options.getActiveTaskId () => active task id or null
 * @param {Function} [options.onAfterCompact] async (taskId) => void — refresh app state
 * @param {Function} [options.getEscapeHtml] () => escapeHtml function from app.js
 */
export function initContextMeter(options = {}) {
    ctx = {
        apiRequest: options.apiRequest,
        showToast: options.showToast || (() => {}),
        getState: options.getState || (() => ({})),
        getActiveTaskId: options.getActiveTaskId || (() => options.getState?.()?.activeTask?.id || null),
        onAfterCompact: options.onAfterCompact || (async () => {}),
        getEscapeHtml: options.getEscapeHtml || null,
    };

    ensureFooterCompactButton();
    wireRosterClicks();

    // Footer Compact button → always one-click "Compact + Memory".
    // The host (app.js) may bind its own handler (which delegates to
    // compactAndSaveMemory) and pass bindFooterButton: false to avoid dupes.
    const compactBtn = document.getElementById('compactBtn');
    if (options.bindFooterButton !== false && compactBtn && compactBtn.dataset.ctxBound !== '1') {
        compactBtn.dataset.ctxBound = '1';
        compactBtn.addEventListener('click', (e) => {
            e.preventDefault();
            compactAndSaveMemory(null);
        });
    }

    paintAgentContext();
    syncOverallMeter();
}

/** Expose the latest context snapshot (for debugging / tests). */
export function getCurrentContext() {
    return currentContext;
}

export default {
    initContextMeter,
    refreshContext,
    scheduleContextRefresh,
    fetchContext,
    compactAndSaveMemory,
    paintAgentContext,
    buildAgentContextHtml,
    normalizeContextPayload,
    contextLevel,
    formatTokens,
    getCurrentContext,
};

/**
 * HarnessMesh — Bottom Status Bar
 * Displays: estimated cost ($), hop count (threshold-colored), WebSocket status,
 * and active agent summary. Pure DOM updates; no framework.
 */

const elCache = {};

function $(id, root) {
    if (!root) root = document;
    return root.querySelector(`#${id}`) || document.getElementById(id);
}

function fmtCost(cost) {
    const n = typeof cost === 'number' && isFinite(cost) ? cost : 0;
    if (n >= 100) return `$${n.toFixed(0)}`;
    return `$${n.toFixed(2)}`;
}

function fmtTokens(n) {
    const v = typeof n === 'number' && isFinite(n) ? n : 0;
    if (v >= 1000000) return `${(v / 1000000).toFixed(1)}M`;
    if (v >= 1000) return `${(v / 1000).toFixed(1)}k`;
    return String(v);
}

/**
 * Ensure the status bar exists in the DOM (index.html ships it, but this is a
 * defensive fallback so the module never throws in older builds).
 */
function ensureDom() {
    if (document.getElementById('statusBar')) return;
    const bar = document.createElement('footer');
    bar.className = 'status-bar';
    bar.id = 'statusBar';
    bar.setAttribute('role', 'contentinfo');
    bar.setAttribute('aria-label', 'Status bar');
    bar.innerHTML = `
        <div class="sb-group sb-group-cost" title="Estimated session cost">
            <span class="sb-label">Cost</span>
            <span class="sb-value" id="sbCost">$0.00</span>
        </div>
        <span class="sb-divider" aria-hidden="true"></span>
        <button type="button" class="sb-group sb-group-hops" id="sbHopsGroup" title="Hops used in this session">
            <span class="sb-label">Hops</span>
            <span class="sb-value" id="sbHops">0 / 6</span>
            <span class="sb-hop-meter" aria-hidden="true"><span class="sb-hop-fill" id="sbHopFill"></span></span>
        </button>
        <span class="sb-divider" aria-hidden="true"></span>
        <button type="button" class="sb-group sb-group-ws" id="sbWsGroup" title="WebSocket connection">
            <span class="sb-dot" id="sbWsDot" aria-hidden="true"></span>
            <span class="sb-value" id="sbWs">Connecting…</span>
        </button>
        <span class="sb-divider" aria-hidden="true"></span>
        <div class="sb-group sb-group-agents" id="sbAgentsGroup" title="Active agents">
            <span class="sb-label">Agents</span>
            <span class="sb-value" id="sbAgents">No agents</span>
        </div>
        <span class="sb-spacer"></span>
        <button type="button" class="sb-group sb-group-model" id="sbModelGroup" title="Model routing recommendation">
            <span class="sb-label">Model</span>
            <span class="sb-value" id="sbModel">—</span>
        </button>
    `;
    document.body.appendChild(bar);
    elCache.statusBar = bar;
}

export function initStatusBar(options = {}) {
    ensureDom();
    const bar = document.getElementById('statusBar');
    if (!bar) return;
    elCache.statusBar = bar;
    elCache.cost = document.getElementById('sbCost');
    elCache.hops = document.getElementById('sbHops');
    elCache.hopsGroup = document.getElementById('sbHopsGroup');
    elCache.hopFill = document.getElementById('sbHopFill');
    elCache.ws = document.getElementById('sbWs');
    elCache.wsGroup = document.getElementById('sbWsGroup');
    elCache.wsDot = document.getElementById('sbWsDot');
    elCache.agents = document.getElementById('sbAgents');
    elCache.agentsGroup = document.getElementById('sbAgentsGroup');
    elCache.model = document.getElementById('sbModel');
    elCache.modelGroup = document.getElementById('sbModelGroup');

    // Click hooks supplied by app.js
    if (options.onHopsClick && elCache.hopsGroup) {
        elCache.hopsGroup.addEventListener('click', options.onHopsClick);
    }
    if (options.onWsClick && elCache.wsGroup) {
        elCache.wsGroup.addEventListener('click', options.onWsClick);
    }
    if (options.onAgentsClick && elCache.agentsGroup) {
        elCache.agentsGroup.addEventListener('click', options.onAgentsClick);
    }
    if (options.onModelClick && elCache.modelGroup) {
        elCache.modelGroup.addEventListener('click', options.onModelClick);
    }

    setWsStatus('connecting');
    updateStatusBar({});
}

export function setStatusCost(estimatedCostUsd) {
    if (!elCache.cost) ensureDom();
    if (!elCache.cost) return;
    const cost = typeof estimatedCostUsd === 'number' ? estimatedCostUsd : 0;
    elCache.cost.textContent = fmtCost(cost);
    elCache.cost.dataset.cost = String(cost);
}

export function setStatusHops(hopCount, maxHops) {
    if (!elCache.hops) ensureDom();
    if (!elCache.hops) return;
    const used = typeof hopCount === 'number' && hopCount > 0 ? hopCount : 0;
    const max = typeof maxHops === 'number' ? maxHops : 0;
    const hasLimit = max > 0;
    const ratio = hasLimit ? Math.min(1, used / max) : 0;

    elCache.hops.textContent = hasLimit ? `${used} / ${max}` : `${used} / ∞`;

    let level = 'ok';
    if (hasLimit && used >= max) level = 'danger';
    else if (hasLimit && used >= max * 0.75) level = 'warn';
    else if (hasLimit && used >= max * 0.5) level = 'caution';

    if (elCache.hopsGroup) {
        elCache.hopsGroup.dataset.level = level;
        elCache.hopsGroup.title = hasLimit
            ? `${used} of ${max} hops used${level === 'danger' ? ' — limit reached' : ''}`
            : `${used} hops used — no limit`;
    }
    if (elCache.hopFill) {
        elCache.hopFill.style.width = hasLimit ? `${Math.round(ratio * 100)}%` : '0%';
        elCache.hopFill.dataset.level = level;
    }
}

export function setWsStatus(status, detail) {
    if (!elCache.ws) ensureDom();
    if (!elCache.ws) return;
    const map = {
        open: { label: 'Connected', title: 'WebSocket connected' },
        connected: { label: 'Connected', title: 'WebSocket connected' },
        connecting: { label: 'Connecting…', title: 'Connecting to WebSocket…' },
        reconnecting: { label: 'Reconnecting…', title: 'Reconnecting to WebSocket…' },
        closed: { label: 'Disconnected', title: 'WebSocket disconnected' },
        disconnected: { label: 'Disconnected', title: 'WebSocket disconnected' },
        error: { label: 'Error', title: 'WebSocket error' }
    };
    const info = map[status] || map.connecting;
    elCache.ws.textContent = detail ? `${info.label}${detail}` : info.label;
    if (elCache.wsGroup) {
        elCache.wsGroup.dataset.wsState = status;
        elCache.wsGroup.title = info.title;
    }
    if (elCache.wsDot) elCache.wsDot.dataset.wsState = status;
}

/**
 * Normalize a raw agent status into one of the canonical UI states:
 * 'working' | 'waiting' | 'paused' | 'error' | 'done' | 'idle'.
 *
 * ONLY actively running/thinking/streaming/tool-calling agents count as
 * "working". Idle / ready / connected / idle-like raw statuses MUST NOT be
 * classified as working.
 */
export function normalizeAgentStatus(raw) {
    const s = String(raw || '').trim().toLowerCase();
    if (!s) return 'idle';
    if (s === 'working' || s === 'running' || s === 'thinking' || s === 'streaming' ||
        s === 'tool_calling' || s === 'tool_call' || s === 'tool_use' || s === 'generating' ||
        s === 'busy' || s === 'active') {
        return 'working';
    }
    if (s === 'waiting' || s === 'waiting_approval' || s === 'waiting_for_approval' ||
        s === 'approval' || s === 'pending_approval' || s === 'needs_approval') {
        return 'waiting';
    }
    if (s === 'paused' || s === 'suspended' || s === 'held') return 'paused';
    if (s === 'error' || s === 'failed' || s === 'failure') return 'error';
    if (s === 'done' || s === 'completed' || s === 'complete' || s === 'finished' ||
        s === 'success' || s === 'idle_done') {
        return 'done';
    }
    // idle, ready, connected, online, standby, stopped, etc. → idle
    return 'idle';
}

export function setStatusAgents(agents) {
    if (!elCache.agents) ensureDom();
    if (!elCache.agents) return;
    const list = Array.isArray(agents) ? agents : [];
    if (list.length === 0) {
        elCache.agents.textContent = 'No agents';
        if (elCache.agentsGroup) elCache.agentsGroup.title = 'No agents in this session';
        return;
    }
    const counts = { working: 0, waiting: 0, paused: 0, error: 0, done: 0, idle: 0 };
    list.forEach(a => {
        const s = normalizeAgentStatus(a && a.status);
        counts[s] = (counts[s] || 0) + 1;
    });
    const working = counts.working || 0;
    const waiting = counts.waiting || 0;
    const total = list.length;

    let summary;
    if (working > 0) {
        summary = `${working} working · ${total} total`;
    } else if (waiting > 0) {
        summary = `${waiting} waiting · ${total} total`;
    } else if (counts.idle > 0) {
        summary = `${counts.idle} ready · idle · ${total} total`;
    } else {
        summary = `${total} total`;
    }

    elCache.agents.textContent = summary;
    if (elCache.agentsGroup) {
        const parts = Object.entries(counts).filter(([, v]) => v > 0).map(([k, v]) => `${v} ${k}`);
        elCache.agentsGroup.title = `Agents: ${parts.join(', ')}`;
        elCache.agentsGroup.dataset.state = working > 0 ? 'working' : (waiting > 0 ? 'waiting' : 'idle');
    }
}

export function setStatusModel(modelLabel, recommendationTitle) {
    if (!elCache.model) ensureDom();
    if (!elCache.model) return;
    elCache.model.textContent = modelLabel || '—';
    if (elCache.modelGroup && recommendationTitle) {
        elCache.modelGroup.title = recommendationTitle;
    }
}

/**
 * Full refresh from the app state object (compact adapter so callers stay simple).
 */
export function updateStatusBar(view = {}) {
    if (view.estimatedCostUsd !== undefined) setStatusCost(view.estimatedCostUsd);
    if (view.hopCount !== undefined || view.maxHops !== undefined) {
        setStatusHops(view.hopCount || 0, view.maxHops !== undefined ? view.maxHops : 0);
    }
    if (view.wsStatus !== undefined) setWsStatus(view.wsStatus, view.wsDetail);
    if (view.agents !== undefined) setStatusAgents(view.agents);
    if (view.modelLabel !== undefined) setStatusModel(view.modelLabel, view.recommendationTitle);
}

export { fmtCost, fmtTokens };

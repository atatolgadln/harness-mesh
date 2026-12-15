/**
 * HarnessMesh — Desktop Native Notifications & Tray Badge
 *
 * Bridges renderer WS events to the Electron main process:
 *   window.harnessConfig.notifyDesktop({ title, body, tag?, urgency?, silent? })
 *   window.harnessConfig.setTrayBadge(count)
 *
 * Triggered events:
 *   - approval_required   -> toast "Approval required" + tray badge = pending approvals
 *   - guardrail_triggered -> toast "Guardrail triggered"
 *   - goal_update         -> toast when goal status becomes passed / failed
 *
 * Also listens to Electron Notification events forwarded through the preload if
 * available (click -> focus window). Everything is guarded so the module works
 * in a plain browser (falls back to Web Notification API when available).
 */

let ctx = {
    showToast: () => {},
    onApprovalClick: null
};

let lastPendingCount = -1;
let badgeSupported = true;
let initialized = false;

function getBridge() {
    return (typeof window !== 'undefined' && window.harnessConfig) || null;
}

function hasElectronNotify() {
    const bridge = getBridge();
    return !!(bridge && typeof bridge.notifyDesktop === 'function');
}

function hasElectronBadge() {
    const bridge = getBridge();
    return !!(bridge && typeof bridge.setTrayBadge === 'function');
}

/** Trigger a desktop toast notification (native if Electron bridge exists, else Web Notification). */
export function notifyDesktop(opts = {}) {
    const title = String(opts.title || 'HarnessMesh');
    const body = String(opts.body || '');
    const payload = {
        title,
        body,
        tag: opts.tag ? String(opts.tag) : undefined,
        urgency: opts.urgency || 'normal',
        silent: !!opts.silent
    };
    try {
        if (hasElectronNotify()) {
            Promise.resolve(getBridge().notifyDesktop(payload)).catch(() => {});
            return true;
        }
        if (typeof Notification !== 'undefined') {
            if (Notification.permission === 'granted') {
                const n = new Notification(title, { body, tag: payload.tag, silent: payload.silent });
                if (ctx.onApprovalClick && opts.kind === 'approval') {
                    n.onclick = () => { try { ctx.onApprovalClick(); } catch (e) { /* ignore */ } };
                }
                return true;
            }
            if (Notification.permission === 'default' && typeof Notification.requestPermission === 'function') {
                Notification.requestPermission().catch(() => {});
            }
        }
    } catch (e) {
        console.debug('[HarnessMesh] Desktop notification unavailable:', e && e.message ? e.message : e);
    }
    return false;
}

/** Sync the tray badge / tooltip with a numeric count (0 clears). */
export function setTrayBadge(count) {
    const n = Math.max(0, Math.floor(Number(count) || 0));
    if (n === lastPendingCount) return;
    lastPendingCount = n;
    try {
        if (hasElectronBadge()) {
            getBridge().setTrayBadge(n);
            return;
        }
        // Browser fallback: update document title prefix
        if (typeof document !== 'undefined' && document.title) {
            const base = document.title.replace(/^\(\d+\+?\)\s*/, '');
            document.title = n > 0 ? `(${n}) ${base}` : base;
        }
    } catch (e) {
        badgeSupported = false;
        console.debug('[HarnessMesh] Tray badge update failed:', e && e.message ? e.message : e);
    }
}

export function getLastBadgeCount() {
    return lastPendingCount;
}

// ==========================================
// Event → notification routing
// ==========================================

let seenGoalStatus = new Map(); // goal_id -> last status

function handleApprovalRequired(payload = {}, pendingCount = null) {
    const agentId = payload.agent_id || 'agent';
    const action = payload.action || payload.details?.action || 'Action requires approval';
    const reason = payload.details?.reason || payload.reason || '';
    notifyDesktop({
        title: `Approval required — ${agentId}`,
        body: reason ? `${action}\n${reason}` : String(action),
        tag: `approval-${payload.id || agentId}`,
        urgency: 'critical',
        kind: 'approval'
    });
    if (typeof pendingCount === 'number') setTrayBadge(pendingCount);
}

function handleGuardrailTriggered(payload = {}) {
    if (payload.resolved === true) return;
    const agentId = payload.agent_id || 'agent';
    const reason = payload.details?.reason || payload.reason || 'Guardrail triggered';
    const guardrails = Array.isArray(payload.details?.triggered_guardrails)
        ? payload.details.triggered_guardrails : [];
    const body = guardrails.length ? `${reason} (${guardrails.join(', ')})` : String(reason);
    notifyDesktop({
        title: `Guardrail triggered — ${agentId}`,
        body,
        tag: `guardrail-${payload.id || agentId}`,
        urgency: 'critical'
    });
}

function handleGoalUpdate(payload = {}) {
    const raw = payload && payload.payload && typeof payload.payload === 'object' ? payload.payload : payload;
    if (!raw || typeof raw !== 'object') return;
    const goalId = raw.goal_id || raw.id || raw.task_id || null;
    const status = String(raw.status || '').toLowerCase();
    if (!goalId || !status) return;
    const prev = seenGoalStatus.get(goalId);
    seenGoalStatus.set(goalId, status);
    if (status !== 'passed' && status !== 'completed' && status !== 'failed') return;
    // Avoid duplicate toasts when the same terminal status is re-broadcast.
    if (prev === status) return;
    const prompt = raw.prompt ? ` — ${String(raw.prompt).slice(0, 140)}` : '';
    const iteration = raw.iteration !== undefined ? ` (iteration ${raw.iteration})` : '';
    const isFailed = status === 'failed';
    notifyDesktop({
        title: isFailed ? 'Goal failed ✗' : (status === 'completed' ? 'Goal completed ✓' : 'Goal passed ✓'),
        body: isFailed
            ? `Verification failed${iteration}${prompt}`
            : `Verification succeeded${iteration}${prompt}`,
        tag: `goal-${goalId}-${status}`,
        urgency: isFailed ? 'critical' : 'normal',
        kind: 'goal'
    });
}

/**
 * Entry point called from app.js for every WS event/payload.
 * Never throws.
 */
export function handleNotificationEvent(type, payload, extra = {}) {
    try {
        if (type === 'approval_required') {
            handleApprovalRequired(payload || {}, extra.pendingCount);
        } else if (type === 'approval_resolved') {
            if (typeof extra.pendingCount === 'number') setTrayBadge(extra.pendingCount);
        } else if (type === 'guardrail_triggered') {
            handleGuardrailTriggered(payload || {});
        } else if (type === 'goal_update') {
            handleGoalUpdate(payload || {});
        }
    } catch (e) {
        console.debug('[HarnessMesh] Notification routing failed:', e && e.message ? e.message : e);
    }
}

export function initDesktopNotifications(options = {}) {
    ctx = {
        showToast: options.showToast || (() => {}),
        onApprovalClick: options.onApprovalClick || null
    };
    initialized = true;
    lastPendingCount = -1;
    // Initial badge sync
    if (typeof options.pendingCount === 'number') setTrayBadge(options.pendingCount);

    // Ask for browser permission only when running outside Electron.
    try {
        if (!hasElectronNotify() && typeof Notification !== 'undefined' && Notification.permission === 'default') {
            if (typeof Notification.requestPermission === 'function') {
                Notification.requestPermission().catch(() => {});
            }
        }
    } catch (e) { /* ignore */ }

    return {
        notify: notifyDesktop,
        setBadge: setTrayBadge,
        handleEvent: handleNotificationEvent,
        isInitialized: () => initialized
    };
}

export default {
    initDesktopNotifications,
    notifyDesktop,
    setTrayBadge,
    handleNotificationEvent
};

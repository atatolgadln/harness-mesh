/**
 * HarnessMesh — Verify-Until-Pass (/goal) Live Progress Card
 *
 * Renders a pinned progress card above the chat stream showing:
 *   - goal prompt
 *   - status badge (running / passed / failed / stopped)
 *   - current iteration / max_iterations progress bar
 *   - verify command + latest output snippet
 *   - a "Stop Goal" button (POST /api/workflows/goal/{goal_id}/stop)
 *
 * Wired from app.js:
 *   - `goal_update` WebSocket events
 *   - initial fetch of GET /api/workflows/goals
 *   - launching `/goal` via POST /api/workflows/goal
 *
 * All dynamic text is escaped via escapeHtml before interpolation.
 */

const API_GOALS = '/api/workflows/goals';
const API_GOAL = '/api/workflows/goal';

let hostEl = null;
let apiRequest = null;
let showToast = () => {};

/** Active goal view models keyed by goal_id. */
const goals = new Map();
/** Order of goal ids (oldest -> newest) so the newest renders on top/bottom consistently. */
const goalOrder = [];

let bodyEl = null;
let emptyEl = null;
let countEl = null;

export function escapeHtml(text) {
    return String(text == null ? '' : text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function truncate(text, maxLen) {
    const str = String(text == null ? '' : text);
    if (str.length <= maxLen) return str;
    return `${str.slice(0, Math.max(0, maxLen - 1)).trimEnd()}…`;
}

/** Map raw backend/WS goal payload into the view model. */
function normalizeGoal(raw) {
    if (!raw || typeof raw !== 'object') return null;
    const goalId = raw.goal_id || raw.goalId || raw.id;
    if (!goalId) return null;
    const iterations = Array.isArray(raw.iterations) ? raw.iterations : [];
    const maxIterations = Number(raw.max_iterations ?? raw.maxIterations ?? 3) || 3;
    const passed = raw.passed === true;

    // Derive the current iteration from the number of completed iteration records,
    // plus the live iteration hint if the backend includes one.
    const completed = iterations.filter(it => it && (it.passed === true || it.exit_code !== undefined || it.output_preview !== undefined)).length;
    const hinted = raw.iteration ?? raw.current_iteration;
    const fallbackIter = completed > 0 ? completed : (raw.status === 'running' ? 1 : 0);
    const currentIteration = Math.min(maxIterations, Math.max(1, Number(hinted ?? fallbackIter) || 0));

    const latest = iterations.length ? iterations[iterations.length - 1] : null;
    const verifyCommand = raw.verify_command || raw.verifyCommand
        || (latest && latest.command) || '';
    const outputSnippet = (latest && (latest.output_preview || latest.output || ''))
        || raw.output_preview || raw.output || '';

    // Backend statuses: running / completed (passed=True) | failed.
    // UI states: running / passed / failed / stopped.
    const rawStatus = String(raw.status || 'running').toLowerCase();
    let status;
    if (rawStatus === 'completed' || rawStatus === 'passed' || rawStatus === 'success' || rawStatus === 'succeeded') {
        status = 'passed';
    } else if (rawStatus === 'cancelled' || rawStatus === 'canceled' || rawStatus === 'stopped' || rawStatus === 'stopping' || rawStatus === 'aborted') {
        status = 'stopped';
    } else if (rawStatus === 'failed' || rawStatus === 'error' || rawStatus === 'timeout') {
        status = 'failed';
    } else {
        status = 'running';
    }

    return {
        goal_id: String(goalId),
        prompt: String(raw.prompt || raw.goal || ''),
        status,
        agent_id: raw.agent_id || raw.agentId || '',
        max_iterations: maxIterations,
        iteration: currentIteration,
        completed_iterations: completed,
        passed,
        verify_command: String(verifyCommand),
        output_preview: String(outputSnippet),
        updated_at: raw.updated_at || raw.updatedAt || null,
        raw,
    };
}

const STATUS_LABELS = {
    running: 'Running',
    passed: 'Passed',
    failed: 'Failed',
    stopped: 'Stopped',
};

function statusLabel(status) {
    return STATUS_LABELS[status] || String(status || 'running');
}

function progressPercent(goal) {
    const total = Math.max(1, goal.max_iterations || 1);
    // When passed or failed/stopped and we have completed iterations, show completion ratio;
    // during running, show the in-progress iteration ratio.
    const used = goal.status === 'running'
        ? Math.max(0, goal.iteration - 1) + 0.5
        : (goal.status === 'passed' ? total : Math.max(goal.iteration, goal.completed_iterations));
    const pct = (used / total) * 100;
    return Math.min(100, Math.max(0, pct));
}

function renderGoalCardHtml(goal) {
    const status = goal.status;
    const pct = Math.round(progressPercent(goal));
    const iterLabel = `${Math.min(goal.iteration, goal.max_iterations)} / ${goal.max_iterations}`;
    const canStop = status === 'running' || status === 'stopping';
    const statusClass = `goal-status-${escapeHtml(status)}`;
    const output = goal.output_preview ? truncate(goal.output_preview, 600) : '';
    const updated = goal.updated_at ? new Date(goal.updated_at) : null;
    const updatedLabel = updated && !isNaN(updated.getTime()) ? updated.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }) : '';

    return `
        <div class="goal-card ${statusClass}" data-goal-id="${escapeHtml(goal.goal_id)}" data-status="${escapeHtml(status)}">
            <div class="goal-card-header">
                <div class="goal-card-title-wrap">
                    <span class="goal-card-icon" aria-hidden="true">🎯</span>
                    <span class="goal-card-title">/goal</span>
                    ${goal.agent_id ? `<span class="goal-card-agent" title="Agent">@${escapeHtml(goal.agent_id)}</span>` : ''}
                    <span class="goal-status-badge ${statusClass}">
                        ${status === 'running' ? '<span class="goal-status-dot" aria-hidden="true"></span>' : ''}
                        ${escapeHtml(statusLabel(status))}
                    </span>
                </div>
                <div class="goal-card-actions">
                    ${updatedLabel ? `<span class="goal-card-updated" title="Last update">${escapeHtml(updatedLabel)}</span>` : ''}
                    ${canStop
                        ? `<button type="button" class="btn btn-danger btn-sm goal-stop-btn" data-goal-stop="${escapeHtml(goal.goal_id)}" title="Stop this goal loop">Stop Goal</button>`
                        : ''}
                </div>
            </div>
            <div class="goal-card-prompt" title="${escapeHtml(goal.prompt || '')}">${escapeHtml(goal.prompt || '(no goal prompt)')}</div>
            <div class="goal-card-progress-row">
                <div class="goal-progress-bar" role="progressbar" aria-valuemin="0" aria-valuemax="${escapeHtml(String(goal.max_iterations))}" aria-valuenow="${escapeHtml(String(Math.min(goal.iteration, goal.max_iterations)))}" aria-label="Goal iteration progress">
                    <div class="goal-progress-fill" style="width: ${pct}%"></div>
                </div>
                <span class="goal-progress-text">Iteration ${escapeHtml(iterLabel)}${goal.passed ? ' · ✓ passed' : ''}</span>
            </div>
            ${goal.verify_command ? `
                <div class="goal-card-verify">
                    <span class="goal-verify-label">Verify</span>
                    <code class="goal-verify-cmd" title="${escapeHtml(goal.verify_command)}">$ ${escapeHtml(truncate(goal.verify_command, 200))}</code>
                </div>` : ''}
            ${output ? `<pre class="goal-card-output" title="Latest verification output">${escapeHtml(output)}</pre>` : ''}
        </div>
    `;
}

function renderAll() {
    if (!bodyEl) return;
    if (goals.size === 0) {
        if (emptyEl) emptyEl.hidden = false;
        bodyEl.innerHTML = '';
        if (countEl) countEl.textContent = '0';
        if (hostEl) hostEl.hidden = true;
        return;
    }
    if (hostEl) hostEl.hidden = false;
    if (emptyEl) emptyEl.hidden = true;
    const list = goalOrder.filter(id => goals.has(id)).map(id => goals.get(id));
    bodyEl.innerHTML = list.map(renderGoalCardHtml).join('');
    if (countEl) countEl.textContent = String(list.length);
}

function onBodyClick(e) {
    const btn = e.target && e.target.closest ? e.target.closest('[data-goal-stop]') : null;
    if (!btn) return;
    e.preventDefault();
    const goalId = btn.getAttribute('data-goal-stop');
    if (goalId) stopGoal(goalId);
}

function ensureDom() {
    if (hostEl) return;
    hostEl = document.getElementById('goalProgressHost');
    if (!hostEl) {
        hostEl = document.createElement('div');
        hostEl.id = 'goalProgressHost';
        hostEl.className = 'goal-progress-host';
        hostEl.hidden = true;
        // Pin above the chat stream inside the center pane
        const anchor = document.getElementById('chatMessages');
        if (anchor && anchor.parentNode) {
            anchor.parentNode.insertBefore(hostEl, anchor);
        } else {
            document.body.appendChild(hostEl);
        }
    }
    hostEl.innerHTML = `
        <div class="goal-progress-panel" role="region" aria-label="Goal progress">
            <div class="goal-progress-panel-head">
                <span class="goal-progress-panel-title">Goal Runs <span class="goal-progress-count" id="goalProgressCount">0</span></span>
            </div>
            <div class="goal-progress-body" id="goalProgressBody"></div>
            <div class="goal-progress-empty" id="goalProgressEmpty" hidden>No active goal runs. Use <code>/goal &lt;prompt&gt;</code> to start a verify-until-pass loop.</div>
        </div>
    `;
    bodyEl = hostEl.querySelector('#goalProgressBody');
    emptyEl = hostEl.querySelector('#goalProgressEmpty');
    countEl = hostEl.querySelector('#goalProgressCount');
    if (bodyEl) bodyEl.addEventListener('click', onBodyClick);
}

/**
 * Initialise the goal card module.
 * @param {{ apiRequest?: Function, showToast?: Function }} options
 */
export function initGoalCard(options = {}) {
    apiRequest = options.apiRequest || null;
    showToast = options.showToast || showToast;
    ensureDom();
}

/** Fetch and render the list of goal runs (GET /api/workflows/goals). */
export async function loadGoals() {
    ensureDom();
    if (typeof apiRequest !== 'function') return;
    try {
        const data = await apiRequest(API_GOALS, { method: 'GET' });
        const list = Array.isArray(data)
            ? data
            : (Array.isArray(data && data.goals) ? data.goals : []);
        goals.clear();
        goalOrder.length = 0;
        list.forEach(raw => {
            const goal = normalizeGoal(raw);
            if (!goal) return;
            goals.set(goal.goal_id, goal);
            goalOrder.push(goal.goal_id);
        });
        renderAll();
    } catch (err) {
        // Endpoint may not exist on older backends — stay quiet, keep panel hidden.
        console.debug('[HarnessMesh] Goals unavailable:', err && err.message ? err.message : err);
        if (goals.size === 0) renderAll();
    }
}

/** Handle a `goal_update` WebSocket event payload (or a full goal record). */
export function handleGoalUpdate(payload) {
    ensureDom();
    if (!payload || typeof payload !== 'object') return;
    // Support both `{ type, payload }` message envelopes and bare goal payloads.
    const raw = payload.payload && typeof payload.payload === 'object' ? payload.payload : payload;
    const goal = normalizeGoal(raw);
    if (!goal) return;
    if (!goals.has(goal.goal_id)) goalOrder.push(goal.goal_id);
    const prev = goals.get(goal.goal_id);
    // Preserve the prompt if a later update payload omits it.
    if (!goal.prompt && prev && prev.prompt) goal.prompt = prev.prompt;
    if (!goal.verify_command && prev && prev.verify_command) goal.verify_command = prev.verify_command;
    if (!goal.max_iterations && prev && prev.max_iterations) goal.max_iterations = prev.max_iterations;
    goals.set(goal.goal_id, goal);
    renderAll();
}

/** Start a /goal loop via POST /api/workflows/goal. */
export async function startGoal(prompt, options = {}) {
    ensureDom();
    const text = String(prompt || '').trim();
    if (!text) {
        showToast('Enter a goal prompt: /goal <prompt>', 'warning');
        return null;
    }
    if (typeof apiRequest !== 'function') return null;
    try {
        const body = {
            prompt: text,
            max_iterations: options.max_iterations || 3,
        };
        if (options.agent_id) body.agent_id = options.agent_id;
        if (options.verify_command) body.verify_command = options.verify_command;
        const response = await apiRequest(API_GOAL, { method: 'POST', body });
        if (response && typeof response === 'object') {
            // The backend response omits `prompt`, so seed it from our request.
            const seeded = { ...response };
            if (!seeded.prompt) seeded.prompt = text;
            handleGoalUpdate(seeded);
        }
        showToast(`Goal started for @${(options.agent_id || (response && response.agent_id) || 'agent')} (max ${body.max_iterations} iterations)`, 'success');
        return response;
    } catch (err) {
        console.error('[HarnessMesh] Goal failed to start:', err);
        showToast(`Goal failed to start: ${err.message || err}`, 'error');
        return null;
    }
}

/** Stop a running goal loop via POST /api/workflows/goal/{goal_id}/stop. */
export async function stopGoal(goalId) {
    if (!goalId) return;
    if (typeof apiRequest !== 'function') return;
    try {
        const response = await apiRequest(`${API_GOAL}/${encodeURIComponent(goalId)}/stop`, { method: 'POST' });
        const existing = goals.get(goalId);
        const updated = response && typeof response === 'object' ? { ...response } : {};
        if (existing && !updated.prompt) updated.prompt = existing.prompt;
        if (existing && !updated.verify_command) updated.verify_command = existing.verify_command;
        if (existing && !updated.max_iterations) updated.max_iterations = existing.max_iterations;
        if (existing && (!Array.isArray(updated.iterations) || updated.iterations.length === 0)) {
            updated.iterations = existing.raw && Array.isArray(existing.raw.iterations) ? existing.raw.iterations : [];
        }
        if (!updated.status) updated.status = 'stopped';
        if (updated.goal_id || existing) updated.goal_id = updated.goal_id || goalId;
        handleGoalUpdate(updated);
        showToast('Goal stopped', 'success');
    } catch (err) {
        console.error('[HarnessMesh] Stop goal failed:', err);
        showToast(`Stop goal failed: ${err.message || err}`, 'error');
    }
}

/** Clear all rendered goals (e.g. when switching sessions). */
export function clearGoals() {
    goals.clear();
    goalOrder.length = 0;
    renderAll();
}

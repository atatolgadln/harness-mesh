/**
 * HarnessMesh Desktop - Renderer Process
 * Modern dark UI with WebSocket live events, REST API integration.
 */

(function () {
    'use strict';

    // ==========================================
    // CONFIG & STATE
    // ==========================================
    const CONFIG = window.harnessConfig || {
        apiBase: 'http://127.0.0.1:8765',
        wsUrl: 'ws://127.0.0.1:8765/ws/events'
    };

    const state = {
        mode: 'live',
        repo: '',
        agents: [],
        activeTask: null,
        tasks: [],
        hopCount: 0,
        maxHops: 6,
        ws: null,
        wsReconnectAttempts: 0,
        selectedDiffAgent: null,
        autoDiffRefresh: localStorage.getItem('harness_auto_diff') !== 'false',
        isConnected: false
    };

    // ==========================================
    // DOM ELEMENTS
    // ==========================================
    const els = {
        // Sidebar
        modeBadge: document.getElementById('modeBadge'),
        workspacePath: document.getElementById('workspacePath'),
        openRepoBtn: document.getElementById('openRepoBtn'),
        hopCounter: document.getElementById('hopCounter'),
        newSessionBtn: document.getElementById('newSessionBtn'),
        taskHistorySelect: document.getElementById('taskHistorySelect'),
        globalPermissionSelect: document.getElementById('globalPermissionSelect'),
        addAgentSelect: document.getElementById('addAgentSelect'),
        agentRoster: document.getElementById('agentRoster'),
        killAllBtn: document.getElementById('killAllBtn'),

        // Chat
        guardrailBanner: document.getElementById('guardrailBanner'),
        bannerText: document.getElementById('bannerText'),
        resumeBtn: document.getElementById('resumeBtn'),
        killAllBtn2: document.getElementById('killAllBtn2'),
        chatMessages: document.getElementById('chatMessages'),
        agentChips: document.getElementById('agentChips'),
        chatInput: document.getElementById('chatInput'),
        sendBtn: document.getElementById('sendBtn'),

        // Diff Drawer
        diffDrawer: document.getElementById('diffDrawer'),
        closeDrawerBtn: document.getElementById('closeDrawerBtn'),
        drawerOverlay: document.getElementById('drawerOverlay'),
        diffAgentSelect: document.getElementById('diffAgentSelect'),
        autoDiffToggle: document.getElementById('autoDiffToggle'),
        refreshDiffBtn: document.getElementById('refreshDiffBtn'),
        mergeBtn: document.getElementById('mergeBtn'),
        diffContent: document.getElementById('diffContent'),
        diffPlaceholder: document.querySelector('.diff-placeholder'),
        diffPre: document.getElementById('diffPre'),
        diffCode: document.getElementById('diffCode')
    };

    // ==========================================
    // UTILITIES
    // ==========================================
    function escapeHtml(text) {
        const div = document.createElement('div');
        div.textContent = text;
        return div.innerHTML;
    }

    function formatTime(date) {
        return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    }

    function showElement(el, show = true) {
        if (show) el.hidden = false;
        else el.hidden = true;
    }

    function setDisabled(el, disabled) {
        el.disabled = disabled;
    }

    async function apiRequest(path, options = {}) {
        const url = `${CONFIG.apiBase}${path}`;
        const defaultOptions = {
            headers: { 'Content-Type': 'application/json' }
        };
        const mergedOptions = { ...defaultOptions, ...options };
        if (mergedOptions.body && typeof mergedOptions.body === 'object') {
            mergedOptions.body = JSON.stringify(mergedOptions.body);
        }

        const response = await fetch(url, mergedOptions);
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            throw new Error(data.detail || `HTTP ${response.status}`);
        }
        return data;
    }

    // ==========================================
    // WEBSOCKET HANDLING
    // ==========================================
    function connectWebSocket() {
        if (state.ws && (state.ws.readyState === WebSocket.OPEN || state.ws.readyState === WebSocket.CONNECTING)) {
            return;
        }

        console.log('[HarnessMesh] Connecting to WebSocket...');
        state.ws = new WebSocket(CONFIG.wsUrl);

        state.ws.onopen = () => {
            console.log('[HarnessMesh] WebSocket connected');
            state.isConnected = true;
            state.wsReconnectAttempts = 0;
        };

        state.ws.onmessage = (event) => {
            try {
                const message = JSON.parse(event.data);
                handleWsMessage(message);
            } catch (err) {
                console.error('[HarnessMesh] Failed to parse WS message:', err);
            }
        };

        state.ws.onclose = () => {
            console.log('[HarnessMesh] WebSocket closed');
            state.isConnected = false;
            scheduleReconnect();
        };

        state.ws.onerror = (err) => {
            console.error('[HarnessMesh] WebSocket error:', err);
        };
    }

    function scheduleReconnect() {
        if (state.wsReconnectAttempts >= 10) {
            console.error('[HarnessMesh] Max reconnection attempts reached');
            return;
        }
        const delay = Math.min(1000 * Math.pow(1.5, state.wsReconnectAttempts), 30000);
        state.wsReconnectAttempts++;
        console.log(`[HarnessMesh] Reconnecting in ${delay}ms (attempt ${state.wsReconnectAttempts})`);
        setTimeout(connectWebSocket, delay);
    }

    function handleWsMessage(message) {
        if (!message || typeof message !== 'object') return;
        const { type, payload } = message;

        if (type === 'state') {
            handleStatePayload(payload);
            return;
        }
        if (type === 'event' && payload) {
            handleAgentEvent(payload);
            return;
        }
        // Raw AgentEvent broadcast from FastAPI (_broadcast_event)
        if (type) {
            handleAgentEvent(message);
        }
    }

    function handleStatePayload(payload) {
        state.mode = payload.mode || 'live';
        state.repo = payload.repo || '';
        state.agents = payload.agents || [];
        state.activeTask = payload.active_task || null;

        updateModeBadge();
        updateWorkspaceDisplay();
        updateAgentRoster();
        updateAgentChips();
        updateDiffAgentSelect();
        updateHopCounter();
        updateGuardrailBanner();
        loadTaskHistory().catch(() => {});
    }

    function updateWorkspaceDisplay() {
        if (!els.workspacePath) return;
        const full = state.repo || '';
        const parts = full.replace(/\\/g, '/').split('/').filter(Boolean);
        const shortName = parts.length ? parts[parts.length - 1] : (full || 'No workspace');
        els.workspacePath.textContent = shortName;
        els.workspacePath.title = full;
    }

    async function loadTaskHistory() {
        if (!els.taskHistorySelect) return;
        const data = await apiRequest('/api/tasks');
        state.tasks = data.tasks || [];
        const activeId = data.active_task_id || state.activeTask?.id || '';

        els.taskHistorySelect.innerHTML = '';
        state.tasks.forEach(task => {
            const opt = document.createElement('option');
            opt.value = task.id;
            const created = task.created_at ? new Date(task.created_at) : null;
            const timeLabel = created && !isNaN(created.getTime())
                ? created.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
                : '';
            const title = (task.title || 'Session').slice(0, 26);
            opt.textContent = `${title} · ${task.hop_count || 0}h${timeLabel ? ' · ' + timeLabel : ''}`;
            opt.selected = task.id === activeId;
            els.taskHistorySelect.appendChild(opt);
        });
    }

    function renderPersistedMessages(messages) {
        Object.keys(activeStreamCards).forEach(k => delete activeStreamCards[k]);
        els.chatMessages.innerHTML = '';

        if (!messages || messages.length === 0) {
            els.chatMessages.innerHTML = `
                <div class="welcome-message">
                    <h2>Session Ready</h2>
                    <p>No messages yet in this session. Type a message or @mention an agent to begin.</p>
                </div>
            `;
            return;
        }

        messages.forEach(msg => {
            const isUser = msg.sender === 'user';
            const card = document.createElement('div');
            card.className = `event-card ${isUser ? 'user' : 'agent'}`;
            const ts = msg.created_at ? new Date(msg.created_at) : new Date();
            const avatar = isUser ? '👤' : (msg.sender || '?').charAt(0).toUpperCase();
            card.innerHTML = `
                <div class="event-avatar">${escapeHtml(avatar)}</div>
                <div class="event-content">
                    <div class="event-header">
                        <span class="event-sender">${escapeHtml(msg.sender || 'system')}</span>
                        <span class="event-time">${formatTime(ts)}</span>
                    </div>
                    <div class="event-message harness-markdown">${formatRichText(msg.content || '')}</div>
                </div>
            `;
            els.chatMessages.appendChild(card);
        });
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
    }

    async function handleOpenRepo() {
        let selectedPath = null;
        if (CONFIG.pickFolder) {
            selectedPath = await CONFIG.pickFolder();
        } else {
            selectedPath = window.prompt('Enter full path to Git repository:', state.repo || '');
        }
        if (!selectedPath) return;

        if (els.openRepoBtn) setDisabled(els.openRepoBtn, true);
        try {
            const newState = await apiRequest('/api/workspace', {
                method: 'POST',
                body: { path: selectedPath }
            });
            handleStatePayload(newState);
            renderPersistedMessages([]);
        } catch (err) {
            console.error('[HarnessMesh] Switch workspace failed:', err);
            alert(`Failed to open repo: ${err.message}`);
        } finally {
            if (els.openRepoBtn) setDisabled(els.openRepoBtn, false);
        }
    }

    async function handleNewSession() {
        if (els.newSessionBtn) setDisabled(els.newSessionBtn, true);
        try {
            const result = await apiRequest('/api/tasks', {
                method: 'POST',
                body: { title: 'Interactive Session' }
            });
            if (result.state) handleStatePayload(result.state);
            renderPersistedMessages([]);
        } catch (err) {
            console.error('[HarnessMesh] New session failed:', err);
            alert(`Failed to create session: ${err.message}`);
        } finally {
            if (els.newSessionBtn) setDisabled(els.newSessionBtn, false);
        }
    }

    async function handleSelectTask(taskId) {
        if (!taskId) return;
        try {
            const result = await apiRequest(`/api/tasks/${taskId}/select`, { method: 'POST' });
            if (result.state) handleStatePayload(result.state);
            renderPersistedMessages(result.messages || []);
        } catch (err) {
            console.error('[HarnessMesh] Switch session failed:', err);
            alert(`Failed to load session: ${err.message}`);
        }
    }

    function formatUsageBadge(usage, fallbackElapsedMs) {
        const parts = [];
        const elapsedMs = (usage && typeof usage.elapsed_ms === 'number')
            ? usage.elapsed_ms
            : fallbackElapsedMs;
        if (typeof elapsedMs === 'number' && elapsedMs >= 0) {
            const secs = elapsedMs / 1000;
            parts.push(`⏱ ${secs < 10 ? secs.toFixed(1) : Math.round(secs)}s`);
        }
        if (usage) {
            if (typeof usage.total_tokens === 'number' && usage.total_tokens > 0) {
                const tok = usage.total_tokens >= 1000
                    ? `${(usage.total_tokens / 1000).toFixed(1)}k`
                    : String(usage.total_tokens);
                parts.push(`${tok} tok`);
            } else if (typeof usage.input_tokens === 'number' || typeof usage.output_tokens === 'number') {
                const inp = usage.input_tokens || 0;
                const out = usage.output_tokens || 0;
                if (inp + out > 0) parts.push(`${inp}↑ ${out}↓`);
            }
        }
        return parts.join(' · ');
    }

    function applyUsageToStreamCard(agentId, usage, isCompleted) {
        const entry = activeStreamCards[agentId];
        if (!entry) return;
        if (usage) {
            entry.usage = { ...(entry.usage || {}), ...usage };
        }
        if (entry.badgeEl) {
            if (isCompleted) {
                const fallbackMs = Date.now() - entry.startedAt;
                const label = formatUsageBadge(entry.usage, fallbackMs);
                entry.badgeEl.textContent = label || 'done';
                entry.badgeEl.classList.add('completed');
            } else if (entry.usage) {
                const label = formatUsageBadge(entry.usage, null);
                if (label) entry.badgeEl.textContent = label;
            }
        }
    }

    // Active streaming card buffers per agent_id
    const activeStreamCards = {};

    function formatRichText(text) {
        if (window.HarnessMarkdown && typeof window.HarnessMarkdown.render === 'function') {
            return window.HarnessMarkdown.render(text);
        }
        return escapeHtml(text)
            .replace(/```(\w+)?\n([\s\S]*?)```/g, '<pre><code class="lang-$1">$2</code></pre>')
            .replace(/`([^`]+)`/g, '<code>$1</code>')
            .replace(/\n/g, '<br>');
    }

    function handleAgentEvent(event) {
        const eventType = event.type;
        const agentId = event.agent_id || 'system';
        const payload = event.payload || {};

        if (eventType === 'status_changed') {
            const agent = state.agents.find(a => a.id === agentId);
            if (agent && payload.status) {
                agent.status = payload.status;
                if (payload.permission_profile || payload.profile) {
                    agent.permission_profile = payload.permission_profile || payload.profile;
                }
                if (payload.model) agent.model = payload.model;
                updateAgentRoster();
                updateAgentChips();
            }
            if (payload.hop_count !== undefined) {
                state.hopCount = payload.hop_count;
                if (state.activeTask) state.activeTask.hop_count = payload.hop_count;
                updateHopCounter();
            }
            if (payload.usage) {
                applyUsageToStreamCard(agentId, payload.usage, false);
            }
            if (payload.status === 'idle' || payload.status === 'error') {
                applyUsageToStreamCard(agentId, payload.usage || null, true);
                delete activeStreamCards[agentId];
                scheduleAutoDiffRefresh(agentId);
            }
            return;
        }

        if (eventType === 'token') {
            const chunk = payload.token || '';
            if (!chunk) return;
            appendStreamToken(agentId, chunk, event.timestamp);
            return;
        }

        if (eventType === 'thought') {
            const thought = payload.thought || '';
            if (!thought) return;
            appendStreamThought(agentId, thought, event.timestamp);
            return;
        }

        if (eventType === 'tool_call') {
            appendStreamToolCall(agentId, payload, event.timestamp);
            scheduleAutoDiffRefresh(agentId);
            return;
        }

        if (eventType === 'guardrail_triggered' || eventType === 'approval_required') {
            const reason = payload.details?.reason || payload.reason || 'Guardrail triggered';
            if (!payload.resolved) {
                state.activeTask = { ...state.activeTask, status: 'paused', pause_reason: reason };
                updateGuardrailBanner();
            }
            renderEventCard({ ...event, content: reason });
            return;
        }

        if (eventType === 'message_posted') {
            // Avoid duplicating streamed agent response if we already streamed it
            if (payload.sender && payload.sender !== 'user' && activeStreamCards[payload.sender]) {
                delete activeStreamCards[payload.sender];
                return;
            }
            renderEventCard({
                ...event,
                agent_id: payload.sender || agentId,
                content: payload.content || ''
            });
            return;
        }

        if (eventType === 'error') {
            delete activeStreamCards[agentId];
            renderEventCard({
                ...event,
                content: payload.error || 'Unknown error'
            });
            return;
        }

        renderEventCard(event);
    }

    let autoDiffTimer = null;
    function scheduleAutoDiffRefresh(agentId) {
        if (!state.autoDiffRefresh) return;
        const agent = state.agents.find(a => a.id === agentId);
        if (!agent || !agent.workdir) return;
        if (autoDiffTimer) clearTimeout(autoDiffTimer);
        autoDiffTimer = setTimeout(() => {
            if (!state.autoDiffRefresh) return;
            if (els.diffAgentSelect) {
                els.diffAgentSelect.value = agentId;
                handleRefreshDiff();
            }
        }, 1200);
    }

    function ensureStreamCard(agentId, timestamp) {
        const welcome = els.chatMessages.querySelector('.welcome-message');
        if (welcome) welcome.remove();

        let entry = activeStreamCards[agentId];
        if (!entry) {
            const agent = state.agents.find(a => a.id === agentId);
            const agentName = agent?.name || agentId;
            const avatarChar = agentName.charAt(0).toUpperCase() || '🤖';
            const card = document.createElement('div');
            card.className = 'event-card agent';
            const ts = timestamp ? new Date(timestamp) : new Date();
            card.innerHTML = `
                <div class="event-avatar">${escapeHtml(avatarChar)}</div>
                <div class="event-content">
                    <div class="event-header">
                        <span class="event-sender">${escapeHtml(agentName)}</span>
                        <span class="event-time">${formatTime(ts)}</span>
                        <span class="event-type-badge">live</span>
                    </div>
                    <details class="thinking-box" hidden>
                        <summary class="thinking-summary">💭 Thinking…</summary>
                        <div class="thinking-body"></div>
                    </details>
                    <div class="tool-activity-list"></div>
                    <div class="event-message harness-markdown"></div>
                </div>
            `;
            els.chatMessages.appendChild(card);
            entry = {
                text: '',
                thoughtText: '',
                startedAt: Date.now(),
                usage: null,
                badgeEl: card.querySelector('.event-type-badge'),
                thinkingBox: card.querySelector('.thinking-box'),
                thinkingBody: card.querySelector('.thinking-body'),
                toolList: card.querySelector('.tool-activity-list'),
                toolPillsByStep: {},
                msgEl: card.querySelector('.event-message')
            };
            activeStreamCards[agentId] = entry;
        }
        return entry;
    }

    function appendStreamThought(agentId, thought, timestamp) {
        const entry = ensureStreamCard(agentId, timestamp);
        entry.thinkingBox.hidden = false;
        entry.thoughtText += (entry.thoughtText ? '\n' : '') + thought;
        entry.thinkingBody.textContent = entry.thoughtText;
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
    }

    function appendStreamToolCall(agentId, payload, timestamp) {
        if (payload.logged) return; // avoid duplicate orchestrator re-emit
        const entry = ensureStreamCard(agentId, timestamp);
        const stepIdx = payload.step_index;
        const key = stepIdx !== undefined && stepIdx !== null ? String(stepIdx) : null;

        let pill = key ? entry.toolPillsByStep[key] : null;
        if (!pill) {
            pill = document.createElement('div');
            pill.className = 'tool-pill';
            entry.toolList.appendChild(pill);
            if (key) entry.toolPillsByStep[key] = pill;
        }

        const toolName = payload.tool || 'tool';
        const rawDetail = payload.detail ? String(payload.detail) : '';
        const detail = rawDetail ? ` — ${rawDetail}` : '';
        const st = String(payload.state || '').toUpperCase();
        const icon = st === 'DONE' || st === 'COMPLETED' ? '✅' : st === 'ERROR' ? '❌' : '⏳';
        const dur = typeof payload.duration === 'number' ? ` (${payload.duration.toFixed(1)}s)` : '';
        pill.textContent = `${icon} ${toolName}${detail}${dur}`;
        pill.title = `${toolName}${detail}${dur}`;
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
    }

    function appendStreamToken(agentId, chunk, timestamp) {
        const entry = ensureStreamCard(agentId, timestamp);
        entry.text += chunk;
        entry.msgEl.innerHTML = formatRichText(entry.text);
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
    }

    function updateAgentStatusFromEvent(agentId, eventType) {
        const agent = state.agents.find(a => a.id === agentId);
        if (!agent) return;

        const statusMap = {
            'agent_started': 'working',
            'agent_thinking': 'working',
            'agent_tool_call': 'working',
            'agent_tool_result': 'working',
            'agent_message': 'working',
            'agent_done': 'done',
            'agent_error': 'error',
            'agent_waiting': 'waiting',
            'guardrail_triggered': 'paused'
        };

        const newStatus = statusMap[eventType] || agent.status;
        if (newStatus !== agent.status) {
            agent.status = newStatus;
            updateAgentRoster();
            updateAgentChips();
        }
    }

    // ==========================================
    // UI UPDATES
    // ==========================================
    function updateModeBadge() {
        document.querySelectorAll('.mode-badge').forEach(badge => {
            badge.textContent = state.mode.toUpperCase();
            badge.classList.toggle('demo', state.mode === 'demo');
        });
    }

    function updateHopCounter() {
        const max = state.activeTask?.max_hops || 6;
        els.hopCounter.textContent = `Hops: ${state.hopCount} / ${max}`;
    }

    function getSessionAgents() {
        const assigned = state.activeTask?.assigned_agents;
        const strict = Boolean(state.activeTask?.metadata?.strict_agents);
        if (Array.isArray(assigned) && (assigned.length > 0 || strict)) {
            const allowed = new Set(assigned);
            return state.agents.filter(a => allowed.has(a.id));
        }
        return state.agents;
    }

    function updateAddAgentSelect() {
        if (!els.addAgentSelect) return;
        const activeIds = new Set(getSessionAgents().map(a => a.id));
        const available = state.agents.filter(a => !activeIds.has(a.id));

        els.addAgentSelect.innerHTML = '<option value="">+ Add Agent to Chat…</option>';
        available.forEach(a => {
            const opt = document.createElement('option');
            opt.value = a.id;
            opt.textContent = `+ ${a.name} (@${a.id})`;
            els.addAgentSelect.appendChild(opt);
        });
        els.addAgentSelect.hidden = available.length === 0;
    }

    function updateAgentRoster() {
        els.agentRoster.innerHTML = '';
        const sessionAgents = getSessionAgents();
        updateAddAgentSelect();

        if (sessionAgents.length === 0) {
            const li = document.createElement('li');
            li.className = 'agent-item';
            li.innerHTML = '<span class="agent-name" style="color: var(--fg-muted);">No agents in this chat — use "+ Add Agent" below</span>';
            els.agentRoster.appendChild(li);
            return;
        }

        sessionAgents.forEach(agent => {
            const li = document.createElement('li');
            li.className = 'agent-item';
            li.dataset.agentId = agent.id;

            const statusClass = agent.status || 'idle';

            const models = Array.isArray(agent.available_models) && agent.available_models.length
                ? agent.available_models
                : [{ id: agent.model || 'default', label: agent.model || 'default' }];
            const modelOptions = models.map(m =>
                `<option value="${escapeHtml(m.id)}" ${agent.model === m.id ? 'selected' : ''}>${escapeHtml(m.label)}</option>`
            ).join('');

            li.innerHTML = `
                <div class="agent-row-top">
                    <span class="agent-status ${escapeHtml(statusClass)}" title="${escapeHtml(statusClass)}"></span>
                    <div class="agent-info">
                        <div class="agent-name">${escapeHtml(agent.name)}</div>
                    </div>
                    <select class="agent-permission" data-agent-id="${escapeHtml(agent.id)}" aria-label="Permission for ${escapeHtml(agent.name)}">
                        <option value="read_only" ${agent.permission_profile === 'read_only' ? 'selected' : ''}>Read Only</option>
                        <option value="worktree_write" ${agent.permission_profile === 'worktree_write' ? 'selected' : ''}>Worktree Write</option>
                        <option value="ask_approval" ${agent.permission_profile === 'ask_approval' ? 'selected' : ''}>Ask Approval</option>
                        <option value="turbo" ${agent.permission_profile === 'turbo' ? 'selected' : ''}>⚡ Turbo (Full)</option>
                    </select>
                    <button type="button" class="agent-remove-btn" data-agent-id="${escapeHtml(agent.id)}" title="Remove @${escapeHtml(agent.id)} from this chat" aria-label="Remove ${escapeHtml(agent.name)}">×</button>
                </div>
                <select class="agent-model-select" data-agent-id="${escapeHtml(agent.id)}" aria-label="Model for ${escapeHtml(agent.name)}">
                    ${modelOptions}
                </select>
            `;

            els.agentRoster.appendChild(li);
        });

        // Attach permission & model change listeners
        els.agentRoster.querySelectorAll('.agent-permission').forEach(select => {
            select.addEventListener('change', handlePermissionChange);
        });
        els.agentRoster.querySelectorAll('.agent-model-select').forEach(select => {
            select.addEventListener('change', handleModelChange);
        });
        els.agentRoster.querySelectorAll('.agent-remove-btn').forEach(btn => {
            btn.addEventListener('click', handleRemoveAgentFromSession);
        });
    }

    async function handleAddAgentToSession(e) {
        const agentId = e.target.value;
        if (!agentId) return;
        e.target.value = '';
        try {
            const res = await apiRequest('/api/task/agents/add', {
                method: 'POST',
                body: { agent_id: agentId }
            });
            if (res.state) handleStatePayload(res.state);
        } catch (err) {
            console.error('[HarnessMesh] Add agent failed:', err);
            alert(`Add agent failed: ${err.message}`);
        }
    }

    async function handleRemoveAgentFromSession(e) {
        const agentId = e.currentTarget.dataset.agentId;
        if (!agentId) return;
        try {
            const res = await apiRequest('/api/task/agents/remove', {
                method: 'POST',
                body: { agent_id: agentId }
            });
            if (res.state) handleStatePayload(res.state);
        } catch (err) {
            console.error('[HarnessMesh] Remove agent failed:', err);
            alert(`Remove agent failed: ${err.message}`);
        }
    }

    function updateAgentChips() {
        els.agentChips.innerHTML = '';

        getSessionAgents().forEach(agent => {
            const chip = document.createElement('button');
            chip.type = 'button';
            chip.className = 'agent-chip';
            chip.dataset.agentId = agent.id;
            chip.title = `Mention @${agent.id}`;

            const statusClass = agent.status || 'idle';
            chip.innerHTML = `
                <span class="chip-status ${escapeHtml(statusClass)}"></span>
                @${escapeHtml(agent.id)}
            `;

            chip.addEventListener('click', () => mentionAgent(agent.id));
            els.agentChips.appendChild(chip);
        });
    }

    function updateDiffAgentSelect() {
        const currentValue = els.diffAgentSelect.value;
        els.diffAgentSelect.innerHTML = '<option value="">Select agent…</option>';

        state.agents.forEach(agent => {
            if (agent.workdir) {
                const option = document.createElement('option');
                option.value = agent.id;
                option.textContent = agent.name;
                els.diffAgentSelect.appendChild(option);
            }
        });

        if (currentValue && [...els.diffAgentSelect.options].some(o => o.value === currentValue)) {
            els.diffAgentSelect.value = currentValue;
        }
    }

    function updateGuardrailBanner() {
        const isPaused = state.activeTask?.status === 'paused';
        showElement(els.guardrailBanner, isPaused);

        if (isPaused) {
            const reason = state.activeTask?.pause_reason || 'Guardrail triggered';
            els.bannerText.textContent = `Task paused — ${reason}`;
        }
    }

    // ==========================================
    // EVENT RENDERING
    // ==========================================
    function renderEventCard(event) {
        // Remove welcome message if present
        const welcome = els.chatMessages.querySelector('.welcome-message');
        if (welcome) welcome.remove();

        const card = document.createElement('div');
        const eventType = event.type || 'unknown';
        const agentId = event.agent_id || 'system';
        const agent = state.agents.find(a => a.id === agentId);
        const agentName = agent?.name || agentId;
        const timestamp = event.timestamp ? new Date(event.timestamp) : new Date();

        let cardClass = 'event-card system';
        let avatarChar = '⚙';

        if (agentId === 'user' || eventType === 'user_message') {
            cardClass = 'event-card user';
            avatarChar = '👤';
        } else if (eventType === 'guardrail_triggered' || eventType === 'approval_required' || eventType === 'error') {
            cardClass = 'event-card error';
            avatarChar = '⚠';
        } else if (agent) {
            cardClass = 'event-card agent';
            avatarChar = agent.name.charAt(0).toUpperCase();
        }

        let messageHtml = '';
        const content = event.content || event.message || JSON.stringify(event.payload || event, null, 2);

        if (typeof content === 'string') {
            messageHtml = formatRichText(content);
        } else {
            messageHtml = '<pre>' + escapeHtml(JSON.stringify(content, null, 2)) + '</pre>';
        }

        card.className = cardClass;
        card.innerHTML = `
            <div class="event-avatar">${avatarChar}</div>
            <div class="event-content">
                <div class="event-header">
                    <span class="event-sender">${escapeHtml(agentName)}</span>
                    <span class="event-time">${formatTime(timestamp)}</span>
                    <span class="event-type-badge">${escapeHtml(eventType)}</span>
                </div>
                <div class="event-message harness-markdown">${messageHtml}</div>
            </div>
        `;

        els.chatMessages.appendChild(card);
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
    }

    // ==========================================
    // ACTION HANDLERS
    // ==========================================
    async function handleModelChange(e) {
        const select = e.target;
        const agentId = select.dataset.agentId;
        const model = select.value;

        try {
            await apiRequest(`/api/agents/${agentId}/model`, {
                method: 'POST',
                body: { model }
            });
            const agent = state.agents.find(a => a.id === agentId);
            if (agent) agent.model = model;
        } catch (err) {
            console.error('[HarnessMesh] Model change failed:', err);
            const agent = state.agents.find(a => a.id === agentId);
            if (agent) select.value = agent.model;
            alert(`Failed to update model: ${err.message}`);
        }
    }

    async function handlePermissionChange(e) {
        const select = e.target;
        const agentId = select.dataset.agentId;
        const profile = select.value;
        select.disabled = true;

        try {
            await apiRequest(`/api/agents/${agentId}/permission`, {
                method: 'POST',
                body: { profile }
            });
            const agent = state.agents.find(a => a.id === agentId);
            if (agent) agent.permission_profile = profile;
            const refreshed = await apiRequest('/api/state');
            handleStatePayload(refreshed);
        } catch (err) {
            console.error('[HarnessMesh] Permission change failed:', err);
            // Revert select on error
            const agent = state.agents.find(a => a.id === agentId);
            if (agent) select.value = agent.permission_profile;
            alert(`Failed to update permission: ${err.message}`);
        } finally {
            select.disabled = false;
        }
    }

    async function handleKillAll() {
        if (!confirm('Emergency stop: Kill all agents and clear tasks?')) return;

        try {
            await apiRequest('/api/task/kill', { method: 'POST' });
            // State updates via WebSocket
        } catch (err) {
            console.error('[HarnessMesh] Kill all failed:', err);
            alert(`Kill all failed: ${err.message}`);
        }
    }

    async function handleResume() {
        try {
            await apiRequest('/api/task/resume', {
                method: 'POST',
                body: { extra_hops: 4 }
            });
            // State updates via WebSocket
        } catch (err) {
            console.error('[HarnessMesh] Resume failed:', err);
            alert(`Resume failed: ${err.message}`);
        }
    }

    function mentionAgent(agentId) {
        const input = els.chatInput;
        const currentValue = input.value;
        const mention = `@${agentId} `;

        if (!currentValue.includes(`@${agentId}`)) {
            input.value = currentValue + (currentValue ? ' ' : '') + mention;
        }
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
    }

    async function handleSendMessage() {
        const content = els.chatInput.value.trim();
        if (!content) return;

        // Disable input while sending
        setDisabled(els.chatInput, true);
        setDisabled(els.sendBtn, true);

        try {
            await apiRequest('/api/message', {
                method: 'POST',
                body: { content }
            });
            els.chatInput.value = '';
            // Message will appear via WebSocket
        } catch (err) {
            console.error('[HarnessMesh] Send message failed:', err);
            alert(`Send failed: ${err.message}`);
        } finally {
            setDisabled(els.chatInput, false);
            setDisabled(els.sendBtn, false);
            els.chatInput.focus();
        }
    }

    async function handleRefreshDiff() {
        const agentId = els.diffAgentSelect.value;
        if (!agentId) {
            alert('Please select an agent first');
            return;
        }

        state.selectedDiffAgent = agentId;
        setDisabled(els.refreshDiffBtn, true);
        setDisabled(els.mergeBtn, true);
        els.diffPlaceholder.hidden = true;
        els.diffPre.hidden = true;
        els.diffCode.textContent = 'Loading…';
        els.diffPre.hidden = false;

        try {
            const data = await apiRequest(`/api/agents/${agentId}/diff`, { method: 'GET' });
            renderDiff(data.diff || '');
            setDisabled(els.mergeBtn, false);
        } catch (err) {
            console.error('[HarnessMesh] Refresh diff failed:', err);
            els.diffCode.textContent = `Error: ${err.message}`;
        } finally {
            setDisabled(els.refreshDiffBtn, false);
        }
    }

    function renderDiff(diffText) {
        if (!diffText || diffText.trim() === '') {
            els.diffPre.hidden = true;
            els.diffPlaceholder.hidden = false;
            return;
        }

        const lines = diffText.split('\n');
        const highlighted = lines.map(line => {
            let cls = 'diff-line context';
            if (line.startsWith('+++') || line.startsWith('---')) cls = 'diff-line header';
            else if (line.startsWith('@@')) cls = 'diff-line marker';
            else if (line.startsWith('+')) cls = 'diff-line added';
            else if (line.startsWith('-')) cls = 'diff-line removed';

            return `<span class="${cls}">${escapeHtml(line)}</span>`;
        }).join('\n');

        els.diffCode.innerHTML = highlighted;
        els.diffPre.hidden = false;
        els.diffPlaceholder.hidden = true;
    }

    async function handleMerge() {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect.value;
        if (!agentId) return;

        if (!confirm(`Merge worktree for ${agentId} into main branch?`)) return;

        setDisabled(els.mergeBtn, true);
        try {
            const result = await apiRequest(`/api/agents/${agentId}/merge`, { method: 'POST' });
            alert(`Merge successful:\n${result.output || 'Completed'}`);
            // Refresh diff to show updated state
            await handleRefreshDiff();
        } catch (err) {
            console.error('[HarnessMesh] Merge failed:', err);
            alert(`Merge failed: ${err.message}`);
        } finally {
            setDisabled(els.mergeBtn, false);
        }
    }

    function toggleDrawer(open) {
        const isOpen = open !== undefined ? open : !els.diffDrawer.classList.contains('open');
        els.diffDrawer.classList.toggle('open', isOpen);
        els.drawerOverlay.classList.toggle('visible', isOpen);
        document.body.style.overflow = isOpen ? 'hidden' : '';
    }

    // ==========================================
    // INITIALIZATION
    // ==========================================
    async function initialize() {
        console.log('[HarnessMesh] Initializing renderer...');

        // Fetch initial state via REST
        try {
            const data = await apiRequest('/api/state');
            handleStatePayload(data);
        } catch (err) {
            console.error('[HarnessMesh] Initial state fetch failed:', err);
            // Will retry via WebSocket
        }

        // Connect WebSocket
        connectWebSocket();

        // Event listeners
        if (els.openRepoBtn) {
            els.openRepoBtn.addEventListener('click', handleOpenRepo);
        }
        if (els.newSessionBtn) {
            els.newSessionBtn.addEventListener('click', handleNewSession);
        }
        if (els.taskHistorySelect) {
            els.taskHistorySelect.addEventListener('change', (e) => {
                handleSelectTask(e.target.value);
            });
        }
        if (els.autoDiffToggle) {
            els.autoDiffToggle.checked = state.autoDiffRefresh;
            els.autoDiffToggle.addEventListener('change', (e) => {
                state.autoDiffRefresh = Boolean(e.target.checked);
                localStorage.setItem('harness_auto_diff', String(state.autoDiffRefresh));
            });
        }

        // Delegated click handler for code copy buttons rendered by Markdown
        if (els.chatMessages) {
            els.chatMessages.addEventListener('click', async (e) => {
                const btn = e.target.closest('.code-copy-btn');
                if (!btn) return;
                const wrapper = btn.closest('.code-block-wrapper');
                const codeEl = wrapper ? wrapper.querySelector('pre code') : null;
                if (!codeEl) return;
                try {
                    await navigator.clipboard.writeText(codeEl.textContent || '');
                    const prev = btn.textContent;
                    btn.textContent = 'Copied!';
                    btn.classList.add('copied');
                    setTimeout(() => {
                        btn.textContent = prev;
                        btn.classList.remove('copied');
                    }, 1500);
                } catch (err) {
                    console.error('[HarnessMesh] Clipboard copy failed:', err);
                }
            });
        }

        if (els.addAgentSelect) {
            els.addAgentSelect.addEventListener('change', handleAddAgentToSession);
        }
        if (els.globalPermissionSelect) {
            els.globalPermissionSelect.addEventListener('change', async (e) => {
                const profile = e.target.value;
                if (!profile) return;
                els.globalPermissionSelect.disabled = true;
                try {
                    await apiRequest('/api/agents/permission-all', {
                        method: 'POST',
                        body: { profile }
                    });
                    const refreshed = await apiRequest('/api/state');
                    handleStatePayload(refreshed);
                } catch (err) {
                    console.error('[HarnessMesh] Global permission update failed:', err);
                    alert(`Permission update failed: ${err.message}`);
                } finally {
                    els.globalPermissionSelect.disabled = false;
                }
            });
        }
        els.killAllBtn.addEventListener('click', handleKillAll);
        els.killAllBtn2.addEventListener('click', handleKillAll);
        els.resumeBtn.addEventListener('click', handleResume);
        els.sendBtn.addEventListener('click', handleSendMessage);
        els.chatInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                handleSendMessage();
            }
        });

        els.refreshDiffBtn.addEventListener('click', handleRefreshDiff);
        els.mergeBtn.addEventListener('click', handleMerge);
        els.closeDrawerBtn.addEventListener('click', () => toggleDrawer(false));
        els.drawerOverlay.addEventListener('click', () => toggleDrawer(false));

        // Keyboard shortcuts
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') toggleDrawer(false);
            if (e.ctrlKey && e.key === 'd') {
                e.preventDefault();
                toggleDrawer(true);
            }
        });

        // Auto-focus input
        els.chatInput.focus();

        console.log('[HarnessMesh] Renderer ready');
    }

    // Start
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initialize);
    } else {
        initialize();
    }
})();
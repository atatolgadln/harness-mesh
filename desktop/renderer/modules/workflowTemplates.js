/**
 * HarnessMesh — Saveable YAML Workflow Templates UI
 *
 * Backed by:
 *   GET    /api/workflow-templates          -> [{ name, yaml_content, ... }] | { templates: [...] }
 *   POST   /api/workflow-templates/         { name, yaml_content } (create)
 *   PUT    /api/workflow-templates/         { name, yaml_content } (update)
 *   DELETE /api/workflow-templates/{name}
 *   POST   /api/workflow-templates/{name}/run
 *
 * Integrated into the Workflows modal as a third tab ("Templates").
 * All dynamic text inserted as HTML is escaped with escapeHtml().
 */

const DEFAULT_YAML = `name: my-workflow
description: Describe what this workflow does
steps:
  - agent: planner
    prompt: "Plan the change"
  - agent: implementer
    prompt: "Implement the plan"
  - agent: reviewer
    prompt: "Review the result"
`;

let ctx = {
    apiRequest: null,
    showToast: () => {},
    getEscapeHtml: null
};

let templates = [];        // [{ name, yaml_content, description? }]
let loading = false;
let loadError = null;
let editingName = null;    // name being edited (null = creating new)
let draftName = '';
let draftYaml = DEFAULT_YAML;
let saving = false;
let runningName = null;
let panelEl = null;

function esc(text) {
    if (ctx.getEscapeHtml) {
        try {
            const fn = ctx.getEscapeHtml();
            if (typeof fn === 'function') return fn(text);
        } catch (e) { /* ignore */ }
    }
    return String(text == null ? '' : text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function normalizeTemplate(raw) {
    if (!raw || typeof raw !== 'object') return null;
    const name = String(raw.name || raw.id || raw.template || '').trim();
    if (!name) return null;
    const yaml = raw.yaml_content ?? raw.yaml ?? raw.content ?? raw.definition ?? '';
    return {
        name,
        yaml_content: String(yaml == null ? '' : yaml),
        description: raw.description ? String(raw.description) : ''
    };
}

export function normalizeTemplatesPayload(raw) {
    let list = [];
    if (Array.isArray(raw)) list = raw;
    else if (raw && typeof raw === 'object') {
        if (Array.isArray(raw.templates)) list = raw.templates;
        else if (raw.templates && typeof raw.templates === 'object') {
            list = Object.entries(raw.templates).map(([name, val]) =>
                (val && typeof val === 'object') ? { name, ...val } : { name, yaml_content: val });
        } else if (Array.isArray(raw.items)) list = raw.items;
        else {
            // Map of name -> { yaml_content } or name -> yaml string
            list = Object.entries(raw)
                .filter(([, v]) => typeof v === 'string' || (v && typeof v === 'object'))
                .map(([name, v]) => (typeof v === 'string' ? { name, yaml_content: v } : { name, ...v }));
        }
    }
    const seen = new Set();
    const out = [];
    list.forEach(item => {
        const t = normalizeTemplate(item);
        if (!t || seen.has(t.name)) return;
        seen.add(t.name);
        out.push(t);
    });
    return out.sort((a, b) => a.name.localeCompare(b.name));
}

/** Ensure the "Templates" tab + panel exist inside the Workflows modal. */
export function ensureWorkflowTemplatesDom() {
    if (panelEl && document.body.contains(panelEl)) return panelEl;
    const modal = document.getElementById('workflowsModal');
    if (!modal) return null;
    const tabs = modal.querySelector('.modal-tabs');
    const body = modal.querySelector('.modal-body');
    if (!tabs || !body) return null;

    if (!tabs.querySelector('.modal-tab[data-tab="templates"]')) {
        const btn = document.createElement('button');
        btn.className = 'modal-tab';
        btn.setAttribute('role', 'tab');
        btn.dataset.tab = 'templates';
        btn.setAttribute('aria-selected', 'false');
        btn.setAttribute('aria-controls', 'templates-panel');
        btn.textContent = 'Templates (YAML)';
        tabs.appendChild(btn);
    }

    panelEl = document.getElementById('templates-panel');
    if (!panelEl) {
        panelEl = document.createElement('div');
        panelEl.className = 'tab-panel';
        panelEl.id = 'templates-panel';
        panelEl.setAttribute('role', 'tabpanel');
        panelEl.hidden = true;
        body.appendChild(panelEl);
    }
    panelEl.innerHTML = `
        <div class="wft-layout">
            <div class="wft-list-col">
                <div class="wft-col-head">
                    <span class="wft-col-title">Saved Templates</span>
                    <button type="button" class="btn btn-secondary btn-sm" id="wftNewBtn">+ New</button>
                </div>
                <div class="wft-list" id="wftList" role="list"></div>
            </div>
            <div class="wft-editor-col">
                <div class="wft-editor-head">
                    <label class="modal-label" for="wftNameInput">Template Name</label>
                    <span class="wft-editing-badge" id="wftEditingBadge" hidden></span>
                </div>
                <input type="text" class="modal-input wft-name-input" id="wftNameInput" placeholder="e.g. bugfix-fast (letters, digits, - and _)" autocomplete="off" spellcheck="false">
                <label class="modal-label" for="wftYamlInput">YAML Workflow Definition</label>
                <textarea class="modal-textarea wft-yaml-input" id="wftYamlInput" rows="11" spellcheck="false" placeholder="name: my-workflow&#10;steps:&#10;  - agent: planner&#10;    prompt: ..."></textarea>
                <div class="wft-editor-actions">
                    <button type="button" class="btn btn-secondary btn-sm" id="wftResetBtn" title="Discard edits">Reset</button>
                    <button type="button" class="btn btn-primary btn-sm" id="wftSaveBtn">Save Template</button>
                </div>
            </div>
        </div>
    `;

    panelEl.addEventListener('click', onPanelClick);
    panelEl.addEventListener('input', onPanelInput);

    draftName = '';
    draftYaml = DEFAULT_YAML;
    editingName = null;
    syncDraftInputs();
    renderTemplateList();
    return panelEl;
}

function syncDraftInputs() {
    if (!panelEl) return;
    const nameInput = panelEl.querySelector('#wftNameInput');
    const yamlInput = panelEl.querySelector('#wftYamlInput');
    if (nameInput && nameInput.value !== draftName) nameInput.value = draftName;
    if (yamlInput && yamlInput.value !== draftYaml) yamlInput.value = draftYaml;
    const badge = panelEl.querySelector('#wftEditingBadge');
    if (badge) {
        badge.hidden = !editingName;
        badge.textContent = editingName ? `Editing: ${editingName}` : '';
    }
    const saveBtn = panelEl.querySelector('#wftSaveBtn');
    if (saveBtn) {
        saveBtn.disabled = saving;
        saveBtn.textContent = saving ? 'Saving…' : (editingName ? 'Update Template' : 'Save Template');
    }
}

function onPanelInput(e) {
    if (!panelEl) return;
    if (e.target.id === 'wftNameInput') draftName = e.target.value;
    else if (e.target.id === 'wftYamlInput') draftYaml = e.target.value;
}

function onPanelClick(e) {
    const target = e.target;
    if (!target || !target.closest) return;

    if (target.closest('#wftNewBtn')) {
        startNewTemplate();
        return;
    }
    if (target.closest('#wftResetBtn')) {
        loadIntoEditor(editingName);
        return;
    }
    if (target.closest('#wftSaveBtn')) {
        saveTemplate();
        return;
    }
    const editBtn = target.closest('[data-wft-edit]');
    if (editBtn) {
        e.stopPropagation();
        const name = editBtn.dataset.wftEdit;
        loadIntoEditor(name);
        const nameInput = panelEl.querySelector('#wftNameInput');
        if (nameInput) nameInput.focus();
        return;
    }
    const runBtn = target.closest('[data-wft-run]');
    if (runBtn) {
        e.stopPropagation();
        runTemplate(runBtn.dataset.wftRun);
        return;
    }
    const delBtn = target.closest('[data-wft-delete]');
    if (delBtn) {
        e.stopPropagation();
        deleteTemplate(delBtn.dataset.wftDelete);
        return;
    }
    const row = target.closest('[data-wft-row]');
    if (row) {
        loadIntoEditor(row.dataset.wftRow);
    }
}

function startNewTemplate() {
    editingName = null;
    draftName = '';
    draftYaml = DEFAULT_YAML;
    syncDraftInputs();
    renderTemplateList();
    const nameInput = panelEl && panelEl.querySelector('#wftNameInput');
    if (nameInput) nameInput.focus();
}

function loadIntoEditor(name) {
    if (!name) return;
    const t = templates.find(x => x.name === name);
    if (!t) return;
    editingName = t.name;
    draftName = t.name;
    draftYaml = t.yaml_content || '';
    syncDraftInputs();
    renderTemplateList();
}

function renderTemplateList() {
    if (!panelEl) return;
    const listEl = panelEl.querySelector('#wftList');
    if (!listEl) return;

    if (loading) {
        listEl.innerHTML = '<div class="wft-empty">Loading templates…</div>';
        return;
    }
    if (loadError) {
        listEl.innerHTML = `<div class="wft-empty wft-error">Could not load templates: ${esc(loadError)}<br><button type="button" class="btn btn-secondary btn-sm wft-retry-btn" id="wftRetryBtn">Retry</button></div>`;
        const retry = listEl.querySelector('#wftRetryBtn');
        if (retry) retry.addEventListener('click', () => loadTemplates());
        return;
    }
    if (!templates.length) {
        listEl.innerHTML = '<div class="wft-empty">No saved workflow templates yet.<br>Write YAML on the right and click <strong>Save Template</strong>.</div>';
        return;
    }

    listEl.innerHTML = templates.map(t => {
        const isActive = t.name === editingName;
        const isRunning = runningName === t.name;
        const summary = t.description || firstMeaningfulLine(t.yaml_content);
        return `
            <div class="wft-row${isActive ? ' active' : ''}" role="listitem" data-wft-row="${esc(t.name)}">
                <div class="wft-row-main">
                    <div class="wft-row-name">${esc(t.name)}</div>
                    <div class="wft-row-desc" title="${esc(summary)}">${esc(summary)}</div>
                </div>
                <div class="wft-row-actions">
                    <button type="button" class="wft-action-btn wft-run-btn" data-wft-run="${esc(t.name)}" title="Run template" ${runningName ? 'disabled' : ''}>${isRunning ? 'Running…' : '▶ Run'}</button>
                    <button type="button" class="wft-action-btn" data-wft-edit="${esc(t.name)}" title="Edit template">Edit</button>
                    <button type="button" class="wft-action-btn wft-del-btn" data-wft-delete="${esc(t.name)}" title="Delete template">Delete</button>
                </div>
            </div>
        `;
    }).join('');
}

function firstMeaningfulLine(yaml) {
    const lines = String(yaml || '').split(/\r?\n/).map(l => l.trim()).filter(l => l && !l.startsWith('#'));
    const desc = lines.find(l => /^description\s*:/i.test(l));
    const pick = desc || lines.find(l => !/^name\s*:/i.test(l)) || '';
    return pick.replace(/^description\s*:\s*/i, '').replace(/^["']|["']$/g, '').slice(0, 120);
}

/** List templates: GET /api/workflow-templates */
export async function loadTemplates() {
    ensureWorkflowTemplatesDom();
    loading = true;
    loadError = null;
    renderTemplateList();
    try {
        if (typeof ctx.apiRequest !== 'function') throw new Error('API client unavailable');
        const raw = await ctx.apiRequest('/api/workflow-templates', { method: 'GET' });
        templates = normalizeTemplatesPayload(raw);
        if (editingName && !templates.some(t => t.name === editingName)) editingName = null;
    } catch (err) {
        loadError = err && err.message ? err.message : String(err);
        templates = [];
        console.warn('[HarnessMesh] Failed to load workflow templates:', err);
    } finally {
        loading = false;
        if (panelEl && document.body.contains(panelEl)) renderTemplateList();
    }
    return templates;
}

/** Create (POST) or update (PUT) the template currently in the editor: /api/workflow-templates/ */
export async function saveTemplate() {
    if (saving) return null;
    if (panelEl) {
        const nameInput = panelEl.querySelector('#wftNameInput');
        const yamlInput = panelEl.querySelector('#wftYamlInput');
        if (nameInput) draftName = nameInput.value;
        if (yamlInput) draftYaml = yamlInput.value;
    }
    const name = String(draftName || '').trim();
    const yaml = String(draftYaml || '');
    if (!name) {
        ctx.showToast('Enter a template name first', 'warning');
        return null;
    }
    if (!/^[a-zA-Z0-9_-]+$/.test(name)) {
        ctx.showToast('Template name may only contain letters, digits, dashes and underscores', 'warning');
        return null;
    }
    if (!yaml.trim()) {
        ctx.showToast('YAML content cannot be empty', 'warning');
        return null;
    }

    saving = true;
    syncDraftInputs();
    renderTemplateList();
    try {
        if (typeof ctx.apiRequest !== 'function') throw new Error('API client unavailable');
        const wasEditing = !!editingName;
        const targetUrl = wasEditing
            ? `/api/workflow-templates/${encodeURIComponent(editingName)}`
            : '/api/workflow-templates';
        await ctx.apiRequest(targetUrl, {
            method: wasEditing ? 'PUT' : 'POST',
            body: { name, yaml_content: yaml }
        });
        // Update local cache immediately so UI reflects the save even if GET is cached.
        const existing = templates.find(t => t.name === name);
        if (existing) {
            existing.yaml_content = yaml;
            existing.description = firstMeaningfulLine(yaml);
        } else {
            templates.push({ name, yaml_content: yaml, description: firstMeaningfulLine(yaml) });
            templates.sort((a, b) => a.name.localeCompare(b.name));
        }
        editingName = name;
        draftName = name;
        draftYaml = yaml;
        ctx.showToast(`Template "${name}" ${wasEditing ? 'updated' : 'saved'}`, 'success');
        // Refresh from the server to stay in sync with on-disk state.
        try {
            const fresh = await ctx.apiRequest('/api/workflow-templates', { method: 'GET' });
            const norm = normalizeTemplatesPayload(fresh);
            if (norm.length) templates = norm;
        } catch (e) { /* keep optimistic copy */ }
        return { name, yaml_content: yaml };
    } catch (err) {
        console.error('[HarnessMesh] Failed to save workflow template:', err);
        ctx.showToast(`Failed to save template: ${err && err.message ? err.message : err}`, 'error');
        return null;
    } finally {
        saving = false;
        syncDraftInputs();
        renderTemplateList();
    }
}

/** Delete a template: DELETE /api/workflow-templates/{name} */
export async function deleteTemplate(name) {
    const target = String(name || '').trim();
    if (!target) return false;
    try {
        if (typeof ctx.apiRequest !== 'function') throw new Error('API client unavailable');
        await ctx.apiRequest(`/api/workflow-templates/${encodeURIComponent(target)}`, { method: 'DELETE' });
        templates = templates.filter(t => t.name !== target);
        if (editingName === target) {
            editingName = null;
            draftName = '';
            draftYaml = DEFAULT_YAML;
            syncDraftInputs();
        }
        ctx.showToast(`Template "${target}" deleted`, 'success');
        renderTemplateList();
        return true;
    } catch (err) {
        console.error('[HarnessMesh] Failed to delete workflow template:', err);
        ctx.showToast(`Failed to delete template: ${err && err.message ? err.message : err}`, 'error');
        return false;
    }
}

/** Run a saved template: POST /api/workflow-templates/{name}/run */
export async function runTemplate(name) {
    const target = String(name || '').trim();
    if (!target || runningName) return null;
    runningName = target;
    renderTemplateList();
    ctx.showToast(`Running workflow template "${target}"…`, 'info');
    try {
        if (typeof ctx.apiRequest !== 'function') throw new Error('API client unavailable');
        const result = await ctx.apiRequest(`/api/workflow-templates/${encodeURIComponent(target)}/run`, {
            method: 'POST',
            body: {}
        });
        const status = (result && (result.status || result.state)) ? String(result.status || result.state) : 'started';
        const wfId = result && (result.workflow_id || result.run_id || result.id || result.task_id);
        const idNote = wfId ? ` (${wfId})` : '';
        ctx.showToast(`Workflow "${target}" ${status}${idNote}`, 'success');
        return result;
    } catch (err) {
        console.error('[HarnessMesh] Failed to run workflow template:', err);
        ctx.showToast(`Failed to run template "${target}": ${err && err.message ? err.message : err}`, 'error');
        return null;
    } finally {
        runningName = null;
        renderTemplateList();
    }
}

/**
 * Hook called by app.js switchWorkflowTab('templates') so the panel shows and
 * templates refresh when the tab is activated.
 */
export function onTemplatesTabShown() {
    ensureWorkflowTemplatesDom();
    syncDraftInputs();
    renderTemplateList();
    loadTemplates().catch(() => {});
}

export function initWorkflowTemplates(options = {}) {
    ctx = {
        apiRequest: options.apiRequest || null,
        showToast: options.showToast || (() => {}),
        getEscapeHtml: options.getEscapeHtml || null
    };
    ensureWorkflowTemplatesDom();
    renderTemplateList();
    return {
        load: loadTemplates,
        save: saveTemplate,
        remove: deleteTemplate,
        run: runTemplate,
        refresh: onTemplatesTabShown
    };
}

export function getTemplates() {
    return templates.slice();
}

export default {
    initWorkflowTemplates,
    ensureWorkflowTemplatesDom,
    onTemplatesTabShown,
    loadTemplates,
    saveTemplate,
    deleteTemplate,
    runTemplate,
    normalizeTemplatesPayload,
    getTemplates
};

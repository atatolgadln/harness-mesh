/**
 * HarnessMesh Desktop - Renderer Process
 * Modern dark UI with WebSocket live events, REST API integration.
 */

    import { initPreferences, getPreferences, setTheme, setDensity, onPreferencesChange } from './modules/preferences.js';
    import { initStatusBar, setStatusCost, setStatusHops, setWsStatus, setStatusAgents, setStatusModel, normalizeAgentStatus } from './modules/statusBar.js';
    import { initShortcutsModal, openShortcutsModal, closeShortcutsModal, isShortcutsModalOpen } from './modules/shortcutsModal.js';
    import { initHooksModal, openHooksModal, closeHooksModal, isHooksModalOpen } from './modules/hooksModal.js';
    import { initGoalCard, loadGoals, handleGoalUpdate, startGoal, stopGoal, clearGoals } from './modules/goalCard.js';
    import {
        initContextMeter,
        refreshContext as refreshContextModule,
        scheduleContextRefresh,
        compactAndSaveMemory,
        paintAgentContext,
        contextLevel
    } from './modules/contextMeter.js';
    import { initPtyTerminal, connect as ptyConnect, closeSession as ptyCloseSession, PTY_TERMINAL_MARKUP } from './modules/ptyTerminal.js';
    import { initWorkflowTemplates, onTemplatesTabShown, ensureWorkflowTemplatesDom } from './modules/workflowTemplates.js';
    import { initDesktopNotifications, handleNotificationEvent, setTrayBadge } from './modules/desktopNotifications.js';

(function () {
    'use strict';

    // ==========================================
    // CONFIG & STATE
    // ==========================================
    const CONFIG = {
        apiBase: (window.harnessConfig && window.harnessConfig.apiBase) || 'http://127.0.0.1:8765',
        wsUrl: (window.harnessConfig && window.harnessConfig.wsUrl) || 'ws://127.0.0.1:8765/ws/events',
        apiToken: (window.harnessConfig && window.harnessConfig.apiToken) || ''
    };

    function isBackendOrigin(rawUrl) {
        if (!rawUrl) return false;
        try {
            const target = new URL(String(rawUrl), CONFIG.apiBase);
            const apiUrl = new URL(CONFIG.apiBase);
            const wsUrl = new URL(CONFIG.wsUrl);
            return target.host === apiUrl.host || target.host === wsUrl.host;
        } catch {
            return false;
        }
    }

    function withWsAuthToken(rawUrl) {
        if (!CONFIG.apiToken || !rawUrl) return rawUrl;
        try {
            const u = new URL(String(rawUrl), window.location?.href || CONFIG.apiBase);
            if (!isBackendOrigin(u.toString())) return rawUrl;
            if (!u.searchParams.has('token')) {
                u.searchParams.set('token', CONFIG.apiToken);
            }
            return u.toString();
        } catch {
            return rawUrl;
        }
    }

    const NativeFetch = typeof window.fetch === 'function' ? window.fetch.bind(window) : null;
    if (NativeFetch) {
        window.fetch = function authFetch(input, init) {
            const rawUrl = typeof input === 'string' ? input : (input && input.url);
            if (CONFIG.apiToken && isBackendOrigin(rawUrl)) {
                const baseHeaders = (init && init.headers)
                    || (typeof Request !== 'undefined' && input instanceof Request ? input.headers : undefined);
                const headers = new Headers(baseHeaders);
                if (!headers.has('Authorization')) {
                    headers.set('Authorization', `Bearer ${CONFIG.apiToken}`);
                }
                return NativeFetch(input, { ...(init || {}), headers });
            }
            return NativeFetch(input, init);
        };
    }

    const NativeWebSocket = typeof window.WebSocket === 'function' ? window.WebSocket : null;
    if (NativeWebSocket) {
        window.WebSocket = class AuthenticatedWebSocket extends NativeWebSocket {
            constructor(url, protocols) {
                const authedUrl = withWsAuthToken(url);
                if (protocols !== undefined) {
                    super(authedUrl, protocols);
                } else {
                    super(authedUrl);
                }
            }
        };
    }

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
        isConnected: false,
        pendingApprovals: new Map(), // request_id -> approval data
        recentWorkspaces: [],
        discoveredModels: {},
        // Phase C state
        workspaceFiles: [],           // file list for @file: autocomplete
        autocompleteActive: false,    // autocomplete popup visibility
        autocompleteItems: [],        // filtered autocomplete items
        autocompleteIndex: -1,        // selected index
        attachments: [],              // pending attachments
        scratchpadOpen: false,        // scratchpad panel visibility
        scratchpadContent: '',        // current scratchpad content
        verifyState: null,            // verification result state
        diffViewMode: 'unified',      // 'unified' | 'split'
        commitPrOpen: false,          // commit/PR section expanded
        customAgentModalOpen: false,  // custom agent modal visibility
        selectedPreset: null,         // selected preset for custom agent
        // Phase D state
        workflowsModalOpen: false,    // workflows modal visibility
        analyticsModalOpen: false,    // analytics modal visibility
        currentWorkflowTab: 'pipeline', // 'pipeline' | 'arena'
        currentPipelineId: null,      // active pipeline workflow ID
        currentArenaId: null,         // active arena workflow ID
        // Agent Stream Tabs & 2-Column Split View
        activeStreamTab: 'all',       // 'all' | agentId
        unreadByAgent: {},            // agentId -> unread count
        splitViewEnabled: false,      // 2-column side-by-side mode
        splitPaneAgents: { left: null, right: null },
        // Wave 1B state
        slashCommands: [],            // available slash commands from /api/commands
        slashPopupActive: false,      // slash command popup visibility
        slashPopupItems: [],          // filtered slash commands
        slashPopupIndex: -1,          // selected index
        promptHistory: [],            // previously sent prompts for ArrowUp/Down
        promptHistoryIndex: -1,       // current position in history
        contextTokens: 0,             // estimated context tokens used
        contextLimit: 200000,         // context window limit (200K default)
        editingMessageId: null,       // message ID currently being edited in-place
        quotedMessage: null,          // { sender, text } currently quoted above input
        compactBtnBusy: false,        // compact button loading state
        commandPaletteOpen: false,    // command palette visibility
        commandPaletteItems: [],      // all command palette items
        commandPaletteFiltered: [],   // filtered items
        commandPaletteIndex: -1,      // selected index
        checkpoints: [],              // worktree checkpoints
        planSteps: [],                // active plan steps
        planChecklistOpen: true,      // plan checklist expanded state
        scratchpadActiveTab: 'scratchpad', // 'scratchpad' | 'memory' | 'skills'
        memoryContent: '',            // HARNESS.md content
        skills: [],                   // discovered skills from /api/skills
        activeSkills: [],             // enabled skill names
        // Wave 2 state
        filesSectionOpen: false,      // files section in sidebar expanded
        filePreviewModalOpen: false,  // file preview modal visibility
        filePreviewPath: '',          // current file being previewed
        terminalDrawerOpen: false,    // terminal drawer visibility
        terminalHistory: [],          // terminal command history
        terminalHistoryIndex: -1,     // current position in terminal history
        terminalTarget: 'repo',       // current terminal target (repo or agent ID)
        // P1B state
        diffComments: {},             // agent_id -> array of comments
        diffCommentFormActive: null,  // { agentId, file, line } for inline form
        // P2A state
        scratchpadPreviewMode: false, // true = preview, false = edit
        // Categorized chat sidebar state
        sessionGroups: null,          // last /api/sessions/grouped payload
        sessionCollapsed: new Set(),  // repo_paths collapsed by the user
        sessionSearchQuery: '',       // live chat filter text
        // Phase A state
        activeActivityView: 'chats',  // 'chats' | 'agents' | 'files' | 'workflows' | 'analytics'
        estimatedCostUsd: 0,          // session estimated cost
        budgetRecommendations: null,  // GET /api/budget/recommendations payload
        wsStatus: 'connecting',       // 'connecting' | 'open' | 'reconnecting' | 'closed' | 'error'
        agentUsage: {},               // agentId -> { tokens, costUsd, ... }
        agentTasks: {},               // agentId -> single-line active task summary
        agentLastActivity: {},        // agentId -> epoch ms of last live token/thought/tool/status activity
        prefsPopoverOpen: false,
        focusedDiffFile: '',          // file path focused from a tool/thinking card
        diffFocusPrev: null,          // { placeholderHidden, preHidden } to restore on clear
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
        removeHopLimitBtn: document.getElementById('removeHopLimitBtn'),
        newSessionBtn: document.getElementById('newSessionBtn'),
        taskHistorySelect: document.getElementById('taskHistorySelect'),
        sessionSearchInput: document.getElementById('sessionSearchInput'),
        sessionProjectList: document.getElementById('sessionProjectList'),
        globalPermissionSelect: document.getElementById('globalPermissionSelect'),
        addAgentSelect: document.getElementById('addAgentSelect'),
        agentRoster: document.getElementById('agentRoster'),
        killAllBtn: document.getElementById('killAllBtn'),
        sidebar: document.getElementById('sidebar'),
        toggleSidebarBtn: document.getElementById('toggleSidebarBtn'),
        recentWorkspaceSelect: document.getElementById('recentWorkspaceSelect'),
        recentWorkspaces: document.getElementById('recentWorkspaces'),
        scratchpadToggleBtn: document.getElementById('scratchpadToggleBtn'),

        // Chat
        guardrailBanner: document.getElementById('guardrailBanner'),
        bannerText: document.getElementById('bannerText'),
        resumeBtn: document.getElementById('resumeBtn'),
        killAllBtn2: document.getElementById('killAllBtn2'),
        chatMessages: document.getElementById('chatMessages'),
        agentChips: document.getElementById('agentChips'),
        chatInput: document.getElementById('chatInput'),
        sendBtn: document.getElementById('sendBtn'),
        chatCanvas: document.getElementById('chatCanvas'),
        attachmentChips: document.getElementById('attachmentChips'),
        agentStreamTabs: document.getElementById('agentStreamTabs'),
        splitViewBtn: document.getElementById('splitViewBtn'),
        splitChatContainer: document.getElementById('splitChatContainer'),
        splitLeftSelect: document.getElementById('splitLeftSelect'),
        splitRightSelect: document.getElementById('splitRightSelect'),
        splitLeftStatusDot: document.getElementById('splitLeftStatusDot'),
        splitRightStatusDot: document.getElementById('splitRightStatusDot'),
        splitLeftCount: document.getElementById('splitLeftCount'),
        splitRightCount: document.getElementById('splitRightCount'),
        splitLeftMessages: document.getElementById('splitLeftMessages'),
        splitRightMessages: document.getElementById('splitRightMessages'),
        splitLeftInput: document.getElementById('splitLeftInput'),
        splitRightInput: document.getElementById('splitRightInput'),
        splitLeftSendBtn: document.getElementById('splitLeftSendBtn'),
        splitRightSendBtn: document.getElementById('splitRightSendBtn'),

        // Diff Drawer
        diffDrawer: document.getElementById('diffDrawer'),
        closeDrawerBtn: document.getElementById('closeDrawerBtn'),
        drawerOverlay: document.getElementById('drawerOverlay'),
        diffAgentSelect: document.getElementById('diffAgentSelect'),
        autoDiffToggle: document.getElementById('autoDiffToggle'),
        refreshDiffBtn: document.getElementById('refreshDiffBtn'),
        mergeBtn: document.getElementById('mergeBtn'),
        discardBtn: document.getElementById('discardBtn'),
        conflictBanner: document.getElementById('conflictBanner'),
        conflictFiles: document.getElementById('conflictFiles'),
        askAgentResolveBtn: document.getElementById('askAgentResolveBtn'),
        diffContent: document.getElementById('diffContent'),
        diffPlaceholder: document.querySelector('.diff-placeholder'),
        diffPre: document.getElementById('diffPre'),
        diffCode: document.getElementById('diffCode'),

        // Splitters
        splitterLeft: document.getElementById('splitterLeft'),
        splitterRight: document.getElementById('splitterRight'),
        toggleDiffBtn: document.getElementById('toggleDiffBtn'),

        // Phase C: Autocomplete
        autocompletePopup: document.getElementById('autocompletePopup'),

        // Phase C: Scratchpad
        scratchpadOverlay: document.getElementById('scratchpadOverlay'),
        scratchpadPanel: document.getElementById('scratchpadPanel'),
        scratchpadCloseBtn: document.getElementById('scratchpadCloseBtn'),
        scratchpadTextarea: document.getElementById('scratchpadTextarea'),
        scratchpadSaveBtn: document.getElementById('scratchpadSaveBtn'),
        skillsList: document.getElementById('skillsList'),

        // Phase C: Verify
        verifySection: document.getElementById('verifySection'),
        verifyCommandInput: document.getElementById('verifyCommandInput'),
        verifyBtn: document.getElementById('verifyBtn'),
        verifyResult: document.getElementById('verifyResult'),
        verifyBadge: document.getElementById('verifyBadge'),
        verifyOutput: document.getElementById('verifyOutput'),
        verifySendFailureBtn: document.getElementById('verifySendFailureBtn'),

        // P1A: Shadow Review
        shadowReviewBtn: document.getElementById('shadowReviewBtn'),
        shadowReviewResult: document.getElementById('shadowReviewResult'),

        // Phase C: Diff View Toggle
        diffViewToggle: document.getElementById('diffViewToggle'),
        diffSplitContainer: document.getElementById('diffSplitContainer'),
        diffSplitOld: document.getElementById('diffSplitOld'),
        diffSplitNew: document.getElementById('diffSplitNew'),

        // Phase C: Commit/PR
        commitPrSection: document.getElementById('commitPrSection'),
        commitPrHeader: document.getElementById('commitPrHeader'),
        commitPrContent: document.getElementById('commitPrContent'),
        changedFilesList: document.getElementById('changedFilesList'),
        commitMessageInput: document.getElementById('commitMessageInput'),
        autoMessageBtn: document.getElementById('autoMessageBtn'),
        commitBtn: document.getElementById('commitBtn'),
        createPrBtn: document.getElementById('createPrBtn'),

        // Phase C: Custom Agent Modal
        customAgentModal: document.getElementById('customAgentModal'),
        customAgentModalClose: document.getElementById('customAgentModalClose'),
        customAgentForm: document.getElementById('customAgentForm'),
        customAgentId: document.getElementById('customAgentId'),
        customAgentName: document.getElementById('customAgentName'),
        customAgentAdapter: document.getElementById('customAgentAdapter'),
        customAgentModelSelect: document.getElementById('customAgentModelSelect'),
        customAgentModel: document.getElementById('customAgentModel'),
        customAgentRole: document.getElementById('customAgentRole'),
        customAgentPermission: document.getElementById('customAgentPermission'),
        presetPills: document.getElementById('presetPills'),
        customAgentCancelBtn: document.getElementById('customAgentCancelBtn'),
        customAgentCreateBtn: document.getElementById('customAgentCreateBtn'),
        addCustomAgentBtn: document.getElementById('addCustomAgentBtn'),

        // Phase D: Workflows Modal
        workflowsBtn: document.getElementById('workflowsBtn'),
        workflowsModal: document.getElementById('workflowsModal'),
        workflowsModalClose: document.getElementById('workflowsModalClose'),
        workflowsCancelBtn: document.getElementById('workflowsCancelBtn'),
        workflowTabs: document.querySelectorAll('.modal-tab'),
        pipelinePanel: document.getElementById('pipeline-panel'),
        arenaPanel: document.getElementById('arena-panel'),
        pipelinePlanner: document.getElementById('pipelinePlanner'),
        pipelineImplementer: document.getElementById('pipelineImplementer'),
        pipelineReviewer: document.getElementById('pipelineReviewer'),
        pipelinePrompt: document.getElementById('pipelinePrompt'),
        startPipelineBtn: document.getElementById('startPipelineBtn'),
        pipelineStatus: document.getElementById('pipelineStatus'),
        arenaAgentA: document.getElementById('arenaAgentA'),
        arenaAgentB: document.getElementById('arenaAgentB'),
        arenaPrompt: document.getElementById('arenaPrompt'),
        runArenaBtn: document.getElementById('runArenaBtn'),
        arenaResults: document.getElementById('arenaResults'),
        arenaCardA: document.getElementById('arenaCardA'),
        arenaCardB: document.getElementById('arenaCardB'),
        arenaCardAgentA: document.getElementById('arenaCardAgentA'),
        arenaCardAgentB: document.getElementById('arenaCardAgentB'),
        arenaCardDiffA: document.getElementById('arenaCardDiffA'),
        arenaCardDiffB: document.getElementById('arenaCardDiffB'),
        arenaCardMetaA: document.getElementById('arenaCardMetaA'),
        arenaCardMetaB: document.getElementById('arenaCardMetaB'),
        arenaPickBtnA: document.querySelector('#arenaCardA .arena-pick-btn'),
        arenaPickBtnB: document.querySelector('#arenaCardB .arena-pick-btn'),

        // Phase D: Analytics Modal
        analyticsBtn: document.getElementById('analyticsBtn'),
        analyticsModal: document.getElementById('analyticsModal'),
        analyticsModalClose: document.getElementById('analyticsModalClose'),
        analyticsCancelBtn: document.getElementById('analyticsCancelBtn'),
        exportMarkdownBtn: document.getElementById('exportMarkdownBtn'),
        handoffGraph: document.getElementById('handoffGraph'),
        handoffTimeline: document.getElementById('handoffTimeline'),
        analyticsTable: document.getElementById('analyticsTable'),
        analyticsTotals: document.getElementById('analyticsTotals'),
        // P1B: Analytics Budget Bar
        analyticsBudgetBar: document.getElementById('analyticsBudgetBar'),
        budgetEstimatedCost: document.getElementById('budgetEstimatedCost'),
        budgetMaxUsdInput: document.getElementById('budgetMaxUsdInput'),
        budgetMaxTokensInput: document.getElementById('budgetMaxTokensInput'),
        budgetSaveBtn: document.getElementById('budgetSaveBtn'),
        budgetWarning: document.getElementById('budgetWarning'),
        budgetWarningText: document.getElementById('budgetWarningText'),

        // Wave 2: Files Section
        sidebarFilesSection: document.getElementById('sidebarFilesSection'),
        toggleFilesSectionBtn: document.getElementById('toggleFilesSectionBtn'),
        fileExplorerSearch: document.getElementById('fileExplorerSearch'),
        fileExplorerList: document.getElementById('fileExplorerList'),

        // Wave 2: File Preview Modal
        filePreviewModal: document.getElementById('filePreviewModal'),
        filePreviewCloseBtn: document.getElementById('filePreviewCloseBtn'),
        filePreviewIcon: document.getElementById('filePreviewIcon'),
        filePreviewPath: document.getElementById('filePreviewPath'),
        filePreviewMeta: document.getElementById('filePreviewMeta'),
        filePreviewCode: document.getElementById('filePreviewCode'),
        filePreviewCopyBtn: document.getElementById('filePreviewCopyBtn'),
        filePreviewInsertBtn: document.getElementById('filePreviewInsertBtn'),
        filePreviewCancelBtn: document.getElementById('filePreviewCancelBtn'),

        // Wave 2: Terminal Drawer
        terminalToggleBtn: document.getElementById('terminalToggleBtn'),
        terminalDrawer: document.getElementById('terminalDrawer'),
        terminalTargetSelect: document.getElementById('terminalTargetSelect'),
        terminalClearBtn: document.getElementById('terminalClearBtn'),
        terminalCloseBtn: document.getElementById('terminalCloseBtn'),
        terminalOutput: document.getElementById('terminalOutput'),
        terminalInput: document.getElementById('terminalInput'),
        terminalRunBtn: document.getElementById('terminalRunBtn'),
        terminalPresets: document.getElementById('terminalPresets'),

        // Wave 1B: New Elements
        slashCommandPopup: document.getElementById('slashCommandPopup'),
        planChecklistBar: document.getElementById('planChecklistBar'),
        planProgress: document.getElementById('planProgress'),
        planProgressFill: document.getElementById('planProgressFill'),
        planCollapseBtn: document.getElementById('planCollapseBtn'),
        planChecklistBody: document.getElementById('planChecklistBody'),
        contextMeter: document.getElementById('contextMeter'),
        contextMeterFill: document.getElementById('contextMeterFill'),
        contextMeterText: document.getElementById('contextMeterText'),
        compactBtn: document.getElementById('compactBtn'),
        goalBtn: document.getElementById('goalBtn'),
        checkpointSelect: document.getElementById('checkpointSelect'),
        createCheckpointBtn: document.getElementById('createCheckpointBtn'),
        rewindCheckpointBtn: document.getElementById('rewindCheckpointBtn'),
        commandPaletteModal: document.getElementById('commandPaletteModal'),
        commandPaletteSearch: document.getElementById('commandPaletteSearch'),
        commandPaletteResults: document.getElementById('commandPaletteResults'),
        scratchpadTabs: document.querySelectorAll('.scratchpad-tab'),
        memoryTextarea: document.getElementById('memoryTextarea'),

        // P1B: Diff Review Comments
        diffCommentsToolbar: document.getElementById('diffCommentsToolbar'),
        diffCommentsList: document.getElementById('diffCommentsList'),
        diffCommentCount: document.getElementById('diffCommentCount'),
        fixReviewCommentsBtn: document.getElementById('fixReviewCommentsBtn'),
        fixCommentCount: document.getElementById('fixCommentCount'),

        // P1B: PR Status
        prStatusPill: document.getElementById('prStatusPill'),

        // Wave 2: Files Section
        sidebarFilesSection: document.getElementById('sidebarFilesSection'),
        toggleFilesSectionBtn: document.getElementById('toggleFilesSectionBtn'),
        fileExplorerSearch: document.getElementById('fileExplorerSearch'),
        fileExplorerList: document.getElementById('fileExplorerList'),

        // Wave 2: File Preview Modal
        filePreviewModal: document.getElementById('filePreviewModal'),
        filePreviewCloseBtn: document.getElementById('filePreviewCloseBtn'),
        filePreviewIcon: document.getElementById('filePreviewIcon'),
        filePreviewPath: document.getElementById('filePreviewPath'),
        filePreviewMeta: document.getElementById('filePreviewMeta'),
        filePreviewCode: document.getElementById('filePreviewCode'),
        filePreviewCopyBtn: document.getElementById('filePreviewCopyBtn'),
        filePreviewInsertBtn: document.getElementById('filePreviewInsertBtn'),
        filePreviewCancelBtn: document.getElementById('filePreviewCancelBtn'),

        // Wave 2: Terminal Drawer
        terminalToggleBtn: document.getElementById('terminalToggleBtn'),
        terminalDrawer: document.getElementById('terminalDrawer'),
        terminalTargetSelect: document.getElementById('terminalTargetSelect'),
        terminalClearBtn: document.getElementById('terminalClearBtn'),
        terminalCloseBtn: document.getElementById('terminalCloseBtn'),
        terminalOutput: document.getElementById('terminalOutput'),
        terminalInput: document.getElementById('terminalInput'),
        terminalRunBtn: document.getElementById('terminalRunBtn'),
        terminalPresets: document.getElementById('terminalPresets'),

        // Wave 1B: New Elements
        slashCommandPopup: document.getElementById('slashCommandPopup'),
        planChecklistBar: document.getElementById('planChecklistBar'),
        planProgress: document.getElementById('planProgress'),
        planProgressFill: document.getElementById('planProgressFill'),
        planCollapseBtn: document.getElementById('planCollapseBtn'),
        planChecklistBody: document.getElementById('planChecklistBody'),
        contextMeter: document.getElementById('contextMeter'),
        contextMeterFill: document.getElementById('contextMeterFill'),
        contextMeterText: document.getElementById('contextMeterText'),
        compactBtn: document.getElementById('compactBtn'),
        goalBtn: document.getElementById('goalBtn'),
        checkpointSelect: document.getElementById('checkpointSelect'),
        createCheckpointBtn: document.getElementById('createCheckpointBtn'),
        rewindCheckpointBtn: document.getElementById('rewindCheckpointBtn'),
        commandPaletteModal: document.getElementById('commandPaletteModal'),
        commandPaletteSearch: document.getElementById('commandPaletteSearch'),
        commandPaletteResults: document.getElementById('commandPaletteResults'),
        scratchpadTabs: document.querySelectorAll('.scratchpad-tab'),
        memoryTextarea: document.getElementById('memoryTextarea'),
        // P2A: Scratchpad elements
        scratchpadModeToggleBtn: document.getElementById('scratchpadModeToggleBtn'),
        scratchpadModeLabel: document.getElementById('scratchpadModeLabel'),
        scratchpadEditor: document.getElementById('scratchpadEditor'),
        scratchpadPreview: document.getElementById('scratchpadPreview'),
        approvePlanBtn: document.getElementById('approvePlanBtn'),
        forkSessionBtn: document.getElementById('forkSessionBtn'),

        // Phase A: Activity bar, preferences, titlebar tools
        activityBar: document.getElementById('activityBar'),
        prefsBtn: document.getElementById('prefsBtn'),
        hooksBtn: document.getElementById('hooksBtn'),
        shortcutsBtn: document.getElementById('shortcutsBtn'),
        diffDrawerEl: document.getElementById('diffDrawer'),
    };

    // ==========================================
    // UTILITIES
    // ==========================================
    function escapeHtml(text) {
        if (text === null || text === undefined) return '';
        return String(text)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    // ANSI SGR Color Renderer — converts common ANSI escape sequences to styled <span> tags
    // Safely escapes HTML first, then converts ANSI codes, strips unknown sequences
    function renderAnsiToHtml(text) {
        if (!text) return '';
        // First, escape all HTML
        let escaped = escapeHtml(text);
        // ANSI SGR regex: \x1b[<codes>m
        // We'll handle common codes: reset(0), bold(1), dim(2), underline(4), blink(5), reverse(7), hidden(8)
        // Foreground: 30-37, 90-97; Background: 40-47, 100-107
        // We'll use a simple state machine approach via regex replacement

        // Map of ANSI codes to CSS classes
        const ansiMap = {
            '0': 'ansi-reset',
            '1': 'ansi-bold',
            '2': 'ansi-dim',
            '3': 'ansi-italic',
            '4': 'ansi-underline',
            '7': 'ansi-reverse',
            '9': 'ansi-strikethrough',
            '22': 'ansi-nobold',
            '23': 'ansi-noitalic',
            '24': 'ansi-nounderline',
            '27': 'ansi-noreverse',
            '29': 'ansi-nostrikethrough',
            '30': 'ansi-fg-black',
            '31': 'ansi-fg-red',
            '32': 'ansi-fg-green',
            '33': 'ansi-fg-yellow',
            '34': 'ansi-fg-blue',
            '35': 'ansi-fg-magenta',
            '36': 'ansi-fg-cyan',
            '37': 'ansi-fg-white',
            '90': 'ansi-fg-bright-black',
            '91': 'ansi-fg-bright-red',
            '92': 'ansi-fg-bright-green',
            '93': 'ansi-fg-bright-yellow',
            '94': 'ansi-fg-bright-blue',
            '95': 'ansi-fg-bright-magenta',
            '96': 'ansi-fg-bright-cyan',
            '97': 'ansi-fg-bright-white',
            '40': 'ansi-bg-black',
            '41': 'ansi-bg-red',
            '42': 'ansi-bg-green',
            '43': 'ansi-bg-yellow',
            '44': 'ansi-bg-blue',
            '45': 'ansi-bg-magenta',
            '46': 'ansi-bg-cyan',
            '47': 'ansi-bg-white',
            '100': 'ansi-bg-bright-black',
            '101': 'ansi-bg-bright-red',
            '102': 'ansi-bg-bright-green',
            '103': 'ansi-bg-bright-yellow',
            '104': 'ansi-bg-bright-blue',
            '105': 'ansi-bg-bright-magenta',
            '106': 'ansi-bg-bright-cyan',
            '107': 'ansi-bg-bright-white',
        };

        // Replace ANSI escape sequences with span tags
        // Pattern: \x1b[<codes>m where codes are semicolon-separated numbers
        // We need to handle nested sequences properly - use a stack-based approach
        // For simplicity and safety, we'll do a single-pass conversion with a stack

        let result = '';
        let i = 0;
        const stack = []; // stack of active CSS classes
        const openSpans = []; // stack of opened span tags (for closing)

        while (i < escaped.length) {
            // Check for ANSI escape sequence
            if (escaped[i] === '\x1b' && i + 1 < escaped.length && escaped[i + 1] === '[') {
                // Find the end of the sequence (the 'm')
                let j = i + 2;
                while (j < escaped.length && escaped[j] !== 'm') {
                    j++;
                }
                if (j < escaped.length && escaped[j] === 'm') {
                    const codeStr = escaped.slice(i + 2, j);
                    const codes = codeStr.split(';').filter(c => c !== '');
                    if (codes.length === 1 && codes[0] === '0') {
                        // Reset - close all open spans
                        while (openSpans.length > 0) {
                            result += '</span>';
                            openSpans.pop();
                        }
                        stack.length = 0;
                    } else {
                        // Apply new codes
                        for (const code of codes) {
                            const className = ansiMap[code];
                            if (className) {
                                stack.push(className);
                            }
                        }
                        // If we have active styles, open a new span with combined classes
                        if (stack.length > 0) {
                            // Close previous span if any
                            if (openSpans.length > 0) {
                                result += '</span>';
                                openSpans.pop();
                            }
                            // Open new span with all current classes
                            const combinedClass = stack.join(' ');
                            result += `<span class="${combinedClass}">`;
                            openSpans.push(combinedClass);
                        }
                    }
                    i = j + 1;
                    continue;
                }
            }
            // Regular character
            result += escaped[i];
            i++;
        }

        // Close any remaining open spans
        while (openSpans.length > 0) {
            result += '</span>';
            openSpans.pop();
        }

        return result;
    }

    // Toast notification system
    function showToast(message, type = 'info', duration = 3000) {
        let container = document.querySelector('.toast-container');
        if (!container) {
            container = document.createElement('div');
            container.className = 'toast-container';
            document.body.appendChild(container);
        }
        const toast = document.createElement('div');
        toast.className = `toast ${type}`;
        const icons = {
            success: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"></polyline></svg>',
            error: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><line x1="15" y1="9" x2="9" y2="15"></line><line x1="9" y1="9" x2="15" y2="15"></line></svg>',
            warning: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>',
            info: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="16" x2="12" y2="12"></line><line x1="12" y1="8" x2="12.01" y2="8"></line></svg>',
        };
        toast.innerHTML = `
            <span class="toast-icon">${icons[type] || icons.info}</span>
            <span class="toast-message">${escapeHtml(message)}</span>
            <button class="toast-close" aria-label="Dismiss">&times;</button>
        `;
        toast.querySelector('.toast-close').addEventListener('click', () => toast.remove());
        container.appendChild(toast);
        setTimeout(() => { if (toast.parentNode) toast.remove(); }, duration);
        return toast;
    }

    function formatTokenCount(tokens) {
        if (tokens >= 1000000) return (tokens / 1000000).toFixed(1) + 'M';
        if (tokens >= 1000) return (tokens / 1000).toFixed(1) + 'K';
        return String(tokens);
    }

    function updateContextMeter() {
        if (!els.contextMeterFill || !els.contextMeterText) return;
        const pct = state.contextLimit > 0 ? (state.contextTokens / state.contextLimit) * 100 : 0;
        const clampedPct = Math.min(100, Math.max(0, pct));
        const level = contextLevel(clampedPct);
        els.contextMeterFill.style.width = `${clampedPct}%`;
        els.contextMeterFill.classList.remove('ok', 'warning', 'danger');
        els.contextMeterFill.classList.add(level);
        els.contextMeterFill.dataset.level = level;
        els.contextMeterText.textContent = `${formatTokenCount(state.contextTokens)} / ${formatTokenCount(state.contextLimit)} · ${Math.round(clampedPct)}%`;
        if (els.contextMeter) {
            els.contextMeter.title = `Context: ${state.contextTokens.toLocaleString()} / ${state.contextLimit.toLocaleString()} tokens (${Math.round(clampedPct)}%)`;
            els.contextMeter.dataset.level = level;
        }
    }

    function estimateTokensFromMessages(messages) {
        // Rough estimation: ~4 chars per token for English text
        let totalChars = 0;
        messages.forEach(m => {
            totalChars += (m.content || '').length;
            if (m.usage) {
                totalChars += (m.usage.input_tokens || 0) * 4;
                totalChars += (m.usage.output_tokens || 0) * 4;
            }
        });
        return Math.ceil(totalChars / 4);
    }

    /**
     * Phase D2: refresh the live context meter via modules/contextMeter.js.
     * The module fetches GET /api/tasks/{id}/context and degrades gracefully
     * (analytics -> message estimate) when the endpoint is empty/unavailable.
     * After it resolves, sync the footer meter + sidebar agent bars.
     */
    async function refreshContextMeter() {
        if (!state.activeTask) {
            state.contextTokens = 0;
            updateContextMeter();
            try { await refreshContextModule(null); } catch (e) { /* no-op */ }
            paintAgentContext();
            return;
        }
        try {
            await refreshContextModule(state.activeTask.id);
        } catch (e) {
            // Module already degrades gracefully; never break the UI.
        }
        // Include scratchpad + project memory overhead if loaded
        const extraChars = (state.scratchpadContent || '').length + (state.memoryContent || '').length;
        if (extraChars > 0) {
            const extraTokens = Math.ceil(extraChars / 4);
            if (state.contextLimit > 0) {
                state.contextTokens = Math.min(state.contextLimit, (state.contextTokens || 0) + extraTokens);
            }
        }
        state.contextTokens = Math.max(state.contextTokens || 0, state.liveTurnTokens || 0);
        updateContextMeter();
        paintAgentContext();
    }

    /**
     * Phase D2: refresh app state after Compact + Memory, then let the module
     * re-fetch context. Best-effort — a failed /api/state never blocks compaction.
     */
    async function refreshStateAfterCompact() {
        try {
            const data = await apiRequest('/api/state');
            if (data) handleStatePayload(data);
        } catch (e) {
            // State refresh is best-effort; contextMeter.refreshContext still runs.
        }
    }

    const AGENT_AVATARS = {
        antigravity: { src: 'avatars/antigravity.svg', brandClass: 'avatar-brand-antigravity' },
        opencode:    { src: 'avatars/opencode.svg',    brandClass: 'avatar-brand-opencode' },
        copilot:     { src: 'avatars/copilot.svg',     brandClass: 'avatar-brand-copilot' },
        claude:      { src: 'avatars/claude.svg',      brandClass: 'avatar-brand-claude' },
        mock:        { src: 'avatars/mock.svg',        brandClass: 'avatar-brand-mock' },
    };

    function resolveAgentAvatar(agentOrId, fallbackName = '') {
        let agent = null;
        if (agentOrId && typeof agentOrId === 'object') {
            agent = agentOrId;
        } else if (typeof agentOrId === 'string') {
            const key = agentOrId.toLowerCase();
            agent = state.agents.find(
                a => (a.id && a.id.toLowerCase() === key) || (a.name && a.name.toLowerCase() === key)
            ) || null;
        }

        const haystack = [
            agent?.adapter,
            agent?.adapter_type,
            agent?.id,
            agent?.name,
            agent?.model,
            typeof agentOrId === 'string' ? agentOrId : '',
            fallbackName,
        ]
            .filter(Boolean)
            .join(' ')
            .toLowerCase();

        if (haystack.includes('antigravity') || haystack.includes('gemini')) {
            return AGENT_AVATARS.antigravity;
        }
        if (
            haystack.includes('opencode') ||
            haystack.includes('nemotron') ||
            haystack.includes('qwen') ||
            haystack.includes('ollama')
        ) {
            return AGENT_AVATARS.opencode;
        }
        if (haystack.includes('copilot') || haystack.includes('github')) {
            return AGENT_AVATARS.copilot;
        }
        if (haystack.includes('claude') || haystack.includes('anthropic')) {
            return AGENT_AVATARS.claude;
        }
        if (haystack.includes('mock') || haystack.includes('demo')) {
            return AGENT_AVATARS.mock;
        }
        return null;
    }

    function renderAgentAvatarHtml(agentOrId, fallbackName = '') {
        const displayName =
            (agentOrId && typeof agentOrId === 'object' ? agentOrId.name || agentOrId.id : '') ||
            fallbackName ||
            (typeof agentOrId === 'string' ? agentOrId : '') ||
            'Agent';
        const avatar = resolveAgentAvatar(agentOrId, fallbackName);
        if (avatar) {
            return `<div class="event-avatar has-logo ${avatar.brandClass}" title="${escapeHtml(displayName)}"><img src="${avatar.src}" alt="${escapeHtml(displayName)}" class="event-avatar-img" draggable="false" /></div>`;
        }
        const initial = displayName.charAt(0).toUpperCase() || '?';
        return `<div class="event-avatar" title="${escapeHtml(displayName)}">${escapeHtml(initial)}</div>`;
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
        const headers = {
            'Content-Type': 'application/json',
            ...(options.headers || {})
        };
        if (CONFIG.apiToken && !headers.Authorization && !headers.authorization) {
            headers.Authorization = `Bearer ${CONFIG.apiToken}`;
        }
        const mergedOptions = { ...options, headers };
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
    // PHASE C: UTILITIES
    // ==========================================

    function getFileIcon(filename) {
        const ext = filename.split('.').pop().toLowerCase();
        const iconMap = {
            'js': '📄', 'ts': '📄', 'jsx': '📄', 'tsx': '📄',
            'py': '🐍', 'rs': '🦀', 'go': '🐹', 'java': '☕',
            'cpp': '📄', 'c': '📄', 'h': '📄', 'hpp': '📄',
            'json': '📋', 'yaml': '📋', 'yml': '📋', 'toml': '📋',
            'md': '📝', 'txt': '📝', 'html': '🌐', 'css': '🎨',
            'png': '🖼️', 'jpg': '🖼️', 'jpeg': '🖼️', 'gif': '🖼️', 'svg': '🖼️',
            'sh': '📜', 'ps1': '📜', 'bat': '📜',
            'dockerfile': '🐳', 'gitignore': '🚫',
        };
        return iconMap[ext] || '📄';
    }

    function highlightMatch(text, query) {
        if (!query) return escapeHtml(text);
        const escaped = escapeHtml(text);
        const escapedQuery = escapeHtml(query);
        const regex = new RegExp(`(${escapedQuery.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')})`, 'gi');
        return escaped.replace(regex, '<span class="autocomplete-item-match">$1</span>');
    }

    // Generate conventional commit message from diff/changed files
    function generateConventionalMessage(files, diffText) {
        if (!files || files.length === 0) return 'chore: update files';

        const statuses = files.map(f => f.status[0]).filter(Boolean);
        const hasNew = statuses.includes('A');
        const hasDeleted = statuses.includes('D');
        const hasModified = statuses.includes('M');
        const hasRenamed = statuses.includes('R');

        let type = 'chore';
        if (hasNew) type = 'feat';
        else if (hasDeleted) type = 'refactor';
        else if (hasModified) type = 'fix';

        // Try to infer scope from file paths
        const paths = files.map(f => f.path);
        const dirs = [...new Set(paths.map(p => p.split('/')[0]).filter(d => d && d !== '.'))];
        const scope = dirs.length === 1 ? dirs[0] : (dirs.length > 1 ? 'multiple' : '');

        const scopePart = scope ? `(${scope})` : '';
        const summary = files.length === 1
            ? `update ${paths[0]}`
            : `${type === 'feat' ? 'add' : type === 'refactor' ? 'restructure' : 'update'} ${files.length} files`;

        return `${type}${scopePart}: ${summary}`;
    }

    // Parse unified diff into hunks for split view
    function parseDiffForSplitView(diffText) {
        const lines = diffText.split('\n');
        const hunks = [];
        let currentHunk = null;
        let oldLineNum = 0;
        let newLineNum = 0;

        for (let i = 0; i < lines.length; i++) {
            const line = lines[i];

            // Hunk header: @@ -oldStart,oldCount +newStart,newCount @@
            const hunkMatch = line.match(/^@@ -(\d+),?(\d*) \+(\d+),?(\d*) @@/);
            if (hunkMatch) {
                if (currentHunk) hunks.push(currentHunk);
                oldLineNum = parseInt(hunkMatch[1], 10) - 1;
                newLineNum = parseInt(hunkMatch[3], 10) - 1;
                currentHunk = {
                    header: line,
                    oldStart: parseInt(hunkMatch[1], 10),
                    newStart: parseInt(hunkMatch[3], 10),
                    lines: [],
                };
                currentHunk.lines.push({ type: 'header', content: line, oldLine: null, newLine: null });
                continue;
            }

            if (currentHunk) {
                if (line.startsWith('+')) {
                    newLineNum++;
                    currentHunk.lines.push({ type: 'added', content: line.slice(1), oldLine: null, newLine: newLineNum });
                } else if (line.startsWith('-')) {
                    oldLineNum++;
                    currentHunk.lines.push({ type: 'removed', content: line.slice(1), oldLine: oldLineNum, newLine: null });
                } else if (line.startsWith(' ')) {
                    oldLineNum++;
                    newLineNum++;
                    currentHunk.lines.push({ type: 'context', content: line.slice(1), oldLine: oldLineNum, newLine: newLineNum });
                } else {
                    // Other lines (e.g., \ No newline at end of file)
                    currentHunk.lines.push({ type: 'context', content: line, oldLine: null, newLine: null });
                }
            } else if (line.startsWith('diff --git')) {
                // File header - capture for display
                if (!currentHunk) {
                    currentHunk = {
                        header: line,
                        oldStart: 0,
                        newStart: 0,
                        lines: [],
                    };
                    currentHunk.lines.push({ type: 'header', content: line, oldLine: null, newLine: null });
                }
            }
        }

        if (currentHunk) hunks.push(currentHunk);
        return hunks;
    }

    // ==========================================
    // WAVE 2: UTILITIES
    // ==========================================

    // Files Section in Sidebar
    function toggleFilesSection() {
        state.filesSectionOpen = !state.filesSectionOpen;
        if (els.sidebarFilesSection) {
            els.sidebarFilesSection.classList.toggle('collapsed', !state.filesSectionOpen);
        }
        if (els.filesSectionContent) {
            els.filesSectionContent.hidden = !state.filesSectionOpen;
        }
        if (state.filesSectionOpen) {
            loadWorkspaceFiles(); // Refresh file list when opening
        }
    }

    function renderFileExplorer() {
        if (!els.fileExplorerList) return;
        const query = els.fileExplorerSearch?.value?.toLowerCase() || '';
        const filtered = state.workspaceFiles
            .filter(f => f.toLowerCase().includes(query))
            .slice(0, 500);

        if (filtered.length === 0) {
            els.fileExplorerList.innerHTML = '<div class="file-explorer-empty">No files found</div>';
            return;
        }

        els.fileExplorerList.innerHTML = filtered.map(file => `
            <button class="file-explorer-item" data-path="${escapeHtml(file)}" type="button" role="option" aria-label="Open ${escapeHtml(file)}">
                <span class="file-explorer-icon">${getFileIcon(file)}</span>
                <span class="file-explorer-path">${highlightMatch(file, query)}</span>
                <button class="file-explorer-insert" type="button" aria-label="Insert @file:${escapeHtml(file)}" title="Insert @file:">＋</button>
            </button>
        `).join('');

        // Attach click handlers
        els.fileExplorerList.querySelectorAll('.file-explorer-item').forEach(item => {
            item.addEventListener('click', (e) => {
                if (e.target.closest('.file-explorer-insert')) {
                    e.stopPropagation();
                    insertFileReference(item.dataset.path);
                } else {
                    openFilePreview(item.dataset.path);
                }
            });
        });
    }

    function filterFileExplorer() {
        renderFileExplorer();
    }

    // File Preview Modal
    async function openFilePreview(filePath) {
        state.filePreviewPath = filePath;
        if (!els.filePreviewModal || !els.filePreviewPath || !els.filePreviewCode) return;

        // Show loading state
        els.filePreviewPath.textContent = filePath;
        els.filePreviewMeta.textContent = 'Loading…';
        els.filePreviewIcon.textContent = getFileIcon(filePath);
        els.filePreviewCode.querySelector('code').textContent = '';
        state.filePreviewModalOpen = true;
        els.filePreviewModal.classList.add('visible');
        els.filePreviewModal.hidden = false;

        try {
            const data = await apiRequest(`/api/workspace/file?path=${encodeURIComponent(filePath)}`);
            els.filePreviewPath.textContent = data.path;
            els.filePreviewMeta.textContent = `${data.lines} lines · ${formatBytes(data.size)}`;
            els.filePreviewCode.querySelector('code').textContent = data.content;
        } catch (err) {
            console.error('[HarnessMesh] File preview failed:', err);
            els.filePreviewMeta.textContent = 'Error loading file';
            els.filePreviewCode.querySelector('code').textContent = `Error: ${err.message}`;
        }
    }

    function closeFilePreview() {
        state.filePreviewModalOpen = false;
        state.filePreviewPath = '';
        if (els.filePreviewModal) {
            els.filePreviewModal.classList.remove('visible');
            els.filePreviewModal.hidden = true;
        }
    }

    function formatBytes(bytes) {
        if (bytes < 1024) return `${bytes} B`;
        if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
        return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    }

    async function copyFilePreview() {
        if (!state.filePreviewPath) return;
        const codeEl = els.filePreviewCode?.querySelector('code');
        if (!codeEl) return;
        try {
            await navigator.clipboard.writeText(codeEl.textContent || '');
            showToast('Copied to clipboard', 'success');
        } catch (err) {
            showToast('Copy failed', 'error');
        }
    }

    function insertFilePreviewReference() {
        if (state.filePreviewPath) {
            insertFileReference(state.filePreviewPath);
            closeFilePreview();
        }
    }

    // Terminal Drawer
    let ptyMarkupInjected = false;
    function ensurePtyTerminalDom() {
        if (ptyMarkupInjected) return;
        const drawer = els.terminalDrawer || document.getElementById('terminalDrawer');
        if (!drawer) return;
        let wrap = drawer.querySelector('.pty-terminal');
        if (!wrap) {
            wrap = document.createElement('div');
            wrap.className = 'pty-terminal';
            wrap.id = 'ptyTerminal';
            wrap.innerHTML = PTY_TERMINAL_MARKUP;
            // Insert right after the header + presets so it becomes the interactive terminal surface.
            const anchor = drawer.querySelector('.terminal-presets') || drawer.querySelector('.terminal-drawer-header');
            if (anchor && anchor.parentNode === drawer) {
                anchor.insertAdjacentElement('afterend', wrap);
            } else {
                drawer.insertBefore(wrap, drawer.firstChild);
            }
        }
        // The legacy one-shot command row is superseded by the interactive PTY input.
        const legacyRow = drawer.querySelector('.terminal-input-row');
        if (legacyRow) legacyRow.hidden = true;
        const legacyOut = drawer.querySelector('.terminal-output');
        if (legacyOut) legacyOut.hidden = true;
        ptyMarkupInjected = true;
    }

    function toggleTerminalDrawer(open) {
        const shouldOpen = open !== undefined ? open : !state.terminalDrawerOpen;
        state.terminalDrawerOpen = shouldOpen;
        if (els.terminalDrawer) {
            els.terminalDrawer.hidden = !shouldOpen;
        }
        if (els.terminalToggleBtn) {
            els.terminalToggleBtn.classList.toggle('active', shouldOpen);
        }
        if (shouldOpen) {
            ensurePtyTerminalDom();
            populateTerminalTargets();
            // Start (or keep) the interactive PTY session when the drawer opens.
            const pty = window.__harnessPty;
            if (pty && pty.isConnected && pty.isConnected()) {
                // Already connected to the current target.
            } else {
                try { ptyConnect(); } catch (e) { console.warn('[HarnessMesh] PTY connect failed:', e); }
            }
            const ptyInput = document.getElementById('ptyFallbackInput');
            if (ptyInput) {
                setTimeout(() => ptyInput.focus(), 50);
            } else if (els.terminalInput) {
                setTimeout(() => els.terminalInput.focus(), 50);
            }
        } else {
            // Panel close: close WS + DELETE the PTY session.
            try { ptyCloseSession(); } catch (e) { /* ignore */ }
        }
    }

    function populateTerminalTargets() {
        if (!els.terminalTargetSelect) return;
        const currentValue = els.terminalTargetSelect.value;
        els.terminalTargetSelect.innerHTML = '<option value="repo">Main Repo</option>';
        
        // Add agents with worktrees
        state.agents.forEach(agent => {
            if (agent.workdir) {
                const opt = document.createElement('option');
                opt.value = agent.id;
                opt.textContent = `${agent.name} (@${agent.id})`;
                els.terminalTargetSelect.appendChild(opt);
            }
        });
        
        if (currentValue && [...els.terminalTargetSelect.options].some(o => o.value === currentValue)) {
            els.terminalTargetSelect.value = currentValue;
            state.terminalTarget = currentValue;
        }
    }

    function clearTerminal() {
        if (els.terminalOutput) {
            els.terminalOutput.innerHTML = '';
        }
    }

    async function runTerminalCommand() {
        const command = els.terminalInput?.value?.trim();
        if (!command) return;

        // Add to history
        state.terminalHistory.push(command);
        if (state.terminalHistory.length > 100) state.terminalHistory.shift();
        state.terminalHistoryIndex = state.terminalHistory.length;

        // Disable input while running
        setDisabled(els.terminalInput, true);
        setDisabled(els.terminalRunBtn, true);

        // Show command in output (escaped — prevents HTML injection in the prompt line)
        appendTerminalOutput(`$ ${escapeHtml(command)}`, 'terminal-prompt');

        try {
            const data = await apiRequest('/api/workspace/exec', {
                method: 'POST',
                body: { command, target: state.terminalTarget || 'repo' }
            });

            // Show output
            if (data.output) {
                appendTerminalOutput(data.output, 'terminal-output-text');
            }

            // Show exit code
            const exitClass = data.exit_code === 0 ? 'success' : 'error';
            const exitLabel = data.exit_code === 0 ? 'exit 0' : `exit ${data.exit_code}`;
            appendTerminalOutput(
                `<span class="terminal-exit ${exitClass}">${exitLabel}</span>` +
                `<span class="terminal-duration">${data.duration_s.toFixed(2)}s</span>`,
                'terminal-exit-line'
            );

        } catch (err) {
            console.error('[HarnessMesh] Terminal exec failed:', err);
            appendTerminalOutput(`Error: ${err.message}`, 'terminal-output-text');
            appendTerminalOutput(
                `<span class="terminal-exit error">exit -1</span>`,
                'terminal-exit-line'
            );
        } finally {
            setDisabled(els.terminalInput, false);
            setDisabled(els.terminalRunBtn, false);
            els.terminalInput.value = '';
            els.terminalInput.focus();
        }
    }

    function appendTerminalOutput(html, className = '') {
        if (!els.terminalOutput) return;
        const line = document.createElement('div');
        line.className = `terminal-line ${className}`;
        // For command output, render ANSI colors; for prompt/exit lines, use as-is
        if (className === 'terminal-output-text') {
            line.innerHTML = renderAnsiToHtml(html);
        } else {
            line.innerHTML = html;
        }
        els.terminalOutput.appendChild(line);
        els.terminalOutput.scrollTop = els.terminalOutput.scrollHeight;
    }

    function handleTerminalKeydown(e) {
        if (e.key === 'Enter') {
            e.preventDefault();
            runTerminalCommand();
        } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            if (state.terminalHistory.length > 0) {
                if (state.terminalHistoryIndex > 0) {
                    state.terminalHistoryIndex--;
                }
                if (state.terminalHistoryIndex >= 0 && state.terminalHistoryIndex < state.terminalHistory.length) {
                    els.terminalInput.value = state.terminalHistory[state.terminalHistoryIndex];
                }
            }
        } else if (e.key === 'ArrowDown') {
            e.preventDefault();
            if (state.terminalHistory.length > 0) {
                if (state.terminalHistoryIndex < state.terminalHistory.length - 1) {
                    state.terminalHistoryIndex++;
                    els.terminalInput.value = state.terminalHistory[state.terminalHistoryIndex];
                } else {
                    state.terminalHistoryIndex = state.terminalHistory.length;
                    els.terminalInput.value = '';
                }
            }
        }
    }

    function handleTerminalTargetChange(e) {
        state.terminalTarget = e.target.value;
        // Re-open the PTY session in the newly selected target's workdir.
        if (state.terminalDrawerOpen) {
            try { ptyConnect(); } catch (err) { console.warn('[HarnessMesh] PTY reconnect failed:', err); }
        }
    }

    // ==========================================
    // WAVE 1B: SLASH COMMANDS & COMMAND PALETTE
    // ==========================================

    async function loadSlashCommands() {
        try {
            const data = await apiRequest('/api/commands');
            state.slashCommands = data.commands || [];
            buildCommandPaletteItems();
            console.log('[HarnessMesh] Loaded', state.slashCommands.length, 'slash commands');
        } catch (err) {
            console.warn('[HarnessMesh] Failed to load slash commands:', err);
            state.slashCommands = [];
        }
    }

    function buildCommandPaletteItems() {
        const items = [];
        // Slash commands
        state.slashCommands.forEach(cmd => {
            const bareName = String(cmd.name || '').replace(/^\/+/, '');
            if (!bareName) return;
            items.push({
                id: `slash:${bareName}`,
                title: `/${bareName}`,
                description: cmd.description || '',
                shortcut: '',
                action: () => executeSlashCommand(bareName, ''),
                category: 'Commands',
                icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>',
            });
        });
        // Quick actions
        const quickActions = [
            { id: 'open-repo', title: 'Open Repo', description: 'Switch active Git repository', shortcut: '', action: handleOpenRepo, category: 'Workspace', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path></svg>' },
            { id: 'new-session', title: 'New Session', description: 'Start a new chat session', shortcut: '', action: handleNewSession, category: 'Session', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"></line><line x1="5" y1="12" x2="19" y2="12"></line></svg>' },
            { id: 'toggle-split', title: 'Toggle Split View', description: 'Toggle 2-column side-by-side agent view', shortcut: '', action: toggleSplitView, category: 'View', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="4" width="8" height="16" rx="1"></rect><rect x="13" y="4" width="8" height="16" rx="1"></rect></svg>' },
            { id: 'toggle-diff', title: 'Toggle Diff Drawer', description: 'Show/hide the diff drawer', shortcut: 'Ctrl+D', action: () => els.toggleDiffBtn?.click(), category: 'View', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="16" y1="13" x2="8" y2="13"></line><line x1="16" y1="17" x2="8" y2="17"></line><polyline points="10 9 9 9 8 9"></polyline></svg>' },
            { id: 'workflows', title: 'Workflows & Arena', description: 'Open Pipeline / Arena workflows', shortcut: 'Ctrl+W', action: openWorkflowsModal, category: 'Workflows', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7" rx="1"></rect><rect x="14" y="3" width="7" height="7" rx="1"></rect><rect x="3" y="14" width="7" height="7" rx="1"></rect><rect x="14" y="14" width="7" height="7" rx="1"></rect><line x1="10" y1="6.5" x2="14" y2="6.5"></line><line x1="10" y1="17.5" x2="14" y2="17.5"></line><line x1="6.5" y1="10" x2="6.5" y2="14"></line><line x1="17.5" y1="10" x2="17.5" y2="14"></line></svg>' },
            { id: 'analytics', title: 'Session Analytics', description: 'Open analytics dashboard with handoff graph', shortcut: 'Ctrl+Shift+A', action: openAnalyticsModal, category: 'Analytics', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="20" x2="18" y2="10"></line><line x1="12" y1="20" x2="12" y2="4"></line><line x1="6" y1="20" x2="6" y2="14"></line></svg>' },
            { id: 'edit-memory', title: 'Edit HARNESS.md', description: 'Open Project Rules (HARNESS.md) in scratchpad', shortcut: '', action: () => { openScratchpad('memory'); }, category: 'Workspace', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="16" y1="13" x2="8" y2="13"></line><line x1="16" y1="17" x2="8" y2="17"></line><polyline points="10 9 9 9 8 9"></polyline></svg>' },
            { id: 'compact', title: 'Compact Context', description: 'Summarize conversation history to save tokens', shortcut: 'Ctrl+Shift+C', action: handleCompactSession, category: 'Session', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg>' },
            { id: 'hooks', title: 'Hooks & Permissions', description: 'Manage allow/ask/deny tool permissions and lifecycle hooks', shortcut: '', action: () => openHooksModal(), category: 'Settings', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path><polyline points="9 12 11 14 15 10"></polyline></svg>' },
            { id: 'shortcuts', title: 'Keyboard Shortcuts', description: 'View all keyboard shortcuts', shortcut: '?', action: () => openShortcutsModal(), category: 'Settings', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>' },
            { id: 'theme-toggle', title: 'Cycle Theme', description: 'Switch between Dark, Light, and System themes', shortcut: '', action: () => {
                const order = ['dark', 'light', 'system'];
                const cur = getPreferences().theme;
                const next = order[(order.indexOf(cur) + 1) % order.length];
                setTheme(next);
                if (typeof showToast === 'function') showToast(`Theme: ${next}`, 'info');
            }, category: 'Settings', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="5"></circle></svg>' },
            { id: 'density-toggle', title: 'Toggle Density', description: 'Switch between Compact and Comfortable density', shortcut: '', action: () => {
                const next = getPreferences().density === 'compact' ? 'comfortable' : 'compact';
                setDensity(next);
                if (typeof showToast === 'function') showToast(`Density: ${next}`, 'info');
            }, category: 'Settings', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="4" y1="6" x2="20" y2="6"></line><line x1="4" y1="12" x2="20" y2="12"></line><line x1="4" y1="18" x2="20" y2="18"></line></svg>' },
        ];
        quickActions.forEach(q => {
            items.push({
                ...q,
                icon: q.icon,
            });
        });
        state.commandPaletteItems = items;
    }

    function filterCommandPalette(query) {
        const q = (query || '').toLowerCase().trim();
        if (!q) {
            state.commandPaletteFiltered = state.commandPaletteItems;
        } else {
            state.commandPaletteFiltered = state.commandPaletteItems.filter(item =>
                item.title.toLowerCase().includes(q) ||
                item.description.toLowerCase().includes(q) ||
                item.category.toLowerCase().includes(q)
            );
        }
        state.commandPaletteIndex = 0;
        renderCommandPaletteResults();
    }

    function renderCommandPaletteResults() {
        if (!els.commandPaletteResults) return;
        let html = '';
        let lastCategory = '';
        state.commandPaletteFiltered.forEach((item, idx) => {
            if (item.category !== lastCategory) {
                if (lastCategory) html += '</div>';
                html += `<div class="command-palette-section">${escapeHtml(item.category)}</div>`;
                lastCategory = item.category;
            }
            const selected = idx === state.commandPaletteIndex ? ' selected' : '';
            html += `
                <div class="command-palette-item${selected}" data-index="${idx}" role="option" aria-selected="${idx === state.commandPaletteIndex}">
                    <span class="command-palette-item-icon">${item.icon}</span>
                    <div class="command-palette-item-content">
                        <div class="command-palette-item-title">${escapeHtml(item.title)}</div>
                        <div class="command-palette-item-desc">${escapeHtml(item.description)}</div>
                    </div>
                    ${item.shortcut ? `<kbd class="command-palette-item-shortcut">${escapeHtml(item.shortcut)}</kbd>` : ''}
                </div>
            `;
        });
        if (lastCategory) html += '</div>';
        if (state.commandPaletteFiltered.length === 0) {
            html = '<div class="command-palette-section">No matches</div><div class="command-palette-item"><div class="command-palette-item-content"><div class="command-palette-item-title">No commands found</div></div></div>';
        }
        els.commandPaletteResults.innerHTML = html;
    }

    function selectCommandPaletteItem(index) {
        const item = state.commandPaletteFiltered[index];
        if (item && item.action) {
            closeCommandPalette();
            item.action();
        }
    }

    function openCommandPalette() {
        if (state.commandPaletteOpen) return;
        state.commandPaletteOpen = true;
        filterCommandPalette('');
        els.commandPaletteSearch.value = '';
        els.commandPaletteModal.classList.add('visible');
        els.commandPaletteModal.hidden = false;
        setTimeout(() => els.commandPaletteSearch.focus(), 50);
    }

    function closeCommandPalette() {
        state.commandPaletteOpen = false;
        state.commandPaletteIndex = -1;
        els.commandPaletteModal.classList.remove('visible');
        els.commandPaletteModal.hidden = true;
        els.commandPaletteSearch.value = '';
    }

    function navigateCommandPalette(direction) {
        if (state.commandPaletteFiltered.length === 0) return;
        state.commandPaletteIndex = (state.commandPaletteIndex + direction + state.commandPaletteFiltered.length) % state.commandPaletteFiltered.length;
        renderCommandPaletteResults();
        const selected = els.commandPaletteResults.querySelector('.command-palette-item.selected');
        if (selected) selected.scrollIntoView({ block: 'nearest' });
    }

    // Slash command & skill autocomplete popup
    function showSlashPopup(query = '') {
        const popup = els.slashCommandPopup;
        if (!popup) return;

        // Build unified list of commands + skills (deduplicated)
        const combined = new Map();
        (state.slashCommands || []).forEach(cmd => {
            if (!cmd || !cmd.name) return;
            combined.set(cmd.name, {
                name: cmd.name,
                description: cmd.description || '',
                source: cmd.source || (cmd.name.startsWith('skill:') ? 'skill' : 'builtin'),
            });
        });
        (state.skills || []).forEach(sk => {
            if (!sk || !sk.name) return;
            const key = `skill:${sk.name}`;
            if (!combined.has(key)) {
                combined.set(key, {
                    name: key,
                    description: sk.description || '',
                    source: 'skill',
                });
            }
        });

        const q = (query || '').trim().toLowerCase();
        const matches = Array.from(combined.values()).filter(cmd => {
            if (!q) return true;
            const bareName = cmd.name.startsWith('skill:') ? cmd.name.slice(6) : cmd.name;
            return (
                cmd.name.toLowerCase().includes(q) ||
                bareName.toLowerCase().includes(q) ||
                (cmd.description || '').toLowerCase().includes(q)
            );
        });

        // Sort: exact/prefix matches first, commands before skills
        matches.sort((a, b) => {
            const aIsSkill = a.source === 'skill' ? 1 : 0;
            const bIsSkill = b.source === 'skill' ? 1 : 0;
            if (q) {
                const aBare = (a.name.startsWith('skill:') ? a.name.slice(6) : a.name).toLowerCase();
                const bBare = (b.name.startsWith('skill:') ? b.name.slice(6) : b.name).toLowerCase();
                const aStarts = a.name.toLowerCase().startsWith(q) || aBare.startsWith(q) ? 0 : 1;
                const bStarts = b.name.toLowerCase().startsWith(q) || bBare.startsWith(q) ? 0 : 1;
                if (aStarts !== bStarts) return aStarts - bStarts;
            }
            if (aIsSkill !== bIsSkill) return aIsSkill - bIsSkill;
            return a.name.localeCompare(b.name);
        });

        const filtered = matches.slice(0, 24);
        if (filtered.length === 0) {
            hideSlashPopup();
            return;
        }

        state.slashPopupItems = filtered;
        state.slashPopupIndex = 0;

        const commandItems = filtered.filter(c => c.source !== 'skill');
        const skillItems = filtered.filter(c => c.source === 'skill');

        const renderRow = (cmd, idx) => {
            const badgeClass = cmd.source === 'skill'
                ? 'slash-badge-skill'
                : cmd.source === 'custom'
                    ? 'slash-badge-custom'
                    : 'slash-badge-builtin';
            const badgeText = cmd.source === 'skill'
                ? 'SKILL'
                : cmd.source === 'custom'
                    ? 'CUSTOM'
                    : 'CMD';
            const selectedCls = idx === 0 ? ' selected' : '';
            return `
                <div class="autocomplete-item slash-item${selectedCls}" data-name="${escapeHtml(cmd.name)}" data-index="${idx}">
                    <div class="slash-item-main">
                        <div class="slash-item-top">
                            <span class="slash-item-name">/${escapeHtml(String(cmd.name || '').replace(/^\/+/, ''))}</span>
                            <span class="slash-item-badge ${badgeClass}">${badgeText}</span>
                        </div>
                        <div class="slash-item-desc">${escapeHtml(cmd.description || '')}</div>
                    </div>
                </div>
            `;
        };

        let html = '';
        let runningIdx = 0;
        if (commandItems.length > 0) {
            html += `<div class="slash-group-header">Commands</div>`;
            commandItems.forEach(cmd => {
                html += renderRow(cmd, runningIdx++);
            });
        }
        if (skillItems.length > 0) {
            html += `<div class="slash-group-header">Skills</div>`;
            skillItems.forEach(cmd => {
                html += renderRow(cmd, runningIdx++);
            });
        }

        popup.innerHTML = html;

        // Unhide FIRST so offsetHeight is measured accurately
        const inputRect = els.chatInput.getBoundingClientRect();
        popup.style.left = `${Math.max(12, inputRect.left)}px`;
        popup.style.width = `${Math.min(500, Math.max(320, Math.round(inputRect.width * 0.65)))}px`;
        popup.hidden = false;
        const popupHeight = popup.offsetHeight || 220;
        popup.style.top = `${Math.max(44, inputRect.top - popupHeight - 8)}px`;
        state.slashPopupActive = true;

        popup.querySelectorAll('.slash-item').forEach(item => {
            item.addEventListener('mousedown', (e) => {
                e.preventDefault();
                insertSlashCommand(item.dataset.name);
            });
        });
    }

    function hideSlashPopup() {
        const popup = els.slashCommandPopup;
        if (popup) popup.hidden = true;
        state.slashPopupActive = false;
        state.slashPopupItems = [];
        state.slashPopupIndex = -1;
    }

    function navigateSlashPopup(direction) {
        if (!state.slashPopupActive || state.slashPopupItems.length === 0) return;
        const items = els.slashCommandPopup.querySelectorAll('.slash-item');
        if (items.length === 0) return;
        if (state.slashPopupIndex >= 0 && state.slashPopupIndex < items.length) {
            items[state.slashPopupIndex].classList.remove('selected');
        }
        state.slashPopupIndex += direction;
        if (state.slashPopupIndex < 0) state.slashPopupIndex = items.length - 1;
        if (state.slashPopupIndex >= items.length) state.slashPopupIndex = 0;
        items[state.slashPopupIndex].classList.add('selected');
        items[state.slashPopupIndex].scrollIntoView({ block: 'nearest' });
    }

    function selectSlashPopupItem() {
        if (!state.slashPopupActive || state.slashPopupItems.length === 0) return;
        const items = els.slashCommandPopup.querySelectorAll('.slash-item');
        const idx = state.slashPopupIndex >= 0 && state.slashPopupIndex < items.length ? state.slashPopupIndex : 0;
        if (items[idx]) {
            insertSlashCommand(items[idx].dataset.name);
        }
    }

    function insertSlashCommand(name) {
        const input = els.chatInput;
        const value = input.value;
        const cursorPos = input.selectionStart;
        const beforeCursor = value.slice(0, cursorPos);
        const afterCursor = value.slice(cursorPos);

        const match = beforeCursor.match(/(^|\s)\/([^\s]*)$/);
        if (match) {
            const prefixLen = match[1].length;
            const slashStart = beforeCursor.length - match[0].length + prefixLen;
            const replacement = `/${name} `;
            input.value = value.slice(0, slashStart) + replacement + afterCursor;
            const newPos = slashStart + replacement.length;
            input.setSelectionRange(newPos, newPos);
        } else {
            input.value = `/${name} `;
            input.setSelectionRange(input.value.length, input.value.length);
        }

        hideSlashPopup();
        autoResizeChatInput();
        input.focus();
    }

    async function executeSlashCommand(name, args) {
        // Built-in commands first
        switch (name) {
            case 'clear': return handleNewSession();
            case 'compact': return handleCompactSession();
            case 'diff': return els.toggleDiffBtn?.click();
            case 'split': return els.splitViewBtn?.click();
            case 'cost': return openAnalyticsModal();
            case 'memory': return openScratchpad('memory');
            case 'test': {
                if (els.diffDrawer) els.diffDrawer.classList.remove('collapsed');
                if (els.toggleDiffBtn) els.toggleDiffBtn.classList.add('active');
                els.verifyBtn?.click();
                return;
            }
            case 'help': return showSlashHelp();
            case 'plan': return sendPlanPrompt(args);
            case 'review': return sendReviewPrompt();
            case 'goal': return startGoalLoop(args);
            case 'council': return startCouncil(args);
            case 'shadow-review': return runShadowReview(args);
            default: break;
        }

        const cmd = state.slashCommands.find(c => c.name === name);
        if (name.startsWith('skill:') || cmd?.source === 'skill') {
            const skillName = name.startsWith('skill:') ? name.slice(6) : name;
            await toggleSkill(skillName, true);
            if (args) {
                const agentId = state.activeStreamTab !== 'all' ? state.activeStreamTab : getSessionAgents()[0]?.id;
                const msg = (agentId && !args.startsWith('@')) ? `@${agentId} ${args}` : args;
                await sendMessageToActiveAgent(msg);
            }
            return;
        }

        // Custom command from .harness/commands/*.md
        if (cmd && cmd.template) {
            const fullPrompt = cmd.template + (args ? ' ' + args : '');
            await sendMessageToActiveAgent(fullPrompt);
        }
    }

    function showSlashHelp() {
        const welcome = els.chatMessages.querySelector('.welcome-message');
        if (welcome) welcome.remove();

        const card = document.createElement('div');
        card.className = 'event-card system';
        card.innerHTML = `
            <div class="event-avatar">⚙</div>
            <div class="event-content">
                <div class="event-header">
                    <span class="event-sender">HarnessMesh</span>
                    <span class="event-time">${formatTime(new Date())}</span>
                    <span class="event-type-badge">Help</span>
                </div>
                <div class="event-message harness-markdown">
                    <h4>Available Slash Commands</h4>
                    <table style="width:100%; border-collapse:collapse; font-size:12px;">
                        <thead><tr style="border-bottom:1px solid var(--card-border);"><th style="text-align:left;padding:4px 8px;">Command</th><th style="text-align:left;padding:4px 8px;">Description</th></tr></thead>
                        <tbody>
                            ${state.slashCommands.map(c => `<tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/${escapeHtml(String(c.name || '').replace(/^\/+/, ''))}</td><td style="padding:4px 8px;color:var(--fg-secondary);">${escapeHtml(c.description || '')}</td></tr>`).join('')}
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/clear</td><td style="padding:4px 8px;color:var(--fg-secondary);">Start new session</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/compact</td><td style="padding:4px 8px;color:var(--fg-secondary);">Summarize conversation history</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/diff</td><td style="padding:4px 8px;color:var(--fg-secondary);">Toggle diff drawer</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/split</td><td style="padding:4px 8px;color:var(--fg-secondary);">Toggle split view</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/cost</td><td style="padding:4px 8px;color:var(--fg-secondary);">Open analytics</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/memory</td><td style="padding:4px 8px;color:var(--fg-secondary);">Open Project Rules (HARNESS.md)</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/test</td><td style="padding:4px 8px;color:var(--fg-secondary);">Run verification on current diff</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/help</td><td style="padding:4px 8px;color:var(--fg-secondary);">Show this help</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/plan &lt;text&gt;</td><td style="padding:4px 8px;color:var(--fg-secondary);">Send planning prompt</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/review</td><td style="padding:4px 8px;color:var(--fg-secondary);">Send code review prompt</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/goal &lt;text&gt;</td><td style="padding:4px 8px;color:var(--fg-secondary);">Verify-until-pass loop until tests pass</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/council &lt;text&gt;</td><td style="padding:4px 8px;color:var(--fg-secondary);">Ask multiple agents in parallel and synthesize a decision</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);color:var(--accent);">/shadow-review</td><td style="padding:4px 8px;color:var(--fg-secondary);">Silent bug &amp; security scan on current diff</td></tr>
                        </tbody>
                    </table>
                    <h4 style="margin-top:16px;">Keyboard Shortcuts</h4>
                    <table style="width:100%; border-collapse:collapse; font-size:12px;">
                        <thead><tr style="border-bottom:1px solid var(--card-border);"><th style="text-align:left;padding:4px 8px;">Shortcut</th><th style="text-align:left;padding:4px 8px;">Action</th></tr></thead>
                        <tbody>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);">Enter</td><td style="padding:4px 8px;color:var(--fg-secondary);">Send message</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);">Shift+Enter</td><td style="padding:4px 8px;color:var(--fg-secondary);">New line</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);">Tab</td><td style="padding:4px 8px;color:var(--fg-secondary);">Insert 2 spaces</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);">ArrowUp/Down</td><td style="padding:4px 8px;color:var(--fg-secondary);">Cycle prompt history</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);">Ctrl+K</td><td style="padding:4px 8px;color:var(--fg-secondary);">Command palette</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);">Ctrl+B</td><td style="padding:4px 8px;color:var(--fg-secondary);">Toggle sidebar</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);">Ctrl+D</td><td style="padding:4px 8px;color:var(--fg-secondary);">Toggle diff drawer</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);">Ctrl+W</td><td style="padding:4px 8px;color:var(--fg-secondary);">Workflows modal</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);">Ctrl+Shift+A</td><td style="padding:4px 8px;color:var(--fg-secondary);">Analytics</td></tr>
                            <tr><td style="padding:4px 8px;font-family:var(--font-mono);">Escape</td><td style="padding:4px 8px;color:var(--fg-secondary);">Stop agent / Close modal</td></tr>
                        </tbody>
                    </table>
                </div>
            </div>
        `;
        tagStreamCard(card, 'system');
        els.chatMessages.appendChild(card);
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
        syncSplitPanesIfOpen();
    }

    async function startGoalLoop(args) {
        const agentId = state.activeStreamTab !== 'all' ? state.activeStreamTab : getSessionAgents()[0]?.id;
        if (!agentId) return showToast('No agent selected', 'warning');
        const prompt = args || 'Complete and verify the current task';
        // Pinned live progress card (desktop/renderer/modules/goalCard.js) posts & renders.
        const response = await startGoal(prompt, { agent_id: agentId, max_iterations: 3 });
        if (response && response.goal_id) {
            // Best-effort transcript note for the chat log (the pinned card above stays live).
            appendGoalCard(response, prompt);
        }
    }

    /** Composer footer "Goal" quick button: launch /goal from the typed text or prefill the composer. */
    function handleGoalButton() {
        const input = els.chatInput;
        if (!input) return;
        const raw = (input.value || '').trim();
        if (raw) {
            // Let handleSendMessage's /goal branch handle either "/goal ..." or a bare prompt.
            const stripped = raw.replace(/^\/goal\b/i, '').trim();
            input.value = stripped ? `/goal ${stripped}` : '/goal';
            input.dispatchEvent(new Event('input', { bubbles: true }));
            handleSendMessage();
            return;
        }
        const agentId = state.activeStreamTab !== 'all' ? state.activeStreamTab : getSessionAgents()[0]?.id;
        if (!agentId) return showToast('No agent selected for /goal', 'warning');
        input.value = '/goal ';
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
        autoResizeChatInput();
    }

    function appendGoalCard(goal, prompt) {
        const welcome = els.chatMessages.querySelector('.welcome-message');
        if (welcome) welcome.remove();
        const card = document.createElement('div');
        card.className = 'event-card system';
        card.dataset.goalId = goal.goal_id;
        const promptText = prompt || goal.prompt || '';
        card.innerHTML = `
            <div class="event-avatar">🎯</div>
            <div class="event-content">
                <div class="event-header">
                    <span class="event-sender">Goal</span>
                    <span class="event-time">${formatTime(new Date())}</span>
                    <span class="event-type-badge">${escapeHtml(goal.status || 'running')}</span>
                </div>
                <div class="event-message">
                    Verify-until-pass loop started for @${escapeHtml(goal.agent_id || 'agent')}
                    (max ${escapeHtml(String(goal.max_iterations || 3))} iterations).
                    ${promptText ? `<div class="goal-card-prompt-note">${escapeHtml(promptText)}</div>` : ''}
                </div>
            </div>
        `;
        tagStreamCard(card, 'system');
        els.chatMessages.appendChild(card);
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
        if (typeof syncSplitPanesIfOpen === 'function') syncSplitPanesIfOpen();
    }

    // ==========================================
    // P1A: COUNCIL MODE & SHADOW REVIEW
    // ==========================================
    function appendCouncilCard(council) {
        const welcome = els.chatMessages.querySelector('.welcome-message');
        if (welcome) welcome.remove();
        const card = document.createElement('div');
        card.className = 'event-card system';
        card.dataset.councilId = council.council_id;
        const opinions = Array.isArray(council.opinions) ? council.opinions : [];
        const opinionRows = opinions.map(op => `
            <div class="council-opinion">
                <div class="council-opinion-header">
                    <strong>${escapeHtml(op.agent_name || op.agent_id)}</strong>
                    <span class="council-opinion-duration">${escapeHtml(String(op.duration_s ?? '?'))}s</span>
                </div>
                <div class="council-opinion-body">${escapeHtml(op.opinion || '')}</div>
            </div>`).join('');
        card.innerHTML = `
            <div class="event-avatar">🏛</div>
            <div class="event-content">
                <div class="event-header">
                    <span class="event-sender">Council</span>
                    <span class="event-time">${formatTime(new Date())}</span>
                    <span class="event-type-badge">${escapeHtml(council.status || 'running')}</span>
                </div>
                <div class="event-message">
                    <div class="council-prompt"><strong>Question:</strong> ${escapeHtml(council.prompt || '')}</div>
                    ${opinionRows}
                    ${council.synthesis ? `<div class="council-synthesis">${escapeHtml(council.synthesis)}</div>` : ''}
                </div>
            </div>
        `;
        tagStreamCard(card, 'system');
        els.chatMessages.appendChild(card);
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
        if (typeof syncSplitPanesIfOpen === 'function') syncSplitPanesIfOpen();
    }

    async function startCouncil(args) {
        const prompt = (args || '').trim();
        if (!prompt) return showToast('Usage: /council <question for all agents>', 'warning');
        const sessionAgents = getSessionAgents().map(a => a.id).slice(0, 4);
        try {
            const response = await apiRequest('/api/workflows/council', {
                method: 'POST',
                body: { prompt, agents: sessionAgents.length >= 2 ? sessionAgents : null },
            });
            showToast(`Council complete · ${(response.opinions || []).length} opinions synthesized`, 'success');
            appendCouncilCard(response);
        } catch (err) {
            showToast(`Council failed: ${err.message}`, 'error');
        }
    }

    function renderShadowReview(result, targetEl) {
        if (!targetEl) return;
        const findings = Array.isArray(result.secret_findings) ? result.secret_findings : [];
        const findingRows = findings.map(f => `
            <li class="shadow-finding ${f.severity === 'high' ? 'high' : 'warning'}">
                [${escapeHtml(f.severity || 'info')}] ${escapeHtml(f.type || 'secret')} · line ${escapeHtml(String(f.line ?? '?'))} · ${escapeHtml(f.snippet || '')}
            </li>`).join('');
        targetEl.className = 'shadow-review-result ' + (result.has_issues ? 'issues' : 'clean');
        targetEl.innerHTML = `
            <div class="shadow-review-header">
                <span class="shadow-review-badge">${result.has_issues ? 'ISSUES' : 'CLEAN'}</span>
                <span class="shadow-review-meta">${escapeHtml(String(result.diff_lines ?? 0))} diff lines · reviewer @${escapeHtml(result.reviewer_agent || '?')}</span>
            </div>
            ${findingRows ? `<ul class="shadow-findings">${findingRows}</ul>` : '<div class="shadow-review-empty">No secrets or PII detected.</div>'}
            <pre class="shadow-review-text">${escapeHtml(result.review || '')}</pre>
        `;
        targetEl.hidden = false;
    }

    async function runShadowReview(args) {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect?.value || (state.activeStreamTab !== 'all' ? state.activeStreamTab : getSessionAgents()[0]?.id);
        if (!agentId) return showToast('No agent selected', 'warning');
        if (els.shadowReviewBtn) {
            setDisabled(els.shadowReviewBtn, true);
            els.shadowReviewBtn.textContent = 'Scanning…';
        }
        if (els.diffDrawer) els.diffDrawer.classList.remove('collapsed');
        if (els.shadowReviewResult) {
            els.shadowReviewResult.hidden = false;
            els.shadowReviewResult.className = 'shadow-review-result';
            els.shadowReviewResult.textContent = 'Running silent review…';
        }
        try {
            const result = await apiRequest('/api/workflows/shadow-review', {
                method: 'POST',
                body: { agent_id: agentId, reviewer_agent: (args || '').trim() || null },
            });
            renderShadowReview(result, els.shadowReviewResult);
            showToast(result.has_issues ? 'Shadow review found issues — see drawer' : 'Shadow review: clean', result.has_issues ? 'warning' : 'success');
        } catch (err) {
            if (els.shadowReviewResult) {
                els.shadowReviewResult.hidden = false;
                els.shadowReviewResult.className = 'shadow-review-result issues';
                els.shadowReviewResult.textContent = `Shadow review failed: ${err.message}`;
            }
            showToast(`Shadow review failed: ${err.message}`, 'error');
        } finally {
            if (els.shadowReviewBtn) {
                setDisabled(els.shadowReviewBtn, false);
                els.shadowReviewBtn.textContent = 'Shadow Review';
            }
        }
    }

    async function sendPlanPrompt(args) {
        const agentId = state.activeStreamTab !== 'all' ? state.activeStreamTab : getSessionAgents()[0]?.id;
        if (!agentId) return showToast('No agent selected', 'warning');
        const prompt = args || 'Create a detailed implementation plan for the current task. Break it down into clear, actionable steps with acceptance criteria.';
        await sendMessageToActiveAgent(`@${agentId} /plan ${prompt}`);
    }

    async function sendReviewPrompt() {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect?.value || (state.activeStreamTab !== 'all' ? state.activeStreamTab : getSessionAgents()[0]?.id);
        if (!agentId) return showToast('No agent or diff selected', 'warning');
        const prompt = 'Review the current changes in the diff. Check for correctness, style, potential bugs, and suggest improvements.';
        await sendMessageToActiveAgent(`@${agentId} /review ${prompt}`);
    }

    async function sendMessageToActiveAgent(content) {
        try {
            await apiRequest('/api/message', { method: 'POST', body: { content } });
        } catch (err) {
            showToast(`Send failed: ${err.message}`, 'error');
        }
    }

    // ==========================================
    // WAVE 1B: PLAN CHECKLIST BANNER
    // ==========================================

    function updatePlanChecklist(steps) {
        if (!Array.isArray(steps) || steps.length === 0) {
            if (els.planChecklistBar) els.planChecklistBar.hidden = true;
            return;
        }
        state.planSteps = steps;
        if (els.planChecklistBar) els.planChecklistBar.hidden = false;

        const done = steps.filter(s => s.status === 'done' || s.status === 'completed').length;
        const total = steps.length;
        const pct = total > 0 ? (done / total) * 100 : 0;

        if (els.planProgress) els.planProgress.textContent = `${done} / ${total}`;
        if (els.planProgressFill) els.planProgressFill.style.width = `${pct}%`;
        if (els.planChecklistTitle) els.planChecklistTitle.textContent = `Plan · ${done} / ${total} done`;

        if (els.planChecklistBody) {
            els.planChecklistBody.innerHTML = steps.map((step, idx) => {
                const allowedStatuses = ['pending', 'in_progress', 'done'];
                const status = allowedStatuses.includes(step.status) ? step.status : 'pending';
                const iconMap = {
                    done: '✓',
                    completed: '✓',
                    in_progress: '⟳',
                    running: '⟳',
                    failed: '✕',
                    error: '✕',
                    pending: '○',
                };
                return `
                    <div class="plan-step ${status}" data-step-index="${idx}">
                        <span class="plan-step-icon">${iconMap[status] || '○'}</span>
                        <span class="plan-step-text">${escapeHtml(step.title || step.name || `Step ${idx + 1}`)}</span>
                    </div>
                `;
            }).join('');
        }
    }

    function togglePlanChecklist() {
        state.planChecklistOpen = !state.planChecklistOpen;
        if (els.planChecklistBody) els.planChecklistBody.hidden = !state.planChecklistOpen;
        if (els.planCollapseBtn) {
            els.planCollapseBtn.querySelector('svg').style.transform = state.planChecklistOpen ? 'rotate(0deg)' : 'rotate(-90deg)';
        }
    }

    // ==========================================
    // WAVE 1B: WORKTREE CHECKPOINTS
    // ==========================================

    async function loadCheckpoints(agentId) {
        if (!agentId) return;
        try {
            const data = await apiRequest(`/api/worktree/${agentId}/checkpoints`);
            state.checkpoints = data.checkpoints || [];
            renderCheckpointSelect();
        } catch (err) {
            console.warn('[HarnessMesh] Failed to load checkpoints:', err);
            state.checkpoints = [];
            renderCheckpointSelect();
        }
    }

    function renderCheckpointSelect() {
        if (!els.checkpointSelect) return;
        const current = els.checkpointSelect.value;
        els.checkpointSelect.innerHTML = '<option value="">Checkpoints…</option>';
        state.checkpoints.forEach(cp => {
            const opt = document.createElement('option');
            opt.value = cp.id;
            const date = cp.created_at ? new Date(cp.created_at).toLocaleString() : '';
            const commitRef = cp.sha || cp.commit || '';
            const shortCommit = commitRef ? String(commitRef).slice(0, 7) : '';
            const meta = [date, shortCommit].filter(Boolean).join(' · ');
            opt.textContent = `${cp.label || cp.name || 'Checkpoint'}${meta ? ` · ${meta}` : ''}`;
            els.checkpointSelect.appendChild(opt);
        });
        if (current && [...els.checkpointSelect.options].some(o => o.value === current)) {
            els.checkpointSelect.value = current;
        }
        const hasCheckpoints = state.checkpoints.length > 0;
        if (els.rewindCheckpointBtn) els.rewindCheckpointBtn.disabled = !hasCheckpoints;
    }

    async function createCheckpoint() {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect?.value;
        if (!agentId) return showToast('No agent selected', 'warning');
        try {
            const name = prompt('Checkpoint name (optional):') || `Checkpoint ${new Date().toLocaleTimeString()}`;
            await apiRequest(`/api/worktree/${agentId}/checkpoints`, {
                method: 'POST',
                body: { label: name }
            });
            showToast('Checkpoint created', 'success');
            await loadCheckpoints(agentId);
        } catch (err) {
            showToast(`Failed: ${err.message}`, 'error');
        }
    }

    async function rewindCheckpoint() {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect?.value;
        const checkpointId = els.checkpointSelect?.value;
        if (!agentId || !checkpointId) return showToast('Select a checkpoint first', 'warning');
        if (!confirm('Rewind worktree to this checkpoint? This will discard all changes since the checkpoint.')) return;
        try {
            await apiRequest(`/api/worktree/${agentId}/rewind`, {
                method: 'POST',
                body: { checkpoint_id: checkpointId }
            });
            showToast('Worktree rewound', 'success');
            await handleRefreshDiff();
            await loadCheckpoints(agentId);
        } catch (err) {
            showToast(`Rewind failed: ${err.message}`, 'error');
        }
    }

    // ==========================================
    // WAVE 1B: COMPACT SESSION
    // ==========================================

    async function handleCompactSession() {
        if (!state.activeTask) return showToast('No active session', 'warning');
        if (state.compactBtnBusy) return;
        state.compactBtnBusy = true;
        if (els.compactBtn) els.compactBtn.disabled = true;
        try {
            // Phase D2: one-click "Compact + Memory" — POST /api/tasks/{id}/compact
            // with { save_to_memory: true }, then refresh state & context meter + toast.
            await compactAndSaveMemory(null);
        } finally {
            state.compactBtnBusy = false;
            if (els.compactBtn) els.compactBtn.disabled = false;
        }
    }

    // ==========================================
    // WAVE 1B: PER-AGENT STOP
    // ==========================================

    async function stopAgent(agentId) {
        try {
            await apiRequest(`/api/agent/${agentId}/stop`, { method: 'POST' });
            showToast(`Stopped ${agentId}`, 'success');
        } catch (err) {
            showToast(`Stop failed: ${err.message}`, 'error');
        }
    }

    // ==========================================
    // WAVE 1B: MESSAGE RETRY/EDIT
    // ==========================================

    function updateQuoteBanner() {
        let banner = document.getElementById('quoteModeBanner');
        if (!state.quotedMessage) {
            if (banner) banner.remove();
            return;
        }
        const preview = state.quotedMessage.text.replace(/\s+/g, ' ').trim();
        const shortPreview = preview.length > 140 ? preview.slice(0, 140) + '…' : preview;
        const senderLabel = escapeHtml(state.quotedMessage.sender || 'message');

        if (!banner && els.chatInput) {
            const inputArea = els.chatInput.closest('.chat-input-area');
            const inputWrapper = els.chatInput.closest('.input-wrapper');
            if (inputArea && inputWrapper) {
                banner = document.createElement('div');
                banner.id = 'quoteModeBanner';
                banner.className = 'quote-mode-banner';
                inputArea.insertBefore(banner, inputWrapper);
            }
        }
        if (banner) {
            banner.innerHTML = `
                <div class="quote-mode-body">
                    <span class="quote-mode-sender">❝ ${senderLabel}</span>
                    <span class="quote-mode-preview">${escapeHtml(shortPreview)}</span>
                </div>
                <button type="button" class="edit-mode-cancel-btn" id="cancelQuoteBtn" title="Remove quote (Esc)">×</button>
            `;
            const cancelBtn = banner.querySelector('#cancelQuoteBtn');
            if (cancelBtn) {
                cancelBtn.addEventListener('click', () => clearQuotedMessage());
            }
        }
    }

    function clearQuotedMessage() {
        state.quotedMessage = null;
        updateQuoteBanner();
    }

    function quoteMessageCard(card, senderFallback = 'message') {
        if (!card) return;
        // Prefer currently highlighted text inside this card if user selected a snippet
        let quotedText = '';
        const sel = window.getSelection ? window.getSelection() : null;
        if (sel && sel.rangeCount > 0) {
            const selectedStr = sel.toString().trim();
            if (selectedStr && card.contains(sel.anchorNode)) {
                quotedText = selectedStr;
            }
        }
        if (!quotedText) {
            quotedText = (card.dataset.rawContent || card.querySelector('.event-message')?.textContent || '').trim();
        }
        if (!quotedText) return;

        const sender = card.querySelector('.event-sender')?.textContent?.trim() || senderFallback;
        state.quotedMessage = { sender, text: quotedText };
        updateQuoteBanner();
        if (els.chatInput) {
            els.chatInput.focus();
        }
    }

    function formatQuotedPrefix(quoted) {
        if (!quoted || !quoted.text) return '';
        const trimmed = quoted.text.trim();
        // Cap extremely long quotes at 1200 chars to keep prompts clean
        const clipped = trimmed.length > 1200 ? trimmed.slice(0, 1200) + '…' : trimmed;
        const lines = clipped.split('\n').map(l => `> ${l}`).join('\n');
        return `> **${quoted.sender}:**\n${lines}\n\n`;
    }

    // Floating Antigravity-style selection popup ("Quote Ctrl+L | Copy")
    let selectionQuotePopupEl = null;
    let pendingSelectionQuote = null;

    function hideSelectionQuotePopup() {
        if (selectionQuotePopupEl) {
            selectionQuotePopupEl.style.display = 'none';
        }
        pendingSelectionQuote = null;
    }

    function getActiveCardSelection() {
        const sel = window.getSelection ? window.getSelection() : null;
        if (!sel || sel.isCollapsed || sel.rangeCount === 0) return null;
        const text = sel.toString().trim();
        if (!text) return null;

        const anchorEl = sel.anchorNode?.nodeType === 3 ? sel.anchorNode.parentElement : sel.anchorNode;
        const focusEl = sel.focusNode?.nodeType === 3 ? sel.focusNode.parentElement : sel.focusNode;
        const card = anchorEl?.closest?.('.event-card') || focusEl?.closest?.('.event-card');
        if (!card) return null;

        // Ignore selections inside inputs/textareas or message-actions buttons
        if (anchorEl?.closest?.('input, textarea, .message-actions')) return null;

        const sender = card.querySelector('.event-sender')?.textContent?.trim() || 'message';
        const rect = sel.getRangeAt(0).getBoundingClientRect();
        if (!rect || (rect.width === 0 && rect.height === 0)) return null;
        return { card, sender, text, rect };
    }

    function applySelectionQuote(info) {
        const target = info || pendingSelectionQuote || getActiveCardSelection();
        if (!target || !target.text) return false;
        state.quotedMessage = { sender: target.sender, text: target.text };
        updateQuoteBanner();
        hideSelectionQuotePopup();
        try {
            window.getSelection()?.removeAllRanges();
        } catch (_) {}
        if (els.chatInput) {
            els.chatInput.focus();
        }
        return true;
    }

    function initSelectionQuotePopup() {
        if (selectionQuotePopupEl) return;
        const popup = document.createElement('div');
        popup.id = 'selectionQuotePopup';
        popup.className = 'selection-quote-popup';
        popup.style.display = 'none';
        popup.innerHTML = `
            <button type="button" class="selection-quote-btn" data-action="quote">
                <span>Quote</span>
                <kbd>Ctrl+L</kbd>
            </button>
            <span class="selection-quote-sep"></span>
            <button type="button" class="selection-quote-btn" data-action="copy">
                <span>Copy</span>
            </button>
        `;
        document.body.appendChild(popup);
        selectionQuotePopupEl = popup;

        // Use mousedown + preventDefault so clicking doesn't collapse the selection first
        popup.addEventListener('mousedown', (e) => {
            e.preventDefault();
            e.stopPropagation();
            const btn = e.target.closest('[data-action]');
            if (!btn) return;
            const action = btn.dataset.action;
            if (action === 'quote') {
                applySelectionQuote();
            } else if (action === 'copy' && pendingSelectionQuote?.text) {
                navigator.clipboard?.writeText(pendingSelectionQuote.text).catch(() => {});
                showToast('Copied selection', 'info');
                hideSelectionQuotePopup();
            }
        });

        const refreshPopup = () => {
            const info = getActiveCardSelection();
            if (!info) {
                hideSelectionQuotePopup();
                return;
            }
            pendingSelectionQuote = info;
            popup.style.display = 'inline-flex';
            const popRect = popup.getBoundingClientRect();
            const pad = 8;
            let left = info.rect.left + (info.rect.width / 2) - (popRect.width / 2);
            left = Math.max(pad, Math.min(left, window.innerWidth - popRect.width - pad));
            let top = info.rect.bottom + 8;
            if (top + popRect.height + pad > window.innerHeight) {
                top = Math.max(pad, info.rect.top - popRect.height - 8);
            }
            popup.style.left = `${Math.round(left)}px`;
            popup.style.top = `${Math.round(top)}px`;
        };

        document.addEventListener('mouseup', (e) => {
            if (popup.contains(e.target)) return;
            setTimeout(refreshPopup, 10);
        });
        document.addEventListener('keyup', (e) => {
            if (e.shiftKey && (e.key.startsWith('Arrow') || e.key === 'Home' || e.key === 'End')) {
                refreshPopup();
            }
        });
        document.addEventListener('mousedown', (e) => {
            if (!popup.contains(e.target)) {
                hideSelectionQuotePopup();
            }
        });
        document.addEventListener('scroll', hideSelectionQuotePopup, true);
    }

    function updateEditModeBanner() {
        let banner = document.getElementById('editModeBanner');
        if (!state.editingMessageId) {
            if (banner) banner.remove();
            els.chatMessages.querySelectorAll('.event-card.editing-target').forEach(el => {
                el.classList.remove('editing-target');
            });
            return;
        }
        if (!banner && els.chatInput) {
            const inputArea = els.chatInput.closest('.chat-input-area');
            const inputWrapper = els.chatInput.closest('.input-wrapper');
            if (inputArea && inputWrapper) {
                banner = document.createElement('div');
                banner.id = 'editModeBanner';
                banner.className = 'edit-mode-banner';
                banner.innerHTML = `
                    <span>✎ Editing message — Enter to update &amp; re-run · Esc to cancel</span>
                    <button type="button" class="edit-mode-cancel-btn" id="cancelEditBtn">Cancel</button>
                `;
                inputArea.insertBefore(banner, inputWrapper);
                const cancelBtn = banner.querySelector('#cancelEditBtn');
                if (cancelBtn) {
                    cancelBtn.addEventListener('click', () => cancelEditMessage({ clearInput: true }));
                }
            }
        }
    }

    function cancelEditMessage({ clearInput = false } = {}) {
        state.editingMessageId = null;
        updateEditModeBanner();
        if (clearInput && els.chatInput) {
            els.chatInput.value = '';
            els.chatInput.style.height = 'auto';
            els.chatInput.style.height = '44px';
        }
    }

    async function retryMessage(messageId) {
        if (!messageId) return;
        cancelEditMessage();
        try {
            const res = await apiRequest(`/api/message/${encodeURIComponent(messageId)}/retry`, {
                method: 'POST',
                body: {}
            });
            if (res && Array.isArray(res.messages)) {
                renderPersistedMessages(res.messages);
            }
            showToast('Message retried', 'success');
        } catch (err) {
            showToast(`Retry failed: ${err.message}`, 'error');
        }
    }

    function editMessage(messageId) {
        const card = els.chatMessages.querySelector(`.event-card.user[data-message-id="${messageId}"]`);
        if (!card) return;
        const content = card.dataset.rawContent || card.querySelector('.event-message')?.textContent || '';
        if (!content) return;

        // Clear any previous edit highlight and mark this card as the active edit target
        els.chatMessages.querySelectorAll('.event-card.editing-target').forEach(el => {
            el.classList.remove('editing-target');
        });
        state.editingMessageId = messageId;
        card.classList.add('editing-target');
        updateEditModeBanner();

        els.chatInput.value = content;
        els.chatInput.focus();
        els.chatInput.selectionStart = els.chatInput.selectionEnd = content.length;
        // Auto-resize
        els.chatInput.style.height = 'auto';
        els.chatInput.style.height = Math.min(els.chatInput.scrollHeight, 200) + 'px';
    }

    // ==========================================
    // WAVE 1B: SCRATCHPAD TABS
    // ==========================================

    function openScratchpad(tab = 'scratchpad') {
        state.scratchpadOpen = true;
        state.scratchpadActiveTab = tab;
        if (els.scratchpadOverlay) {
            els.scratchpadOverlay.classList.add('visible');
            els.scratchpadOverlay.hidden = false;
        }
        if (els.scratchpadPanel) {
            els.scratchpadPanel.classList.add('open');
        }
        if (els.scratchpadToggleBtn) {
            els.scratchpadToggleBtn.classList.add('active');
        }
        switchScratchpadTab(tab);
        if (tab === 'scratchpad' && els.scratchpadTextarea) {
            els.scratchpadTextarea.value = state.scratchpadContent;
            els.scratchpadTextarea.focus();
        } else if (tab === 'memory' && els.memoryTextarea) {
            els.memoryTextarea.value = state.memoryContent;
            els.memoryTextarea.focus();
        }
    }

    function closeScratchpad() {
        state.scratchpadOpen = false;
        if (els.scratchpadOverlay) {
            els.scratchpadOverlay.classList.remove('visible');
            els.scratchpadOverlay.hidden = true;
        }
        if (els.scratchpadPanel) {
            els.scratchpadPanel.classList.remove('open');
        }
        if (els.scratchpadToggleBtn) {
            els.scratchpadToggleBtn.classList.remove('active');
        }
    }

    function switchScratchpadTab(tab) {
        state.scratchpadActiveTab = tab;
        document.querySelectorAll('.scratchpad-tab').forEach(t => {
            const active = t.dataset.tab === tab;
            t.classList.toggle('active', active);
            t.setAttribute('aria-selected', active);
        });
        document.querySelectorAll('.scratchpad-tabpanel').forEach(p => {
            p.hidden = p.id !== `${tab}-tabpanel`;
        });
        if (els.scratchpadSaveBtn) {
            els.scratchpadSaveBtn.hidden = tab === 'skills';
        }
        // P2A: Show/hide preview toggle for scratchpad tab only
        if (els.scratchpadModeToggleBtn) {
            els.scratchpadModeToggleBtn.hidden = tab !== 'scratchpad';
        }
        if (els.approvePlanBtn) {
            els.approvePlanBtn.hidden = tab !== 'scratchpad';
        }
        if (tab === 'skills') {
            loadSkills();
        }
        // Reset preview mode when switching tabs
        if (tab !== 'scratchpad') {
            state.scratchpadPreviewMode = false;
            if (els.scratchpadTextarea) els.scratchpadTextarea.hidden = false;
            if (els.scratchpadPreview) els.scratchpadPreview.hidden = true;
            if (els.scratchpadModeLabel) els.scratchpadModeLabel.textContent = 'Preview';
        }
    }

    async function loadSkills() {
        try {
            const data = await apiRequest('/api/skills');
            state.skills = Array.isArray(data.skills) ? data.skills : [];
            state.activeSkills = Array.isArray(data.active_skills) ? data.active_skills : [];
            renderSkillsList();
        } catch (err) {
            console.warn('[HarnessMesh] Failed to load skills:', err);
            if (els.skillsList) {
                els.skillsList.innerHTML = '<div class="skills-empty">Failed to load skills.</div>';
            }
        }
    }

    function renderSkillsList() {
        if (!els.skillsList) return;
        if (!state.skills.length) {
            els.skillsList.innerHTML = '<div class="skills-empty">No skills found in .harness/skills, .agents/skills, or ~/.gemini/config/skills.</div>';
            return;
        }
        const activeSet = new Set(state.activeSkills || []);
        els.skillsList.innerHTML = '';
        state.skills.forEach(skill => {
            const isEnabled = activeSet.has(skill.name);
            const item = document.createElement('div');
            item.className = `skill-item${isEnabled ? ' active' : ''}`;
            item.innerHTML = `
                <div class="skill-item-info">
                    <div class="skill-item-header">
                        <span class="skill-item-name">${escapeHtml(skill.name)}</span>
                        <span class="skill-source-badge ${escapeHtml(skill.source || '')}">${escapeHtml(skill.source || 'skill')}</span>
                    </div>
                    <div class="skill-item-desc" title="${escapeHtml(skill.description || '')}">${escapeHtml(skill.description || 'No description')}</div>
                </div>
                <button type="button" class="skill-toggle-btn${isEnabled ? ' active' : ''}">${isEnabled ? 'ON' : 'OFF'}</button>
            `;
            item.querySelector('.skill-toggle-btn').addEventListener('click', () => {
                toggleSkill(skill.name, !isEnabled);
            });
            els.skillsList.appendChild(item);
        });
    }

    async function toggleSkill(name, enabled = null) {
        try {
            const body = enabled === null ? { name } : { name, enabled };
            const data = await apiRequest('/api/skills/toggle', { method: 'POST', body });
            state.activeSkills = Array.isArray(data.active_skills) ? data.active_skills : [];
            renderSkillsList();
            const isNowActive = state.activeSkills.includes(name);
            showToast(`${isNowActive ? 'Activated' : 'Deactivated'} skill: ${name}`, isNowActive ? 'success' : 'info');
        } catch (err) {
            showToast(`Skill toggle failed: ${err.message}`, 'error');
        }
    }

    async function saveScratchpad() {
        const tab = state.scratchpadActiveTab;
        if (tab === 'scratchpad') {
            const content = els.scratchpadTextarea?.value || '';
            try {
                await apiRequest('/api/task/scratchpad', { method: 'PUT', body: { content } });
                state.scratchpadContent = content;
                showToast('Scratchpad saved', 'success');
                closeScratchpad();
            } catch (err) {
                showToast(`Save failed: ${err.message}`, 'error');
            }
        } else if (tab === 'memory') {
            const content = els.memoryTextarea?.value || '';
            try {
                await apiRequest('/api/workspace/memory', { method: 'PUT', body: { content } });
                state.memoryContent = content;
                showToast('Project Rules saved', 'success');
                closeScratchpad();
            } catch (err) {
                showToast(`Save failed: ${err.message}`, 'error');
            }
        }
    }

    // ==========================================
    // P2A: SCRATCHPAD PREVIEW MODE TOGGLE
    // ==========================================
    function toggleScratchpadPreviewMode() {
        state.scratchpadPreviewMode = !state.scratchpadPreviewMode;
        const isPreview = state.scratchpadPreviewMode;
        
        if (els.scratchpadModeLabel) {
            els.scratchpadModeLabel.textContent = isPreview ? 'Edit' : 'Preview';
        }
        if (els.scratchpadTextarea) {
            els.scratchpadTextarea.hidden = isPreview;
        }
        if (els.scratchpadPreview) {
            els.scratchpadPreview.hidden = !isPreview;
            if (isPreview) {
                renderScratchpadPreview();
            }
        }
    }

    function renderScratchpadPreview() {
        if (!els.scratchpadPreview || !els.scratchpadTextarea) return;
        const content = els.scratchpadTextarea.value || '';
        if (window.HarnessMarkdown && window.HarnessMarkdown.render) {
            els.scratchpadPreview.innerHTML = window.HarnessMarkdown.render(content);
            // Initialize mermaid toggle buttons
            els.scratchpadPreview.querySelectorAll('.mermaid-toggle-source').forEach(btn => {
                btn.addEventListener('click', (e) => {
                    const targetId = btn.dataset.target;
                    const target = document.getElementById(targetId);
                    if (target) {
                        target.hidden = !target.hidden;
                        btn.querySelector('span').textContent = target.hidden ? 'View Source' : 'Hide Source';
                    }
                });
            });
        } else {
            els.scratchpadPreview.textContent = content;
        }
    }

    // ==========================================
    // P2A: APPROVE PLAN & EXECUTE
    // ==========================================
    async function handleApprovePlan() {
        if (!state.activeTask) return showToast('No active session', 'warning');
        
        const content = els.scratchpadTextarea?.value?.trim() || state.scratchpadContent;
        if (!content) return showToast('Scratchpad is empty', 'warning');

        // Determine target agent (first assigned agent)
        let targetAgent = state.activeTask.assigned_agents?.[0];
        if (!targetAgent) {
            // Try to get from agents list
            targetAgent = state.agents?.[0]?.id;
        }
        if (!targetAgent) return showToast('No target agent available', 'error');

        setDisabled(els.approvePlanBtn, true);
        const originalText = els.approvePlanBtn.innerHTML;
        els.approvePlanBtn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="animation: spin 1s linear infinite;"><circle cx="12" cy="12" r="10" stroke-opacity="0.25"></circle><path d="M12 2a10 10 0 0 1 10 10" stroke-opacity="1"></path></svg><span>Approving…</span>';

        try {
            const response = await apiRequest('/api/task/approve-plan', {
                method: 'POST',
                body: { agent_id: targetAgent, plan_content: content }
            });
            showToast(`Plan approved & dispatched to @${response.agent_id}`, 'success');
            closeScratchpad();
        } catch (err) {
            showToast(`Approve failed: ${err.message}`, 'error');
        } finally {
            setDisabled(els.approvePlanBtn, false);
            els.approvePlanBtn.innerHTML = originalText;
        }
    }

    // ==========================================
    // P2A: FORK SESSION
    // ==========================================
    async function handleForkSession() {
        if (!state.activeTask) return showToast('No active session', 'warning');

        setDisabled(els.forkSessionBtn, true);
        const originalText = els.forkSessionBtn.textContent;
        els.forkSessionBtn.textContent = 'Forking…';

        try {
            const response = await apiRequest(`/api/tasks/${state.activeTask.id}/fork`, {
                method: 'POST',
                body: { title: `Fork: ${state.activeTask.title}` }
            });
            showToast('Session forked successfully', 'success');
            // The state broadcast will handle switching to the new task
        } catch (err) {
            showToast(`Fork failed: ${err.message}`, 'error');
        } finally {
            setDisabled(els.forkSessionBtn, false);
            els.forkSessionBtn.textContent = originalText;
        }
    }

    // ==========================================
    // P2A: REWIND MESSAGE (add to user message cards)
    // ==========================================
    async function handleRewindMessage(messageId) {
        if (!state.activeTask) return showToast('No active session', 'warning');
        if (!confirm('Rewind conversation to this message? This will delete all messages after it.')) return;

        try {
            const response = await apiRequest(`/api/tasks/${state.activeTask.id}/rewind-turn`, {
                method: 'POST',
                body: { message_id: messageId }
            });
            showToast(`Rewound: ${response.deleted_messages} message(s) deleted`, 'success');
            await handleSelectTask(state.activeTask.id);
        } catch (err) {
            showToast(`Rewind failed: ${err.message}`, 'error');
        }
    }

    async function loadMemory() {
        try {
            const data = await apiRequest('/api/workspace/memory');
            state.memoryContent = data.content || '';
            if (els.memoryTextarea) els.memoryTextarea.value = state.memoryContent;
        } catch (err) {
            console.warn('[HarnessMesh] Failed to load memory:', err);
        }
    }

    // ==========================================
    // SPLITTER & LAYOUT PERSISTENCE
    // ==========================================
    const LAYOUT_DEFAULTS = {
        sidebarWidth: 290,
        drawerWidth: 420,
        sidebarCollapsed: false,
        drawerCollapsed: false
    };

    function loadLayoutState() {
        try {
            const saved = localStorage.getItem('harness_layout');
            if (saved) {
                return { ...LAYOUT_DEFAULTS, ...JSON.parse(saved) };
            }
        } catch (e) {
            console.warn('[HarnessMesh] Failed to load layout state:', e);
        }
        return LAYOUT_DEFAULTS;
    }

    function saveLayoutState(layout) {
        try {
            localStorage.setItem('harness_layout', JSON.stringify(layout));
        } catch (e) {
            console.warn('[HarnessMesh] Failed to save layout state:', e);
        }
    }

    function applyLayoutState(layout) {
        // Apply sidebar width
        if (layout.sidebarWidth) {
            document.documentElement.style.setProperty('--sidebar-width', `${Math.max(180, Math.min(460, layout.sidebarWidth))}px`);
        }
        // Apply drawer width
        if (layout.drawerWidth) {
            document.documentElement.style.setProperty('--drawer-width', `${Math.max(240, Math.min(680, layout.drawerWidth))}px`);
        }
        // Apply collapsed states
        if (els.sidebar) {
            els.sidebar.classList.toggle('collapsed', layout.sidebarCollapsed);
        }
        if (els.diffDrawer) {
            els.diffDrawer.classList.toggle('collapsed', layout.drawerCollapsed);
        }
        if (els.toggleSidebarBtn) {
            els.toggleSidebarBtn.classList.toggle('active', layout.sidebarCollapsed);
        }
        if (els.toggleDiffBtn && els.diffDrawer) {
            // .active only when the diff drawer is actually open/expanded (NOT collapsed)
            const mobile = window.innerWidth <= 900;
            const open = mobile ? els.diffDrawer.classList.contains('open') : true;
            els.toggleDiffBtn.classList.toggle('active', !layout.drawerCollapsed && open);
        }
    }

    function initSplitters() {
        const layout = loadLayoutState();
        applyLayoutState(layout);

        // Splitter drag state
        let draggingSplitter = null;
        let startX = 0;
        let startSidebarWidth = 0;
        let startDrawerWidth = 0;

        function onMouseMove(e) {
            if (!draggingSplitter) return;
            if (e.buttons === 0) {
                onMouseUp();
                return;
            }
            e.preventDefault();

            const deltaX = e.clientX - startX;

            if (draggingSplitter === 'left') {
                // Resize sidebar
                const newWidth = Math.max(180, Math.min(460, startSidebarWidth + deltaX));
                document.documentElement.style.setProperty('--sidebar-width', `${newWidth}px`);
                layout.sidebarWidth = newWidth;
            } else if (draggingSplitter === 'right') {
                // Resize drawer (dragging left increases drawer width)
                const newWidth = Math.max(240, Math.min(680, startDrawerWidth - deltaX));
                document.documentElement.style.setProperty('--drawer-width', `${newWidth}px`);
                layout.drawerWidth = newWidth;
            }
        }

        function onMouseUp() {
            if (!draggingSplitter) return;
            if (els.splitterLeft) els.splitterLeft.classList.remove('dragging');
            if (els.splitterRight) els.splitterRight.classList.remove('dragging');
            saveLayoutState(layout);
            draggingSplitter = null;
            window.removeEventListener('mousemove', onMouseMove);
            window.removeEventListener('mouseup', onMouseUp);
            window.removeEventListener('blur', onMouseUp);
            document.body.style.cursor = '';
            document.body.style.userSelect = '';
        }

        // Left splitter (sidebar ↔ center)
        if (els.splitterLeft) {
            els.splitterLeft.addEventListener('mousedown', (e) => {
                if (e.button !== 0) return; // Only left click
                if (els.sidebar?.classList.contains('collapsed')) return;
                draggingSplitter = 'left';
                els.splitterLeft.classList.add('dragging');
                startX = e.clientX;
                const sidebarStyle = getComputedStyle(document.documentElement);
                startSidebarWidth = parseFloat(sidebarStyle.getPropertyValue('--sidebar-width')) || 290;
                window.addEventListener('mousemove', onMouseMove);
                window.addEventListener('mouseup', onMouseUp);
                window.addEventListener('blur', onMouseUp);
                document.body.style.cursor = 'col-resize';
                document.body.style.userSelect = 'none';
                e.preventDefault();
            });

            // Keyboard support for splitter
            els.splitterLeft.addEventListener('keydown', (e) => {
                if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
                    e.preventDefault();
                    const step = e.shiftKey ? 40 : 10;
                    const delta = e.key === 'ArrowRight' ? step : -step;
                    const currentWidth = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--sidebar-width')) || 290;
                    const newWidth = Math.max(180, Math.min(460, currentWidth + delta));
                    document.documentElement.style.setProperty('--sidebar-width', `${newWidth}px`);
                    layout.sidebarWidth = newWidth;
                    saveLayoutState(layout);
                }
            });
        }

        // Right splitter (center ↔ drawer)
        if (els.splitterRight) {
            els.splitterRight.addEventListener('mousedown', (e) => {
                if (e.button !== 0) return; // Only left click
                if (els.diffDrawer?.classList.contains('collapsed')) return;
                draggingSplitter = 'right';
                els.splitterRight.classList.add('dragging');
                startX = e.clientX;
                const drawerStyle = getComputedStyle(document.documentElement);
                startDrawerWidth = parseFloat(drawerStyle.getPropertyValue('--drawer-width')) || 420;
                window.addEventListener('mousemove', onMouseMove);
                window.addEventListener('mouseup', onMouseUp);
                window.addEventListener('blur', onMouseUp);
                document.body.style.cursor = 'col-resize';
                document.body.style.userSelect = 'none';
                e.preventDefault();
            });

            // Keyboard support for splitter
            els.splitterRight.addEventListener('keydown', (e) => {
                if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
                    e.preventDefault();
                    const step = e.shiftKey ? 40 : 10;
                    const delta = e.key === 'ArrowLeft' ? step : -step; // Opposite direction for right splitter
                    const currentWidth = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--drawer-width')) || 420;
                    const newWidth = Math.max(240, Math.min(680, currentWidth + delta));
                    document.documentElement.style.setProperty('--drawer-width', `${newWidth}px`);
                    layout.drawerWidth = newWidth;
                    saveLayoutState(layout);
                }
            });
        }

        // Toggle sidebar collapse
        if (els.toggleSidebarBtn && els.sidebar) {
            els.toggleSidebarBtn.addEventListener('click', () => {
                const collapsed = !els.sidebar.classList.contains('collapsed');
                els.sidebar.classList.toggle('collapsed', collapsed);
                els.toggleSidebarBtn.classList.toggle('active', collapsed);
                layout.sidebarCollapsed = collapsed;
                saveLayoutState(layout);
            });
        }

        // Toggle drawer collapse from titlebar button
        if (els.toggleDiffBtn && els.diffDrawer) {
            els.toggleDiffBtn.addEventListener('click', () => {
                const collapsed = !els.diffDrawer.classList.contains('collapsed');
                els.diffDrawer.classList.toggle('collapsed', collapsed);
                if (!collapsed) els.diffDrawer.classList.add('open');
                // .active only when the diff drawer is open/expanded (not collapsed)
                els.toggleDiffBtn.classList.toggle('active', !collapsed);
                layout.drawerCollapsed = collapsed;
                saveLayoutState(layout);
            });
        }

        // Handle the close drawer (×) button on both desktop (collapse) and mobile (overlay)
        if (els.closeDrawerBtn && els.diffDrawer) {
            els.closeDrawerBtn.addEventListener('click', () => {
                els.diffDrawer.classList.remove('open');
                els.diffDrawer.classList.add('collapsed');
                if (els.toggleDiffBtn) {
                    els.toggleDiffBtn.classList.remove('active');
                }
                if (els.drawerOverlay) {
                    els.drawerOverlay.hidden = true;
                    els.drawerOverlay.classList.remove('visible');
                }
                layout.drawerCollapsed = true;
                saveLayoutState(layout);
            });
        }

        if (els.drawerOverlay && els.diffDrawer) {
            els.drawerOverlay.addEventListener('click', () => {
                els.diffDrawer.classList.remove('open');
                els.drawerOverlay.hidden = true;
                els.drawerOverlay.classList.remove('visible');
            });
        }

        // Keyboard shortcuts
        document.addEventListener('keydown', (e) => {
            if (e.ctrlKey && e.key === 'b') {
                e.preventDefault();
                if (els.toggleSidebarBtn) els.toggleSidebarBtn.click();
            }
            if (e.ctrlKey && e.key === 'd') {
                e.preventDefault();
                if (els.toggleDiffBtn) els.toggleDiffBtn.click();
            }
            if (e.key === 'Escape' && els.diffDrawer?.classList.contains('open')) {
                if (els.closeDrawerBtn) els.closeDrawerBtn.click();
            }
        });
    }

    // ==========================================
    // WEBSOCKET HANDLING
    // ==========================================
    function connectWebSocket() {
        if (state.ws && (state.ws.readyState === WebSocket.OPEN || state.ws.readyState === WebSocket.CONNECTING)) {
            return;
        }

        console.log('[HarnessMesh] Connecting to WebSocket...');
        state.wsStatus = 'connecting';
        setWsStatus('connecting');
        state.ws = new WebSocket(withWsAuthToken(CONFIG.wsUrl));

        state.ws.onopen = () => {
            console.log('[HarnessMesh] WebSocket connected');
            state.isConnected = true;
            state.wsStatus = 'open';
            state.wsReconnectAttempts = 0;
            setWsStatus('open');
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
            state.wsStatus = 'closed';
            setWsStatus('closed');
            scheduleReconnect();
        };

        state.ws.onerror = (err) => {
            console.error('[HarnessMesh] WebSocket error:', err);
            state.wsStatus = 'error';
            setWsStatus('error');
        };
    }

    function scheduleReconnect() {
        if (state.wsReconnectAttempts >= 10) {
            console.error('[HarnessMesh] Max reconnection attempts reached');
            state.wsStatus = 'closed';
            setWsStatus('closed');
            return;
        }
        const delay = Math.min(1000 * Math.pow(1.5, state.wsReconnectAttempts), 30000);
        state.wsReconnectAttempts++;
        state.wsStatus = 'reconnecting';
        setWsStatus('reconnecting', ` #${state.wsReconnectAttempts}`);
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
        if (type === 'goal_update') {
            handleGoalUpdate(payload);
            try { handleNotificationEvent('goal_update', payload); } catch (e) { /* ignore */ }
            return;
        }
        if (type === 'event' && payload) {
            handleAgentEvent(payload);
            return;
        }
        // Raw AgentEvent broadcast from FastAPI (_broadcast_event)
        if (type) {
            // Raw approval_required / guardrail_triggered envelopes skip the active-task filter above.
            if ((type === 'approval_required' || type === 'guardrail_triggered' || type === 'goal_update') &&
                message.task_id && state.activeTask?.id && message.task_id !== state.activeTask.id) {
                return;
            }
            if (type === 'approval_required' && message.payload) {
                // Raw envelopes: route through the approval handler so cards + notifications fire.
                handleApprovalEvent(message);
                return;
            }
            if (type === 'guardrail_triggered' && message.payload && !message.agent_id) {
                message.agent_id = message.payload.agent_id || 'system';
            }
            handleAgentEvent(message);
        }
    }

    // ==========================================
    // APPROVAL HANDLING
    // ==========================================
    function handleApprovalEvent(event) {
        const payload = event.payload || {};
        const requestId = payload.id;
        const resolved = payload.resolved === true;
        const actionType = payload.action_type; // 'approval_resolved'

        if (resolved || actionType === 'approval_resolved') {
            // Approval was resolved (approved or rejected)
            const approval = state.pendingApprovals.get(requestId);
            if (approval) {
                approval.resolved = true;
                approval.approved = payload.approved === true;
                renderApprovalCardUpdate(requestId, approval);
            }
            state.pendingApprovals.delete(requestId);
            try {
                handleNotificationEvent('approval_resolved', payload, { pendingCount: state.pendingApprovals.size });
                setTrayBadge(state.pendingApprovals.size);
            } catch (e) { /* ignore */ }
        } else {
            // New approval request
            const approval = {
                id: requestId,
                task_id: payload.task_id,
                agent_id: payload.agent_id,
                action: payload.action,
                details: payload.details || {},
                created_at: payload.created_at,
                approved: null,
                resolved: false
            };
            state.pendingApprovals.set(requestId, approval);
            renderApprovalCard(approval);
            try {
                handleNotificationEvent('approval_required', { ...payload, ...approval }, { pendingCount: state.pendingApprovals.size });
                setTrayBadge(state.pendingApprovals.size);
            } catch (e) { /* ignore */ }
        }
    }

    function renderApprovalCard(approval) {
        const welcome = els.chatMessages.querySelector('.welcome-message');
        if (welcome) welcome.remove();

        const card = document.createElement('div');
        card.className = 'event-card approval';
        card.dataset.approvalId = approval.id;

        const agent = state.agents.find(a => a.id === approval.agent_id);
        const agentName = agent?.name || approval.agent_id;
        const timestamp = approval.created_at ? new Date(approval.created_at) : new Date();

        const details = approval.details || {};
        const reason = details.reason || 'Action requires approval';
        const triggeredGuardrails = details.triggered_guardrails || [];
        const alwaysAllow = extractAlwaysAllowInfo(approval, details);

        card.innerHTML = `
            ${renderAgentAvatarHtml(agent || approval.agent_id, agentName)}
            <div class="event-content">
                <div class="event-header">
                    <span class="event-sender">${escapeHtml(agentName)}</span>
                    <span class="event-time">${formatTime(timestamp)}</span>
                    <span class="event-type-badge">Approval Required</span>
                </div>
                <div class="event-message harness-markdown">${formatRichText(approval.action)}</div>
                <div class="approval-details">
                    <div class="approval-detail-row">
                        <span class="approval-detail-label">Reason:</span>
                        <span class="approval-detail-value">${escapeHtml(reason)}</span>
                    </div>
                    ${triggeredGuardrails.length > 0 ? `
                    <div class="approval-detail-row">
                        <span class="approval-detail-label">Guardrails:</span>
                        <span class="approval-detail-value">${escapeHtml(triggeredGuardrails.join(', '))}</span>
                    </div>
                    ` : ''}
                    ${details.suggested_extra_hops ? `
                    <div class="approval-detail-row">
                        <span class="approval-detail-label">Extra Hops:</span>
                        <span class="approval-detail-value">${escapeHtml(String(Number(details.suggested_extra_hops) || 0))}</span>
                    </div>
                    ` : ''}
                </div>
                <div class="approval-actions">
                    <button class="btn btn-primary btn-sm approve-btn" data-request-id="${escapeHtml(approval.id)}">Approve</button>
                    ${alwaysAllow ? `<button class="btn btn-secondary btn-sm always-allow-btn" data-request-id="${escapeHtml(approval.id)}" data-always-tool="${escapeHtml(alwaysAllow.tool)}" data-always-path="${escapeHtml(alwaysAllow.pathPattern)}" title="Allow ${escapeHtml(alwaysAllow.tool)} for ${escapeHtml(alwaysAllow.pathPattern)} without asking again">Always Allow (tool + path)</button>` : ''}
                    <button class="btn btn-danger btn-sm reject-btn" data-request-id="${escapeHtml(approval.id)}">Reject</button>
                </div>
            </div>
        `;

        tagStreamCard(card, approval.agent_id || 'system');
        markAgentUnread(approval.agent_id);
        els.chatMessages.appendChild(card);
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
        syncSplitPanesIfOpen();

        // Attach event listeners
        card.querySelector('.approve-btn').addEventListener('click', (e) => {
            handleApprovalAction(approval.id, true);
        });
        card.querySelector('.reject-btn').addEventListener('click', (e) => {
            handleApprovalAction(approval.id, false);
        });
        const alwaysBtn = card.querySelector('.always-allow-btn');
        if (alwaysBtn) {
            alwaysBtn.addEventListener('click', () => handleAlwaysAllow(approval, alwaysBtn));
        }
    }

    // ==========================================
    // PHASE B: ALWAYS ALLOW (tool + path) VIA HOOKS
    // ==========================================
    function normalizeApprovalPath(path) {
        if (!path) return '';
        return String(path).replace(/\\/g, '/').replace(/^\.\//, '');
    }

    /**
     * Derive { tool, pathPattern } for the "Always Allow (tool + path)" hook rule
     * from whatever shape the approval payload carries.
     */
    function extractAlwaysAllowInfo(approval, details) {
        const d = details || {};
        const tool = details.tool || details.tool_name || d.action_type
            || approval.tool || approval.tool_name || '';
        if (!tool) return null;
        const rawPath = details.path || details.file_path || details.filePath
            || details.target_path || d.target || details.workdir || '';
        const pathPattern = rawPath ? normalizeApprovalPath(rawPath) : '*';
        return { tool: String(tool), pathPattern };
    }

    async function handleAlwaysAllow(approval, button) {
        const info = extractAlwaysAllowInfo(approval, approval.details || {});
        if (!info) return showToast('Cannot determine tool for this approval', 'warning');
        if (button) {
            button.disabled = true;
            button.textContent = 'Saving…';
        }
        try {
            await apiRequest('/api/hooks/always-allow', {
                method: 'POST',
                body: { tool: info.tool, path_pattern: info.pathPattern }
            });
            showToast(`Always allowing ${info.tool} (${info.pathPattern})`, 'success');
            // Approve the pending request now that the hook will cover it
            await handleApprovalAction(approval.id, true);
            if (approval.details) approval.details.always_allowed = true;
        } catch (err) {
            console.error('[HarnessMesh] Always-allow failed:', err);
            showToast(`Always Allow failed: ${err.message}`, 'error');
            if (button) {
                button.disabled = false;
                button.textContent = 'Always Allow (tool + path)';
            }
        }
    }

    function renderApprovalCardUpdate(requestId, approval) {
        const card = els.chatMessages.querySelector(`.event-card.approval[data-approval-id="${requestId}"]`);
        if (!card) return;

        if (approval.approved) {
            card.classList.add('resolved');
            card.classList.remove('rejected');
            const badge = card.querySelector('.event-type-badge');
            if (badge) badge.textContent = 'Approved';
        } else {
            card.classList.add('rejected');
            card.classList.remove('resolved');
            const badge = card.querySelector('.event-type-badge');
            if (badge) badge.textContent = 'Rejected';
        }

        // Remove action buttons
        const actions = card.querySelector('.approval-actions');
        if (actions) actions.remove();
        syncSplitPanesIfOpen();
    }

    async function handleApprovalAction(requestId, approved) {
        try {
            const endpoint = approved ? `/api/approvals/${requestId}/approve` : `/api/approvals/${requestId}/reject`;
            await apiRequest(endpoint, { method: 'POST' });
            // The WebSocket will broadcast the resolution, which will update the card
        } catch (err) {
            console.error('[HarnessMesh] Approval action failed:', err);
            alert(`Failed to ${approved ? 'approve' : 'reject'}: ${err.message}`);
        }
    }

    async function loadBudgetRecommendations() {
        if (!window.__HARNESSMESH_REC_DISABLED__) {
            try {
                const data = await apiRequest('/api/budget/recommendations', { method: 'GET' });
                state.budgetRecommendations = data || null;
            } catch (err) {
                // Endpoint may not exist yet — keep UI clean without rec tooltips.
                console.debug('[HarnessMesh] Budget recommendations unavailable:', err.message || err);
                state.budgetRecommendations = null;
            }
        }
        attachModelRecTooltips();
    }

    /**
     * Normalize the budget recommendation payload into a tooltip view-model.
     *
     * Canonical GET /api/budget/recommendations shape:
     *   {
     *     task_id, budget_status: {...},
     *     model_routing: { recommended_model, recommended_agent, tier, reason,
     *                      estimated_cost_per_1k_tokens, budget_pressure, complexity_classification },
     *     tooltip: "multi-line rationale string"
     *   }
     * Legacy shapes (recommendation / recommended / suggestion) are still tolerated.
     */
    function getModelRecommendation() {
        const raw = state.budgetRecommendations;
        if (!raw || typeof raw !== 'object') return null;
        const routing = raw.model_routing && typeof raw.model_routing === 'object' ? raw.model_routing : null;
        const rec = routing || raw.recommendation || raw.recommended || raw.suggestion || raw;
        if (!rec || typeof rec !== 'object') return null;
        const model = rec.recommended_model || rec.model || rec.model_id
            || raw.recommended_model || raw.model || '';
        const tooltipText = typeof raw.tooltip === 'string' ? raw.tooltip.trim() : '';
        const budgetStatus = raw.budget_status && typeof raw.budget_status === 'object' ? raw.budget_status : null;
        if (!model && !tooltipText) return null;
        const reason = rec.reason || rec.rationale || rec.explanation
            || raw.reason || (tooltipText ? tooltipText.split('\n')[0] : '')
            || 'Recommended for the current budget.';
        return {
            model: model ? String(model) : 'Auto routing',
            reason: String(reason),
            tooltip: tooltipText,
            agent: rec.recommended_agent || raw.recommended_agent || '',
            tier: rec.tier || raw.tier || '',
            complexity: rec.complexity_classification || '',
            budgetPressure: rec.budget_pressure === true,
            costPer1k: rec.estimated_cost_per_1k_tokens ?? rec.estimated_cost_per_1k ?? null,
            inputTokens: rec.input_tokens ?? raw.input_tokens ?? budgetStatus?.input_tokens,
            outputTokens: rec.output_tokens ?? raw.output_tokens ?? budgetStatus?.output_tokens,
            estimatedCostUsd: rec.estimated_cost_usd ?? rec.cost_usd ?? raw.estimated_cost_usd ?? budgetStatus?.estimated_cost_usd,
            remainingUsd: raw.remaining_budget_usd ?? rec.remaining_budget_usd
                ?? (budgetStatus && typeof budgetStatus.max_budget_usd === 'number'
                    ? Math.max(0, budgetStatus.max_budget_usd - (budgetStatus.estimated_cost_usd || 0))
                    : undefined),
            raw
        };
    }

    let modelRecTooltipEl = null;
    let modelRecHideTimer = null;
    let modelRecAnchor = null;

    function ensureModelRecTooltip() {
        if (modelRecTooltipEl) return modelRecTooltipEl;
        modelRecTooltipEl = document.createElement('div');
        modelRecTooltipEl.className = 'model-rec-tooltip';
        modelRecTooltipEl.id = 'modelRecTooltip';
        modelRecTooltipEl.setAttribute('role', 'tooltip');
        document.body.appendChild(modelRecTooltipEl);
        modelRecTooltipEl.addEventListener('mouseenter', () => { if (modelRecHideTimer) clearTimeout(modelRecHideTimer); });
        modelRecTooltipEl.addEventListener('mouseleave', hideModelRecTooltip);
        return modelRecTooltipEl;
    }

    function hideModelRecTooltip() {
        if (!modelRecTooltipEl) return;
        modelRecTooltipEl.classList.remove('visible');
        modelRecAnchor = null;
    }

    function showModelRecTooltip(anchor) {
        const rec = getModelRecommendation();
        if (!rec) {
            showToast('No model routing recommendation available yet', 'info');
            return;
        }
        const tip = ensureModelRecTooltip();
        const metaParts = [];
        if (rec.agent) metaParts.push(`agent ${rec.agent}`);
        if (rec.tier) metaParts.push(`tier ${rec.tier}`);
        if (rec.complexity) metaParts.push(`complexity ${rec.complexity}`);
        if (typeof rec.costPer1k === 'number') metaParts.push(`$${rec.costPer1k.toFixed(6)} / 1K tok`);
        if (typeof rec.inputTokens === 'number' || typeof rec.outputTokens === 'number') {
            metaParts.push(`in ${rec.inputTokens ?? '?'} · out ${rec.outputTokens ?? '?'} tokens`);
        }
        if (typeof rec.estimatedCostUsd === 'number') metaParts.push(`est. $${rec.estimatedCostUsd.toFixed(2)}`);
        if (typeof rec.remainingUsd === 'number') metaParts.push(`remaining $${rec.remainingUsd.toFixed(2)}`);
        const tooltipHtml = rec.tooltip
            ? `<div class="mrt-tooltip-body">${escapeHtml(rec.tooltip).replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>').replace(/\n/g, '<br>')}</div>`
            : `<div class="mrt-reason">${escapeHtml(rec.reason)}</div>`;
        tip.innerHTML = `
            <div class="mrt-title">💡 Model Routing Recommendation</div>
            <div class="mrt-model">${escapeHtml(rec.model)}</div>
            ${tooltipHtml}
            ${metaParts.length ? `<div class="mrt-meta">${escapeHtml(metaParts.join(' · '))}</div>` : ''}
        `;
        tip.classList.add('visible');
        modelRecAnchor = anchor || null;

        // Position near the anchor
        const rect = anchor ? anchor.getBoundingClientRect() : null;
        const tipRect = tip.getBoundingClientRect();
        const margin = 8;
        let top = 12;
        let left = window.innerWidth - tipRect.width - 12;
        if (rect) {
            top = rect.bottom + 6;
            left = Math.max(8, Math.min(window.innerWidth - tipRect.width - 8, rect.left + rect.width / 2 - tipRect.width / 2));
            if (top + tipRect.height > window.innerHeight - 34) {
                top = Math.max(8, rect.top - tipRect.height - 6);
            }
        }
        tip.style.top = `${Math.round(top)}px`;
        tip.style.left = `${Math.round(left)}px`;
        void margin;

        if (modelRecHideTimer) clearTimeout(modelRecHideTimer);
        modelRecHideTimer = setTimeout(hideModelRecTooltip, 5500);
    }

    function initModelRecTooltipGlobal() {
        document.addEventListener('click', (e) => {
            if (!modelRecTooltipEl || !modelRecTooltipEl.classList.contains('visible')) return;
            if (modelRecTooltipEl.contains(e.target)) return;
            if (modelRecAnchor && (modelRecAnchor === e.target || modelRecAnchor.contains?.(e.target))) return;
            hideModelRecTooltip();
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && modelRecTooltipEl?.classList.contains('visible')) hideModelRecTooltip();
        });
    }

    function applyModelRecToSelect(select) {
        if (!select) return;
        const rec = getModelRecommendation();
        const baseTitle = select.dataset.baseTitle || select.title || '';
        if (!select.dataset.baseTitle) select.dataset.baseTitle = baseTitle;

        // Remove any injected recommendation option first
        const existing = select.querySelector('option[data-rec-option="true"]');
        if (existing) existing.remove();

        if (!rec) {
            select.classList.remove('has-model-rec');
            select.title = select.dataset.baseTitle || '';
            return;
        }
        const hasModel = [...select.options].some(o => o.value === rec.model);
        if (hasModel) {
            const img = document.createElement('option');
            img.value = rec.model;
            img.textContent = `★ Recommended: ${rec.model}`;
            img.setAttribute('data-rec-option', 'true');
            img.hidden = true;
            select.appendChild(img);
        }
        select.classList.add('has-model-rec');
        select.title = `${select.dataset.baseTitle ? select.dataset.baseTitle + ' — ' : ''}Recommended: ${rec.model} · ${rec.reason}`;
    }

    function attachModelRecTooltips() {
        const rec = getModelRecommendation();
        document.querySelectorAll('.agent-model-select').forEach(applyModelRecToSelect);

        // Budget indicator (analytics budget bar) + status bar model chip
        const budgetBar = document.getElementById('analyticsBudgetBar');
        const budgetIndicator = document.getElementById('budgetEstimatedCost');
        if (budgetIndicator) {
            if (rec) {
                budgetIndicator.classList.add('has-model-rec');
                budgetIndicator.title = `Recommended model: ${rec.model} — ${rec.reason}`;
            } else {
                budgetIndicator.classList.remove('has-model-rec');
                budgetIndicator.title = '';
            }
        }
        if (budgetBar) budgetBar.dataset.hasRec = rec ? 'true' : 'false';

        const sbModel = document.getElementById('sbModelGroup');
        if (sbModel) {
            if (rec) {
                sbModel.classList.add('has-model-rec');
                sbModel.title = `Recommended: ${rec.model} — ${rec.reason}`;
                setStatusModel(getActiveModelLabel(), `Recommended: ${rec.model} — ${rec.reason}`);
            } else {
                sbModel.classList.remove('has-model-rec');
                setStatusModel(getActiveModelLabel());
            }
        }
    }

    function handleStatePayload(payload) {
        const prevTaskId = state.activeTask?.id || null;
        const nextTaskId = payload.active_task?.id || null;
        const taskChanged = prevTaskId !== nextTaskId;
        if (taskChanged) {
            // Reset per-session transient status bar data
            state.estimatedCostUsd = 0;
            state.agentUsage = {};
            state.agentTasks = {};
            state.agentLastActivity = {};
            state.budgetRecommendations = null;
            setStatusCost(0);
            setStatusModel(getActiveModelLabel());
            // Reset per-session goal runs, then reload for the new session
            clearGoals();
            loadGoals().catch(() => {});
        }
        state.mode = payload.mode || 'live';
        state.repo = payload.repo || '';
        state.agents = (payload.agents || []).map(a => a && typeof a === 'object'
            ? { ...a, status: normalizeAgentStatus(a.status) }
            : a);
        state.activeTask = payload.active_task || null;
        state.hopCount = state.activeTask?.hop_count ?? 0;
        state.maxHops = state.activeTask?.max_hops ?? 0;

        // Load plan steps from active task metadata
        if (state.activeTask?.metadata?.plan_steps) {
            updatePlanChecklist(state.activeTask.metadata.plan_steps);
        }
        // Load scratchpad content from active task metadata
        if (state.activeTask?.metadata?.scratchpad !== undefined) {
            state.scratchpadContent = state.activeTask.metadata.scratchpad || '';
            if (els.scratchpadTextarea) {
                els.scratchpadTextarea.value = state.scratchpadContent;
            }
        }

        updateModeBadge();
        updateWorkspaceDisplay();
        updateAgentRoster();
        updateAgentChips();
        renderAgentStreamTabs();
        populateSplitPaneSelects();
        updateSplitPaneHeaders();
        updateDiffAgentSelect();
        updateHopCounter();
        updateGuardrailBanner();
        updateRecentWorkspaces();
        loadTaskHistory().catch(() => {});
        refreshContextMeter();

        // Phase A: live status bar
        refreshCostFromPayload(payload);
        syncStatusBarAgents();
        setStatusModel(getActiveModelLabel());
        if (taskChanged && nextTaskId) {
            loadBudgetRecommendations().catch(() => {});
        }
    }

    // ==========================================
    // PHASE A: COST / USAGE / STATUS BAR HELPERS
    // ==========================================
    function refreshCostFromPayload(payload) {
        if (!payload || typeof payload !== 'object') return;
        const task = payload.active_task || {};
        const cost = payload.estimated_cost_usd
            ?? payload.cost_usd
            ?? task.estimated_cost_usd
            ?? task.cost_usd;
        if (typeof cost === 'number' && isFinite(cost)) {
            state.estimatedCostUsd = cost;
            setStatusCost(cost);
        }
        // Seed per-agent usage from payload if provided
        const perAgent = payload.agent_usage || payload.agent_stats || task.metadata?.agent_usage;
        if (Array.isArray(perAgent)) {
            perAgent.forEach(a => {
                if (!a) return;
                const id = a.agent_id || a.id;
                if (id) updateAgentUsage(id, {
                    tokens: a.total_tokens ?? ((a.input_tokens || 0) + (a.output_tokens || 0)),
                    costUsd: a.estimated_cost_usd ?? a.cost_usd ?? 0
                });
            });
        } else if (perAgent && typeof perAgent === 'object') {
            Object.entries(perAgent).forEach(([id, u]) => {
                if (u) updateAgentUsage(id, {
                    tokens: u.total_tokens ?? ((u.input_tokens || 0) + (u.output_tokens || 0)),
                    costUsd: u.estimated_cost_usd ?? u.cost_usd ?? 0
                });
            });
        }
    }

    function updateAgentUsage(agentId, usage) {
        if (!agentId || !usage) return;
        const prev = state.agentUsage[agentId] || { tokens: 0, costUsd: 0 };
        const nextTokens = typeof usage.tokens === 'number'
            ? usage.tokens
            : (prev.tokens || 0) + (typeof usage.input_tokens === 'number' || typeof usage.output_tokens === 'number'
                ? (usage.input_tokens || 0) + (usage.output_tokens || 0)
                : 0);
        const nextCost = typeof usage.costUsd === 'number' ? usage.costUsd : (prev.costUsd || 0);
        state.agentUsage[agentId] = { tokens: nextTokens, costUsd: nextCost };
        if (nextCost > 0 && state.estimatedCostUsd < nextCost) {
            state.estimatedCostUsd = Object.values(state.agentUsage)
                .reduce((sum, u) => sum + (u.costUsd || 0), 0);
            setStatusCost(state.estimatedCostUsd);
        }
    }

    function getActiveModelLabel() {
        const agents = state.agents || [];
        const working = agents.filter(a => a && a.status === 'working');
        const sample = working[0] || agents[0];
        if (!sample || !sample.model) return '—';
        const model = String(sample.model);
        return model.length > 28 ? `${model.slice(0, 27)}…` : model;
    }

    function initPhaseAStatusBar() {
        initStatusBar({
            onHopsClick: () => {
                ensureSidebarVisible();
                applyActivityView('chats');
            },
            onWsClick: () => {
                if (state.wsStatus === 'open' || state.wsStatus === 'connected') {
                    showToast('WebSocket connected', 'info');
                } else {
                    state.wsReconnectAttempts = 0;
                    connectWebSocket();
                }
            },
            onAgentsClick: () => {
                ensureSidebarVisible();
                applyActivityView('agents');
            },
            onModelClick: () => {
                showModelRecTooltip(els.prefsBtn || document.getElementById('sbModelGroup'));
            }
        });
        setStatusCost(state.estimatedCostUsd || 0);
        setStatusHops(state.hopCount, state.activeTask?.max_hops ?? 0);
        setWsStatus(state.wsStatus);
        syncStatusBarAgents();
    }

    function updateWorkspaceDisplay() {
        if (!els.workspacePath) return;
        const full = state.repo || '';
        const parts = full.replace(/\\/g, '/').split('/').filter(Boolean);
        const shortName = parts.length ? parts[parts.length - 1] : (full || 'No workspace');
        els.workspacePath.textContent = shortName;
        els.workspacePath.title = full;
    }

    async function updateRecentWorkspaces() {
        if (!els.recentWorkspaceSelect || !els.recentWorkspaces) return;

        // Try to load from Electron IPC (packaged app) first, fall back to localStorage (dev mode)
        try {
            if (window.harnessConfig && typeof window.harnessConfig.getRecentWorkspaces === 'function') {
                const recent = await window.harnessConfig.getRecentWorkspaces();
                state.recentWorkspaces = recent || [];
            } else {
                throw new Error('IPC not available');
            }
        } catch (e) {
            // Fallback to localStorage for dev mode
            try {
                const saved = localStorage.getItem('harness_recent_workspaces');
                if (saved) {
                    state.recentWorkspaces = JSON.parse(saved);
                }
            } catch (e2) {
                state.recentWorkspaces = [];
            }
        }

        // Add current repo if not already in list
        if (state.repo) {
            state.recentWorkspaces = state.recentWorkspaces.filter(p => p !== state.repo);
            state.recentWorkspaces.unshift(state.repo);
            state.recentWorkspaces = state.recentWorkspaces.slice(0, 8);

            // Persist to localStorage in dev mode
            try {
                localStorage.setItem('harness_recent_workspaces', JSON.stringify(state.recentWorkspaces));
            } catch (e) {}
        }

        // Update dropdown
        const currentValue = els.recentWorkspaceSelect.value;
        els.recentWorkspaceSelect.innerHTML = '<option value="">Select a recent workspace…</option>';
        state.recentWorkspaces.forEach(path => {
            const opt = document.createElement('option');
            opt.value = path;
            const parts = path.replace(/\\/g, '/').split('/').filter(Boolean);
            opt.textContent = parts.length ? parts[parts.length - 1] : path;
            opt.title = path;
            els.recentWorkspaceSelect.appendChild(opt);
        });

        els.recentWorkspaces.hidden = state.recentWorkspaces.length === 0;
    }

    async function handleRecentWorkspaceSelect(e) {
        const path = e.target.value;
        if (!path) return;
        e.target.value = '';

        if (els.openRepoBtn) setDisabled(els.openRepoBtn, true);
        try {
            const newState = await apiRequest('/api/workspace', {
                method: 'POST',
                body: { path }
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

    // ==========================================
    // MODEL DISCOVERY
    // ==========================================
    async function discoverModels() {
        try {
            const data = await apiRequest('/api/models/discover');
            state.discoveredModels = data.models || {};

            // Update agent model selectors with discovered models
            updateAgentModelSelects();
        } catch (err) {
            console.warn('[HarnessMesh] Model discovery failed:', err);
        }
    }

    function updateAgentModelSelects() {
        // Update roster model selects (look up catalog by adapter, falling back to id)
        document.querySelectorAll('.agent-model-select').forEach(select => {
            const agentId = select.dataset.agentId;
            const agent = state.agents.find(a => a.id === agentId);
            const currentModel = agent?.model || select.value;
            const sourceModels = agent
                ? (state.discoveredModels?.[agent.adapter || agent.id] || BUILTIN_MODEL_CATALOG[agent.adapter || agent.id] || [])
                : [];
            const models = sourceModels.length
                ? sourceModels
                : getAgentModels(agent ? { ...agent, model: currentModel } : { id: agentId, model: currentModel });

            if (models.length > 0) {
                // Build options from discovered models
                const options = models.map(m =>
                    `<option value="${escapeHtml(m.id)}" ${currentModel === m.id ? 'selected' : ''}>${escapeHtml(m.label || m.id)}</option>`
                ).join('');
                const extra = currentModel && !models.some(m => m.id === currentModel)
                    ? `<option value="${escapeHtml(currentModel)}" selected>${escapeHtml(currentModel)}</option>`
                    : '';

                // Add custom model option
                select.innerHTML = extra + options + `<option value="__custom__">Custom model ID…</option>`;
            }
        });
    }

    async function handleModelChangeWithCustom(e) {
        const select = e.target;
        const agentId = select.dataset.agentId;
        const model = select.value;

        if (model === '__custom__') {
            // Show inline input for custom model ID
            const currentAgent = state.agents.find(a => a.id === agentId);
            const customModel = prompt('Enter custom model ID:', currentAgent?.model || '');
            if (!customModel) {
                select.value = currentAgent?.model || '';
                return;
            }
            await handleModelChangeDirect(agentId, customModel);
            // Refresh to include the custom model in the list
            await discoverModels();
        } else {
            await handleModelChangeDirect(agentId, model);
        }
    }

    async function handleModelChangeDirect(agentId, model) {
        try {
            await apiRequest(`/api/agents/${agentId}/model`, {
                method: 'POST',
                body: { model }
            });
            const agent = state.agents.find(a => a.id === agentId);
            if (agent) agent.model = model;
        } catch (err) {
            console.error('[HarnessMesh] Model change failed:', err);
            alert(`Failed to update model: ${err.message}`);
        }
    }

    async function loadTaskHistory() {
        // Load the flat task list (keeps the legacy selector populated).
        if (els.taskHistorySelect) {
            try {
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
            } catch (err) {
                console.warn('[HarnessMesh] Task history load failed:', err);
            }
        }

        // Load the categorized, cross-project session list.
        if (!els.sessionProjectList) return;
        try {
            state.sessionGroups = await apiRequest('/api/sessions/grouped');
        } catch (err) {
            console.warn('[HarnessMesh] Grouped sessions load failed:', err);
            state.sessionGroups = state.sessionGroups || { projects: [], active_task_id: null };
        }
        renderSessionProjects();
    }

    // ==========================================
    // CATEGORIZED CHAT SIDEBAR
    // ==========================================
    function formatRelativeTime(iso) {
        if (!iso) return '';
        const date = new Date(iso);
        if (isNaN(date.getTime())) return '';
        const now = new Date();
        const diffMs = now.getTime() - date.getTime();
        const diffMin = Math.floor(diffMs / 60000);

        if (diffMin < 1) return 'now';
        if (diffMin < 60) return `${diffMin}m`;

        const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
        const startOfYesterday = startOfToday - 86400000;
        const ts = date.getTime();
        if (ts >= startOfToday) return `${Math.floor(diffMin / 60)}h`;
        if (ts >= startOfYesterday) return 'Yesterday';

        const diffDays = Math.floor((startOfToday - ts) / 86400000) + 1;
        if (diffDays < 7) return `${diffDays}d`;
        return date.toLocaleDateString([], { month: 'short', day: 'numeric' });
    }

    function truncateTitle(text, maxLen = 42) {
        const title = (text || 'New Session').trim() || 'New Session';
        return title.length > maxLen ? `${title.slice(0, maxLen - 1).trimEnd()}…` : title;
    }

    function renderSessionProjects() {
        if (!els.sessionProjectList) return;
        const data = state.sessionGroups || { projects: [], active_task_id: null };
        const projects = Array.isArray(data.projects) ? data.projects : [];
        const query = (state.sessionSearchQuery || '').trim().toLowerCase();
        const activeTaskId = data.active_task_id || state.activeTask?.id || null;

        els.sessionProjectList.innerHTML = '';

        if (!projects.length) {
            els.sessionProjectList.innerHTML = '<div class="session-list-empty">No chats yet</div>';
            return;
        }

        let rendered = 0;
        projects.forEach(project => {
            const repoPath = project.repo_path || '';
            const allTasks = Array.isArray(project.tasks) ? project.tasks : [];
            const tasks = query
                ? allTasks.filter(t => (t.title || '').toLowerCase().includes(query))
                : allTasks;
            if (query && tasks.length === 0) return;
            rendered += 1;

            const collapsed = query ? false : state.sessionCollapsed.has(repoPath);
            const group = document.createElement('div');
            group.className = `session-project-group${collapsed ? ' collapsed' : ''}`;
            group.dataset.repoPath = repoPath;

            const header = document.createElement('button');
            header.type = 'button';
            header.className = 'session-project-header';
            header.dataset.action = 'toggle-project';
            header.dataset.repoPath = repoPath;
            header.title = repoPath;
            header.innerHTML = `
                <span class="project-folder">${project.is_active ? '📂' : '📁'}</span>
                <span class="project-name">${escapeHtml(project.project_name || repoPath)}</span>
                <span class="project-count">${tasks.length}</span>
                <span class="project-chevron">▼</span>
            `;
            group.appendChild(header);

            const list = document.createElement('div');
            list.className = 'session-chat-list';
            list.setAttribute('role', 'group');

            tasks.forEach(task => {
                const isActive = task.id === activeTaskId;
                const row = document.createElement('div');
                row.className = `session-chat-row${isActive ? ' active' : ''}`;
                row.dataset.action = 'select-chat';
                row.dataset.taskId = task.id;
                row.dataset.repoPath = repoPath;
                row.setAttribute('role', 'treeitem');
                row.setAttribute('tabindex', '0');
                if (isActive) row.setAttribute('aria-current', 'true');
                const fullTitle = (task.title || 'New Session').trim() || 'New Session';
                const hops = Number(task.hop_count || 0);
                row.innerHTML = `
                    <span class="session-chat-title" title="${escapeHtml(fullTitle)}">${escapeHtml(truncateTitle(fullTitle))}</span>
                    <span class="session-chat-hops">${hops}h</span>
                    <span class="session-chat-time">${escapeHtml(formatRelativeTime(task.updated_at || task.created_at))}</span>
                    <span class="session-chat-actions">
                        <button type="button" class="session-chat-action rename" data-action="rename-chat" data-task-id="${escapeHtml(task.id)}" title="Rename">✎</button>
                        <button type="button" class="session-chat-action delete" data-action="delete-chat" data-task-id="${escapeHtml(task.id)}" title="Delete">×</button>
                    </span>
                `;
                list.appendChild(row);
            });

            group.appendChild(list);
            els.sessionProjectList.appendChild(group);
        });

        if (!rendered) {
            els.sessionProjectList.innerHTML = '<div class="session-list-empty">No matching chats</div>';
        }
    }

    function toggleSessionProject(repoPath) {
        if (!repoPath) return;
        if (state.sessionCollapsed.has(repoPath)) {
            state.sessionCollapsed.delete(repoPath);
        } else {
            state.sessionCollapsed.add(repoPath);
        }
        renderSessionProjects();
    }

    async function handleSessionChatClick(row) {
        const taskId = row?.dataset?.taskId;
        const repoPath = row?.dataset?.repoPath;
        if (!taskId) return;

        const activeRepo = state.sessionGroups?.active_repo || state.repo || '';
        const sameRepo = !repoPath || repoPath === activeRepo;

        if (!sameRepo) {
            try {
                const newState = await apiRequest('/api/workspace', {
                    method: 'POST',
                    body: { path: repoPath },
                });
                handleStatePayload(newState);
                renderPersistedMessages([]);
                await handleSelectTask(taskId);
            } catch (err) {
                console.error('[HarnessMesh] Cross-project switch failed:', err);
                alert(`Failed to open project: ${err.message}`);
            }
            return;
        }

        await handleSelectTask(taskId);
    }

    async function handleRenameSessionTask(taskId) {
        if (!taskId) return;
        let currentTitle = '';
        (state.sessionGroups?.projects || []).forEach(project => {
            (project.tasks || []).forEach(t => {
                if (t.id === taskId) currentTitle = t.title || '';
            });
        });
        if (!currentTitle && state.activeTask?.id === taskId) {
            currentTitle = state.activeTask.title || '';
        }

        const nextTitle = window.prompt('Rename chat:', currentTitle);
        if (nextTitle === null) return;
        const title = nextTitle.trim();
        if (!title || title === currentTitle) return;

        try {
            const result = await apiRequest(`/api/tasks/${encodeURIComponent(taskId)}`, {
                method: 'PATCH',
                body: { title },
            });
            if (result.state) handleStatePayload(result.state);
            await loadTaskHistory();
        } catch (err) {
            console.error('[HarnessMesh] Rename failed:', err);
            alert(`Failed to rename chat: ${err.message}`);
        }
    }

    async function handleDeleteSessionTask(taskId) {
        if (!taskId) return;
        if (!window.confirm('Delete this chat? This cannot be undone.')) return;

        try {
            const result = await apiRequest(`/api/tasks/${encodeURIComponent(taskId)}`, {
                method: 'DELETE',
            });
            if (result.state) handleStatePayload(result.state);
            if (result.active_task_id && state.activeTask) {
                await handleSelectTask(state.activeTask.id);
            } else {
                await loadTaskHistory();
            }
        } catch (err) {
            console.error('[HarnessMesh] Delete failed:', err);
            alert(`Failed to delete chat: ${err.message}`);
        }
    }

    function handleSessionListClick(e) {
        const actionEl = e.target.closest('[data-action]');
        if (!actionEl) return;
        const action = actionEl.dataset.action;

        if (action === 'toggle-project') {
            toggleSessionProject(actionEl.dataset.repoPath);
            return;
        }
        if (action === 'rename-chat') {
            e.stopPropagation();
            handleRenameSessionTask(actionEl.dataset.taskId);
            return;
        }
        if (action === 'delete-chat') {
            e.stopPropagation();
            handleDeleteSessionTask(actionEl.dataset.taskId);
            return;
        }
        if (action === 'select-chat') {
            handleSessionChatClick(actionEl);
        }
    }

    function renderPersistedMessages(messages) {
        Object.keys(activeStreamCards).forEach(k => delete activeStreamCards[k]);
        splitLiveCards.left = null;
        splitLiveCards.right = null;
        els.chatMessages.innerHTML = '';
        messageIdCounter = 0; // Reset counter for consistent IDs

        if (!messages || messages.length === 0) {
            els.chatMessages.innerHTML = `
                <div class="welcome-message">
                    <h2>Session Ready</h2>
                    <p>No messages yet in this session. Type a message or @mention an agent to begin.</p>
                </div>
            `;
            syncSplitPanesIfOpen();
            return;
        }

        messages.forEach(msg => {
            const isUser = msg.sender === 'user';
            const agent = !isUser
                ? state.agents.find(a => a.id === msg.sender || a.name === msg.sender)
                : null;
            const senderName = isUser ? 'user' : (agent?.name || msg.sender || 'system');
            const card = document.createElement('div');
            card.className = `event-card ${isUser ? 'user' : 'agent'}`;
            const ts = msg.created_at ? new Date(msg.created_at) : new Date();
            const avatarHtml = isUser
                ? '<div class="event-avatar">👤</div>'
                : renderAgentAvatarHtml(agent || msg.sender, senderName);

            // Prefer real DB message ID so retry/edit/rewind target the persisted message
            const messageId = msg.id || `msg_${++messageIdCounter}_${Date.now()}`;
            card.dataset.messageId = messageId;
            card.dataset.rawContent = msg.content || '';

            let actionsHtml = '';
            if (isUser) {
                actionsHtml = `
                    <div class="message-actions">
                        <button class="message-action-btn" data-action="quote" aria-label="Quote" title="Quote message">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                <path d="M3 21c3 0 7-1 7-8V5c0-1.25-.756-2.017-2-2H4c-1.25 0-2 .75-2 1.972V11c0 1.25.75 2 2 2 1 0 1 0 1 1v1c0 1-1 2-2 2s-1 .008-1 1.031V20c0 1 0 1 1 1z"></path>
                                <path d="M15 21c3 0 7-1 7-8V5c0-1.25-.757-2.017-2-2h-4c-1.25 0-2 .75-2 1.972V11c0 1.25.75 2 2 2h.75c0 2.25.25 4-2.75 4v3c0 1 0 1 1 1z"></path>
                            </svg>
                        </button>
                        <button class="message-action-btn" data-action="retry" aria-label="Retry" title="Retry">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                <polyline points="1 4 1 10 7 10"></polyline>
                                <path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"></path>
                            </svg>
                        </button>
                        <button class="message-action-btn" data-action="edit" aria-label="Edit" title="Edit">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path>
                                <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path>
                            </svg>
                        </button>
                        <button class="message-action-btn rewind-btn" data-action="rewind" aria-label="Rewind here" title="Rewind here">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                <path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"></path>
                                <path d="M3 3v5h5"></path>
                            </svg>
                        </button>
                    </div>
                `;
            } else {
                actionsHtml = `
                    <div class="message-actions">
                        <button class="message-action-btn" data-action="quote" aria-label="Quote" title="Quote message">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                <path d="M3 21c3 0 7-1 7-8V5c0-1.25-.756-2.017-2-2H4c-1.25 0-2 .75-2 1.972V11c0 1.25.75 2 2 2 1 0 1 0 1 1v1c0 1-1 2-2 2s-1 .008-1 1.031V20c0 1 0 1 1 1z"></path>
                                <path d="M15 21c3 0 7-1 7-8V5c0-1.25-.757-2.017-2-2h-4c-1.25 0-2 .75-2 1.972V11c0 1.25.75 2 2 2h.75c0 2.25.25 4-2.75 4v3c0 1 0 1 1 1z"></path>
                            </svg>
                        </button>
                    </div>
                `;
            }

            card.innerHTML = `
                ${avatarHtml}
                <div class="event-content">
                    <div class="event-header">
                        <span class="event-sender">${escapeHtml(senderName)}</span>
                        <span class="event-time">${formatTime(ts)}</span>
                    </div>
                    <div class="event-message harness-markdown">${formatRichText(msg.content || '')}</div>
                </div>
                ${actionsHtml}
            `;

            const quoteBtn = card.querySelector('[data-action="quote"]');
            if (quoteBtn) {
                quoteBtn.addEventListener('click', () => quoteMessageCard(card, senderName));
            }
            if (isUser) {
                card.querySelector('[data-action="retry"]').addEventListener('click', () => retryMessage(messageId));
                card.querySelector('[data-action="edit"]').addEventListener('click', () => editMessage(messageId));
                card.querySelector('[data-action="rewind"]').addEventListener('click', () => handleRewindMessage(messageId));
                tagStreamCard(card, 'user', extractMentionTargets(msg.content || ''));
            } else {
                tagStreamCard(card, agent?.id || msg.sender || 'system');
            }
            els.chatMessages.appendChild(card);
        });
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
        syncSplitPanesIfOpen();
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
            // Phase D2: fetch the live context meter for the newly selected task
            refreshContextMeter();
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
            // Phase A: per-agent cost/token tracking (cumulative across turns)
            const total = typeof usage.total_tokens === 'number'
                ? usage.total_tokens
                : ((usage.input_tokens || 0) + (usage.output_tokens || 0));
            const cost = typeof usage.estimated_cost_usd === 'number' ? usage.estimated_cost_usd
                : (typeof usage.cost_usd === 'number' ? usage.cost_usd : undefined);
            // status_changed usage payloads can be cumulative snapshots — prefer max for tokens
            const prev = state.agentUsage[agentId] || { tokens: 0, costUsd: 0 };
            const nextTokens = usage.cumulative === false ? (prev.tokens || 0) + total : Math.max(prev.tokens || 0, total);
            if (nextTokens > 0 || cost !== undefined) {
                state.agentUsage[agentId] = {
                    tokens: nextTokens,
                    costUsd: cost !== undefined ? Math.max(prev.costUsd || 0, cost) : (prev.costUsd || 0)
                };
                const sum = Object.values(state.agentUsage).reduce((s, u) => s + (u.costUsd || 0), 0);
                if (sum > 0) {
                    state.estimatedCostUsd = Math.max(state.estimatedCostUsd || 0, sum);
                    setStatusCost(state.estimatedCostUsd);
                }
            }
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
        syncSplitStreamingCard(agentId, isCompleted);
    }

    // Active streaming card buffers per agent_id
    const activeStreamCards = {};
    const splitLiveCards = { left: null, right: null };

    function extractMentionTargets(content) {
        if (!content || typeof content !== 'string') return 'all';
        const matches = [...content.matchAll(/@([a-zA-Z0-9_-]+)/g)].map(m => m[1].toLowerCase());
        if (matches.length === 0 || matches.includes('all')) return 'all';
        const matchedIds = [];
        for (const token of matches) {
            const agent = state.agents.find(a =>
                a.id.toLowerCase() === token || (a.name && a.name.toLowerCase() === token)
            );
            if (agent && !matchedIds.includes(agent.id)) {
                matchedIds.push(agent.id);
            }
        }
        return matchedIds.length > 0 ? matchedIds.join(',') : 'all';
    }

    function cardMatchesAgent(card, agentId) {
        if (!card || !agentId || agentId === 'all') return true;
        const cardAgent = card.dataset.agentId || 'system';
        if (cardAgent === agentId) return true;
        if (cardAgent === 'user') {
            const targets = card.dataset.targets || 'all';
            return targets === 'all' || targets.split(',').includes(agentId);
        }
        return false;
    }

    function applyCardStreamFilter(card) {
        if (!card) return;
        if (state.activeStreamTab === 'all') {
            card.classList.remove('stream-filtered-out');
            return;
        }
        const visible = cardMatchesAgent(card, state.activeStreamTab);
        card.classList.toggle('stream-filtered-out', !visible);
    }

    function tagStreamCard(card, agentId, targets = null) {
        if (!card) return;
        card.dataset.agentId = agentId || 'system';
        if (targets !== null) {
            card.dataset.targets = targets;
        }
        applyCardStreamFilter(card);
    }

    function applyStreamTabFilter() {
        if (!els.chatMessages) return;
        els.chatMessages.querySelectorAll('.event-card').forEach(applyCardStreamFilter);
    }

    function markAgentUnread(agentId) {
        if (!agentId || agentId === 'user' || agentId === 'system') return;
        if (state.activeStreamTab === 'all' || state.activeStreamTab === agentId) return;
        state.unreadByAgent[agentId] = (state.unreadByAgent[agentId] || 0) + 1;
        renderAgentStreamTabs();
    }

    function setActiveStreamTab(tabId) {
        state.activeStreamTab = tabId || 'all';
        if (state.activeStreamTab === 'all') {
            state.unreadByAgent = {};
        } else {
            delete state.unreadByAgent[state.activeStreamTab];
        }
        if (els.chatInput) {
            if (state.activeStreamTab === 'all') {
                els.chatInput.placeholder = 'Message @agent… (type @file: for files)';
            } else {
                const agent = state.agents.find(a => a.id === state.activeStreamTab);
                const label = agent?.name || state.activeStreamTab;
                els.chatInput.placeholder = `Message @${label}… (auto-targeted, type @file: for files)`;
            }
        }
        renderAgentStreamTabs();
        applyStreamTabFilter();
    }

    function renderAgentStreamTabs() {
        if (!els.agentStreamTabs) return;
        const sessionAgents = getSessionAgents();
        if (state.activeStreamTab !== 'all' && !sessionAgents.some(a => a.id === state.activeStreamTab)) {
            state.activeStreamTab = 'all';
        }

        els.agentStreamTabs.innerHTML = '';

        const allBtn = document.createElement('button');
        allBtn.type = 'button';
        allBtn.className = `agent-stream-tab${state.activeStreamTab === 'all' ? ' active' : ''}`;
        allBtn.setAttribute('role', 'tab');
        allBtn.setAttribute('aria-selected', state.activeStreamTab === 'all' ? 'true' : 'false');
        allBtn.textContent = 'All';
        allBtn.addEventListener('click', () => setActiveStreamTab('all'));
        els.agentStreamTabs.appendChild(allBtn);

        sessionAgents.forEach(agent => {
            const isActive = state.activeStreamTab === agent.id;
            const unread = state.unreadByAgent[agent.id] || 0;
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = `agent-stream-tab${isActive ? ' active' : ''}`;
            btn.dataset.agentId = agent.id;
            btn.setAttribute('role', 'tab');
            btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
            btn.innerHTML = `
                <span class="tab-status-dot ${escapeHtml(getEffectiveAgentStatus(agent))}"></span>
                <span class="tab-label">${escapeHtml(agent.name || agent.id)}</span>
                ${unread > 0 ? `<span class="tab-unread-badge">${unread}</span>` : ''}
            `;
            btn.addEventListener('click', () => setActiveStreamTab(agent.id));
            els.agentStreamTabs.appendChild(btn);
        });
    }

    function getSplitPaneEls(paneKey) {
        return paneKey === 'left'
            ? {
                select: els.splitLeftSelect,
                dot: els.splitLeftStatusDot,
                count: els.splitLeftCount,
                messages: els.splitLeftMessages,
                input: els.splitLeftInput,
                sendBtn: els.splitLeftSendBtn,
            }
            : {
                select: els.splitRightSelect,
                dot: els.splitRightStatusDot,
                count: els.splitRightCount,
                messages: els.splitRightMessages,
                input: els.splitRightInput,
                sendBtn: els.splitRightSendBtn,
            };
    }

    function updateSplitPaneHeaders() {
        ['left', 'right'].forEach(paneKey => {
            const pane = getSplitPaneEls(paneKey);
            const agentId = state.splitPaneAgents[paneKey];
            const agent = state.agents.find(a => a.id === agentId);
            if (pane.dot) {
                pane.dot.className = `split-pane-status-dot ${getEffectiveAgentStatus(agent)}`;
            }
            if (pane.input) {
                pane.input.placeholder = agent ? `Message @${agent.name || agent.id}…` : 'Select an agent…';
            }
        });
    }

    function populateSplitPaneSelects() {
        const sessionAgents = getSessionAgents();
        const ids = sessionAgents.map(a => a.id);

        if (!state.splitPaneAgents.left || !ids.includes(state.splitPaneAgents.left)) {
            state.splitPaneAgents.left = ids[0] || '';
        }
        if (!state.splitPaneAgents.right || !ids.includes(state.splitPaneAgents.right)) {
            state.splitPaneAgents.right = ids[1] || ids[0] || '';
        }

        ['left', 'right'].forEach(paneKey => {
            const pane = getSplitPaneEls(paneKey);
            if (!pane.select) return;
            const current = state.splitPaneAgents[paneKey] || '';
            pane.select.innerHTML = '';
            sessionAgents.forEach(agent => {
                const opt = document.createElement('option');
                opt.value = agent.id;
                opt.textContent = agent.name || agent.id;
                pane.select.appendChild(opt);
            });
            pane.select.value = current;
        });

        updateSplitPaneHeaders();
        syncSplitPanesIfOpen();
    }

    function linkifyFilePaths(text, options = {}) {
        const raw = String(text == null ? '' : text);
        if (!raw) return '';
        // Path-like tokens with a file extension (e.g. src/app.py, ./desktop/app.js, C:\repo\a\b.ts, index.html)
        const re = /(?:[A-Za-z]:[\\/]|\.{1,2}[\\/]|[\w.-]+[\\/])*[\w.-]+\.(?:py|pyi|js|mjs|cjs|jsx|ts|tsx|json|md|css|scss|html|htm|yml|yaml|toml|txt|sh|ps1|bat|go|rs|java|rb|c|cpp|h|hpp|sql|env|ini|cfg|xml|sql|vue|svelte)\b/g;
        let html = '';
        let last = 0;
        let match;
        while ((match = re.exec(raw)) !== null) {
            const token = match[0];
            const start = match.index;
            // Skip matches inside URLs (http://...)
            const before = raw.slice(Math.max(0, start - 8), start);
            if (/https?:\/\/$/.test(before)) continue;
            if (start > last) html += options.escapeHtml ? options.escapeHtml(raw.slice(last, start)) : escapeHtml(raw.slice(last, start));
            const escPath = escapeHtml(token);
            html += `<button type="button" class="file-path-link" data-file-path="${escPath}" title="Open ${escPath} in Diff panel"><span class="file-path-link-icon" aria-hidden="true">📄</span>${escPath}</button>`;
            last = start + token.length;
        }
        if (last < raw.length) html += options.escapeHtml ? options.escapeHtml(raw.slice(last)) : escapeHtml(raw.slice(last));
        return html;
    }

    /**
     * Focus/open a file inside the Diff drawer.
     * - Ensures the diff drawer is expanded.
     * - Scrolls to the file's diff section if present; otherwise shows a focus banner
     *   and keeps the diff visible so the user can jump straight to it.
     */
    function focusFileInDiff(filePath) {
        const target = String(filePath || '').trim();
        if (!target) return;
        state.focusedDiffFile = target;

        // Expand drawer if collapsed
        if (els.diffDrawerEl) {
            els.diffDrawerEl.classList.remove('collapsed');
            els.diffDrawerEl.classList.add('open');
            const layout = loadLayoutState();
            if (layout.drawerCollapsed) {
                layout.drawerCollapsed = false;
                saveLayoutState(layout);
            }
            if (els.toggleDiffBtn) els.toggleDiffBtn.classList.add('active');
            if (els.drawerOverlay) els.drawerOverlay.classList.remove('visible');
            els.diffDrawerEl.classList.remove('file-focus-flash');
            void els.diffDrawerEl.offsetWidth;
            els.diffDrawerEl.classList.add('file-focus-flash');
        }

        // Focus banner above diff content
        let banner = document.getElementById('diffFileFocusBanner');
        const diffContent = els.diffContent;
        if (!banner && diffContent && diffContent.parentNode) {
            banner = document.createElement('div');
            banner.id = 'diffFileFocusBanner';
            banner.className = 'diff-file-focus-banner';
            banner.setAttribute('role', 'status');
            diffContent.parentNode.insertBefore(banner, diffContent);
        }
        if (banner) {
            banner.innerHTML = `
                <span aria-hidden="true">📄</span>
                <span>Focused</span>
                <span class="diff-file-focus-name" title="${escapeHtml(target)}">${escapeHtml(target)}</span>
                <button type="button" class="diff-file-focus-clear" title="Clear focused file" aria-label="Clear focused file">×</button>
            `;
            banner.hidden = false;
            banner.querySelector('.diff-file-focus-clear')?.addEventListener('click', clearFocusedDiffFile);
        }

        // Scroll to matching file section in unified / split diff if rendered
        const norm = target.replace(/\\/g, '/');
        const candidates = document.querySelectorAll('#diffCode .diff-file-header, #diffPre .diff-file-header, #diffContent .diff-file-header, #diffSplitOldContent .diff-file-header, #diffSplitNewContent .diff-file-header');
        let scrolled = false;
        candidates.forEach(header => {
            const text = (header.textContent || '').replace(/\\/g, '/');
            if (!scrolled && (text.includes(norm) || norm.endsWith(text.trim()))) {
                try { header.scrollIntoView({ block: 'start', behavior: 'smooth' }); } catch (e) {}
                header.classList.add('diff-file-focused');
                setTimeout(() => header.classList.remove('diff-file-focused'), 1800);
                scrolled = true;
            }
        });

        // Fallback: make sure diff content is visible (hide the placeholder)
        if (!scrolled && diffContent) {
            const placeholder = diffContent.querySelector('.diff-placeholder');
            if (placeholder && els.diffPre && els.diffPre.hidden && els.diffSplitContainer?.hidden !== false) {
                // No diff yet loaded; keep placeholder but note the focused file
            }
            if (els.diffDrawerEl && typeof els.diffDrawerEl.scrollIntoView === 'function') {
                try { els.diffDrawerEl.scrollIntoView({ block: 'nearest' }); } catch (e) {}
            }
        }

        // Remember previous close-state so we can restore it
        if (!state.diffFocusPrev) {
            state.diffFocusPrev = { layoutWasCollapsed: loadLayoutState().drawerCollapsed };
        }
        if (typeof toggleDrawer === 'function' && window.innerWidth <= 900) {
            toggleDrawer(true);
        }
    }

    function clearFocusedDiffFile() {
        state.focusedDiffFile = '';
        const banner = document.getElementById('diffFileFocusBanner');
        if (banner) banner.hidden = true;
        state.diffFocusPrev = null;
    }

    // ==========================================
    // PHASE A: ACTIVITY BAR / PREFERENCES / MODALS
    // ==========================================
    function ensureSidebarVisible() {
        if (!els.sidebar) return;
        if (els.sidebar.classList.contains('collapsed')) {
            els.sidebar.classList.remove('collapsed');
            const layout = loadLayoutState();
            if (layout.sidebarCollapsed) {
                layout.sidebarCollapsed = false;
                saveLayoutState(layout);
            }
            if (els.toggleSidebarBtn) els.toggleSidebarBtn.classList.remove('active');
        }
    }

    function applyActivityView(view) {
        const valid = ['chats', 'agents', 'files', 'workflows', 'analytics'];
        const next = valid.includes(view) ? view : 'chats';
        state.activeActivityView = next;

        // Update rail highlighting
        document.querySelectorAll('#activityBar .activity-item').forEach(btn => {
            const active = btn.dataset.view === next;
            btn.classList.toggle('active', active);
            btn.setAttribute('aria-current', active ? 'page' : 'false');
        });

        // Show only sidebar sections belonging to the active view (CSS class-driven)
        if (els.sidebar) {
            els.sidebar.classList.remove('view-chats', 'view-agents', 'view-files', 'view-workflows', 'view-analytics');
            els.sidebar.classList.add(`view-${next}`);

            // Keep the files explorer expanded when entering the files view
            if (next === 'files' && els.filesSectionContent && els.filesSectionContent.hidden) {
                toggleFilesSection();
            }
        }

        // Views that are modal/drawer-based surface their panel.
        // When switching to a non-modal view, close any modal opened by a previous view.
        if (next !== 'workflows' && state.workflowsModalOpen) closeWorkflowsModal();
        if (next !== 'analytics' && state.analyticsModalOpen) closeAnalyticsModal();

        if (next === 'workflows') {
            if (!state.workflowsModalOpen) openWorkflowsModal();
        } else if (next === 'analytics') {
            if (!state.analyticsModalOpen) openAnalyticsModal();
        }
    }

    function wireActivityBar() {
        if (!els.activityBar) return;
        els.activityBar.addEventListener('click', (e) => {
            const btn = e.target.closest('.activity-item');
            if (!btn) return;
            const view = btn.dataset.view;
            if (!view) return;
            ensureSidebarVisible();
            applyActivityView(view);
        });
    }

    function ensurePrefsPopover() {
        let pop = document.getElementById('uiPrefsPopover');
        if (pop) return pop;
        pop = document.createElement('div');
        pop.className = 'ui-prefs-popover';
        pop.id = 'uiPrefsPopover';
        pop.hidden = true;
        pop.setAttribute('role', 'dialog');
        pop.setAttribute('aria-label', 'Appearance & density');
        pop.innerHTML = `
            <div>
                <span class="ui-prefs-section-label">Theme</span>
                <div class="ui-prefs-seg" id="prefsThemeSeg" role="radiogroup" aria-label="Theme">
                    <button type="button" data-pref-theme="dark" title="Dark theme">
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"></path></svg>
                        Dark
                    </button>
                    <button type="button" data-pref-theme="light" title="Light theme">
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="5"></circle><line x1="12" y1="1" x2="12" y2="3"></line><line x1="12" y1="21" x2="12" y2="23"></line><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"></line><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"></line><line x1="1" y1="12" x2="3" y2="12"></line><line x1="21" y1="12" x2="23" y2="12"></line><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"></line><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"></line></svg>
                        Light
                    </button>
                    <button type="button" data-pref-theme="system" title="Follow system theme">
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="2" y="3" width="20" height="14" rx="2"></rect><line x1="8" y1="21" x2="16" y2="21"></line><line x1="12" y1="17" x2="12" y2="21"></line></svg>
                        System
                    </button>
                </div>
            </div>
            <div>
                <span class="ui-prefs-section-label">Density</span>
                <div class="ui-prefs-seg" id="prefsDensitySeg" role="radiogroup" aria-label="Density">
                    <button type="button" data-pref-density="compact" title="Compact spacing">Compact</button>
                    <button type="button" data-pref-density="comfortable" title="Comfortable spacing">Comfortable</button>
                </div>
            </div>
        `;
        document.body.appendChild(pop);

        pop.addEventListener('click', (e) => {
            const themeBtn = e.target.closest('[data-pref-theme]');
            if (themeBtn) {
                setTheme(themeBtn.dataset.prefTheme);
                syncPrefsPopover();
                return;
            }
            const densityBtn = e.target.closest('[data-pref-density]');
            if (densityBtn) {
                setDensity(densityBtn.dataset.prefDensity);
                syncPrefsPopover();
                return;
            }
        });

        document.addEventListener('click', (e) => {
            if (!state.prefsPopoverOpen) return;
            if (pop.contains(e.target) || els.prefsBtn?.contains(e.target)) return;
            togglePrefsPopover(false);
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && state.prefsPopoverOpen) togglePrefsPopover(false);
        });
        return pop;
    }

    function syncPrefsPopover() {
        const prefs = getPreferences();
        document.querySelectorAll('#prefsThemeSeg button').forEach(btn => {
            const active = btn.dataset.prefTheme === prefs.theme;
            btn.classList.toggle('active', active);
            btn.setAttribute('aria-checked', active ? 'true' : 'false');
        });
        document.querySelectorAll('#prefsDensitySeg button').forEach(btn => {
            const active = btn.dataset.prefDensity === prefs.density;
            btn.classList.toggle('active', active);
            btn.setAttribute('aria-checked', active ? 'true' : 'false');
        });
    }

    function togglePrefsPopover(open) {
        const pop = ensurePrefsPopover();
        const next = open !== undefined ? open : !state.prefsPopoverOpen;
        state.prefsPopoverOpen = next;
        pop.hidden = !next;
        if (els.prefsBtn) {
            els.prefsBtn.classList.toggle('active', next);
            els.prefsBtn.setAttribute('aria-expanded', next ? 'true' : 'false');
        }
        if (next) syncPrefsPopover();
    }

    /** When a modal-based sidebar view closes, return to the Chats view. */
    function onModalBackdropClosed() {
        const view = state.activeActivityView;
        const modalId = view === 'workflows' ? 'workflowsModal'
            : (view === 'analytics' ? 'analyticsModal' : null);
        if (!modalId) return;
        const modal = document.getElementById(modalId);
        if (modal && (modal.hidden || !modal.classList.contains('visible'))) {
            applyActivityView('chats');
        }
    }

    function initPhaseA() {
        initPreferences();
        ensurePrefsPopover();
        syncPrefsPopover();
        onPreferencesChange((prefs) => {
            syncPrefsPopover();
            if (prefs.density === 'compact') ensureSidebarVisible();
        });

        // Keyboard shortcuts modal
        initShortcutsModal({
            onOpen: () => {},
            onClose: () => {}
        });

        // Hooks settings modal
        initHooksModal({
            apiRequest,
            showToast,
            onSaved: () => {}
        });

        // Phase B: Verify-Until-Pass (/goal) live progress card
        initGoalCard({ apiRequest, showToast });

        // Phase C: Desktop native notifications + tray badge
        initDesktopNotifications({
            showToast,
            pendingCount: state.pendingApprovals.size,
            onApprovalClick: () => {
                const first = state.pendingApprovals.values().next().value;
                if (first) {
                    let card = null;
                    document.querySelectorAll('.event-card.approval').forEach(c => {
                        if (!card && c.dataset.approvalId === String(first.id)) card = c;
                    });
                    if (card && typeof card.scrollIntoView === 'function') card.scrollIntoView({ behavior: 'smooth', block: 'center' });
                }
            }
        });

        // Phase C: Saveable YAML Workflow Templates tab inside the Workflows modal
        initWorkflowTemplates({
            apiRequest,
            showToast,
            getEscapeHtml: () => escapeHtml
        });

        // Phase C: Interactive PTY terminal (drawer)
        window.__harnessPty = initPtyTerminal({
            apiRequest,
            showToast,
            getTarget: () => state.terminalTarget || 'repo',
            getState: () => state,
            getWsBase: () => CONFIG.wsUrl,
            isOpen: () => !!state.terminalDrawerOpen
        });

        // Ensure PTY session is closed on window unload (also handled inside the module).
        window.addEventListener('beforeunload', () => {
            try { ptyCloseSession(); } catch (e) { /* ignore */ }
        });

        // Phase D2: live context fidelity meter + one-click Compact + Memory
        initContextMeter({
            apiRequest,
            showToast,
            getState: () => state,
            getActiveTaskId: () => state.activeTask?.id || null,
            onAfterCompact: refreshStateAfterCompact,
            getEscapeHtml: () => escapeHtml,
            // Footer #compactBtn is bound below (and by handleCompactSession) to avoid double handlers.
            bindFooterButton: false
        });

        // Preferences popover button (theme + density)
        if (els.prefsBtn) {
            els.prefsBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                togglePrefsPopover();
            });
        }
    }

    function wirePhaseAChatListeners() {
        if (els.chatMessages) {
            els.chatMessages.addEventListener('click', (e) => {
                const fileLink = e.target.closest('.file-path-link');
                if (!fileLink) return;
                e.preventDefault();
                e.stopPropagation();
                focusFileInDiff(fileLink.dataset.filePath || fileLink.textContent || '');
            });
        }
    }

    function renderSplitPane(paneKey) {
        const pane = getSplitPaneEls(paneKey);
        if (!pane.messages || !els.chatMessages) return;
        const agentId = state.splitPaneAgents[paneKey];
        pane.messages.innerHTML = '';
        splitLiveCards[paneKey] = null;

        if (!agentId) {
            pane.messages.innerHTML = '<div class="split-pane-empty">No active agent selected.</div>';
            if (pane.count) pane.count.textContent = '0';
            return;
        }

        const cards = Array.from(els.chatMessages.querySelectorAll('.event-card'))
            .filter(c => cardMatchesAgent(c, agentId));

        if (cards.length === 0) {
            pane.messages.innerHTML = '<div class="split-pane-empty">No messages for this agent yet.</div>';
            if (pane.count) pane.count.textContent = '0';
            return;
        }

        const activeEntry = activeStreamCards[agentId];
        cards.forEach(srcCard => {
            const clone = srcCard.cloneNode(true);
            clone.classList.remove('stream-filtered-out');
            pane.messages.appendChild(clone);
            if (activeEntry && activeEntry.card === srcCard) {
                splitLiveCards[paneKey] = { sourceCard: srcCard, cloneCard: clone };
            }
        });

        if (pane.count) pane.count.textContent = String(cards.length);
        pane.messages.scrollTop = pane.messages.scrollHeight;
    }

    function syncSplitPanesIfOpen() {
        if (!state.splitViewEnabled) return;
        renderSplitPane('left');
        renderSplitPane('right');
    }

    function syncSplitStreamingCard(agentId, finalized = false) {
        if (!state.splitViewEnabled) return;
        const activeEntry = activeStreamCards[agentId];
        if (!activeEntry || !activeEntry.card) return;

        ['left', 'right'].forEach(paneKey => {
            if (state.splitPaneAgents[paneKey] !== agentId) return;
            const pane = getSplitPaneEls(paneKey);
            if (!pane.messages) return;

            let live = splitLiveCards[paneKey];
            if (!live || live.sourceCard !== activeEntry.card) {
                const empty = pane.messages.querySelector('.split-pane-empty');
                if (empty) empty.remove();
                const clone = activeEntry.card.cloneNode(true);
                clone.classList.remove('stream-filtered-out');
                pane.messages.appendChild(clone);
                live = { sourceCard: activeEntry.card, cloneCard: clone };
                splitLiveCards[paneKey] = live;
                if (pane.count) {
                    const n = pane.messages.querySelectorAll('.event-card').length;
                    pane.count.textContent = String(n);
                }
            } else {
                live.cloneCard.innerHTML = activeEntry.card.innerHTML;
            }
            pane.messages.scrollTop = pane.messages.scrollHeight;
            if (finalized) {
                splitLiveCards[paneKey] = null;
            }
        });
    }

    function toggleSplitView() {
        state.splitViewEnabled = !state.splitViewEnabled;
        if (els.splitViewBtn) {
            els.splitViewBtn.classList.toggle('active', state.splitViewEnabled);
            els.splitViewBtn.setAttribute('aria-pressed', state.splitViewEnabled ? 'true' : 'false');
        }
        if (els.chatMessages) {
            els.chatMessages.hidden = state.splitViewEnabled;
        }
        if (els.splitChatContainer) {
            els.splitChatContainer.hidden = !state.splitViewEnabled;
        }
        if (state.splitViewEnabled) {
            populateSplitPaneSelects();
            syncSplitPanesIfOpen();
        } else {
            splitLiveCards.left = null;
            splitLiveCards.right = null;
            els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
        }
    }

    async function handleSplitPaneSend(paneKey) {
        const pane = getSplitPaneEls(paneKey);
        const agentId = state.splitPaneAgents[paneKey];
        if (!pane.input || !agentId) return;
        const raw = pane.input.value.trim();
        if (!raw) return;

        const content = raw.startsWith('@') ? raw : `@${agentId} ${raw}`;
        setDisabled(pane.input, true);
        setDisabled(pane.sendBtn, true);
        try {
            await apiRequest('/api/message', {
                method: 'POST',
                body: { content }
            });
            pane.input.value = '';
        } catch (err) {
            console.error('[HarnessMesh] Split pane send failed:', err);
            alert(`Send failed: ${err.message}`);
        } finally {
            setDisabled(pane.input, false);
            setDisabled(pane.sendBtn, false);
            pane.input.focus();
        }
    }

    function formatRichText(text) {
        if (window.HarnessMarkdown && typeof window.HarnessMarkdown.render === 'function') {
            return window.HarnessMarkdown.render(text);
        }
        return escapeHtml(text)
            .replace(/```(\w+)?\n([\s\S]*?)```/g, '<pre><code class="lang-$1">$2</code></pre>')
            .replace(/`([^`]+)`/g, '<code>$1</code>')
            .replace(/\n/g, '<br>');
    }

    const SESSION_SCOPED_EVENTS = new Set([
        'token',
        'thought',
        'tool_call',
        'message_posted',
        'approval_required',
        'guardrail_triggered',
        'error'
    ]);

    function handleAgentEvent(event) {
        const eventType = event.type;
        const agentId = event.agent_id || 'system';
        const payload = event.payload || {};

        if (
            SESSION_SCOPED_EVENTS.has(eventType) &&
            event.task_id &&
            state.activeTask?.id &&
            event.task_id !== state.activeTask.id
        ) {
            return;
        }

        if (eventType === 'status_changed') {
            const agent = state.agents.find(a => a.id === agentId);
            if (agent && payload.status) {
                agent.status = normalizeAgentStatus(payload.status);
                if (agent.status === 'working') markAgentActivity(agentId);
                if (payload.permission_profile || payload.profile) {
                    agent.permission_profile = payload.permission_profile || payload.profile;
                }
                if (payload.model) agent.model = payload.model;
                updateAgentRoster();
                updateAgentChips();
                renderAgentStreamTabs();
                updateSplitPaneHeaders();
                syncStatusBarAgents();
            }
            if (payload.hop_count !== undefined) {
                state.hopCount = payload.hop_count;
                if (state.activeTask) state.activeTask.hop_count = payload.hop_count;
                updateHopCounter();
            }
            if (payload.usage) {
                applyUsageToStreamCard(agentId, payload.usage, false);
                const u = payload.usage;
                const reported = (u.total_tokens || ((u.input_tokens || 0) + (u.output_tokens || 0)));
                if (reported > 0) {
                    state.liveTurnTokens = (state.liveTurnTokens || 0) + reported;
                    state.contextTokens = Math.max(state.contextTokens || 0, state.liveTurnTokens);
                    updateContextMeter();
                }
                // Phase A: per-agent cost/token bar in roster + status bar
                updateAgentUsage(agentId, {
                    tokens: u.total_tokens ?? reported,
                    costUsd: typeof u.estimated_cost_usd === 'number' ? u.estimated_cost_usd
                        : (typeof u.cost_usd === 'number' ? u.cost_usd : undefined)
                });
                if (typeof payload.cost_usd === 'number' || typeof payload.estimated_cost_usd === 'number') {
                    state.estimatedCostUsd += payload.cost_usd ?? payload.estimated_cost_usd;
                    setStatusCost(state.estimatedCostUsd);
                }
                updateAgentRoster();
            }
            if (payload.status === 'idle' || payload.status === 'error') {
                applyUsageToStreamCard(agentId, payload.usage || null, true);
                syncSplitStreamingCard(agentId, true);
                delete activeStreamCards[agentId];
                scheduleAutoDiffRefresh(agentId);
                refreshContextMeter();
            }
            return;
        }

        if (eventType === 'token') {
            const chunk = payload.token || '';
            if (!chunk) return;
            markAgentActivity(agentId);
            appendStreamToken(agentId, chunk, event.timestamp);
            return;
        }

        if (eventType === 'thought') {
            const thought = payload.thought || '';
            if (!thought) return;
            markAgentActivity(agentId);
            appendStreamThought(agentId, thought, event.timestamp);
            return;
        }

        if (eventType === 'tool_call') {
            markAgentActivity(agentId);
            appendStreamToolCall(agentId, payload, event.timestamp);
            scheduleAutoDiffRefresh(agentId);
            // Check for plan steps in tool call (update_steps tool)
            if (Array.isArray(payload.steps)) {
                updatePlanChecklist(payload.steps);
            }
            return;
        }

        if (eventType === 'guardrail_triggered') {
            const reason = payload.details?.reason || payload.reason || 'Guardrail triggered';
            if (!payload.resolved) {
                state.activeTask = { ...state.activeTask, status: 'paused', pause_reason: reason };
                updateGuardrailBanner();
            }
            renderEventCard({ ...event, content: reason });
            try { handleNotificationEvent('guardrail_triggered', { agent_id: agentId, ...payload, details: payload.details || { reason } }); } catch (e) { /* ignore */ }
            return;
        }

        if (eventType === 'approval_required') {
            handleApprovalEvent(event);
            return;
        }

        if (eventType === 'message_posted') {
            // Phase D2: message arrival → refresh the live context meter (debounced)
            scheduleContextRefresh(state.activeTask?.id);
            // Interactive question asked by an agent via MCP ask_user_question -> question card
            if (isInteractiveQuestionPayload(payload)) {
                if (payload.sender && activeStreamCards[payload.sender]) {
                    syncSplitStreamingCard(payload.sender, true);
                    delete activeStreamCards[payload.sender];
                }
                renderQuestionEventCard(payload);
                return;
            }
            // Avoid duplicating streamed agent response if we already streamed it
            if (payload.sender && payload.sender !== 'user' && activeStreamCards[payload.sender]) {
                syncSplitStreamingCard(payload.sender, true);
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
            syncSplitStreamingCard(agentId, true);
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
            const card = document.createElement('div');
            card.className = 'event-card agent';
            card.dataset.stopAgent = agentId;
            const ts = timestamp ? new Date(timestamp) : new Date();
            card.innerHTML = `
                ${renderAgentAvatarHtml(agent || agentId, agentName)}
                <div class="event-content">
                    <div class="event-header streaming-agent-header">
                        <span class="event-sender">${escapeHtml(agentName)}</span>
                        <span class="event-time">${formatTime(ts)}</span>
                        <span class="event-type-badge">live</span>
                        <button type="button" class="streaming-stop-btn" data-agent-id="${escapeHtml(agentId)}" title="Stop ${escapeHtml(agentName)}" aria-label="Stop ${escapeHtml(agentName)}">■</button>
                    </div>
                    <details class="thinking-box" hidden>
                        <summary class="thinking-summary">💭 Thinking…</summary>
                        <div class="thinking-body"></div>
                    </details>
                    <div class="tool-activity-list"></div>
                    <div class="event-message harness-markdown"></div>
                </div>
                <div class="message-actions">
                    <button class="message-action-btn" data-action="quote" aria-label="Quote" title="Quote message">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <path d="M3 21c3 0 7-1 7-8V5c0-1.25-.756-2.017-2-2H4c-1.25 0-2 .75-2 1.972V11c0 1.25.75 2 2 2 1 0 1 0 1 1v1c0 1-1 2-2 2s-1 .008-1 1.031V20c0 1 0 1 1 1z"></path>
                            <path d="M15 21c3 0 7-1 7-8V5c0-1.25-.757-2.017-2-2h-4c-1.25 0-2 .75-2 1.972V11c0 1.25.75 2 2 2h.75c0 2.25.25 4-2.75 4v3c0 1 0 1 1 1z"></path>
                        </svg>
                    </button>
                </div>
            `;
            tagStreamCard(card, agentId);
            markAgentUnread(agentId);
            els.chatMessages.appendChild(card);
            // Attach stop & quote button listeners
            card.querySelector('.streaming-stop-btn').addEventListener('click', (e) => {
                e.stopPropagation();
                stopAgent(agentId);
            });
            card.querySelector('[data-action="quote"]').addEventListener('click', () => {
                quoteMessageCard(card, agentName);
            });
            entry = {
                card,
                text: '',
                thoughtText: '',
                startedAt: Date.now(),
                usage: null,
                badgeEl: card.querySelector('.event-type-badge'),
                thinkingBox: card.querySelector('.thinking-box'),
                thinkingBody: card.querySelector('.thinking-body'),
                toolList: card.querySelector('.tool-activity-list'),
                toolCardsByKey: {},
                lastRunningCardByTool: {},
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
        entry.thinkingBody.innerHTML = linkifyFilePaths(entry.thoughtText);
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
        syncSplitStreamingCard(agentId, false);
    }

    // ==========================================
    // INTERACTIVE QUESTION CARD
    // ==========================================
    function isInteractiveQuestionPayload(payload) {
        return Boolean(payload)
            && payload.interactive_question === true
            && Array.isArray(payload.questions)
            && payload.questions.length > 0;
    }

    function buildQuestionCardHtml(payload) {
        const questions = Array.isArray(payload.questions) ? payload.questions : [];
        const blocks = questions.map((q, qi) => {
            if (!q || typeof q !== 'object') return '';
            const header = q.header ? escapeHtml(String(q.header)) : '';
            const questionText = escapeHtml(String(q.question || ''));
            const multiple = Boolean(q.multiple);
            const inputType = multiple ? 'checkbox' : 'radio';
            const options = Array.isArray(q.options) ? q.options : [];
            const groupName = `qgroup_${mutateId()}`;
            const optionCards = options.map((opt, oi) => {
                const label = typeof opt === 'string' ? opt : String(opt?.label ?? '');
                const description = typeof opt === 'object' && opt ? (opt.description || '') : '';
                const optId = `${groupName}_${qi}_${oi}`;
                return `
                    <label class="question-option" for="${optId}">
                        <input type="${inputType}" name="${groupName}_${qi}" value="${escapeHtml(label)}" id="${optId}">
                        <span class="question-option-body">
                            <span class="question-option-label">${escapeHtml(label)}</span>
                            ${description ? `<span class="question-option-desc">${escapeHtml(String(description))}</span>` : ''}
                        </span>
                    </label>
                `;
            }).join('');
            return `
                <div class="question-block" data-question-index="${qi}" data-multiple="${multiple ? 'true' : 'false'}">
                    ${header ? `<div class="question-header">${header}</div>` : ''}
                    <div class="question-text">${questionText}</div>
                    ${optionCards ? `<div class="question-options">${optionCards}</div>` : ''}
                    <input type="text" class="question-other-input" placeholder="Other / custom answer…" aria-label="Other / custom answer">
                </div>
            `;
        }).join('');

        return `
            <div class="question-card" data-answered="false">
                <div class="question-card-head">
                    <span class="question-card-badge">❓ Question</span>
                    <span class="question-card-status">Awaiting your answer</span>
                </div>
                <div class="question-card-body">
                    ${blocks}
                </div>
                <div class="question-card-actions">
                    <button type="button" class="btn btn-primary question-submit-btn">Submit Answer</button>
                </div>
            </div>
        `;
    }

    let questionIdCounter = 0;
    function mutateId() {
        return `q${++questionIdCounter}`;
    }

    function formatQuestionAnswer(question, selected, other) {
        const labels = Array.isArray(selected) ? selected.filter(Boolean) : [];
        let text = labels.join(', ');
        if (other && other.trim()) {
            text = text ? `${text}; ${other.trim()}` : other.trim();
        }
        if (!text) return '';
        const header = question && question.header ? `${question.header}: ` : '';
        return `${header}${text}`;
    }

    function collectQuestionAnswer(card) {
        const payloadHolder = card._questionPayload || {};
        const questions = Array.isArray(payloadHolder.questions) ? payloadHolder.questions : [];
        const blocks = card.querySelectorAll('.question-block');
        const answers = [];
        blocks.forEach((block, qi) => {
            const q = questions[qi] || {};
            const selected = Array.from(block.querySelectorAll('input[type="radio"]:checked, input[type="checkbox"]:checked'))
                .map(i => i.value);
            const other = block.querySelector('.question-other-input')?.value || '';
            const formatted = formatQuestionAnswer(q, selected, other);
            if (formatted) answers.push(formatted);
        });
        return answers.join(' | ');
    }

    async function submitQuestionAnswer(card, agentId) {
        if (!card || card.dataset.answered === 'true') return;
        const answer = collectQuestionAnswer(card);
        if (!answer) {
            alert('Please select an option or type an answer first.');
            return;
        }
        const target = card.dataset.questionAgent || agentId || 'agent';
        card.dataset.answered = 'true';
        card.classList.add('answered');

        const statusEl = card.querySelector('.question-card-status');
        if (statusEl) statusEl.textContent = `Answered: ${answer}`;
        card.querySelectorAll('input, button').forEach(el => { el.disabled = true; });

        try {
            await apiRequest('/api/message', {
                method: 'POST',
                body: { content: `@${target} ${answer}` }
            });
        } catch (err) {
            console.error('[HarnessMesh] Question answer send failed:', err);
            card.dataset.answered = 'false';
            card.classList.remove('answered');
            if (statusEl) statusEl.textContent = 'Awaiting your answer';
            card.querySelectorAll('input, button').forEach(el => { el.disabled = false; });
            alert(`Failed to send answer: ${err.message}`);
        }
    }

    function wireQuestionCard(card, agentId) {
        const submitBtn = card.querySelector('.question-submit-btn');
        if (submitBtn) {
            submitBtn.addEventListener('click', () => submitQuestionAnswer(card, agentId));
        }
        // "Other" text input clears exclusive radio when typed (free-text wins)
        card.querySelectorAll('.question-other-input').forEach(input => {
            input.addEventListener('input', () => {
                if (!input.value.trim()) return;
                const block = input.closest('.question-block');
                if (block && block.dataset.multiple !== 'true') {
                    block.querySelectorAll('input[type="radio"]').forEach(r => { r.checked = false; });
                }
            });
        });
    }

    function mountQuestionCard(cardInner, payload, agentId) {
        cardInner._questionPayload = payload;
        cardInner.dataset.questionAgent = payload.sender || agentId || '';
        wireQuestionCard(cardInner, agentId);
    }

    function getToolCardIcon(toolName) {
        const t = String(toolName || '').toLowerCase();
        if (['run_command', 'shell', 'bash', 'exec', 'terminal', 'command'].some(k => t.includes(k))) return '>_';
        if (['read_file', 'read', 'view_file'].some(k => t.includes(k))) return '📄';
        if (['edit_file', 'write_file', 'edit', 'write', 'replace_file_content'].some(k => t.includes(k))) return '✏️';
        if (['glob', 'grep', 'search', 'find_by_name'].some(k => t.includes(k))) return '🔍';
        return '⚙';
    }

    function isShellTool(toolName) {
        const t = String(toolName || '').toLowerCase();
        return ['run_command', 'shell', 'bash', 'exec', 'terminal', 'command'].some(k => t.includes(k));
    }

    function shortenToolPath(text) {
        if (!text) return '';
        let out = String(text);
        out = out.replace(/[A-Za-z]:[^\s"'`]*?[\\/]\.harness[\\/]worktrees[\\/][^\\/]+[\\/]/gi, '');
        out = out.replace(/[^\s"'`]*?[\\/]\.harness[\\/]worktrees[\\/][^\\/]+[\\/]/gi, '');
        if (state.repo) {
            const normRepo = state.repo.replace(/\\/g, '/').replace(/\/+$/, '');
            const winRepo = state.repo.replace(/\//g, '\\').replace(/\\+$/, '');
            if (normRepo) out = out.split(normRepo + '/').join('');
            if (winRepo) out = out.split(winRepo + '\\').join('');
        }
        return out;
    }

    function formatToolDetail(toolName, payload) {
        if (String(toolName || '').toLowerCase() === 'update_steps') {
            return 'Plan updated';
        }
        const raw = payload.detail ? String(payload.detail) : '';
        return shortenToolPath(raw);
    }

    function appendStreamToolCall(agentId, payload, timestamp) {
        if (payload.logged) return; // avoid duplicate orchestrator re-emit
        const entry = ensureStreamCard(agentId, timestamp);

        // Interactive question prompts render as a question card (never a red tool error)
        if (isInteractiveQuestionPayload(payload)) {
            const qKey = `question:${payload.call_id || mutateId()}`;
            let qCard = entry.toolCardsByKey[qKey];
            if (!qCard) {
                qCard = document.createElement('div');
                qCard.className = 'stream-question-slot';
                qCard.innerHTML = buildQuestionCardHtml(payload);
                entry.toolList.appendChild(qCard);
                entry.toolCardsByKey[qKey] = qCard;
                mountQuestionCard(
                    qCard.querySelector('.question-card'),
                    { ...payload, sender: payload.sender || agentId },
                    agentId
                );
            }
            els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
            syncSplitStreamingCard(agentId, false);
            return;
        }

        const toolName = payload.tool || 'tool';
        // Phase A: track single-line active task summary for the roster card
        if (!payload.logged) {
            const taskText = payload.summary
                || (payload.detail ? `${toolName} ${payload.detail}` : toolName);
            state.agentTasks[agentId] = String(taskText).replace(/\s+/g, ' ').trim().slice(0, 160);
        }
        const callId = payload.call_id ? String(payload.call_id) : '';
        const stepIdx = payload.step_index;
        const key = callId
            ? `call:${callId}`
            : (stepIdx !== undefined && stepIdx !== null ? `step:${stepIdx}` : null);

        let card = key ? entry.toolCardsByKey[key] : null;
        if (!card && entry.lastRunningCardByTool[toolName]) {
            card = entry.lastRunningCardByTool[toolName];
        }
        if (!card) {
            card = document.createElement('details');
            card.className = 'tool-card running';
            entry.toolList.appendChild(card);
            if (key) entry.toolCardsByKey[key] = card;
        }

        const st = String(payload.state || '').toUpperCase();
        const exitCode = payload.exit_code;
        const isError = Boolean(payload.is_error)
            || st === 'ERROR'
            || st === 'FAILED'
            || (typeof exitCode === 'number' && exitCode !== 0);
        const isDone = !isError && (st === 'DONE' || st === 'COMPLETED' || st === 'SUCCESS');
        const statusClass = isError ? 'error' : isDone ? 'done' : 'running';

        if (statusClass === 'running') {
            entry.lastRunningCardByTool[toolName] = card;
        } else if (entry.lastRunningCardByTool[toolName] === card) {
            delete entry.lastRunningCardByTool[toolName];
        }

        card.className = `tool-card ${statusClass}`;
        if (isError) {
            card.open = true;
        }

        const icon = getToolCardIcon(toolName);
        const rawDetail = payload.detail ? String(payload.detail) : '';
        const shortDetail = formatToolDetail(toolName, payload);
        const durText = typeof payload.duration === 'number' ? `${payload.duration.toFixed(1)}s` : '';
        const statusGlyph = isError ? '✕' : isDone ? '✓' : '◌';
        const showExit = (exitCode !== undefined && exitCode !== null)
            && (isShellTool(toolName) || typeof exitCode === 'number');

        const rawInput = payload.input !== undefined && payload.input !== null ? String(payload.input) : '';
        const showInput = rawInput && String(toolName).toLowerCase() !== 'update_steps';
        const cmdPrefix = isShellTool(toolName) && !rawInput.trim().startsWith('$') ? '$ ' : '';
        const rawOutput = payload.output !== undefined && payload.output !== null ? String(payload.output) : '';

        card.innerHTML = `
            <summary class="tool-card-summary">
                <span class="tool-card-summary-left">
                    <span class="tool-card-icon">${escapeHtml(icon)}</span>
                    <span class="tool-card-label">${escapeHtml(toolName)}</span>
                    ${shortDetail ? `<span class="tool-card-detail" title="${escapeHtml(rawDetail)}">${linkifyFilePaths(shortDetail)}</span>` : ''}
                </span>
                <span class="tool-card-meta">
                    ${showExit ? `<span class="tool-card-exit ${exitCode !== 0 ? 'nonzero' : ''}">exit ${escapeHtml(String(exitCode))}</span>` : ''}
                    ${durText ? `<span class="tool-card-duration">(${escapeHtml(durText)})</span>` : ''}
                    <span class="tool-card-status ${statusClass}" aria-label="${statusClass}">${statusGlyph}</span>
                    <span class="tool-card-chevron" aria-hidden="true">▸</span>
                </span>
            </summary>
            <div class="tool-card-body">
                ${showInput ? `<div class="tool-card-command">${escapeHtml(cmdPrefix)}${linkifyFilePaths(shortenToolPath(rawInput))}</div>` : ''}
                ${rawOutput
                    ? `<div class="tool-card-output-wrap">
                        <button type="button" class="tool-card-copy-btn">Copy</button>
                        <pre class="tool-card-output">${escapeHtml(rawOutput)}</pre>
                       </div>`
                    : `<div class="tool-card-empty">${statusClass === 'running' ? 'Running…' : 'No output'}</div>`
                }
            </div>
        `;

        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
        syncSplitStreamingCard(agentId, false);
    }

    function appendStreamToken(agentId, chunk, timestamp) {
        const entry = ensureStreamCard(agentId, timestamp);
        entry.text += chunk;
        entry.msgEl.innerHTML = formatRichText(entry.text);
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
        syncSplitStreamingCard(agentId, false);
    }

    function updateAgentStatusFromEvent(agentId, eventType) {
        const agent = state.agents.find(a => a.id === agentId);
        if (!agent) return;

        // Only actively running / thinking / streaming / tool-calling events mean 'working'.
        // Legacy 'agent_*' names are kept as aliases of those active states.
        const statusMap = {
            'agent_started': 'working',
            'agent_thinking': 'working',
            'agent_tool_call': 'working',
            'agent_tool_result': 'working',
            'agent_streaming': 'working',
            'agent_message': 'working',
            'token': 'working',
            'thought': 'working',
            'tool_call': 'working',
            'agent_done': 'done',
            'agent_idle': 'idle',
            'agent_ready': 'idle',
            'agent_connected': 'idle',
            'agent_error': 'error',
            'error': 'error',
            'agent_waiting': 'waiting',
            'agent_waiting_approval': 'waiting',
            'approval_required': 'waiting',
            'guardrail_triggered': 'paused'
        };

        const newStatus = normalizeAgentStatus(statusMap[eventType] || agent.status);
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
        const max = state.activeTask?.max_hops ?? 0;
        els.hopCounter.textContent = max > 0 ? `Hops: ${state.hopCount} / ${max}` : `Hops: ${state.hopCount}`;
        setStatusHops(state.hopCount, max);

        // Legacy sessions only: offer a one-click way to drop the hop cap.
        const removeLimitBtn = els.removeHopLimitBtn;
        if (removeLimitBtn) {
            const show = max > 0 && Boolean(state.activeTask?.id);
            removeLimitBtn.hidden = !show;
            removeLimitBtn.disabled = !show;
            removeLimitBtn.title = show
                ? `Remove hop limit (currently ${max}) — run this session with unlimited hops`
                : '';
        }
    }

    async function handleRemoveHopLimit() {
        const taskId = state.activeTask?.id;
        if (!taskId) return showToast('No active session', 'warning');

        const btn = els.removeHopLimitBtn;
        if (btn) btn.disabled = true;
        try {
            await apiRequest(`/api/tasks/${taskId}/max-hops`, {
                method: 'POST',
                body: { max_hops: 0 }
            });
            if (state.activeTask) state.activeTask.max_hops = 0;
            state.maxHops = 0;
            updateHopCounter();
            showToast('Hop limit removed — unlimited hops', 'success');

            // Refresh canonical state from the server
            const refreshed = await apiRequest('/api/state');
            handleStatePayload(refreshed);
        } catch (err) {
            console.error('[HarnessMesh] Failed to remove hop limit:', err);
            showToast(`Failed to remove hop limit: ${err.message}`, 'error');
            if (btn) btn.disabled = false;
        }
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

    // Window within which live activity (token/thought/tool/status) counts an
    // agent as genuinely "working" even if the server only sent a bare status.
    const AGENT_ACTIVITY_TTL_MS = 15000;

    /**
     * Effective display status for an agent card/tab/chip/status-bar entry.
     * A raw "working" status is only trusted when there is recent live
     * activity or an open streaming card for that agent; otherwise the agent
     * is shown as idle/ready (stale statuses from a previous run never leak
     * "WORKING" into the UI).
     */
    function getEffectiveAgentStatus(agent) {
        const norm = normalizeAgentStatus(agent?.status);
        if (norm !== 'working') return norm;
        const id = agent?.id;
        if (id && activeStreamCards[id]) return 'working';
        const last = id ? (state.agentLastActivity[id] || 0) : 0;
        if (last && (Date.now() - last) < AGENT_ACTIVITY_TTL_MS) return 'working';
        return 'idle';
    }

    function markAgentActivity(agentId) {
        if (!agentId) return;
        state.agentLastActivity[agentId] = Date.now();
    }

    function getSessionAgentsWithEffectiveStatus() {
        return getSessionAgents().map(a => a && typeof a === 'object'
            ? { ...a, status: getEffectiveAgentStatus(a) }
            : a);
    }

    function syncStatusBarAgents() {
        setStatusAgents(getSessionAgentsWithEffectiveStatus());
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
        // Preserve focus on an open roster select while live updates rebuild the list
        const active = document.activeElement;
        let focusSelect = null;
        if (active && els.agentRoster?.contains(active) && active.matches('select')) {
            focusSelect = { agentId: active.dataset.agentId, cls: active.className };
        }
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

            const statusClass = getEffectiveAgentStatus(agent);
            const isWorking = statusClass === 'working';

            const models = getAgentModels(agent);
            const hasCurrentModel = models.some(m => m.id === agent.model);
            const currentModelOption = hasCurrentModel || !agent.model
                ? ''
                : `<option value="${escapeHtml(agent.model)}" selected>${escapeHtml(agent.model)}</option>`;
            const modelOptions = currentModelOption + models.map(m =>
                `<option value="${escapeHtml(m.id)}" ${agent.model === m.id ? 'selected' : ''}>${escapeHtml(m.label || m.id)}</option>`
            ).join('');

            // Phase A: colored status badge + single-line active task summary
            const statusLabel = ({
                working: 'Working',
                waiting: 'Waiting',
                paused: 'Paused',
                error: 'Error',
                done: 'Done',
                idle: 'Idle'
            })[statusClass] || 'Idle';
            const taskSummary = state.agentTasks[agent.id]
                || (typeof agent.current_task === 'string' ? agent.current_task : '')
                || (typeof agent.active_task === 'string' ? agent.active_task : '');
            const taskSummaryHtml = taskSummary
                ? `<div class="agent-task-summary has-task" title="${escapeHtml(taskSummary)}">${escapeHtml(taskSummary)}</div>`
                : '';

            // Phase A: per-agent cost/token bar
            const usage = state.agentUsage[agent.id] || { tokens: 0, costUsd: 0 };
            const totalTokens = typeof usage.tokens === 'number' ? usage.tokens : 0;
            const maxTokens = Math.max(1, ...Object.values(state.agentUsage).map(u => u?.tokens || 0), totalTokens);
            const usagePct = totalTokens > 0 ? Math.max(4, Math.round((totalTokens / maxTokens) * 100)) : 0;
            const tokenLabel = totalTokens >= 1000 ? `${(totalTokens / 1000).toFixed(1)}k` : String(totalTokens);
            const costLabel = typeof usage.costUsd === 'number' && usage.costUsd > 0 ? `$${usage.costUsd.toFixed(2)}` : '$0.00';

            li.innerHTML = `
                <div class="agent-row-top">
                    <span class="agent-status ${escapeHtml(statusClass)}" title="${escapeHtml(statusClass)}"></span>
                    <div class="agent-info">
                        <div class="agent-name" title="${escapeHtml(agent.name || agent.id)}">${escapeHtml(agent.name || agent.id)}</div>
                    </div>
                    <span class="agent-status-badge ${escapeHtml(statusClass)}" data-status="${escapeHtml(statusClass)}">${escapeHtml(statusLabel)}</span>
                </div>
                <div class="agent-row-controls">
                    <select class="agent-permission" data-agent-id="${escapeHtml(agent.id)}" aria-label="Permission for ${escapeHtml(agent.name)}">
                        <option value="read_only" ${agent.permission_profile === 'read_only' ? 'selected' : ''}>Read Only</option>
                        <option value="worktree_write" ${agent.permission_profile === 'worktree_write' ? 'selected' : ''}>Worktree Write</option>
                        <option value="ask_approval" ${agent.permission_profile === 'ask_approval' ? 'selected' : ''}>Ask Approval</option>
                        <option value="turbo" ${agent.permission_profile === 'turbo' ? 'selected' : ''}>⚡ Turbo (Full)</option>
                    </select>
                    ${isWorking ? `<button type="button" class="agent-stop-btn" data-agent-id="${escapeHtml(agent.id)}" title="Stop ${escapeHtml(agent.name)}" aria-label="Stop ${escapeHtml(agent.name)}">■</button>` : ''}
                    <button type="button" class="agent-remove-btn" data-agent-id="${escapeHtml(agent.id)}" title="Remove @${escapeHtml(agent.id)} from this chat" aria-label="Remove ${escapeHtml(agent.name)}">×</button>
                </div>
                ${taskSummaryHtml}
                <select class="agent-model-select" data-agent-id="${escapeHtml(agent.id)}" aria-label="Model for ${escapeHtml(agent.name)}">
                    ${modelOptions}
                </select>
                <div class="agent-usage-bar" title="Tokens: ${escapeHtml(String(totalTokens))} · Cost: ${escapeHtml(costLabel)}">
                    <span class="agent-usage-track" aria-hidden="true"><span class="agent-usage-fill" style="width:${usagePct}%"></span></span>
                    <span class="agent-usage-cost">${escapeHtml(costLabel)}</span>
                    <span class="agent-usage-tokens">${escapeHtml(tokenLabel)} tok</span>
                </div>
            `;

            els.agentRoster.appendChild(li);
            applyModelRecToSelect(li.querySelector('.agent-model-select'));
        });

        // Attach permission & model change listeners
        els.agentRoster.querySelectorAll('.agent-permission').forEach(select => {
            select.addEventListener('change', handlePermissionChange);
        });
        els.agentRoster.querySelectorAll('.agent-model-select').forEach(select => {
            select.addEventListener('change', handleModelChangeWithCustom);
        });
        els.agentRoster.querySelectorAll('.agent-remove-btn').forEach(btn => {
            btn.addEventListener('click', handleRemoveAgentFromSession);
        });
        // Attach stop button listeners
        els.agentRoster.querySelectorAll('.agent-stop-btn').forEach(btn => {
            btn.addEventListener('click', (e) => {
                const agentId = e.currentTarget.dataset.agentId;
                stopAgent(agentId);
            });
        });

        // Restore focus to the rebuilt select (matches on data-agent-id)
        if (focusSelect && focusSelect.agentId) {
            const escapedId = (typeof CSS !== 'undefined' && CSS.escape)
                ? CSS.escape(focusSelect.agentId)
                : String(focusSelect.agentId).replace(/["\\]/g, '\\$&');
            const targetCls = (focusSelect.cls || 'agent-model-select').split(' ')[0];
            const restored = els.agentRoster.querySelector(`select.${targetCls}[data-agent-id="${escapedId}"]`)
                || els.agentRoster.querySelector('select[data-agent-id="' + escapedId + '"]');
            if (restored) {
                try { restored.focus({ preventScroll: true }); } catch (e) {}
            }
        }

        // Phase D2: paint the live context meter row under each agent card
        paintAgentContext();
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

            const statusClass = getEffectiveAgentStatus(agent);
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
    let messageIdCounter = 0;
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

        // Prefer real DB message ID from event payload so retry/edit/rewind work on live cards
        const messageId = (event.payload && event.payload.id)
            || event.message_id
            || event.id
            || `msg_${++messageIdCounter}_${Date.now()}`;

        let cardClass = 'event-card system';
        let avatarHtml = '<div class="event-avatar">⚙</div>';

        if (agentId === 'user' || eventType === 'user_message') {
            cardClass = 'event-card user';
            avatarHtml = '<div class="event-avatar">👤</div>';
        } else if (eventType === 'guardrail_triggered' || eventType === 'approval_required' || eventType === 'error') {
            cardClass = 'event-card error';
            avatarHtml = '<div class="event-avatar">⚠</div>';
        } else if (agent || resolveAgentAvatar(agentId, agentName)) {
            cardClass = 'event-card agent';
            avatarHtml = renderAgentAvatarHtml(agent || agentId, agentName);
        }

        let messageHtml = '';
        const content = event.content || event.message || JSON.stringify(event.payload || event, null, 2);

        if (typeof content === 'string') {
            messageHtml = formatRichText(content);
        } else {
            messageHtml = '<pre>' + escapeHtml(JSON.stringify(content, null, 2)) + '</pre>';
        }

        card.className = cardClass;
        card.dataset.messageId = messageId;
        if (typeof content === 'string') {
            card.dataset.rawContent = content;
        }
        card.innerHTML = `
            ${avatarHtml}
            <div class="event-content">
                <div class="event-header">
                    <span class="event-sender">${escapeHtml(agentName)}</span>
                    <span class="event-time">${formatTime(timestamp)}</span>
                    <span class="event-type-badge">${escapeHtml(eventType)}</span>
                </div>
                <div class="event-message harness-markdown">${messageHtml}</div>
            </div>
        `;

        // Add quote/retry/edit/rewind actions for user messages, and quote for agent messages
        if (agentId === 'user' || eventType === 'user_message') {
            const actionsHtml = `
                <div class="message-actions">
                    <button class="message-action-btn" data-action="quote" aria-label="Quote" title="Quote message">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <path d="M3 21c3 0 7-1 7-8V5c0-1.25-.756-2.017-2-2H4c-1.25 0-2 .75-2 1.972V11c0 1.25.75 2 2 2 1 0 1 0 1 1v1c0 1-1 2-2 2s-1 .008-1 1.031V20c0 1 0 1 1 1z"></path>
                            <path d="M15 21c3 0 7-1 7-8V5c0-1.25-.757-2.017-2-2h-4c-1.25 0-2 .75-2 1.972V11c0 1.25.75 2 2 2h.75c0 2.25.25 4-2.75 4v3c0 1 0 1 1 1z"></path>
                        </svg>
                    </button>
                    <button class="message-action-btn" data-action="retry" aria-label="Retry" title="Retry">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <polyline points="1 4 1 10 7 10"></polyline>
                            <path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"></path>
                        </svg>
                    </button>
                    <button class="message-action-btn" data-action="edit" aria-label="Edit" title="Edit">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path>
                            <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path>
                        </svg>
                    </button>
                    <button class="message-action-btn rewind-btn" data-action="rewind" aria-label="Rewind here" title="Rewind here">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"></path>
                            <path d="M3 3v5h5"></path>
                        </svg>
                    </button>
                </div>
            `;
            card.innerHTML += actionsHtml;
            // Attach event listeners
            card.querySelector('[data-action="quote"]').addEventListener('click', () => quoteMessageCard(card, agentName));
            card.querySelector('[data-action="retry"]').addEventListener('click', () => retryMessage(messageId));
            card.querySelector('[data-action="edit"]').addEventListener('click', () => editMessage(messageId));
            card.querySelector('[data-action="rewind"]').addEventListener('click', () => handleRewindMessage(messageId));
            tagStreamCard(card, 'user', extractMentionTargets(typeof content === 'string' ? content : ''));
        } else {
            if (cardClass.includes('agent')) {
                card.innerHTML += `
                    <div class="message-actions">
                        <button class="message-action-btn" data-action="quote" aria-label="Quote" title="Quote message">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                <path d="M3 21c3 0 7-1 7-8V5c0-1.25-.756-2.017-2-2H4c-1.25 0-2 .75-2 1.972V11c0 1.25.75 2 2 2 1 0 1 0 1 1v1c0 1-1 2-2 2s-1 .008-1 1.031V20c0 1 0 1 1 1z"></path>
                                <path d="M15 21c3 0 7-1 7-8V5c0-1.25-.757-2.017-2-2h-4c-1.25 0-2 .75-2 1.972V11c0 1.25.75 2 2 2h.75c0 2.25.25 4-2.75 4v3c0 1 0 1 1 1z"></path>
                            </svg>
                        </button>
                    </div>
                `;
                card.querySelector('[data-action="quote"]').addEventListener('click', () => quoteMessageCard(card, agentName));
            }
            tagStreamCard(card, agentId);
            markAgentUnread(agentId);
        }
        els.chatMessages.appendChild(card);
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
        syncSplitPanesIfOpen();
    }

    function renderQuestionEventCard(payload) {
        const welcome = els.chatMessages.querySelector('.welcome-message');
        if (welcome) welcome.remove();

        const agentId = payload.sender || 'system';
        const agent = state.agents.find(a => a.id === agentId);
        const agentName = agent?.name || agentId;

        const card = document.createElement('div');
        card.className = 'event-card agent question-event-card';
        card.innerHTML = `
            ${renderAgentAvatarHtml(agent || agentId, agentName)}
            <div class="event-content">
                <div class="event-header">
                    <span class="event-sender">${escapeHtml(agentName)}</span>
                    <span class="event-time">${formatTime(new Date())}</span>
                    <span class="event-type-badge">question</span>
                </div>
                ${buildQuestionCardHtml(payload)}
            </div>
        `;
        tagStreamCard(card, agentId);
        markAgentUnread(agentId);
        mountQuestionCard(card.querySelector('.question-card'), payload, agentId);
        els.chatMessages.appendChild(card);
        els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
        syncSplitPanesIfOpen();
    }

    // ==========================================
    // ACTION HANDLERS
    // ==========================================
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
            setStatusModel(getActiveModelLabel());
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

    async function checkMergeConflicts(agentId) {
        try {
            const data = await apiRequest(`/api/worktree/${agentId}/check-merge`, { method: 'GET' });
            if (data.has_conflicts) {
                showConflictBanner(data.conflicting_files, data.summary);
            }
        } catch (err) {
            console.warn('[HarnessMesh] Conflict check failed:', err);
        }
    }

    function showConflictBanner(conflictingFiles, summary) {
        if (!els.conflictBanner || !els.conflictFiles) return;

        const filesText = conflictingFiles.length > 0
            ? conflictingFiles.slice(0, 3).join(', ') + (conflictingFiles.length > 3 ? ` +${conflictingFiles.length - 3} more` : '')
            : 'Unknown files';

        els.conflictFiles.textContent = filesText;
        els.conflictBanner.hidden = false;
    }

    async function handleDiscard() {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect.value;
        if (!agentId) return;

        if (!confirm(`Discard ALL changes (committed and uncommitted) on worktree for ${agentId}? This resets the branch to the base branch HEAD and cannot be undone.`)) return;

        setDisabled(els.discardBtn, true);
        try {
            const result = await apiRequest(`/api/worktree/${agentId}/discard`, { method: 'POST' });
            alert(`Worktree discarded:\n${result.message || 'Completed'}`);
            // Refresh diff to show updated state
            await handleRefreshDiff();
        } catch (err) {
            console.error('[HarnessMesh] Discard failed:', err);
            alert(`Discard failed: ${err.message}`);
        } finally {
            setDisabled(els.discardBtn, false);
        }
    }

    async function handleMerge() {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect.value;
        if (!agentId) return;

        // Check conflicts first
        try {
            const conflictData = await apiRequest(`/api/worktree/${agentId}/check-merge`, { method: 'GET' });
            if (conflictData.has_conflicts) {
                if (!confirm(`Merge conflicts detected in ${conflictData.conflicting_files.length} file(s). Merge anyway?`)) {
                    return;
                }
            }
        } catch (err) {
            console.warn('[HarnessMesh] Pre-merge conflict check failed:', err);
        }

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

    async function handleAskAgentResolve() {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect.value;
        if (!agentId) return;

        try {
            const result = await apiRequest(`/api/worktree/${agentId}/resolve-conflicts`, {
                method: 'POST',
                body: {}
            });
            alert(`Agent prompted to resolve conflicts:\n${result.message || 'Prompt sent'}`);
        } catch (err) {
            console.error('[HarnessMesh] Ask agent to resolve failed:', err);
            alert(`Failed to prompt agent: ${err.message}`);
        }
    }

    // ==========================================
    // PHASE C: WORKSPACE FILES & @file: AUTOCOMPLETE
    // ==========================================
    // NOTE: renderDiff() lives in the P1B diff view section (unified + split modes).
    // Load workspace files for the @file: picker AND refresh the sidebar file explorer.
    async function loadWorkspaceFiles() {
        try {
            const data = await apiRequest('/api/workspace/files', { method: 'GET' });
            state.workspaceFiles = data.files || [];
            console.log(`[HarnessMesh] Loaded ${state.workspaceFiles.length} workspace files`);
            renderFileExplorer();
        } catch (err) {
            console.warn('[HarnessMesh] Failed to load workspace files:', err);
            state.workspaceFiles = [];
            renderFileExplorer();
        }
    }

    function showAutocompletePopup(query) {
        const popup = els.autocompletePopup;
        if (!popup) return;

        const filtered = state.workspaceFiles
            .filter(f => f.toLowerCase().includes(query.toLowerCase()))
            .slice(0, 20);

        if (filtered.length === 0) {
            popup.hidden = true;
            state.autocompleteActive = false;
            return;
        }

        state.autocompleteItems = filtered;
        state.autocompleteIndex = -1;

        popup.innerHTML = filtered.map(file => `
            <div class="autocomplete-item" data-path="${escapeHtml(file)}">
                <span class="autocomplete-item-icon">${getFileIcon(file)}</span>
                <span class="autocomplete-item-path">${highlightMatch(file, query)}</span>
            </div>
        `).join('');

        // Position popup near chat input
        const inputRect = els.chatInput.getBoundingClientRect();
        popup.style.left = `${inputRect.left}px`;
        popup.style.top = `${inputRect.top - popup.offsetHeight - 8}px`;
        popup.hidden = false;
        state.autocompleteActive = true;

        // Attach click handlers
        popup.querySelectorAll('.autocomplete-item').forEach(item => {
            item.addEventListener('click', () => {
                insertFileReference(item.dataset.path);
            });
        });
    }

    function hideAutocompletePopup() {
        const popup = els.autocompletePopup;
        if (popup) {
            popup.hidden = true;
        }
        state.autocompleteActive = false;
        state.autocompleteItems = [];
        state.autocompleteIndex = -1;
    }

    function navigateAutocomplete(direction) {
        if (!state.autocompleteActive || state.autocompleteItems.length === 0) return;

        const items = els.autocompletePopup.querySelectorAll('.autocomplete-item');
        if (items.length === 0) return;

        // Remove current selection
        if (state.autocompleteIndex >= 0 && state.autocompleteIndex < items.length) {
            items[state.autocompleteIndex].classList.remove('selected');
        }

        // Calculate new index
        state.autocompleteIndex += direction;
        if (state.autocompleteIndex < 0) state.autocompleteIndex = items.length - 1;
        if (state.autocompleteIndex >= items.length) state.autocompleteIndex = 0;

        // Add selection to new item
        items[state.autocompleteIndex].classList.add('selected');
        items[state.autocompleteIndex].scrollIntoView({ block: 'nearest' });
    }

    function selectAutocompleteItem() {
        if (!state.autocompleteActive || state.autocompleteIndex < 0) return;
        const items = els.autocompletePopup.querySelectorAll('.autocomplete-item');
        if (state.autocompleteIndex < items.length) {
            insertFileReference(items[state.autocompleteIndex].dataset.path);
        }
    }

    function insertFileReference(filePath) {
        const input = els.chatInput;
        const currentValue = input.value;
        const mention = `@file:${filePath} `;

        // Replace @file:query with the full path
        const atFileIndex = currentValue.lastIndexOf('@file:');
        if (atFileIndex >= 0) {
            // Find the end of the current query (space or end of string)
            const queryEnd = currentValue.indexOf(' ', atFileIndex);
            if (queryEnd >= 0) {
                input.value = currentValue.slice(0, atFileIndex) + mention + currentValue.slice(queryEnd + 1);
            } else {
                input.value = currentValue.slice(0, atFileIndex) + mention;
            }
        } else {
            input.value = currentValue + (currentValue ? ' ' : '') + mention;
        }

        hideAutocompletePopup();
        input.focus();
        // Move cursor to end
        input.setSelectionRange(input.value.length, input.value.length);
    }

    // Handle @file: and /command /skill autocomplete + auto-resize in chat input
    function handleChatInputAutocomplete(e) {
        const input = e.target;
        const value = input.value;
        const cursorPos = input.selectionStart;

        autoResizeChatInput();

        const beforeCursor = value.slice(0, cursorPos);

        // 1. Check @file: autocomplete
        const atFileMatch = beforeCursor.match(/@file:([^\s]*)$/);
        if (atFileMatch) {
            hideSlashPopup();
            showAutocompletePopup(atFileMatch[1]);
            return;
        }
        hideAutocompletePopup();

        // 2. Check /command or /skill autocomplete (at start or after whitespace, e.g. "@opencode /vibe")
        const slashMatch = beforeCursor.match(/(?:^|\s)\/([^\s]*)$/);
        if (slashMatch) {
            showSlashPopup(slashMatch[1]);
        } else {
            hideSlashPopup();
        }
    }

    // Handle keyboard navigation in autocomplete
    function handleChatInputKeydown(e) {
        const input = e.target;
        const value = input.value;
        const cursorPos = input.selectionStart;

        // Handle autocomplete popups first (they take priority)
        if (state.autocompleteActive) {
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                navigateAutocomplete(1);
                return;
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                navigateAutocomplete(-1);
                return;
            } else if (e.key === 'Enter' || e.key === 'Tab') {
                e.preventDefault();
                selectAutocompleteItem();
                return;
            } else if (e.key === 'Escape') {
                hideAutocompletePopup();
                return;
            }
        }

        if (state.slashPopupActive) {
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                navigateSlashPopup(1);
                return;
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                navigateSlashPopup(-1);
                return;
            } else if (e.key === 'Enter' || e.key === 'Tab') {
                e.preventDefault();
                selectSlashPopupItem();
                return;
            } else if (e.key === 'Escape') {
                hideSlashPopup();
                return;
            }
        }

        if (e.key === 'Escape' && state.editingMessageId) {
            e.preventDefault();
            cancelEditMessage({ clearInput: true });
            return;
        }

        if (e.key === 'Escape' && state.quotedMessage) {
            e.preventDefault();
            clearQuotedMessage();
            return;
        }

        // Handle command palette
        if (state.commandPaletteOpen) {
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                navigateCommandPalette(1);
                return;
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                navigateCommandPalette(-1);
                return;
            } else if (e.key === 'Enter') {
                e.preventDefault();
                selectCommandPaletteItem(state.commandPaletteIndex);
                return;
            } else if (e.key === 'Escape') {
                closeCommandPalette();
                return;
            }
        }

        // Tab: insert 2 spaces (when no popup active)
        if (e.key === 'Tab' && !state.autocompleteActive && !state.slashPopupActive) {
            e.preventDefault();
            const start = input.selectionStart;
            const end = input.selectionEnd;
            input.value = value.slice(0, start) + '  ' + value.slice(end);
            input.setSelectionRange(start + 2, start + 2);
            autoResizeChatInput();
            return;
        }

        // Enter: send message (when no popup active and not Shift+Enter)
        if (e.key === 'Enter' && !e.shiftKey && !state.autocompleteActive && !state.slashPopupActive) {
            e.preventDefault();
            handleSendMessage();
            return;
        }

        // ArrowUp/Down: cycle prompt history (when cursor at start/end of input)
        if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && !state.autocompleteActive && !state.slashPopupActive) {
            const isFirstLine = cursorPos <= value.indexOf('\n') + 1 || value.indexOf('\n') === -1;
            const isLastLine = cursorPos >= value.lastIndexOf('\n') || value.indexOf('\n') === -1;
            if ((e.key === 'ArrowUp' && isFirstLine) || (e.key === 'ArrowDown' && isLastLine)) {
                e.preventDefault();
                cyclePromptHistory(e.key === 'ArrowUp' ? -1 : 1);
                return;
            }
        }

        // Ctrl+K: open command palette
        if (e.ctrlKey && e.key === 'k') {
            e.preventDefault();
            openCommandPalette();
            return;
        }
    }

    // Handle blur to hide autocomplete (with delay for click handling)
    function handleChatInputBlur() {
        setTimeout(() => {
            hideAutocompletePopup();
            hideSlashPopup();
        }, 200);
    }

    function autoResizeChatInput() {
        const input = els.chatInput;
        input.style.height = 'auto';
        input.style.height = Math.min(input.scrollHeight, 200) + 'px';
    }

    function cyclePromptHistory(direction) {
        if (state.promptHistory.length === 0) return;
        if (state.promptHistoryIndex === -1) {
            // Save current input as temporary
            state.tempPrompt = els.chatInput.value;
        }
        state.promptHistoryIndex = Math.max(0, Math.min(state.promptHistory.length - 1, state.promptHistoryIndex + direction));
        const prompt = state.promptHistory[state.promptHistoryIndex];
        els.chatInput.value = prompt;
        els.chatInput.setSelectionRange(prompt.length, prompt.length);
        autoResizeChatInput();
    }

    async function handleChatInputPaste(e) {
        const items = e.clipboardData?.items;
        if (!items) return;
        for (const item of items) {
            if (item.type.startsWith('image/')) {
                e.preventDefault();
                const file = item.getAsFile();
                if (file) {
                    await uploadImageAttachment(file);
                }
            }
        }
    }

    async function uploadImageAttachment(file) {
        try {
            const base64 = await readFileAsBase64(file);
            const result = await apiRequest('/api/workspace/attachments', {
                method: 'POST',
                body: { filename: file.name, content_base64: base64 }
            });
            state.attachments.push({
                name: file.name,
                path: result.relative_path,
                size: result.size,
            });
            renderAttachmentChips();
            showToast('Image attached', 'success');
        } catch (err) {
            showToast(`Image upload failed: ${err.message}`, 'error');
        }
    }

    // ==========================================
    // PHASE C: DRAG & DROP ATTACHMENTS
    // ==========================================
    function setupDragAndDrop() {
        const dropZone = els.chatCanvas; // Use the whole chat canvas as drop zone

        ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(eventName => {
            dropZone.addEventListener(eventName, preventDefaults, false);
            document.body.addEventListener(eventName, preventDefaults, false);
        });

        ['dragenter', 'dragover'].forEach(eventName => {
            dropZone.addEventListener(eventName, highlightDropZone, false);
        });

        ['dragleave', 'drop'].forEach(eventName => {
            dropZone.addEventListener(eventName, unhighlightDropZone, false);
        });

        dropZone.addEventListener('drop', handleDrop, false);
    }

    function preventDefaults(e) {
        e.preventDefault();
        e.stopPropagation();
    }

    function highlightDropZone() {
        els.chatCanvas.classList.add('drag-over');
    }

    function unhighlightDropZone() {
        els.chatCanvas.classList.remove('drag-over');
    }

    async function handleDrop(e) {
        const dt = e.dataTransfer;
        const files = dt.files;

        if (!files.length) return;

        for (const file of Array.from(files)) {
            await addAttachment(file);
        }
    }

    async function addAttachment(file) {
        // Validate file type (images, logs, text)
        const allowedTypes = [
            'image/', 'text/', 'application/json', 'application/xml',
            'application/javascript', 'application/typescript'
        ];
        const isAllowed = allowedTypes.some(t => file.type.startsWith(t)) ||
            ['.log', '.txt', '.md', '.json', '.yaml', '.yml', '.toml', '.xml'].some(ext => file.name.endsWith(ext));

        if (!isAllowed) {
            alert(`File type not supported: ${file.name}`);
            return;
        }

        // Check size (10 MB)
        if (file.size > 10 * 1024 * 1024) {
            alert(`File too large: ${file.name} (max 10 MB)`);
            return;
        }

        // Read as base64
        const base64 = await readFileAsBase64(file);

        // Upload to server
        try {
            const result = await apiRequest('/api/workspace/attachments', {
                method: 'POST',
                body: {
                    filename: file.name,
                    content_base64: base64,
                }
            });

            // Add to pending attachments
            state.attachments.push({
                name: file.name,
                path: result.relative_path,
                size: result.size,
            });

            renderAttachmentChips();
        } catch (err) {
            console.error('[HarnessMesh] Attachment upload failed:', err);
            alert(`Failed to upload attachment: ${err.message}`);
        }
    }

    function readFileAsBase64(file) {
        return new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => {
                const result = reader.result;
                const base64 = result.split(',')[1];
                resolve(base64);
            };
            reader.onerror = reject;
            reader.readAsDataURL(file);
        });
    }

    function renderAttachmentChips() {
        const container = els.attachmentChips;
        if (!container) return;

        container.innerHTML = state.attachments.map((att, index) => `
            <div class="attachment-chip" data-index="${index}">
                <span class="attachment-chip-name">${getFileIcon(att.name)} ${escapeHtml(att.name)}</span>
                <button class="attachment-chip-remove" data-index="${index}" aria-label="Remove attachment">×</button>
            </div>
        `).join('');

        // Attach remove handlers
        container.querySelectorAll('.attachment-chip-remove').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                const index = parseInt(btn.dataset.index, 10);
                removeAttachment(index);
            });
        });
    }

    function removeAttachment(index) {
        state.attachments.splice(index, 1);
        renderAttachmentChips();
    }

    function getAttachmentsForMessage() {
        return state.attachments.map(att => att.path);
    }

    function clearAttachments() {
        state.attachments = [];
        renderAttachmentChips();
    }

    // ==========================================
    // PHASE C: SHARED SCRATCHPAD / TASK SPEC
    // ==========================================
    async function loadScratchpad() {
        try {
            const data = await apiRequest('/api/task/scratchpad', { method: 'GET' });
            state.scratchpadContent = data.content || '';
            if (els.scratchpadTextarea) {
                els.scratchpadTextarea.value = state.scratchpadContent;
            }
        } catch (err) {
            console.warn('[HarnessMesh] Failed to load scratchpad:', err);
        }
    }

    // Wave 1B versions of openScratchpad/closeScratchpad/saveScratchpad are defined earlier
    // with support for both Task Scratchpad and Project Rules (HARNESS.md) tabs.
    // The toggleScratchpad function is kept for backward compatibility.
    function toggleScratchpad() {
        if (state.scratchpadOpen) {
            closeScratchpad();
        } else {
            openScratchpad('scratchpad');
        }
    }

    // ==========================================
    // PHASE C: VERIFICATION GATE
    // ==========================================
    async function runVerification(agentId, command) {
        if (!agentId) return;

        showElement(els.verifySection, true);
        showElement(els.verifyResult, false);
        showElement(els.verifySendFailureBtn, false);
        setDisabled(els.verifyBtn, true);
        els.verifyBtn.textContent = 'Running...';

        try {
            const result = await apiRequest(`/api/worktree/${agentId}/verify`, {
                method: 'POST',
                body: { command: command || null }
            });

            state.verifyState = result;
            renderVerificationResult(result);

            if (!result.passed) {
                showElement(els.verifySendFailureBtn, true);
            }
        } catch (err) {
            console.error('[HarnessMesh] Verification failed:', err);
            alert(`Verification failed: ${err.message}`);
        } finally {
            setDisabled(els.verifyBtn, false);
            els.verifyBtn.textContent = 'Run';
        }
    }

    function renderVerificationResult(result) {
        const resultEl = els.verifyResult;
        const badgeEl = els.verifyBadge;
        const outputEl = els.verifyOutput;

        if (!resultEl || !badgeEl || !outputEl) return;

        resultEl.className = 'verify-result ' + (result.passed ? 'passed' : 'failed');
        badgeEl.textContent = result.passed ? 'PASS' : 'FAIL';
        outputEl.textContent = `$ ${result.command}\n${result.output}`;

        showElement(resultEl, true);
    }

    async function sendFailureToAgent() {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect.value;
        if (!agentId || !state.verifyState) return;

        const { command, output } = state.verifyState;
        const message = `@${agentId} The verification command failed:\n\n\`\`\`bash\n$ ${command}\n${output}\n\`\`\`\n\nPlease fix the issues and re-run verification.`;

        try {
            await apiRequest('/api/message', {
                method: 'POST',
                body: { content: message }
            });
            alert('Failure sent to agent');
        } catch (err) {
            console.error('[HarnessMesh] Failed to send failure to agent:', err);
            alert(`Failed to send: ${err.message}`);
        }
    }

    // ==========================================
    // PHASE C: RICH DIFF VIEWER (UNIFIED/SPLIT TOGGLE)
    // ==========================================
    function toggleDiffView() {
        state.diffViewMode = state.diffViewMode === 'unified' ? 'split' : 'unified';
        updateDiffViewToggle();
        // Re-render current diff
        if (els.diffCode.textContent || els.diffSplitOldContent?.textContent) {
            // We need the raw diff text - store it when rendering
            if (state.lastDiffText) {
                renderDiff(state.lastDiffText);
                // Re-attach comment buttons after view toggle
                setTimeout(() => attachDiffCommentButtons(), 0);
            }
        }
    }

    function updateDiffViewToggle() {
        const btn = els.diffViewToggle;
        if (!btn) return;

        if (state.diffViewMode === 'unified') {
            btn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                <rect x="3" y="3" width="7" height="18" rx="1"></rect>
                <rect x="14" y="3" width="7" height="18" rx="1"></rect>
            </svg><span>Unified</span>`;
            btn.dataset.mode = 'unified';
            showElement(els.diffPre, true);
            showElement(els.diffSplitContainer, false);
        } else {
            btn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                <rect x="3" y="3" width="18" height="18" rx="1"></rect>
                <line x1="12" y1="3" x2="12" y2="21"></line>
            </svg><span>Split</span>`;
            btn.dataset.mode = 'split';
            showElement(els.diffPre, false);
            showElement(els.diffSplitContainer, true);
        }
        btn.classList.toggle('active', state.diffViewMode === 'split');
    }

    // ==========================================
    // PHASE B: FILE & HUNK-LEVEL DIFF MERGE / REVERT
    // ==========================================

    /**
     * Parse a unified git diff into structured file sections + hunks.
     * Returns [{ oldPath, newPath, path, headerLines, hunks: [{ header, lines }] }]
     * where each hunk's `lines` are raw unified-diff lines (including leading ' ', '+', '-').
     */
    function parseUnifiedDiffForActions(diffText) {
        const files = [];
        if (typeof diffText !== 'string' || !diffText.trim()) return files;
        const lines = diffText.split('\n');
        let file = null;
        let hunk = null;

        const ensureFile = () => {
            if (!file) {
                file = { oldPath: '', newPath: '', path: '', headerLines: [], hunks: [] };
                files.push(file);
            }
            return file;
        };

        for (let i = 0; i < lines.length; i++) {
            const line = lines[i];
            if (line.startsWith('diff --git ')) {
                const m = line.match(/^diff --git a\/(.+) b\/(.+)$/);
                file = {
                    oldPath: m ? m[1] : '',
                    newPath: m ? m[2] : '',
                    path: m ? m[2] : '',
                    headerLines: [line],
                    hunks: [],
                };
                files.push(file);
                hunk = null;
                continue;
            }
            if (line.startsWith('--- ') || line.startsWith('+++ ')) {
                const f = ensureFile();
                f.headerLines.push(line);
                if (line.startsWith('--- ')) {
                    const p = line.slice(4).replace(/^a\//, '').trim();
                    if (p && p !== '/dev/null') f.oldPath = p;
                } else {
                    const p = line.slice(4).replace(/^b\//, '').trim();
                    if (p && p !== '/dev/null') {
                        f.newPath = p;
                        f.path = p;
                    }
                }
                continue;
            }
            if (line.startsWith('@@')) {
                const f = ensureFile();
                hunk = { header: line, lines: [] };
                f.hunks.push(hunk);
                continue;
            }
            // File metadata lines between diff --git and the first hunk
            if (!hunk && file && (
                line.startsWith('index ') || line.startsWith('new file mode') ||
                line.startsWith('deleted file mode') || line.startsWith('old mode') ||
                line.startsWith('new mode') || line.startsWith('similarity index') ||
                line.startsWith('rename from ') || line.startsWith('rename to ') ||
                line.startsWith('copy from ') || line.startsWith('copy to ')
            )) {
                file.headerLines.push(line);
                if (line.startsWith('rename to ')) {
                    file.newPath = line.slice('rename to '.length).trim();
                    file.path = file.newPath;
                }
                continue;
            }
            if (hunk) {
                // Keep every line in the hunk (including no-newline markers)
                hunk.lines.push(line);
            }
        }

        // Normalize path fallback
        files.forEach(f => {
            if (!f.path) f.path = f.newPath || f.oldPath || '';
            // Trim trailing empty line artifact from the final hunk split
            f.hunks.forEach(h => {
                while (h.lines.length && h.lines[h.lines.length - 1] === '') {
                    // A blank line inside a diff is actually a context line " " — only drop
                    // a pure empty trailing element produced by split('\n').
                    h.lines.pop();
                }
            });
        });

        return files;
    }

    /** Build a minimal, valid unified patch for a single hunk of a file. */
    function buildHunkPatch(fileSection, hunk) {
        const patchLines = [];
        const file = fileSection || {};
        const oldPath = file.oldPath || file.newPath || file.path || '';
        const newPath = file.newPath || file.oldPath || file.path || '';
        // Header lines: prefer diff --git + ---/+++ already parsed; synthesize if missing.
        const headerLines = Array.isArray(file.headerLines) ? file.headerLines : [];
        const hasDiffGit = headerLines.some(l => l.startsWith('diff --git '));
        if (!hasDiffGit && oldPath && newPath) {
            patchLines.push(`diff --git a/${oldPath} b/${newPath}`);
        } else if (hasDiffGit) {
            const dg = headerLines.find(l => l.startsWith('diff --git '));
            if (dg) patchLines.push(dg);
        }
        const hasOld = headerLines.some(l => l.startsWith('--- '));
        const hasNew = headerLines.some(l => l.startsWith('+++ '));
        if (!hasOld) patchLines.push(`--- a/${oldPath}`);
        else patchLines.push(headerLines.find(l => l.startsWith('--- ')));
        if (!hasNew) patchLines.push(`+++ b/${newPath}`);
        else patchLines.push(headerLines.find(l => l.startsWith('+++ ')));

        patchLines.push(hunk.header);
        (Array.isArray(hunk.lines) ? hunk.lines : []).forEach(l => patchLines.push(l));

        // Terminate with newline so `git apply` parses the final line.
        return `${patchLines.join('\n')}\n`;
    }

    async function handleMergeFile(filePath) {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect?.value;
        if (!agentId) return showToast('No agent selected', 'warning');
        if (!filePath) return showToast('No file selected', 'warning');
        try {
            const result = await apiRequest(`/api/worktree/${encodeURIComponent(agentId)}/merge-files`, {
                method: 'POST',
                body: { files: [filePath] },
            });
            showToast(result?.message || `Merged ${filePath}`, 'success');
            await handleRefreshDiff();
        } catch (err) {
            console.error('[HarnessMesh] Merge file failed:', err);
            showToast(`Merge file failed: ${err.message || err}`, 'error');
        }
    }

    async function handleRevertFile(filePath) {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect?.value;
        if (!agentId) return showToast('No agent selected', 'warning');
        if (!filePath) return showToast('No file selected', 'warning');
        if (!confirm(`Revert all changes to ${filePath} on this worktree?`)) return;
        try {
            const result = await apiRequest(`/api/worktree/${encodeURIComponent(agentId)}/revert-files`, {
                method: 'POST',
                body: { files: [filePath] },
            });
            showToast(result?.message || `Reverted ${filePath}`, 'success');
            await handleRefreshDiff();
        } catch (err) {
            console.error('[HarnessMesh] Revert file failed:', err);
            showToast(`Revert file failed: ${err.message || err}`, 'error');
        }
    }

    async function handleApplyHunk(patch, action) {
        const agentId = state.selectedDiffAgent || els.diffAgentSelect?.value;
        if (!agentId) return showToast('No agent selected', 'warning');
        if (!patch) return showToast('Could not build hunk patch', 'warning');
        if (action === 'revert' && !confirm('Revert this hunk in the worktree?')) return;
        try {
            const result = await apiRequest(`/api/worktree/${encodeURIComponent(agentId)}/apply-hunk`, {
                method: 'POST',
                body: { patch, action: action === 'revert' ? 'revert' : 'merge' },
            });
            showToast(result?.message || (action === 'revert' ? 'Hunk reverted' : 'Hunk merged'), 'success');
            await handleRefreshDiff();
        } catch (err) {
            console.error(`[HarnessMesh] ${action} hunk failed:`, err);
            showToast(`${action === 'revert' ? 'Revert' : 'Merge'} hunk failed: ${err.message || err}`, 'error');
        }
    }

    // ==========================================
    // PHASE D4: DIFF HUNK CONTEXT ("ⓘ" - Why this change?)
    // ==========================================

    function jumpToHunkContextMessage(messageId) {
        if (!messageId || !els.chatMessages) return;
        const target = els.chatMessages.querySelector(`[data-message-id="${CSS.escape ? CSS.escape(String(messageId)) : String(messageId).replace(/"/g, '\\"')}"]`);
        if (!target) {
            showToast('Source message is not in the current chat view', 'info');
            return;
        }
        try { target.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch (e) {}
        target.classList.remove('hunk-context-flash');
        // Force reflow so re-adding the class replays the CSS animation
        void target.offsetWidth;
        target.classList.add('hunk-context-flash');
        setTimeout(() => target.classList.remove('hunk-context-flash'), 1900);
    }

    async function handleHunkContextClick(btn) {
        if (!btn) return;
        const hunkId = btn.dataset.hunkInfo || btn.closest('[data-hunk-id]')?.dataset.hunkId || '';
        const scopeRoot = btn.closest('#diffCode, #diffSplitContainer, #diffPre') || btn.parentElement?.parentElement || document;

        // Toggle off if a banner for this hunk is already open in this view
        // (split view renders the same hunk bar in both panes, so remove all matching banners
        // and reset the aria-expanded state on both info buttons)
        const existing = Array.from(scopeRoot.querySelectorAll('.diff-hunk-context-banner'))
            .filter(b => b.dataset.hunkId === hunkId);
        if (existing.length > 0) {
            existing.forEach(b => b.remove());
            scopeRoot.querySelectorAll('[data-hunk-info]').forEach(b => {
                if (b.dataset.hunkInfo === hunkId) b.setAttribute('aria-expanded', 'false');
            });
            return;
        }
        if (btn.classList.contains('is-loading')) return;

        const bar = btn.closest('.diff-split-hunk-bar, .diff-hunk-header, .diff-line');
        const file = btn.dataset.hunkFile || bar?.dataset.diffFile || bar?.dataset.hunkFile || '';
        const hunk_header = btn.dataset.hunkHeader || bar?.dataset.hunkHeader || '';
        const hunk_text = btn.dataset.hunkText || bar?.dataset.hunkText || '';

        const agentId = state.selectedDiffAgent || els.diffAgentSelect?.value;
        if (!agentId) return showToast('No agent selected', 'warning');

        const infoButtonsInScope = () => scopeRoot.querySelectorAll('[data-hunk-info]');
        const setExpanded = (val) => {
            infoButtonsInScope().forEach(b => {
                if (b.dataset.hunkInfo === hunkId) b.setAttribute('aria-expanded', val ? 'true' : 'false');
            });
        };
        btn.classList.add('is-loading');
        setExpanded(true);
        let data;
        try {
            data = await apiRequest(`/api/worktree/${encodeURIComponent(agentId)}/hunk-context`, {
                method: 'POST',
                body: {
                    file,
                    hunk_header,
                    hunk_text,
                    task_id: state.activeTask?.id,
                },
            });
        } catch (err) {
            console.error('[HarnessMesh] Hunk context failed:', err);
            infoButtonsInScope().forEach(b => b.classList.remove('is-loading'));
            setExpanded(false);
            showToast(`Hunk context failed: ${err.message || err}`, 'error');
            return;
        }
        infoButtonsInScope().forEach(b => b.classList.remove('is-loading'));

        // View may have re-rendered while awaiting; bail if the button is gone
        if (!btn.isConnected) return;

        const found = data && data.found === true;
        const sender = found ? String(data.sender || 'context') : '';
        const rawSummary = found ? String(data.summary || '') : '';
        // One-line rationale summary: collapse whitespace and trim
        const summary = found && rawSummary
            ? rawSummary.replace(/\s+/g, ' ').trim()
            : '';
        const messageId = found && data.message_id ? String(data.message_id) : '';

        const buildBanner = () => {
            const banner = document.createElement('div');
            banner.className = 'diff-hunk-context-banner' + (found ? '' : ' is-empty');
            banner.dataset.hunkId = hunkId;
            if (found && summary) {
                banner.innerHTML =
                    `<span class="diff-hunk-context-sender">${escapeHtml(sender)}</span>` +
                    `<span class="diff-hunk-context-summary">${escapeHtml(summary)}</span>` +
                    (messageId ? `<button type="button" class="diff-hunk-context-jump" title="Jump to source message">Jump</button>` : '');
                const summaryEl = banner.querySelector('.diff-hunk-context-summary');
                if (summaryEl) summaryEl.title = summary;
                const jumpBtn = banner.querySelector('.diff-hunk-context-jump');
                if (jumpBtn) {
                    jumpBtn.addEventListener('click', (e) => {
                        e.preventDefault();
                        e.stopPropagation();
                        jumpToHunkContextMessage(messageId);
                    });
                }
                banner.style.cursor = messageId ? 'pointer' : '';
                if (messageId) {
                    banner.title = 'Click to jump to the source message';
                    banner.addEventListener('click', (e) => {
                        if (e.target.closest('.diff-hunk-context-jump')) return;
                        jumpToHunkContextMessage(messageId);
                    });
                }
            } else {
                banner.textContent = 'No rationale found';
            }
            return banner;
        };

        // Insert directly below the hunk header in this pane
        const banner = buildBanner();
        if (bar && bar.parentElement) {
            bar.insertAdjacentElement('afterend', banner);
        } else if (btn.parentElement) {
            btn.parentElement.insertAdjacentElement('afterend', banner);
        }

        // In split view, mirror the banner under the twin hunk bar in the opposite pane
        const pane = btn.closest('.diff-split-content');
        if (pane) {
            const twinPane = pane.id === 'diffSplitOldContent'
                ? els.diffSplitNewContent
                : els.diffSplitOldContent;
            if (twinPane) {
                const twinBar = Array.from(twinPane.querySelectorAll('.diff-split-hunk-bar, [data-hunk-id]'))
                    .find(el => el.dataset.hunkId === hunkId && el !== bar);
                if (twinBar && twinBar.parentElement) {
                    twinBar.insertAdjacentElement('afterend', buildBanner());
                }
            }
        }
    }

    function bindHunkInfoButtons(root) {
        if (!root) return;
        root.querySelectorAll('[data-hunk-info]').forEach(btn => {
            if (btn.dataset.bound === '1') return;
            btn.dataset.bound = '1';
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                handleHunkContextClick(btn).catch(err => {
                    console.error('[HarnessMesh] handleHunkContextClick failed:', err);
                });
            });
        });
    }

    function renderUnifiedDiffWithActions(diffText) {
        const files = parseUnifiedDiffForActions(diffText);
        if (files.length === 0) {
            // Fallback: no recognizable file structure — render raw lines safely.
            const lines = String(diffText).split('\n');
            return lines.map(line => {
                let cls = 'diff-line context';
                if (line.startsWith('+++') || line.startsWith('---')) cls = 'diff-line header';
                else if (line.startsWith('diff --git')) cls = 'diff-line header';
                else if (line.startsWith('@@')) cls = 'diff-line marker';
                else if (line.startsWith('+')) cls = 'diff-line added';
                else if (line.startsWith('-')) cls = 'diff-line removed';
                return `<span class="${cls}">${escapeHtml(line)}</span>`;
            }).join('\n');
        }

        const htmlParts = [];
        files.forEach(file => {
            const filePath = file.path || '';
            const filePathEsc = escapeHtml(filePath);
            file.headerLines.forEach(hl => {
                const isDiffGit = hl.startsWith('diff --git ');
                if (isDiffGit && filePath) {
                    const anchorId = `diff-file-${filePath.replace(/[^a-zA-Z0-9_-]/g, '_')}`;
                    htmlParts.push(`<span class="diff-line header diff-file-header" id="${escapeHtml(anchorId)}" data-diff-file="${filePathEsc}">${escapeHtml(hl)}<span class="diff-file-actions"><button type="button" class="diff-action-btn diff-merge-file-btn" data-merge-file="${filePathEsc}" title="Merge only this file into the main branch">Merge File</button><button type="button" class="diff-action-btn diff-revert-file-btn" data-revert-file="${filePathEsc}" title="Revert only this file in the worktree">Revert File</button></span></span>`);
                } else if (hl.startsWith('+++ ') && filePath) {
                    const anchorId = `diff-file-${filePath.replace(/[^a-zA-Z0-9_-]/g, '_')}`;
                    htmlParts.push(`<span class="diff-line header" id="${escapeHtml(anchorId)}" data-diff-file="${filePathEsc}">${escapeHtml(hl)}</span>`);
                } else {
                    htmlParts.push(`<span class="diff-line header">${escapeHtml(hl)}</span>`);
                }
            });

            file.hunks.forEach((hunk, hunkIdx) => {
                const patch = buildHunkPatch(file, hunk);
                const hunkId = `${filePath.replace(/[^a-zA-Z0-9_-]/g, '_')}__${hunkIdx}`;
                const hunkText = (Array.isArray(hunk.lines) ? hunk.lines : []).join('\n');
                htmlParts.push(`<span class="diff-line marker diff-hunk-header" data-diff-file="${filePathEsc}" data-hunk-id="${escapeHtml(hunkId)}" data-hunk-patch="${escapeHtml(patch)}" data-hunk-header="${escapeHtml(hunk.header)}" data-hunk-text="${escapeHtml(hunkText)}">${escapeHtml(hunk.header)}<span class="diff-hunk-actions"><button type="button" class="diff-action-btn diff-hunk-info-btn" data-hunk-info="${escapeHtml(hunkId)}" title="Why this change?" aria-label="Why this change?" aria-expanded="false">ⓘ</button><button type="button" class="diff-action-btn diff-merge-hunk-btn" data-merge-hunk="${escapeHtml(hunkId)}" data-hunk-patch="${escapeHtml(patch)}" title="Merge only this hunk">Merge Hunk</button><button type="button" class="diff-action-btn diff-revert-hunk-btn" data-revert-hunk="${escapeHtml(hunkId)}" data-hunk-patch="${escapeHtml(patch)}" title="Revert only this hunk">Revert Hunk</button></span></span>`);
                hunk.lines.forEach(line => {
                    let cls = 'diff-line context';
                    if (line.startsWith('+')) cls = 'diff-line added';
                    else if (line.startsWith('-')) cls = 'diff-line removed';
                    else if (line.startsWith('\\')) cls = 'diff-line context';
                    htmlParts.push(`<span class="${cls}">${escapeHtml(line)}</span>`);
                });
            });
        });

        return htmlParts.join('\n');
    }

    function attachDiffActionButtons() {
        const root = els.diffCode;
        if (!root) return;
        root.querySelectorAll('[data-merge-file]').forEach(btn => {
            if (btn.dataset.bound === '1') return;
            btn.dataset.bound = '1';
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                handleMergeFile(btn.dataset.mergeFile);
            });
        });
        root.querySelectorAll('[data-revert-file]').forEach(btn => {
            if (btn.dataset.bound === '1') return;
            btn.dataset.bound = '1';
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                handleRevertFile(btn.dataset.revertFile);
            });
        });
        root.querySelectorAll('[data-merge-hunk]').forEach(btn => {
            if (btn.dataset.bound === '1') return;
            btn.dataset.bound = '1';
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                handleApplyHunk(btn.dataset.hunkPatch, 'merge');
            });
        });
        root.querySelectorAll('[data-revert-hunk]').forEach(btn => {
            if (btn.dataset.bound === '1') return;
            btn.dataset.bound = '1';
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                handleApplyHunk(btn.dataset.hunkPatch, 'revert');
            });
        });
        bindHunkInfoButtons(root);
    }

    function renderDiff(diffText) {
        // Store for view switching
        state.lastDiffText = diffText;

        if (!diffText || diffText.trim() === '') {
            els.diffPre.hidden = true;
            els.diffSplitContainer.hidden = true;
            els.diffPlaceholder.hidden = false;
            return;
        }

        els.diffPlaceholder.hidden = true;

        if (state.diffViewMode === 'unified') {
            // Unified view with per-file & per-hunk Merge/Revert actions
            els.diffCode.innerHTML = renderUnifiedDiffWithActions(diffText);
            showElement(els.diffPre, true);
            showElement(els.diffSplitContainer, false);
            attachDiffActionButtons();
        } else {
            // Split view
            renderSplitDiff(diffText);
        }

        // Attach comment buttons after rendering
        setTimeout(() => attachDiffCommentButtons(), 0);

        // Phase A: if a file was focused from a tool/thinking card, scroll to it
        if (state.focusedDiffFile) {
            scrollDiffToFocusedFile();
        }
    }

    function scrollDiffToFocusedFile() {
        const target = state.focusedDiffFile;
        if (!target) return;
        const norm = target.replace(/\\/g, '/').replace(/^\.\//, '');
        const anchors = document.querySelectorAll('#diffCode [data-diff-file], #diffSplitOldContent [data-diff-file], #diffSplitNewContent [data-diff-file]');
        for (const el of anchors) {
            const file = String(el.dataset.diffFile || '').replace(/\\/g, '/');
            if (file === norm || norm.endsWith(file) || file.endsWith(norm)) {
                try { el.scrollIntoView({ block: 'start', behavior: 'smooth' }); } catch (e) {}
                el.classList.add('diff-file-focused');
                setTimeout(() => el.classList.remove('diff-file-focused'), 1600);
                return;
            }
        }
    }

    function renderSplitDiff(diffText) {
        const hunks = parseDiffForSplitView(diffText);

        let oldHtml = '';
        let newHtml = '';
        let currentFile = '';
        let hunkIndexInFile = 0;

        // Parse structured file sections so we can build per-hunk patches for split view too.
        const parsedFiles = parseUnifiedDiffForActions(diffText);

        hunks.forEach(hunk => {
            // Add file header if present
            if (hunk.lines.some(l => l.type === 'header' && l.content.startsWith('diff --git'))) {
                const headerLine = hunk.lines.find(l => l.type === 'header' && l.content.startsWith('diff --git'));
                if (headerLine) {
                    const match = headerLine.content.match(/diff --git a\/(.+) b\/(.+)/);
                    const oldPath = match ? match[1] : '';
                    const newPath = match ? match[2] : '';
                    currentFile = newPath || currentFile;
                    hunkIndexInFile = 0;
                    if (els.diffSplitOldPath) els.diffSplitOldPath.textContent = oldPath;
                    if (els.diffSplitNewPath) els.diffSplitNewPath.textContent = newPath;
                    if (newPath) {
                        const newPathEsc = escapeHtml(newPath);
                        const actionsHtml = `<span class="diff-file-actions"><button type="button" class="diff-action-btn diff-merge-file-btn" data-merge-file="${newPathEsc}" title="Merge only this file into the main branch">Merge File</button><button type="button" class="diff-action-btn diff-revert-file-btn" data-revert-file="${newPathEsc}" title="Revert only this file in the worktree">Revert File</button></span>`;
                        oldHtml += `<div class="diff-split-file-anchor" data-diff-file="${newPathEsc}"><span class="diff-split-file-anchor-name">${newPathEsc}</span>${actionsHtml}</div>`;
                        newHtml += `<div class="diff-split-file-anchor" data-diff-file="${newPathEsc}"><span class="diff-split-file-anchor-name">${newPathEsc}</span>${actionsHtml}</div>`;
                    }
                }
            }

            // Build hunk action bar for split view
            const hunkHeaderLine = hunk.lines.find(l => l.type === 'header' && l.content.startsWith('@@'));
            if (hunkHeaderLine && currentFile) {
                const fileSection = parsedFiles.find(f => (f.path === currentFile) || (f.newPath === currentFile) || (f.oldPath === currentFile));
                const structuredHunk = fileSection ? fileSection.hunks[hunkIndexInFile] : null;
                const patch = (fileSection && structuredHunk)
                    ? buildHunkPatch(fileSection, structuredHunk)
                    : '';
                const hunkId = `${currentFile.replace(/[^a-zA-Z0-9_-]/g, '_')}__${hunkIndexInFile}`;
                hunkIndexInFile++;
                const hunkText = (structuredHunk && Array.isArray(structuredHunk.lines))
                    ? structuredHunk.lines.join('\n')
                    : hunk.lines
                        .filter(l => l.type === 'added' || l.type === 'removed' || l.type === 'context')
                        .map(l => (l.type === 'added' ? '+' : l.type === 'removed' ? '-' : ' ') + l.content)
                        .join('\n');
                const hunkFileEsc = escapeHtml(currentFile);
                const hunkHeaderEsc = escapeHtml(hunkHeaderLine.content);
                const hunkTextEsc = escapeHtml(hunkText);
                const infoBtn = `<button type="button" class="diff-action-btn diff-hunk-info-btn" data-hunk-info="${escapeHtml(hunkId)}" data-hunk-file="${hunkFileEsc}" data-hunk-header="${hunkHeaderEsc}" data-hunk-text="${hunkTextEsc}" title="Why this change?" aria-label="Why this change?" aria-expanded="false">ⓘ</button>`;
                if (patch) {
                    const hunkActions = `<div class="diff-split-hunk-bar" data-hunk-id="${escapeHtml(hunkId)}" data-hunk-file="${hunkFileEsc}" data-hunk-header="${hunkHeaderEsc}" data-hunk-text="${hunkTextEsc}"><span class="diff-split-hunk-header">${escapeHtml(hunkHeaderLine.content)}</span><span class="diff-hunk-actions">${infoBtn}<button type="button" class="diff-action-btn diff-merge-hunk-btn" data-merge-hunk="${escapeHtml(hunkId)}" data-hunk-patch="${escapeHtml(patch)}" title="Merge only this hunk">Merge Hunk</button><button type="button" class="diff-action-btn diff-revert-hunk-btn" data-revert-hunk="${escapeHtml(hunkId)}" data-hunk-patch="${escapeHtml(patch)}" title="Revert only this hunk">Revert Hunk</button></span></div>`;
                    oldHtml += hunkActions;
                    newHtml += hunkActions;
                } else if (structuredHunk || hunkText) {
                    const hunkActions = `<div class="diff-split-hunk-bar" data-hunk-id="${escapeHtml(hunkId)}" data-hunk-file="${hunkFileEsc}" data-hunk-header="${hunkHeaderEsc}" data-hunk-text="${hunkTextEsc}"><span class="diff-split-hunk-header">${escapeHtml(hunkHeaderLine.content)}</span><span class="diff-hunk-actions">${infoBtn}</span></div>`;
                    oldHtml += hunkActions;
                    newHtml += hunkActions;
                }
            }

            hunk.lines.forEach(line => {
                const oldLineNum = line.oldLine !== null ? line.oldLine : '';
                const newLineNum = line.newLine !== null ? line.newLine : '';

                const oldLineHtml = `<div class="diff-split-line ${line.type}">
                    <span class="diff-split-line-num">${escapeHtml(String(oldLineNum))}</span>
                    <span class="diff-split-line-content">${escapeHtml(line.content)}</span>
                </div>`;

                const newLineHtml = `<div class="diff-split-line ${line.type}">
                    <span class="diff-split-line-num">${escapeHtml(String(newLineNum))}</span>
                    <span class="diff-split-line-content">${escapeHtml(line.content)}</span>
                </div>`;

                if (line.type === 'removed' || line.type === 'context' || line.type === 'header') {
                    oldHtml += oldLineHtml;
                }
                if (line.type === 'added' || line.type === 'context' || line.type === 'header') {
                    newHtml += newLineHtml;
                }
            });
        });

        if (els.diffSplitOldContent) els.diffSplitOldContent.innerHTML = oldHtml;
        if (els.diffSplitNewContent) els.diffSplitNewContent.innerHTML = newHtml;

        showElement(els.diffPre, false);
        showElement(els.diffSplitContainer, true);
        attachSplitDiffActionButtons();
    }

    function attachSplitDiffActionButtons() {
        const roots = [els.diffSplitOldContent, els.diffSplitNewContent].filter(Boolean);
        roots.forEach(root => {
            root.querySelectorAll('[data-merge-file]').forEach(btn => {
                if (btn.dataset.bound === '1') return;
                btn.dataset.bound = '1';
                btn.addEventListener('click', (e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    handleMergeFile(btn.dataset.mergeFile);
                });
            });
            root.querySelectorAll('[data-revert-file]').forEach(btn => {
                if (btn.dataset.bound === '1') return;
                btn.dataset.bound = '1';
                btn.addEventListener('click', (e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    handleRevertFile(btn.dataset.revertFile);
                });
            });
            root.querySelectorAll('[data-merge-hunk]').forEach(btn => {
                if (btn.dataset.bound === '1') return;
                btn.dataset.bound = '1';
                btn.addEventListener('click', (e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    handleApplyHunk(btn.dataset.hunkPatch, 'merge');
                });
            });
            root.querySelectorAll('[data-revert-hunk]').forEach(btn => {
                if (btn.dataset.bound === '1') return;
                btn.dataset.bound = '1';
                btn.addEventListener('click', (e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    handleApplyHunk(btn.dataset.hunkPatch, 'revert');
                });
            });
            bindHunkInfoButtons(root);
        });
    }

    // ==========================================
    // P1B: DIFF INLINE REVIEW COMMENTS
    // ==========================================

    function loadDiffComments(agentId) {
        return apiRequest(`/api/worktree/${agentId}/comments`, { method: 'GET' })
            .then(data => data.comments || [])
            .catch(err => {
                console.warn('[HarnessMesh] Failed to load diff comments:', err);
                return [];
            });
    }

    function renderDiffComments(agentId, comments) {
        state.diffComments[agentId] = comments || [];

        const toolbar = els.diffCommentsToolbar;
        const list = els.diffCommentsList;
        const countEl = els.diffCommentCount;
        const fixBtn = els.fixReviewCommentsBtn;
        const fixCountEl = els.fixCommentCount;

        if (!toolbar || !list) return;

        const unresolved = comments.filter(c => !c.resolved);
        const totalCount = comments.length;
        const unresolvedCount = unresolved.length;

        // Update toolbar
        toolbar.hidden = totalCount === 0;
        if (countEl) countEl.textContent = totalCount;

        // Update fix button
        if (fixBtn && fixCountEl) {
            fixBtn.disabled = unresolvedCount === 0;
            fixCountEl.textContent = unresolvedCount;
        }

        // Render comments list
        if (totalCount === 0) {
            list.hidden = true;
            list.innerHTML = '';
            return;
        }

        list.hidden = false;
        list.innerHTML = comments.map(comment => `
            <div class="diff-comment-item${comment.resolved ? ' resolved' : ''}" data-comment-id="${escapeHtml(comment.id)}">
                <div class="diff-comment-header">
                    <div class="diff-comment-file-line">
                        <span class="diff-comment-file">${escapeHtml(comment.file)}</span>
                        <span class="diff-comment-line">:${comment.line}</span>
                        ${comment.resolved ? '<span class="diff-comment-resolved-badge">Resolved</span>' : ''}
                    </div>
                    <button type="button" class="diff-comment-delete-btn" aria-label="Delete comment" title="Delete">×</button>
                </div>
                <div class="diff-comment-body">${escapeHtml(comment.body)}</div>
            </div>
        `).join('');

        // Attach delete handlers
        list.querySelectorAll('.diff-comment-delete-btn').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                const item = btn.closest('.diff-comment-item');
                if (item) {
                    deleteDiffComment(agentId, item.dataset.commentId);
                }
            });
        });
    }

    async function deleteDiffComment(agentId, commentId) {
        try {
            await apiRequest(`/api/worktree/${agentId}/comments/${commentId}`, { method: 'DELETE' });
            showToast('Comment deleted', 'success');
            // Reload comments
            const comments = await loadDiffComments(agentId);
            renderDiffComments(agentId, comments);
        } catch (err) {
            console.error('[HarnessMesh] Delete comment failed:', err);
            showToast(`Delete failed: ${err.message}`, 'error');
        }
    }

    function showAddCommentForm(agentId, file, line) {
        // Close any existing form
        closeAddCommentForm();

        state.diffCommentFormActive = { agentId, file, line };

        // Find the diff line element to insert form after it
        // We'll insert at the end of the diff content for simplicity
        const diffContent = els.diffContent;
        if (!diffContent) return;

        const form = document.createElement('div');
        form.className = 'diff-comment-form';
        form.dataset.agentId = agentId;
        form.dataset.file = file;
        form.dataset.line = line;
        form.innerHTML = `
            <textarea placeholder="Add review comment…" aria-label="Review comment"></textarea>
            <div class="form-actions">
                <button type="button" class="btn btn-secondary btn-sm cancel-btn">Cancel</button>
                <button type="button" class="btn btn-primary btn-sm save-btn">Save</button>
            </div>
        `;

        diffContent.appendChild(form);

        const textarea = form.querySelector('textarea');
        textarea.focus();

        form.querySelector('.cancel-btn').addEventListener('click', () => closeAddCommentForm());
        form.querySelector('.save-btn').addEventListener('click', () => {
            const body = textarea.value.trim();
            if (body) {
                saveDiffComment(agentId, file, line, body);
            }
            closeAddCommentForm();
        });

        // Enter to save, Escape to cancel
        textarea.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                form.querySelector('.save-btn').click();
            } else if (e.key === 'Escape') {
                closeAddCommentForm();
            }
        });
    }

    function closeAddCommentForm() {
        const existing = els.diffContent?.querySelector('.diff-comment-form');
        if (existing) existing.remove();
        state.diffCommentFormActive = null;
    }

    async function saveDiffComment(agentId, file, line, body) {
        try {
            const result = await apiRequest(`/api/worktree/${agentId}/comments`, {
                method: 'POST',
                body: { file, line, body }
            });
            showToast('Comment added', 'success');
            // Reload comments
            const comments = await loadDiffComments(agentId);
            renderDiffComments(agentId, comments);
        } catch (err) {
            console.error('[HarnessMesh] Save comment failed:', err);
            showToast(`Save failed: ${err.message}`, 'error');
        }
    }

    async function fixDiffComments(agentId) {
        const fixBtn = els.fixReviewCommentsBtn;
        if (fixBtn) {
            setDisabled(fixBtn, true);
            fixBtn.innerHTML = `
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="animation: spin 1s linear infinite;">
                    <polyline points="16 18 22 12 16 6"></polyline>
                    <polyline points="8 6 2 12 8 18"></polyline>
                </svg>
                <span>Fixing…</span>
            `;
        }

        try {
            const result = await apiRequest(`/api/worktree/${agentId}/fix-comments`, { method: 'POST' });
            showToast(`Dispatched ${result.count} comments to agent`, 'success');
            // Reload comments
            const comments = await loadDiffComments(agentId);
            renderDiffComments(agentId, comments);
        } catch (err) {
            console.error('[HarnessMesh] Fix comments failed:', err);
            if (err.message?.includes('400')) {
                showToast('No unresolved comments to fix', 'info');
            } else {
                showToast(`Fix failed: ${err.message}`, 'error');
            }
        } finally {
            if (fixBtn) {
                setDisabled(fixBtn, false);
                fixBtn.innerHTML = `
                    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <polyline points="16 18 22 12 16 6"></polyline>
                        <polyline points="8 6 2 12 8 18"></polyline>
                    </svg>
                    <span>Fix Comments (<span id="fixCommentCount">0</span>)</span>
                `;
                // Re-attach the fixCommentCount element reference if needed
                if (els.fixCommentCount) {
                    const newCountEl = fixBtn.querySelector('#fixCommentCount');
                    if (newCountEl) {
                        // Update the reference
                        Object.defineProperty(els, 'fixCommentCount', { value: newCountEl, writable: true, configurable: true });
                    }
                }
            }
        }
    }

    // Add comment button handlers to diff lines
    function attachDiffCommentButtons() {
        // For unified view
        if (els.diffCode) {
            els.diffCode.querySelectorAll('.diff-line').forEach(lineEl => {
                // Skip if already has button
                if (lineEl.querySelector('.add-comment-btn')) return;

                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'add-comment-btn';
                btn.title = 'Add review comment';
                btn.innerHTML = '+';
                btn.setAttribute('aria-label', 'Add review comment');

                btn.addEventListener('click', (e) => {
                    e.stopPropagation();
                    const agentId = state.selectedDiffAgent || els.diffAgentSelect?.value;
                    if (!agentId) return showToast('No agent selected', 'warning');

                    // Get file and line from context
                    const { file, line } = getDiffLineContext(lineEl);
                    if (file && line) {
                        showAddCommentForm(agentId, file, line);
                    }
                });

                lineEl.style.position = 'relative';
                lineEl.appendChild(btn);
            });
        }

        // For split view - new pane
        if (els.diffSplitNewContent) {
            els.diffSplitNewContent.querySelectorAll('.diff-split-line.added, .diff-split-line.context').forEach(lineEl => {
                if (lineEl.querySelector('.add-comment-btn')) return;

                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'add-comment-btn';
                btn.title = 'Add review comment';
                btn.innerHTML = '+';
                btn.setAttribute('aria-label', 'Add review comment');

                btn.addEventListener('click', (e) => {
                    e.stopPropagation();
                    const agentId = state.selectedDiffAgent || els.diffAgentSelect?.value;
                    if (!agentId) return showToast('No agent selected', 'warning');

                    const file = els.diffSplitNewPath?.textContent || '';
                    const lineNum = lineEl.querySelector('.diff-split-line-num')?.textContent;
                    if (file && lineNum) {
                        showAddCommentForm(agentId, file, parseInt(lineNum, 10));
                    }
                });

                lineEl.style.position = 'relative';
                lineEl.appendChild(btn);
            });
        }
    }

    function getDiffLineContext(lineEl) {
        // Walk up to find the file header (+++ b/<file>)
        let file = '';
        let line = 1;
        let current = lineEl.previousElementSibling;
        let newLineNum = null;

        while (current) {
            const text = current.textContent || '';
            if (text.startsWith('+++ b/')) {
                file = text.slice(6).trim();
                break;
            }
            if (text.startsWith('@@')) {
                const match = text.match(/\+(\d+)/);
                if (match) newLineNum = parseInt(match[1], 10);
            }
            if (text.startsWith('+') && !text.startsWith('+++')) {
                if (newLineNum !== null) newLineNum++;
            } else if (text.startsWith(' ') && newLineNum !== null) {
                newLineNum++;
            }
            current = current.previousElementSibling;
        }

        if (newLineNum !== null) line = newLineNum;

        return { file, line };
    }

    // ==========================================
    // P1B: PR STATUS PILL
    // ==========================================

    async function loadPRStatus() {
        if (!els.prStatusPill) return;

        try {
            const data = await apiRequest('/api/workspace/pr/status', { method: 'GET' });
            renderPRStatus(data);
        } catch (err) {
            console.warn('[HarnessMesh] Failed to load PR status:', err);
            renderPRStatus({ available: false, reason: 'Failed to load' });
        }
    }

    function renderPRStatus(data) {
        const pill = els.prStatusPill;
        if (!pill) return;

        if (data.available && data.pr) {
            const pr = data.pr;
            const state = pr.state?.toLowerCase() || 'unknown';
            const reviewDecision = pr.reviewDecision?.toLowerCase() || 'pending';
            const checks = pr.statusCheckRollup?.state || 'pending';

            let statusText = `#${pr.number}: ${pr.title}`;
            let statusClass = 'available';

            if (state === 'closed') {
                statusClass = 'unavailable';
                statusText += ' (Closed)';
            } else if (state === 'merged') {
                statusClass = 'available';
                statusText += ' (Merged ✓)';
            } else if (reviewDecision === 'changes_requested') {
                statusText += ' (Changes Requested)';
            } else if (reviewDecision === 'approved') {
                statusText += ' (Approved ✓)';
            }

            if (checks && checks !== 'pending') {
                statusText += ` · Checks: ${checks}`;
            }

            pill.innerHTML = `
                <span class="pr-status-icon"></span>
                <span class="pr-status-text">${escapeHtml(statusText)}</span>
            `;
            pill.className = `pr-status-pill ${statusClass}`;
            pill.hidden = false;
        } else {
            pill.innerHTML = `
                <span class="pr-status-icon"></span>
                <span class="pr-status-text">${escapeHtml(data.reason || 'No PR found')}</span>
            `;
            pill.className = 'pr-status-pill unavailable';
            pill.hidden = false;
        }
    }

    // ==========================================
    // P1B: BUDGET & COST BAR IN ANALYTICS
    // ==========================================

    async function loadBudgetBar() {
        if (!state.activeTask || !els.analyticsBudgetBar) return;

        try {
            const data = await apiRequest(`/api/tasks/${state.activeTask.id}/budget`, { method: 'GET' });
            renderBudgetBar(data);
        } catch (err) {
            console.warn('[HarnessMesh] Failed to load budget:', err);
        }
    }

    function renderBudgetBar(data) {
        const bar = els.analyticsBudgetBar;
        const costEl = els.budgetEstimatedCost;
        const maxUsdInput = els.budgetMaxUsdInput;
        const maxTokensInput = els.budgetMaxTokensInput;
        const warning = els.budgetWarning;
        const warningText = els.budgetWarningText;

        if (!bar || !costEl) return;

        bar.hidden = false;

        // Format cost
        const cost = data.estimated_cost_usd || 0;
        costEl.textContent = `$${cost.toFixed(2)}`;
        state.estimatedCostUsd = cost;
        setStatusCost(cost);

        // Set max budget inputs
        if (maxUsdInput) {
            maxUsdInput.value = data.max_budget_usd !== null && data.max_budget_usd !== undefined
                ? data.max_budget_usd.toFixed(2)
                : '';
            maxUsdInput.placeholder = data.max_budget_usd ? data.max_budget_usd.toFixed(2) : 'No limit';
        }
        if (maxTokensInput) {
            maxTokensInput.value = data.max_tokens !== null && data.max_tokens !== undefined
                ? String(data.max_tokens)
                : '';
            maxTokensInput.placeholder = data.max_tokens ? String(data.max_tokens) : 'No limit';
        }

        // Show warning if exceeded
        if (data.exceeded) {
            warning.hidden = false;
            if (warningText) {
                const reasons = [];
                if (data.max_budget_usd !== null && data.max_budget_usd !== undefined && cost >= data.max_budget_usd) {
                    reasons.push(`Budget exceeded ($${cost.toFixed(2)} ≥ $${data.max_budget_usd.toFixed(2)})`);
                }
                if (data.max_tokens !== null && data.max_tokens !== undefined && data.total_tokens >= data.max_tokens) {
                    reasons.push(`Token limit exceeded (${data.total_tokens.toLocaleString()} ≥ ${data.max_tokens.toLocaleString()})`);
                }
                warningText.textContent = reasons.join('; ');
            }
        } else {
            warning.hidden = true;
        }
    }

    async function saveBudgetLimits() {
        if (!state.activeTask) return;

        const maxUsd = els.budgetMaxUsdInput?.value?.trim();
        const maxTokens = els.budgetMaxTokensInput?.value?.trim();

        const body = {};
        if (maxUsd !== '') body.max_budget_usd = parseFloat(maxUsd);
        if (maxTokens !== '') body.max_tokens = parseInt(maxTokens, 10);

        try {
            await apiRequest(`/api/tasks/${state.activeTask.id}/budget`, {
                method: 'PUT',
                body
            });
            showToast('Budget limits saved', 'success');
            await loadBudgetBar();
        } catch (err) {
            console.error('[HarnessMesh] Save budget failed:', err);
            showToast(`Save failed: ${err.message}`, 'error');
        }
    }

    // ==========================================
    // PHASE C: COMMIT / PR SECTION
    // ==========================================
    function toggleCommitPrSection() {
        state.commitPrOpen = !state.commitPrOpen;
        els.commitPrSection?.classList.toggle('open', state.commitPrOpen);
    }

    async function loadWorkspaceStatus() {
        try {
            const data = await apiRequest('/api/workspace/status', { method: 'GET' });
            renderChangedFiles(data.files || []);
            // Store branch for PR creation
            state.currentBranch = data.branch;
        } catch (err) {
            console.warn('[HarnessMesh] Failed to load workspace status:', err);
        }
    }

    function renderChangedFiles(files) {
        const container = els.changedFilesList;
        if (!container) return;

        container.innerHTML = files.map(file => {
            const status = file.status || '??';
            const statusChar = status[0] || '?';
            return `
                <label class="changed-file-item">
                    <input type="checkbox" value="${escapeHtml(file.path)}" checked>
                    <span class="changed-file-status ${escapeHtml(statusChar === '?' ? '??' : statusChar)}">${escapeHtml(statusChar)}</span>
                    <span class="changed-file-path">${escapeHtml(file.path)}</span>
                </label>
            `;
        }).join('');
    }

    function getSelectedFiles() {
        const checkboxes = els.changedFilesList?.querySelectorAll('input[type="checkbox"]:checked');
        return checkboxes ? Array.from(checkboxes).map(cb => cb.value) : [];
    }

    async function generateAutoMessage() {
        const files = getSelectedFiles();
        const fileObjs = files.map(path => {
            const el = els.changedFilesList?.querySelector(`input[value="${path}"]`);
            const status = el?.parentElement?.querySelector('.changed-file-status')?.textContent || 'M';
            return { path, status };
        });
        const message = generateConventionalMessage(fileObjs, state.lastDiffText);
        if (els.commitMessageInput) {
            els.commitMessageInput.value = message;
        }
    }

    async function handleCommit() {
        const files = getSelectedFiles();
        const message = els.commitMessageInput?.value?.trim();

        if (!message) {
            alert('Please enter a commit message');
            return;
        }

        setDisabled(els.commitBtn, true);
        els.commitBtn.textContent = 'Committing...';

        try {
            const result = await apiRequest('/api/workspace/commit', {
                method: 'POST',
                body: { files: files.length > 0 ? files : null, message }
            });
            alert(`Committed: ${result.commit_hash}\n${result.summary}`);
            els.commitMessageInput.value = '';
            await loadWorkspaceStatus();
            await handleRefreshDiff();
        } catch (err) {
            console.error('[HarnessMesh] Commit failed:', err);
            alert(`Commit failed: ${err.message}`);
        } finally {
            setDisabled(els.commitBtn, false);
            els.commitBtn.textContent = 'Commit';
        }
    }

    async function handleCreatePR() {
        const title = els.commitMessageInput?.value?.trim();
        if (!title) {
            alert('Please enter a PR title (commit message)');
            return;
        }

        const body = `Created via HarnessMesh\n\nBranch: ${state.currentBranch || 'unknown'}`;

        setDisabled(els.createPrBtn, true);
        els.createPrBtn.textContent = 'Creating PR...';

        try {
            const result = await apiRequest('/api/workspace/pr', {
                method: 'POST',
                body: { title, body, base: null }
            });
            alert(`PR created: #${result.number}\n${result.url}`);
        } catch (err) {
            console.error('[HarnessMesh] PR creation failed:', err);
            alert(`PR creation failed: ${err.message}`);
        } finally {
            setDisabled(els.createPrBtn, false);
            els.createPrBtn.textContent = 'Create PR';
        }
    }

    // ==========================================
    // PHASE C: CUSTOM AGENT MODAL
    // ==========================================
    let agentPresets = [];

    async function loadAgentPresets() {
        try {
            const data = await apiRequest('/api/agents/presets', { method: 'GET' });
            agentPresets = data.presets || [];
            renderPresetPills();
        } catch (err) {
            console.warn('[HarnessMesh] Failed to load agent presets:', err);
        }
    }

    function renderPresetPills() {
        const container = els.presetPills;
        if (!container) return;

        container.innerHTML = agentPresets.map(preset => `
            <button type="button" class="preset-pill" data-preset-id="${escapeHtml(preset.id)}" data-preset="${escapeHtml(JSON.stringify(preset))}">
                <span class="preset-pill-icon">${getPresetIcon(preset.id)}</span>
                <span>${escapeHtml(preset.name)}</span>
            </button>
        `).join('');

        container.querySelectorAll('.preset-pill').forEach(pill => {
            pill.addEventListener('click', () => selectPreset(pill));
        });
    }

    function getPresetIcon(presetId) {
        const icons = {
            'reviewer': '👁️',
            'security': '🔒',
            'tester': '🧪',
            'architect': '🏗️',
        };
        return icons[presetId] || '🤖';
    }

    // ==========================================
    // CUSTOM AGENT MODEL CATALOG
    // ==========================================
    const BUILTIN_MODEL_CATALOG = {
        antigravity: [
            { id: 'gemini-4-neon-medium', label: 'Gemini 4 Neon (Medium)' },
            { id: 'gemini-4-neon-high', label: 'Gemini 4 Neon (High)' },
            { id: 'gemini-4-neon-xhigh', label: 'Gemini 4 Neon (XHigh)' },
            { id: 'gemini-4-carbon-medium', label: 'Gemini 4 Carbon (Medium)' },
            { id: 'gemini-4-hydrogen-medium', label: 'Gemini 4 Hydrogen (Medium)' },
            { id: 'claude-sonnet-5-5-medium', label: 'Claude Sonnet 5.5 (Medium)' },
            { id: 'claude-opus-5-5-medium', label: 'Claude Opus 5.5 (Medium)' },
            { id: 'default', label: 'CLI Default' },
        ],
        opencode: [
            { id: 'nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b', label: 'Nemotron 3 Ultra 550B' },
            { id: 'amd-token-lab/Qwen3.8-27B', label: 'Qwen 3.8 27B' },
            { id: 'amd-token-lab/DeepSeek-V4-Flash', label: 'DeepSeek V4 Flash' },
            { id: 'amd-token-lab/DeepSeek-V4.1-Flash', label: 'DeepSeek V4.1 Flash' },
            { id: 'amd-token-lab/Gemma-4-31B-IT', label: 'Gemma 4 31B' },
        ],
        copilot: [
            { id: 'default', label: 'Copilot Auto' },
            { id: 'gpt-5.6-sol', label: 'GPT-5.6 Sol' },
            { id: 'claude-sonnet-4.5', label: 'Claude Sonnet 4.5' },
            { id: 'gpt-5', label: 'GPT-5' },
        ],
        claude: [
            { id: 'default', label: 'Claude Default' },
            { id: 'sonnet', label: 'Claude Sonnet' },
            { id: 'opus', label: 'Claude Opus' },
        ],
        mock: [
            { id: 'mock-model', label: 'Mock Model' },
        ],
    };

    // Resolve the model catalog for an adapter, preferring discovered models.
    function getModelsForAdapter(adapter) {
        const key = adapter || 'antigravity';
        const discovered = state.discoveredModels?.[key];
        if (Array.isArray(discovered) && discovered.length > 0) {
            return discovered;
        }
        return BUILTIN_MODEL_CATALOG[key] || BUILTIN_MODEL_CATALOG.antigravity;
    }

    // Resolve the catalog for a roster agent by its adapter (falling back to its id).
    function getAgentModels(agent) {
        if (!agent) return [];
        const discovered = state.discoveredModels?.[agent.adapter || agent.id];
        if (Array.isArray(discovered) && discovered.length > 0) {
            return discovered;
        }
        const builtin = BUILTIN_MODEL_CATALOG[agent.adapter || agent.id];
        if (Array.isArray(builtin) && builtin.length > 0) {
            return builtin;
        }
        if (Array.isArray(agent.available_models) && agent.available_models.length > 0) {
            return agent.available_models;
        }
        return [{ id: agent.model || 'default', label: agent.model || 'default' }];
    }

    function populateCustomAgentModelSelect(preferredModel) {
        const select = els.customAgentModelSelect;
        if (!select) return;
        const adapter = els.customAgentAdapter?.value || 'antigravity';
        const models = getModelsForAdapter(adapter);
        const options = models.map(m =>
            `<option value="${escapeHtml(m.id)}">${escapeHtml(m.label || m.id)}</option>`
        ).join('');
        select.innerHTML = options + '<option value="__custom__">Custom model ID…</option>';

        const wanted = preferredModel || state.customAgentModelSelection || null;
        if (wanted && [...select.options].some(o => o.value === wanted)) {
            select.value = wanted;
        } else if (wanted) {
            // Preset/custom model not in catalog -> reveal manual input
            select.value = '__custom__';
        }
        syncCustomAgentModelInput();
    }

    function syncCustomAgentModelInput() {
        const select = els.customAgentModelSelect;
        const input = els.customAgentModel;
        if (!select || !input) return;
        const isCustom = select.value === '__custom__';
        input.hidden = !isCustom;
        if (!isCustom) {
            input.value = select.value;
        }
    }

    function getSelectedCustomAgentModel() {
        const select = els.customAgentModelSelect;
        if (select && select.value && select.value !== '__custom__') {
            return select.value.trim();
        }
        return (els.customAgentModel?.value || '').trim();
    }

    function selectPreset(pill) {
        // Remove previous selection
        els.presetPills?.querySelectorAll('.preset-pill').forEach(p => p.classList.remove('selected'));
        // Add selection
        pill.classList.add('selected');
        state.selectedPreset = JSON.parse(pill.dataset.preset);

        // Fill form fields
        if (els.customAgentId) els.customAgentId.value = state.selectedPreset.id;
        if (els.customAgentName) els.customAgentName.value = state.selectedPreset.name;
        if (els.customAgentAdapter) els.customAgentAdapter.value = 'antigravity'; // default
        state.customAgentModelSelection = state.selectedPreset.default_model;
        populateCustomAgentModelSelect(state.selectedPreset.default_model);
        if (els.customAgentRole) els.customAgentRole.value = state.selectedPreset.role;
        if (els.customAgentPermission) els.customAgentPermission.value = state.selectedPreset.recommended_permission;
    }

    function openCustomAgentModal() {
        state.customAgentModalOpen = true;
        state.selectedPreset = null;
        // Reset form
        if (els.customAgentForm) els.customAgentForm.reset();
        state.customAgentModelSelection = null;
        if (els.customAgentAdapter) els.customAgentAdapter.value = 'antigravity';
        if (els.customAgentModel) {
            els.customAgentModel.value = '';
            els.customAgentModel.hidden = true;
        }
        populateCustomAgentModelSelect();
        if (els.presetPills) {
            els.presetPills.querySelectorAll('.preset-pill').forEach(p => p.classList.remove('selected'));
        }
        if (els.customAgentModal) {
            els.customAgentModal.classList.add('visible');
            els.customAgentModal.hidden = false;
        }
        if (els.customAgentId) els.customAgentId.focus();
    }

    function closeCustomAgentModal() {
        state.customAgentModalOpen = false;
        if (els.customAgentModal) {
            els.customAgentModal.classList.remove('visible');
            els.customAgentModal.hidden = true;
        }
    }

    // ==========================================
    // PHASE D: WORKFLOWS MODAL
    // ==========================================

    function refreshWorkflowTabs() {
        els.workflowTabs = document.querySelectorAll('#workflowsModal .modal-tab');
        els.templatesPanel = document.getElementById('templates-panel');
    }

    function openWorkflowsModal() {
        // Keep the PTY drawer from competing with the modal for space / focus.
        if (state.terminalDrawerOpen) toggleTerminalDrawer(false);
        ensureWorkflowTemplatesDom();
        state.workflowsModalOpen = true;
        state.currentWorkflowTab = 'pipeline';
        if (els.workflowsModal) {
            els.workflowsModal.classList.add('visible');
            els.workflowsModal.hidden = false;
        }
        refreshWorkflowTabs();
        switchWorkflowTab('pipeline');
        populateAgentSelects();
        if (els.pipelinePrompt) els.pipelinePrompt.focus();
    }

    function closeWorkflowsModal() {
        state.workflowsModalOpen = false;
        state.currentPipelineId = null;
        state.currentArenaId = null;
        if (els.workflowsModal) {
            els.workflowsModal.classList.remove('visible');
            els.workflowsModal.hidden = true;
        }
        // Reset form
        if (els.pipelinePrompt) els.pipelinePrompt.value = '';
        if (els.arenaPrompt) els.arenaPrompt.value = '';
        if (els.pipelineStatus) els.pipelineStatus.hidden = true;
        if (els.arenaResults) els.arenaResults.hidden = true;
        resetPipelineStages();
    }

    function switchWorkflowTab(tab) {
        if (tab !== 'pipeline' && tab !== 'arena' && tab !== 'templates') tab = 'pipeline';
        state.currentWorkflowTab = tab;
        const isPipeline = tab === 'pipeline';
        const isArena = tab === 'arena';
        const isTemplates = tab === 'templates';
        if (isTemplates) ensureWorkflowTemplatesDom();
        refreshWorkflowTabs();

        // Update tab buttons
        els.workflowTabs.forEach(t => {
            const active = t.dataset.tab === tab;
            t.classList.toggle('active', active);
            t.setAttribute('aria-selected', active ? 'true' : 'false');
        });

        // Update panels
        if (els.pipelinePanel) {
            els.pipelinePanel.classList.toggle('active', isPipeline);
            els.pipelinePanel.hidden = !isPipeline;
        }
        if (els.arenaPanel) {
            els.arenaPanel.classList.toggle('active', isArena);
            els.arenaPanel.hidden = !isArena;
        }
        if (els.templatesPanel) {
            els.templatesPanel.classList.toggle('active', isTemplates);
            els.templatesPanel.hidden = !isTemplates;
        }

        // Update footer buttons
        if (els.startPipelineBtn) {
            els.startPipelineBtn.style.display = isPipeline ? 'inline-flex' : 'none';
        }
        if (els.runArenaBtn) {
            els.runArenaBtn.style.display = isArena ? 'inline-flex' : 'none';
        }
        if (isTemplates) {
            try { onTemplatesTabShown(); } catch (e) { console.warn('[HarnessMesh] Templates tab failed:', e); }
        }
    }

    function populateAgentSelects() {
        const sessionAgents = getSessionAgents();
        const optionsHtml = sessionAgents.map(a => 
            `<option value="${escapeHtml(a.id)}">${escapeHtml(a.name)} (${escapeHtml(a.id)})</option>`
        ).join('');
        
        const selects = [
            els.pipelinePlanner, els.pipelineImplementer, els.pipelineReviewer,
            els.arenaAgentA, els.arenaAgentB
        ];
        
        selects.forEach(select => {
            if (select) {
                const currentValue = select.value;
                select.innerHTML = '<option value="">Select agent…</option>' + optionsHtml;
                if (currentValue && [...select.options].some(o => o.value === currentValue)) {
                    select.value = currentValue;
                }
            }
        });
    }

    function resetPipelineStages() {
        const stages = ['plan', 'implement', 'review'];
        stages.forEach(stage => {
            const el = document.querySelector(`.pipeline-stage[data-stage="${stage}"]`);
            if (el) {
                el.classList.remove('running', 'completed', 'failed');
                const icon = el.querySelector('.stage-icon');
                if (icon) icon.textContent = '○';
                const status = el.querySelector('.stage-status');
                if (status) status.textContent = 'Pending';
            }
        });
    }

    function updatePipelineStage(stageName, status, response = null) {
        const el = document.querySelector(`.pipeline-stage[data-stage="${stageName}"]`);
        if (!el) return;
        
        el.classList.remove('running', 'completed', 'failed');
        el.classList.add(status);
        
        const icon = el.querySelector('.stage-icon');
        const statusEl = el.querySelector('.stage-status');
        
        if (status === 'running') {
            if (icon) icon.textContent = '⟳';
            if (statusEl) statusEl.textContent = 'Running…';
        } else if (status === 'completed') {
            if (icon) icon.textContent = '✓';
            if (statusEl) statusEl.textContent = 'Completed';
        } else if (status === 'failed') {
            if (icon) icon.textContent = '✗';
            if (statusEl) statusEl.textContent = 'Failed';
        }
    }

    async function handleStartPipeline() {
        const planner = els.pipelinePlanner?.value;
        const implementer = els.pipelineImplementer?.value;
        const reviewer = els.pipelineReviewer?.value;
        const prompt = els.pipelinePrompt?.value?.trim();
        
        if (!prompt) {
            alert('Please enter a task prompt');
            return;
        }
        
        if (!planner || !implementer || !reviewer) {
            alert('Please select all three agents');
            return;
        }
        
        setDisabled(els.startPipelineBtn, true);
        els.startPipelineBtn.textContent = 'Starting…';
        if (els.pipelineStatus) els.pipelineStatus.hidden = false;
        resetPipelineStages();
        
        try {
            const response = await apiRequest('/api/workflows/pipeline', {
                method: 'POST',
                body: {
                    template: 'plan_implement_review',
                    prompt,
                    planner_agent: planner,
                    implementer_agent: implementer,
                    reviewer_agent: reviewer,
                }
            });
            
            state.currentPipelineId = response.workflow_id;
            
            // Poll for status updates
            pollPipelineStatus(response.workflow_id);
            
        } catch (err) {
            console.error('[HarnessMesh] Pipeline start failed:', err);
            alert(`Failed to start pipeline: ${err.message}`);
        } finally {
            setDisabled(els.startPipelineBtn, false);
            els.startPipelineBtn.textContent = 'Start Pipeline';
        }
    }

    async function pollPipelineStatus(workflowId) {
        const maxAttempts = 60; // 30 seconds max
        let attempts = 0;
        
        const poll = async () => {
            if (attempts >= maxAttempts) return;
            attempts++;
            
            try {
                const response = await apiRequest(`/api/workflows/${workflowId}`);
                const stages = response.stages || [];
                
                stages.forEach((stage, idx) => {
                    const stageNames = ['plan', 'implement', 'review'];
                    const stageName = stageNames[idx];
                    if (stageName) {
                        updatePipelineStage(stageName, stage.status, stage.response);
                    }
                });
                
                if (response.status === 'completed') {
                    // All done
                    stages.forEach((stage, idx) => {
                        const stageNames = ['plan', 'implement', 'review'];
                        const stageName = stageNames[idx];
                        if (stageName && stage.status !== 'failed') {
                            updatePipelineStage(stageName, 'completed', stage.response);
                        }
                    });
                    return;
                } else if (response.status === 'failed') {
                    // Find failed stage
                    stages.forEach((stage, idx) => {
                        const stageNames = ['plan', 'implement', 'review'];
                        const stageName = stageNames[idx];
                        if (stageName && stage.status === 'failed') {
                            updatePipelineStage(stageName, 'failed', stage.error);
                        }
                    });
                    return;
                }
                
                // Continue polling
                setTimeout(poll, 500);
            } catch (err) {
                console.error('[HarnessMesh] Pipeline poll failed:', err);
                setTimeout(poll, 1000);
            }
        };
        
        poll();
    }

    async function handleRunArena() {
        const agentA = els.arenaAgentA?.value;
        const agentB = els.arenaAgentB?.value;
        const prompt = els.arenaPrompt?.value?.trim();
        
        if (!prompt) {
            alert('Please enter a prompt');
            return;
        }
        
        if (!agentA || !agentB) {
            alert('Please select both agents');
            return;
        }
        
        if (agentA === agentB) {
            alert('Please select two different agents');
            return;
        }
        
        setDisabled(els.runArenaBtn, true);
        els.runArenaBtn.textContent = 'Running…';
        if (els.arenaResults) els.arenaResults.hidden = true;
        
        try {
            const response = await apiRequest('/api/workflows/arena', {
                method: 'POST',
                body: {
                    prompt,
                    agents: [agentA, agentB],
                }
            });
            
            state.currentArenaId = response.arena_id;
            
            // Update card headers
            if (els.arenaCardAgentA) els.arenaCardAgentA.textContent = agentA;
            if (els.arenaCardAgentB) els.arenaCardAgentB.textContent = agentB;
            if (els.arenaCardDiffA) els.arenaCardDiffA.textContent = 'Running…';
            if (els.arenaCardDiffB) els.arenaCardDiffB.textContent = 'Running…';
            if (els.arenaCardMetaA) els.arenaCardMetaA.textContent = '';
            if (els.arenaCardMetaB) els.arenaCardMetaB.textContent = '';
            
            // Disable pick buttons initially
            if (els.arenaPickBtnA) els.arenaPickBtnA.disabled = true;
            if (els.arenaPickBtnB) els.arenaPickBtnB.disabled = true;
            
            // Poll for status updates
            pollArenaStatus(response.arena_id);
            
        } catch (err) {
            console.error('[HarnessMesh] Arena start failed:', err);
            alert(`Failed to start arena: ${err.message}`);
        } finally {
            setDisabled(els.runArenaBtn, false);
            els.runArenaBtn.textContent = 'Run Arena';
        }
    }

    async function pollArenaStatus(arenaId) {
        const maxAttempts = 60;
        let attempts = 0;
        
        const poll = async () => {
            if (attempts >= maxAttempts) return;
            attempts++;
            
            try {
                const response = await apiRequest(`/api/workflows/arena/${arenaId}`);
                const agents = response.agents || [];
                
                agents.forEach((agent, idx) => {
                    const isA = idx === 0;
                    const diffEl = isA ? els.arenaCardDiffA : els.arenaCardDiffB;
                    const metaEl = isA ? els.arenaCardMetaA : els.arenaCardMetaB;
                    const pickBtn = isA ? els.arenaPickBtnA : els.arenaPickBtnB;
                    
                    if (agent.status === 'completed' && agent.response) {
                        if (diffEl) diffEl.textContent = agent.response.slice(0, 500) + (agent.response.length > 500 ? '…' : '');
                        if (metaEl) {
                            const parts = [];
                            if (agent.duration_s) parts.push(`${agent.duration_s.toFixed(1)}s`);
                            if (agent.tokens) parts.push(`${Math.round(agent.tokens)} tok`);
                            if (agent.diff) parts.push('has diff');
                            metaEl.textContent = parts.join(' · ');
                        }
                        if (pickBtn) pickBtn.disabled = false;
                    } else if (agent.status === 'failed') {
                        if (diffEl) diffEl.textContent = `Error: ${agent.error || 'Unknown error'}`;
                        if (pickBtn) pickBtn.disabled = true;
                    } else {
                        if (diffEl) diffEl.textContent = 'Running…';
                        if (pickBtn) pickBtn.disabled = true;
                    }
                });
                
                if (response.status === 'completed') {
                    if (els.arenaResults) els.arenaResults.hidden = false;
                    return;
                }
                
                setTimeout(poll, 500);
            } catch (err) {
                console.error('[HarnessMesh] Arena poll failed:', err);
                setTimeout(poll, 1000);
            }
        };
        
        poll();
    }

    async function handleArenaPick(which) {
        if (!state.currentArenaId) return;
        
        const agentId = which === 'a' ? els.arenaAgentA?.value : els.arenaAgentB?.value;
        if (!agentId) return;
        
        const pickBtn = which === 'a' ? els.arenaPickBtnA : els.arenaPickBtnB;
        if (pickBtn) {
            setDisabled(pickBtn, true);
            pickBtn.textContent = 'Picking…';
        }
        
        try {
            const response = await apiRequest(`/api/workflows/arena/${state.currentArenaId}/pick`, {
                method: 'POST',
                body: {
                    winner_agent: agentId,
                    merge: true,
                    discard_losers: true,
                }
            });
            
            alert(response.summary || `Winner picked: ${agentId}`);
            closeWorkflowsModal();
            
        } catch (err) {
            console.error('[HarnessMesh] Arena pick failed:', err);
            alert(`Failed to pick winner: ${err.message}`);
        } finally {
            if (pickBtn) {
                setDisabled(pickBtn, false);
                pickBtn.textContent = 'Pick Winner & Merge';
            }
        }
    }

    // ==========================================
    // PHASE D: ANALYTICS MODAL
    // ==========================================

    function openAnalyticsModal() {
        state.analyticsModalOpen = true;
        if (els.analyticsModal) {
            els.analyticsModal.classList.add('visible');
            els.analyticsModal.hidden = false;
        }
        loadAnalytics();
    }

    function closeAnalyticsModal() {
        state.analyticsModalOpen = false;
        if (els.analyticsModal) {
            els.analyticsModal.classList.remove('visible');
            els.analyticsModal.hidden = true;
        }
    }

    async function loadAnalytics() {
        if (!state.activeTask) return;
        
        try {
            const response = await apiRequest(`/api/tasks/${state.activeTask.id}/analytics`);
            renderHandoffGraph(response.handoffs || [], response.timeline || []);
            renderAnalyticsTable(response.agent_stats || {}, response.totals || {});
            // P1B: Load budget bar
            await loadBudgetBar();
            
        } catch (err) {
            console.error('[HarnessMesh] Analytics load failed:', err);
        }
    }

    function renderHandoffGraph(handoffs, timeline) {
        if (!els.handoffGraph || !els.handoffTimeline) return;
        
        // Build unique agent list from handoffs
        const agents = new Set();
        handoffs.forEach(h => {
            agents.add(h.from_agent);
            agents.add(h.to_agent);
        });
        const agentList = Array.from(agents);
        
        // Simple force-directed layout (simplified for small graphs)
        const width = 600;
        const height = 300;
        const centerX = width / 2;
        const centerY = height / 2;
        const radius = Math.min(width, height) / 3;
        
        const positions = {};
        agentList.forEach((agent, i) => {
            const angle = (i / agentList.length) * Math.PI * 2 - Math.PI / 2;
            positions[agent] = {
                x: centerX + radius * Math.cos(angle),
                y: centerY + radius * Math.sin(angle),
            };
        });
        
        // Draw edges
        let svgEdges = '';
        handoffs.forEach(h => {
            const from = positions[h.from_agent];
            const to = positions[h.to_agent];
            if (from && to) {
                // Draw curved arrow
                const midX = (from.x + to.x) / 2;
                const midY = (from.y + to.y) / 2;
                const dx = to.x - from.x;
                const dy = to.y - from.y;
                const dist = Math.sqrt(dx * dx + dy * dy);
                const perpX = -dy / dist * 30;
                const perpY = dx / dist * 30;
                const ctrlX = midX + perpX;
                const ctrlY = midY + perpY;
                
                svgEdges += `
                    <path d="M${from.x},${from.y} Q${ctrlX},${ctrlY} ${to.x},${to.y}" 
                          stroke="var(--accent)" stroke-width="2" fill="none" 
                          marker-end="url(#arrowhead)" opacity="0.7"/>
                    <text x="${ctrlX}" y="${ctrlY - 5}" text-anchor="middle" font-size="11" fill="var(--accent)" font-weight="600">${h.count}</text>
                `;
            }
        });
        
        // Draw nodes
        let svgNodes = '';
        agentList.forEach(agent => {
            const pos = positions[agent];
            if (pos) {
                svgNodes += `
                    <circle cx="${pos.x}" cy="${pos.y}" r="30" fill="var(--card-rest)" stroke="var(--accent)" stroke-width="2"/>
                    <text x="${pos.x}" y="${pos.y + 4}" text-anchor="middle" font-size="11" font-weight="600" fill="var(--fg-primary)">${escapeHtml(agent)}</text>
                `;
            }
        });
        
        els.handoffGraph.innerHTML = `
            <defs>
                <marker id="arrowhead" markerWidth="10" markerHeight="7" refX="9" refY="3.5" orient="auto">
                    <polygon points="0 0, 10 3.5, 0 7" fill="var(--accent)"/>
                </marker>
            </defs>
            ${svgEdges}
            ${svgNodes}
        `;
        
        // Render timeline
        if (timeline.length > 0) {
            els.handoffTimeline.innerHTML = timeline.map((hop, idx) => `
                <div class="handoff-hop">
                    <span class="hop-index">${idx + 1}.</span>
                    <span class="hop-from">${escapeHtml(hop.sender)}</span>
                    <span class="hop-arrow">→</span>
                    <span class="hop-to">${escapeHtml(hop.recipient)}</span>
                    <span class="hop-time">${new Date(hop.timestamp).toLocaleTimeString()}</span>
                    <span class="hop-preview">${escapeHtml(hop.preview)}</span>
                </div>
            `).join('');
        } else {
            els.handoffTimeline.innerHTML = '<div style="color: var(--fg-tertiary); padding: 16px; text-align: center;">No handoffs recorded yet</div>';
        }
    }

    function renderAnalyticsTable(agentStats, totals) {
        if (!els.analyticsTable || !els.analyticsTotals) return;
        
        const tbody = els.analyticsTable.querySelector('tbody');
        if (!tbody) return;
        
        tbody.innerHTML = Object.entries(agentStats).map(([agentId, stats]) => `
            <tr>
                <td class="agent-col">${escapeHtml(agentId)}</td>
                <td class="num-col">${stats.messages}</td>
                <td class="num-col">${stats.input_tokens}</td>
                <td class="num-col">${stats.output_tokens}</td>
                <td class="num-col">${stats.total_tokens}</td>
                <td class="num-col">${stats.duration_s.toFixed(2)}</td>
            </tr>
        `).join('');
        
        if (Object.keys(agentStats).length === 0) {
            tbody.innerHTML = '<tr><td colspan="6" style="text-align: center; color: var(--fg-tertiary);">No agent activity yet</td></tr>';
        }
        
        els.analyticsTotals.innerHTML = `
            <div class="total-item">
                <span class="total-label">Total Messages</span>
                <span class="total-value">${totals.total_messages || 0}</span>
            </div>
            <div class="total-item">
                <span class="total-label">Total Hops</span>
                <span class="total-value">${totals.total_hops || 0}</span>
            </div>
            <div class="total-item">
                <span class="total-label">Total Tokens</span>
                <span class="total-value">${totals.total_tokens || 0}</span>
            </div>
            <div class="total-item">
                <span class="total-label">Total Duration</span>
                <span class="total-value">${(totals.total_duration_s || 0).toFixed(2)}s</span>
            </div>
        `;
    }

    async function handleExportMarkdown() {
        if (!state.activeTask) return;
        
        try {
            setDisabled(els.exportMarkdownBtn, true);
            els.exportMarkdownBtn.innerHTML = `
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="margin-right: 6px; animation: spin 1s linear infinite;">
                    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
                    <polyline points="7 10 12 15 17 10"></polyline>
                    <line x1="12" y1="15" x2="12" y2="3"></line>
                </svg>
                Exporting…
            `;
            
            const exportHeaders = CONFIG.apiToken ? { Authorization: `Bearer ${CONFIG.apiToken}` } : {};
            const response = await fetch(`${CONFIG.apiBase}/api/tasks/${state.activeTask.id}/export`, {
                headers: exportHeaders
            });
            
            if (!response.ok) {
                throw new Error(`HTTP ${response.status}`);
            }
            
            const blob = await response.blob();
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `harness-session-${state.activeTask.id}.md`;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
            
        } catch (err) {
            console.error('[HarnessMesh] Export failed:', err);
            alert(`Export failed: ${err.message}`);
        } finally {
            setDisabled(els.exportMarkdownBtn, false);
            els.exportMarkdownBtn.innerHTML = `
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="margin-right: 6px;">
                    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
                    <polyline points="7 10 12 15 17 10"></polyline>
                    <line x1="12" y1="15" x2="12" y2="3"></line>
                </svg>
                Export Markdown
            `;
        }
    }

    async function createCustomAgent(e) {
        e.preventDefault();

        const agentData = {
            id: els.customAgentId?.value?.trim(),
            name: els.customAgentName?.value?.trim(),
            adapter: els.customAgentAdapter?.value,
            model: getSelectedCustomAgentModel(),
            role: els.customAgentRole?.value?.trim(),
            permission: els.customAgentPermission?.value,
        };

        // Validate
        if (!agentData.id || !agentData.name || !agentData.model || !agentData.role) {
            alert('Please fill all required fields');
            return;
        }

        if (!/^[a-z0-9_-]+$/.test(agentData.id)) {
            alert('Agent ID must be lowercase alphanumeric with underscores/hyphens only');
            return;
        }

        setDisabled(els.customAgentCreateBtn, true);
        els.customAgentCreateBtn.textContent = 'Creating...';

        try {
            const result = await apiRequest('/api/agents/custom', {
                method: 'POST',
                body: agentData
            });
            alert(`Custom agent created: ${result.name} (@${result.agent_id})`);
            closeCustomAgentModal();
            // State will update via WebSocket broadcast
        } catch (err) {
            console.error('[HarnessMesh] Custom agent creation failed:', err);
            alert(`Failed to create agent: ${err.message}`);
        } finally {
            setDisabled(els.customAgentCreateBtn, false);
            els.customAgentCreateBtn.textContent = 'Create Agent';
        }
    }

    // ==========================================
    // MODIFIED: handleSendMessage to include attachments
    // ==========================================
    async function handleSendMessage() {
        let content = els.chatInput.value.trim();
        if (!content && state.attachments.length === 0) return;

        // Phase B: launch /goal directly from the composer (POST /api/workflows/goal)
        // Matches optional leading @agent mention followed by "/goal <prompt>".
        if (content && !state.editingMessageId) {
            const goalMatch = content.match(/^(?:@([A-Za-z0-9_.-]+)\s+)?\/goal(?:\s+([\s\S]*))?$/i);
            if (goalMatch) {
                const mentionAgent = goalMatch[1] || '';
                const goalArgs = (goalMatch[2] || '').trim();
                const fallbackAgent = state.activeStreamTab !== 'all' ? state.activeStreamTab : getSessionAgents()[0]?.id;
                const agentId = mentionAgent || fallbackAgent;
                if (!agentId) {
                    showToast('No agent selected for /goal', 'warning');
                    return;
                }
                els.chatInput.value = '';
                els.chatInput.style.height = 'auto';
                els.chatInput.style.height = '44px';
                hideSlashPopup();
                const prompt = goalArgs || 'Complete and verify the current task';
                const response = await startGoal(prompt, { agent_id: agentId, max_iterations: 3 });
                if (response && response.goal_id) appendGoalCard(response, prompt);
                return;
            }
        }

        // Auto-target active agent tab if not already @-prefixed
        if (state.activeStreamTab !== 'all' && content && !content.startsWith('@')) {
            content = `@${state.activeStreamTab} ${content}`;
        }

        // Include quoted message block + attachment paths
        const quotePrefix = state.quotedMessage ? formatQuotedPrefix(state.quotedMessage) : '';
        const attachmentPaths = getAttachmentsForMessage();
        const bodyWithAttachments = attachmentPaths.length > 0
            ? content + (content ? '\n\n' : '') + attachmentPaths.map(p => `@file:${p}`).join(' ')
            : content;
        const fullContent = quotePrefix + bodyWithAttachments;

        // Track prompt history (only user-typed content, not attachments)
        if (content) {
            state.promptHistory.unshift(content);
            if (state.promptHistory.length > 50) state.promptHistory.pop();
            state.promptHistoryIndex = -1;
            state.tempPrompt = null;
        }

        // Disable input while sending
        setDisabled(els.chatInput, true);
        setDisabled(els.sendBtn, true);

        try {
            if (state.editingMessageId) {
                const editId = state.editingMessageId;
                const res = await apiRequest(`/api/message/${encodeURIComponent(editId)}/retry`, {
                    method: 'POST',
                    body: { content: fullContent }
                });
                cancelEditMessage({ clearInput: true });
                clearQuotedMessage();
                clearAttachments();
                if (res && Array.isArray(res.messages)) {
                    renderPersistedMessages(res.messages);
                }
                showToast('Message updated & re-sent', 'success');
            } else {
                await apiRequest('/api/message', {
                    method: 'POST',
                    body: { content: fullContent }
                });
                els.chatInput.value = '';
                // Reset textarea height
                els.chatInput.style.height = 'auto';
                els.chatInput.style.height = '44px';
                clearQuotedMessage();
                clearAttachments();
                // Message will appear via WebSocket
            }
        } catch (err) {
            console.error('[HarnessMesh] Send message failed:', err);
            alert(`Send failed: ${err.message}`);
        } finally {
            setDisabled(els.chatInput, false);
            setDisabled(els.sendBtn, false);
            els.chatInput.focus();
        }
    }

    // ==========================================
    // MODIFIED: handleRefreshDiff to load workspace status and show verify/commit sections
    // ==========================================
    async function handleRefreshDiff() {
        const agentId = els.diffAgentSelect.value;
        if (!agentId) {
            alert('Please select an agent first');
            return;
        }

        state.selectedDiffAgent = agentId;
        setDisabled(els.refreshDiffBtn, true);
        setDisabled(els.mergeBtn, true);
        setDisabled(els.discardBtn, true);
        els.diffPlaceholder.hidden = true;
        els.diffPre.hidden = true;
        els.diffCode.textContent = 'Loading…';
        els.diffPre.hidden = false;

        // Hide conflict banner on refresh
        if (els.conflictBanner) els.conflictBanner.hidden = true;

        try {
            const data = await apiRequest(`/api/agents/${agentId}/diff`, { method: 'GET' });
            renderDiff(data.diff || '');
            setDisabled(els.mergeBtn, false);
            setDisabled(els.discardBtn, false);

            // Check for merge conflicts
            await checkMergeConflicts(agentId);

            // Load workspace status for commit/PR section
            await loadWorkspaceStatus();

            // Load checkpoints for this agent
            await loadCheckpoints(agentId);

            // Load diff comments for this agent
            const comments = await loadDiffComments(agentId);
            renderDiffComments(agentId, comments);

            // Attach comment buttons to diff lines
            attachDiffCommentButtons();

            // Load PR status
            await loadPRStatus();

            // Show verify and commit/PR sections
            showElement(els.verifySection, true);
            showElement(els.commitPrSection, true);
        } catch (err) {
            console.error('[HarnessMesh] Refresh diff failed:', err);
            els.diffCode.textContent = `Error: ${err.message}`;
        } finally {
            setDisabled(els.refreshDiffBtn, false);
        }
    }

    /**
     * Single source of truth for #toggleDiffBtn .active state:
     * .active ONLY when #diffDrawer is actually open / expanded, never when collapsed.
     */
    function syncDiffToggleBtn() {
        if (!els.toggleDiffBtn || !els.diffDrawer) return;
        const collapsed = els.diffDrawer.classList.contains('collapsed');
        const mobile = window.innerWidth <= 900;
        const open = mobile ? els.diffDrawer.classList.contains('open') : !collapsed;
        const isExpanded = !collapsed && open;
        els.toggleDiffBtn.classList.toggle('active', isExpanded);
        els.toggleDiffBtn.setAttribute('aria-pressed', isExpanded ? 'true' : 'false');
    }

    function toggleDrawer(open) {
        const isOpen = open !== undefined ? open : !els.diffDrawer.classList.contains('open');
        els.diffDrawer.classList.toggle('open', isOpen);
        els.drawerOverlay?.classList.toggle('visible', isOpen);
        document.body.style.overflow = isOpen ? 'hidden' : '';
        syncDiffToggleBtn();
    }

    // ==========================================
    // INITIALIZATION
    // ==========================================
    async function initialize() {
        console.log('[HarnessMesh] Initializing renderer...');

        if (window.harnessConfig && typeof window.harnessConfig.getConfig === 'function') {
            try {
                const runtimeConfig = await window.harnessConfig.getConfig();
                if (runtimeConfig && typeof runtimeConfig === 'object') {
                    if (runtimeConfig.apiBase) CONFIG.apiBase = runtimeConfig.apiBase;
                    if (runtimeConfig.wsUrl) CONFIG.wsUrl = runtimeConfig.wsUrl;
                    if (typeof runtimeConfig.apiToken === 'string') CONFIG.apiToken = runtimeConfig.apiToken;
                }
            } catch (err) {
                console.warn('[HarnessMesh] Failed to load runtime config:', err);
            }
        }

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

        // Initialize splitters and layout persistence
        initSplitters();

        // Event listeners
        if (els.openRepoBtn) {
            els.openRepoBtn.addEventListener('click', handleOpenRepo);
        }
        if (els.newSessionBtn) {
            els.newSessionBtn.addEventListener('click', handleNewSession);
        }
        if (els.removeHopLimitBtn) {
            els.removeHopLimitBtn.addEventListener('click', handleRemoveHopLimit);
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
        if (els.recentWorkspaceSelect) {
            els.recentWorkspaceSelect.addEventListener('change', handleRecentWorkspaceSelect);
        }
        // Phase A: shared model-recommendation tooltip dismissal
        initModelRecTooltipGlobal();
        // Phase A: bottom status bar wiring
        initPhaseAStatusBar();
        if (els.sessionProjectList) {
            els.sessionProjectList.addEventListener('click', handleSessionListClick);
            els.sessionProjectList.addEventListener('keydown', (e) => {
                if (e.key !== 'Enter' && e.key !== ' ') return;
                const row = e.target.closest('[data-action="select-chat"]');
                if (!row) return;
                e.preventDefault();
                handleSessionChatClick(row);
            });
        }
        if (els.sessionSearchInput) {
            els.sessionSearchInput.addEventListener('input', (e) => {
                state.sessionSearchQuery = e.target.value || '';
                renderSessionProjects();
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

        // Agent stream tabs & 2-column split view
        renderAgentStreamTabs();
        if (els.splitViewBtn) {
            els.splitViewBtn.addEventListener('click', toggleSplitView);
        }
        if (els.chatMessages) {
            els.chatMessages.addEventListener('click', async (e) => {
                const copyBtn = e.target.closest('.tool-card-copy-btn');
                if (!copyBtn) return;
                const outputEl = copyBtn.closest('.tool-card-output-wrap')?.querySelector('.tool-card-output');
                if (!outputEl) return;
                try {
                    await navigator.clipboard.writeText(outputEl.textContent || '');
                    copyBtn.textContent = 'Copied!';
                    setTimeout(() => { copyBtn.textContent = 'Copy'; }, 1500);
                } catch {
                    // Clipboard unavailable
                }
            });
        }
        ['left', 'right'].forEach(paneKey => {
            const pane = getSplitPaneEls(paneKey);
            if (pane.select) {
                pane.select.addEventListener('change', (e) => {
                    state.splitPaneAgents[paneKey] = e.target.value;
                    updateSplitPaneHeaders();
                    renderSplitPane(paneKey);
                });
            }
            if (pane.sendBtn) {
                pane.sendBtn.addEventListener('click', () => handleSplitPaneSend(paneKey));
            }
            if (pane.input) {
                pane.input.addEventListener('keydown', (e) => {
                    if (e.key === 'Enter' && !e.shiftKey) {
                        e.preventDefault();
                        handleSplitPaneSend(paneKey);
                    }
                });
            }
            if (pane.messages) {
                pane.messages.addEventListener('click', async (e) => {
                    const copyBtn = e.target.closest('.tool-card-copy-btn');
                    if (copyBtn) {
                        const outputEl = copyBtn.closest('.tool-card-output-wrap')?.querySelector('.tool-card-output');
                        if (outputEl) {
                            try {
                                await navigator.clipboard.writeText(outputEl.textContent || '');
                                copyBtn.textContent = 'Copied!';
                                setTimeout(() => { copyBtn.textContent = 'Copy'; }, 1500);
                            } catch {
                                // Clipboard unavailable
                            }
                        }
                        return;
                    }
                    const approveBtn = e.target.closest('.approve-btn');
                    if (approveBtn?.dataset.requestId) {
                        handleApprovalAction(approveBtn.dataset.requestId, true);
                        return;
                    }
                    const rejectBtn = e.target.closest('.reject-btn');
                    if (rejectBtn?.dataset.requestId) {
                        handleApprovalAction(rejectBtn.dataset.requestId, false);
                    }
                });
            }
        });
        
        // Chat input: autocomplete, keydown, and Enter to send
        els.chatInput.addEventListener('input', handleChatInputAutocomplete);
        els.chatInput.addEventListener('keydown', handleChatInputKeydown);
        els.chatInput.addEventListener('blur', handleChatInputBlur);
        els.chatInput.addEventListener('paste', handleChatInputPaste);

        // Phase C: Drag and drop for attachments
        setupDragAndDrop();

        // Phase C: Scratchpad toggle
        if (els.scratchpadToggleBtn) {
            els.scratchpadToggleBtn.addEventListener('click', toggleScratchpad);
        }
        if (els.scratchpadCloseBtn) {
            els.scratchpadCloseBtn.addEventListener('click', closeScratchpad);
        }
        if (els.scratchpadOverlay) {
            els.scratchpadOverlay.addEventListener('click', closeScratchpad);
        }
        if (els.scratchpadSaveBtn) {
            els.scratchpadSaveBtn.addEventListener('click', saveScratchpad);
        }

        // P2A: Scratchpad Edit/Preview toggle
        if (els.scratchpadModeToggleBtn) {
            els.scratchpadModeToggleBtn.addEventListener('click', toggleScratchpadPreviewMode);
        }

        // P2A: Approve Plan & Execute
        if (els.approvePlanBtn) {
            els.approvePlanBtn.addEventListener('click', handleApprovePlan);
        }

        // P2A: Fork Session
        if (els.forkSessionBtn) {
            els.forkSessionBtn.addEventListener('click', handleForkSession);
        }

        // Phase C: Verify
        if (els.verifyBtn) {
            els.verifyBtn.addEventListener('click', () => {
                const agentId = state.selectedDiffAgent || els.diffAgentSelect.value;
                const command = els.verifyCommandInput?.value?.trim() || null;
                runVerification(agentId, command);
            });
        }
        if (els.verifySendFailureBtn) {
            els.verifySendFailureBtn.addEventListener('click', sendFailureToAgent);
        }
        if (els.shadowReviewBtn) {
            els.shadowReviewBtn.addEventListener('click', () => runShadowReview(''));
        }

        // Phase C: Diff view toggle
        if (els.diffViewToggle) {
            els.diffViewToggle.addEventListener('click', toggleDiffView);
        }

        // Diff agent select change -> load checkpoints and comments
        if (els.diffAgentSelect) {
            els.diffAgentSelect.addEventListener('change', (e) => {
                const agentId = e.target.value;
                if (agentId) {
                    loadCheckpoints(agentId);
                    loadDiffComments(agentId).then(comments => renderDiffComments(agentId, comments));
                } else {
                    state.checkpoints = [];
                    renderCheckpointSelect();
                    // Clear comments UI
                    if (els.diffCommentsToolbar) els.diffCommentsToolbar.hidden = true;
                    if (els.diffCommentsList) { els.diffCommentsList.hidden = true; els.diffCommentsList.innerHTML = ''; }
                    clearFocusedDiffFile();
                }
            });
        }

        // Phase C: Commit/PR
        if (els.commitPrHeader) {
            els.commitPrHeader.addEventListener('click', toggleCommitPrSection);
        }
        if (els.autoMessageBtn) {
            els.autoMessageBtn.addEventListener('click', generateAutoMessage);
        }
        if (els.commitBtn) {
            els.commitBtn.addEventListener('click', handleCommit);
        }
        if (els.createPrBtn) {
            els.createPrBtn.addEventListener('click', handleCreatePR);
        }

        // Phase C: Custom Agent Modal
        if (els.addCustomAgentBtn) {
            els.addCustomAgentBtn.addEventListener('click', openCustomAgentModal);
        }
        if (els.customAgentModalClose) {
            els.customAgentModalClose.addEventListener('click', closeCustomAgentModal);
        }
        if (els.customAgentModal) {
            els.customAgentModal.addEventListener('click', (e) => {
                if (e.target === els.customAgentModal) closeCustomAgentModal();
            });
        }
        if (els.customAgentCancelBtn) {
            els.customAgentCancelBtn.addEventListener('click', closeCustomAgentModal);
        }
        if (els.customAgentForm) {
            els.customAgentForm.addEventListener('submit', createCustomAgent);
        }
        if (els.customAgentAdapter) {
            els.customAgentAdapter.addEventListener('change', () => {
                state.customAgentModelSelection = null;
                populateCustomAgentModelSelect();
            });
        }
        if (els.customAgentModelSelect) {
            els.customAgentModelSelect.addEventListener('change', syncCustomAgentModelInput);
        }

        // Phase D: Workflows Modal
        if (els.workflowsBtn) {
            els.workflowsBtn.addEventListener('click', () => { openWorkflowsModal(); });
        }
        if (els.workflowsModalClose) {
            els.workflowsModalClose.addEventListener('click', () => { closeWorkflowsModal(); onModalBackdropClosed(); });
        }
        if (els.workflowsModal) {
            els.workflowsModal.addEventListener('click', (e) => {
                if (e.target === els.workflowsModal) { closeWorkflowsModal(); onModalBackdropClosed(); }
            });
        }
        if (els.workflowsCancelBtn) {
            els.workflowsCancelBtn.addEventListener('click', () => { closeWorkflowsModal(); onModalBackdropClosed(); });
        }
        // Tab switching
        // Delegated on the tab strip so dynamically-added tabs (Templates) are covered.
        const workflowTabStrip = document.querySelector('#workflowsModal .modal-tabs');
        if (workflowTabStrip) {
            workflowTabStrip.addEventListener('click', (e) => {
                const tab = e.target.closest('.modal-tab');
                if (tab && tab.dataset.tab) switchWorkflowTab(tab.dataset.tab);
            });
        }
        // Pipeline start
        if (els.startPipelineBtn) {
            els.startPipelineBtn.addEventListener('click', handleStartPipeline);
        }
        // Arena start
        if (els.runArenaBtn) {
            els.runArenaBtn.addEventListener('click', handleRunArena);
        }
        // Arena pick buttons
        if (els.arenaPickBtnA) {
            els.arenaPickBtnA.addEventListener('click', () => handleArenaPick('a'));
        }
        if (els.arenaPickBtnB) {
            els.arenaPickBtnB.addEventListener('click', () => handleArenaPick('b'));
        }

        // Phase D: Analytics Modal
        if (els.analyticsBtn) {
            els.analyticsBtn.addEventListener('click', () => { openAnalyticsModal(); });
        }
        if (els.analyticsModalClose) {
            els.analyticsModalClose.addEventListener('click', () => { closeAnalyticsModal(); onModalBackdropClosed(); });
        }
        if (els.analyticsModal) {
            els.analyticsModal.addEventListener('click', (e) => {
                if (e.target === els.analyticsModal) { closeAnalyticsModal(); onModalBackdropClosed(); }
            });
        }
        if (els.analyticsCancelBtn) {
            els.analyticsCancelBtn.addEventListener('click', () => { closeAnalyticsModal(); onModalBackdropClosed(); });
        }
        if (els.exportMarkdownBtn) {
            els.exportMarkdownBtn.addEventListener('click', handleExportMarkdown);
        }

        els.refreshDiffBtn.addEventListener('click', handleRefreshDiff);
        els.mergeBtn.addEventListener('click', handleMerge);
        if (els.discardBtn) {
            els.discardBtn.addEventListener('click', handleDiscard);
        }
        if (els.askAgentResolveBtn) {
            els.askAgentResolveBtn.addEventListener('click', handleAskAgentResolve);
        }
        // P1B: Fix review comments button
        if (els.fixReviewCommentsBtn) {
            els.fixReviewCommentsBtn.addEventListener('click', () => {
                const agentId = state.selectedDiffAgent || els.diffAgentSelect?.value;
                if (agentId) fixDiffComments(agentId);
            });
        }
        // P1B: Budget save button
        if (els.budgetSaveBtn) {
            els.budgetSaveBtn.addEventListener('click', saveBudgetLimits);
        }
        // closeDrawerBtn and drawerOverlay handlers are in initSplitters()

        // Wave 1B: Compact button — Phase D2 delegates to one-click Compact + Memory
        if (els.compactBtn) {
            els.compactBtn.addEventListener('click', handleCompactSession);
        }

        // Phase B: /goal quick-launch button
        if (els.goalBtn) {
            els.goalBtn.addEventListener('click', handleGoalButton);
        }

        // Wave 1B: Checkpoints
        if (els.createCheckpointBtn) {
            els.createCheckpointBtn.addEventListener('click', createCheckpoint);
        }
        if (els.rewindCheckpointBtn) {
            els.rewindCheckpointBtn.addEventListener('click', rewindCheckpoint);
        }
        if (els.checkpointSelect) {
            els.checkpointSelect.addEventListener('change', () => {
                const hasValue = !!els.checkpointSelect.value;
                if (els.rewindCheckpointBtn) els.rewindCheckpointBtn.disabled = !hasValue;
            });
        }

        // Wave 1B: Plan checklist collapse
        if (els.planCollapseBtn) {
            els.planCollapseBtn.addEventListener('click', togglePlanChecklist);
        }

        // Wave 1B: Command Palette
        if (els.commandPaletteSearch) {
            els.commandPaletteSearch.addEventListener('input', (e) => filterCommandPalette(e.target.value));
            els.commandPaletteSearch.addEventListener('keydown', (e) => {
                if (e.key === 'Escape') closeCommandPalette();
            });
        }
        if (els.commandPaletteModal) {
            els.commandPaletteModal.addEventListener('click', (e) => {
                if (e.target === els.commandPaletteModal) closeCommandPalette();
            });
        }
        if (els.commandPaletteResults) {
            els.commandPaletteResults.addEventListener('click', (e) => {
                const item = e.target.closest('.command-palette-item');
                if (item) {
                    const index = parseInt(item.dataset.index, 10);
                    selectCommandPaletteItem(index);
                }
            });
        }

        // Wave 1B: Scratchpad tabs
        if (els.scratchpadTabs) {
            els.scratchpadTabs.forEach(tab => {
                tab.addEventListener('click', () => switchScratchpadTab(tab.dataset.tab));
            });
        }
        if (els.scratchpadSaveBtn) {
            // Override to handle both tabs
            els.scratchpadSaveBtn.removeEventListener('click', saveScratchpad);
            els.scratchpadSaveBtn.addEventListener('click', saveScratchpad);
        }

        // Wave 2: Files Section
        if (els.toggleFilesSectionBtn) {
            els.toggleFilesSectionBtn.addEventListener('click', toggleFilesSection);
        }
        if (els.fileExplorerSearch) {
            els.fileExplorerSearch.addEventListener('input', filterFileExplorer);
        }

        // Wave 2: File Preview Modal
        if (els.filePreviewCloseBtn) {
            els.filePreviewCloseBtn.addEventListener('click', closeFilePreview);
        }
        if (els.filePreviewCancelBtn) {
            els.filePreviewCancelBtn.addEventListener('click', closeFilePreview);
        }
        if (els.filePreviewModal) {
            els.filePreviewModal.addEventListener('click', (e) => {
                if (e.target === els.filePreviewModal) closeFilePreview();
            });
        }
        if (els.filePreviewCopyBtn) {
            els.filePreviewCopyBtn.addEventListener('click', copyFilePreview);
        }
        if (els.filePreviewInsertBtn) {
            els.filePreviewInsertBtn.addEventListener('click', insertFilePreviewReference);
        }

        // Wave 2: Terminal Drawer
        if (els.terminalToggleBtn) {
            els.terminalToggleBtn.addEventListener('click', () => toggleTerminalDrawer());
        }
        if (els.terminalCloseBtn) {
            els.terminalCloseBtn.addEventListener('click', () => toggleTerminalDrawer(false));
        }
        if (els.terminalClearBtn) {
            els.terminalClearBtn.addEventListener('click', clearTerminal);
        }
        if (els.terminalRunBtn) {
            els.terminalRunBtn.addEventListener('click', runTerminalCommand);
        }
        if (els.terminalInput) {
            els.terminalInput.addEventListener('keydown', handleTerminalKeydown);
        }
        if (els.terminalTargetSelect) {
            els.terminalTargetSelect.addEventListener('change', handleTerminalTargetChange);
        }
        // Terminal Quick Presets
        if (els.terminalPresets) {
            els.terminalPresets.addEventListener('click', (e) => {
                const btn = e.target.closest('.terminal-preset-btn');
                if (!btn) return;
                const cmd = btn.dataset.cmd;
                if (cmd) {
                    els.terminalInput.value = cmd;
                    runTerminalCommand();
                }
            });
        }

        // Keyboard shortcuts (additional ones not handled in initSplitters)
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && els.diffDrawer?.classList.contains('open')) {
                toggleDrawer(false);
            }
            if (e.key === 'Escape' && state.scratchpadOpen) {
                closeScratchpad();
            }
            if (e.key === 'Escape' && state.customAgentModalOpen) {
                closeCustomAgentModal();
            }
            if (e.key === 'Escape' && state.workflowsModalOpen) {
                closeWorkflowsModal();
                onModalBackdropClosed();
            }
            if (e.key === 'Escape' && state.analyticsModalOpen) {
                closeAnalyticsModal();
                onModalBackdropClosed();
            }
            if (e.key === 'Escape' && state.commandPaletteOpen) {
                closeCommandPalette();
            }
            if (e.key === 'Escape' && isShortcutsModalOpen()) {
                closeShortcutsModal();
            }
            if (e.key === 'Escape' && isHooksModalOpen()) {
                closeHooksModal();
            }
            // Phase A: '?' or Ctrl+/ opens the Keyboard Shortcuts modal
            if ((e.key === '?' || (e.ctrlKey && e.key === '/')) && !state.commandPaletteOpen) {
                const t = e.target;
                const typing = t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable);
                if (!typing || e.ctrlKey) {
                    e.preventDefault();
                    openShortcutsModal();
                    return;
                }
            }
            // Ctrl+W for Workflows
            if (e.ctrlKey && e.key === 'w') {
                e.preventDefault();
                openWorkflowsModal();
            }
            // Ctrl+Shift+A for Analytics
            if (e.ctrlKey && e.shiftKey && e.key === 'a') {
                e.preventDefault();
                openAnalyticsModal();
            }
            // Ctrl+Shift+C for Compact
            if (e.ctrlKey && e.shiftKey && e.key === 'c') {
                e.preventDefault();
                handleCompactSession();
            }
            // Ctrl+L to Quote active text selection in any message card (Antigravity style)
            if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'l') {
                const info = getActiveCardSelection();
                if (info) {
                    e.preventDefault();
                    applySelectionQuote(info);
                    return;
                }
            }
            // Ctrl+` for Terminal Drawer
            if (e.key === '`' && (e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                toggleTerminalDrawer();
            }
            // Escape to stop working agent on active tab
            if (e.key === 'Escape' && !state.scratchpadOpen && !state.customAgentModalOpen &&
                !state.workflowsModalOpen && !state.analyticsModalOpen && !state.commandPaletteOpen &&
                !isShortcutsModalOpen() && !isHooksModalOpen() && !state.prefsPopoverOpen &&
                !els.diffDrawer?.classList.contains('open') && !state.autocompleteActive && !state.slashPopupActive) {
                const workingAgent = state.agents.find(a => a.status === 'working' &&
                    (state.activeStreamTab === 'all' || a.id === state.activeStreamTab));
                if (workingAgent) {
                    stopAgent(workingAgent.id);
                }
            }
        });

        // Phase A: clickable file paths in tool/thinking cards
        wirePhaseAChatListeners();

        // Phase A: activity bar view switching
        wireActivityBar();
        applyActivityView(state.activeActivityView);
        setStatusModel(getActiveModelLabel());

        // Discover models on startup
        await discoverModels();

        // Load slash commands
        await loadSlashCommands();

        // Phase C: Load workspace files for autocomplete
        await loadWorkspaceFiles();

        // Phase C: Load scratchpad
        await loadScratchpad();

        // Load memory (HARNESS.md)
        await loadMemory();

        // Phase C: Load agent presets
        await loadAgentPresets();

        // Initialize floating selection quote popup
        initSelectionQuotePopup();

        // Phase A: modules, activity bar, titlebar tools
        initPhaseA();

        // Phase B: initial fetch of goal runs (GET /api/workflows/goals)
        loadGoals().catch(() => {});

        // Phase A: budget routing recommendations (best-effort; backend may not expose it yet)
        loadBudgetRecommendations().catch(() => {});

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
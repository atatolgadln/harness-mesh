/**
 * HarnessMesh Desktop - Electron Main Process
 * Spawns Python FastAPI server, waits for health, opens BrowserWindow.
 * Includes System Tray support and dynamic port allocation.
 */

const { app, BrowserWindow, dialog, ipcMain, shell, Tray, Menu, nativeImage, Notification } = require('electron');
const { spawn } = require('child_process');
const crypto = require('crypto');
const path = require('path');
const fs = require('fs');
const net = require('net');
const { fileURLToPath } = require('url');

// ==========================================
// EARLY: Single instance lock (MUST be before app.on('ready', ...))
// ==========================================
const gotTheLock = app.requestSingleInstanceLock();
if (!gotTheLock) {
    app.quit();
    process.exit(0);
}

// ==========================================
// Startup logging to userData/startup.log
// ==========================================
const startupLogPath = path.join(app.getPath('userData'), 'startup.log');
function logStartup(message) {
    const timestamp = new Date().toISOString();
    const line = `[${timestamp}] ${message}\n`;
    try {
        fs.appendFileSync(startupLogPath, line);
    } catch (e) {
        // Ignore logging errors
    }
    console.log(`[HarnessMesh] ${message}`);
}

// Initialize startup log
try {
    fs.writeFileSync(startupLogPath, `[${new Date().toISOString()}] === HarnessMesh startup ===\n`);
} catch (e) {
    // Ignore
}
logStartup(`App starting: packaged=${app.isPackaged}, platform=${process.platform}, resourcesPath=${process.resourcesPath}`);

/**
 * Parse an integer TCP port (1024-65535) from `--<flagName>=<port>` or `--<flagName> <port>`.
 */
function parseCliPort(flagName) {
    const prefix = `--${flagName}=`;
    let raw = null;
    for (let i = 0; i < process.argv.length; i++) {
        const arg = process.argv[i];
        if (arg.startsWith(prefix)) {
            raw = arg.slice(prefix.length);
            break;
        }
        if (arg === `--${flagName}` && i + 1 < process.argv.length) {
            raw = process.argv[i + 1];
            break;
        }
    }
    if (!raw || !/^\d+$/.test(raw)) {
        return null;
    }
    const port = Number(raw);
    if (!Number.isInteger(port) || port < 1024 || port > 65535) {
        return null;
    }
    return port;
}

// Opt-in QA remote debugging (must be configured before app ready)
const qaPort = parseCliPort('qa-port');
if (qaPort !== null) {
    app.commandLine.appendSwitch('remote-debugging-port', String(qaPort));
    logStartup(`QA remote debugging enabled on port ${qaPort}`);
}

// Global references
let mainWindow = null;
let pythonProcess = null;
let isQuitting = false;
let tray = null;
let trayBadgeCount = 0;
let trayBaseIcon = null;
let trayContextMenu = null;
let serverPort = 8765; // Will be dynamically allocated
const SERVER_HOST = '127.0.0.1';
const API_TOKEN = crypto.randomBytes(24).toString('hex');
const RENDERER_INDEX_PATH = path.resolve(__dirname, 'renderer', 'index.html');
const MAX_HEALTH_RETRIES = 60; // 30 seconds at 500ms intervals
const HEALTH_RETRY_INTERVAL = 500;

/**
 * Find an available TCP port on 127.0.0.1, preferring 8765.
 * Returns a Promise that resolves to the port number.
 */
function findAvailablePort(preferredPort = 8765) {
    return new Promise((resolve) => {
        const server = net.createServer();
        server.listen(preferredPort, SERVER_HOST, () => {
            const port = server.address().port;
            server.close(() => resolve(port));
        });
        server.on('error', () => {
            // Preferred port in use, find any free ephemeral port
            const fallbackServer = net.createServer();
            fallbackServer.listen(0, SERVER_HOST, () => {
                const port = fallbackServer.address().port;
                fallbackServer.close(() => resolve(port));
            });
            fallbackServer.on('error', () => {
                // Very unlikely, but fallback to preferred port anyway
                resolve(preferredPort);
            });
        });
    });
}

/**
 * Read/write lightweight user settings (last opened workspace, recent workspaces) in Electron userData.
 */
function getSettingsPath() {
    return path.join(app.getPath('userData'), 'settings.json');
}

function loadSettings() {
    try {
        const raw = fs.readFileSync(getSettingsPath(), 'utf8');
        return JSON.parse(raw);
    } catch {
        return {};
    }
}

function saveSettings(patch) {
    try {
        const current = loadSettings();
        const next = { ...current, ...patch };
        fs.mkdirSync(app.getPath('userData'), { recursive: true });
        fs.writeFileSync(getSettingsPath(), JSON.stringify(next, null, 2), 'utf8');
    } catch (err) {
        console.warn('[HarnessMesh] Failed to save settings:', err.message);
    }
}

function addRecentWorkspace(workspacePath) {
    try {
        const settings = loadSettings();
        let recent = settings.recentWorkspaces || [];
        // Remove if already exists
        recent = recent.filter(p => p !== workspacePath);
        // Add to front
        recent.unshift(workspacePath);
        // Keep only last 8
        recent = recent.slice(0, 8);
        saveSettings({ ...settings, recentWorkspaces: recent, lastWorkspace: workspacePath });
    } catch (err) {
        console.warn('[HarnessMesh] Failed to save recent workspace:', err.message);
    }
}

function getRecentWorkspaces() {
    try {
        const settings = loadSettings();
        return settings.recentWorkspaces || [];
    } catch {
        return [];
    }
}

/**
 * Determine initial workspace path.
 * In dev mode, defaults to the parent repository directory.
 * In packaged mode, reopens last selected workspace or falls back to a writable folder in userData.
 */
function resolveInitialRepoPath() {
    if (!app.isPackaged) {
        return path.resolve(__dirname, '..');
    }
    const settings = loadSettings();
    if (settings.lastWorkspace && fs.existsSync(settings.lastWorkspace)) {
        return settings.lastWorkspace;
    }
    const defaultWorkspace = path.join(app.getPath('userData'), 'default-workspace');
    fs.mkdirSync(defaultWorkspace, { recursive: true });
    return defaultWorkspace;
}

/**
 * Resolve the Python executable path (development mode only).
 * Prefers ../.venv/Scripts/python.exe (Windows) or ../.venv/bin/python (Unix).
 * Falls back to 'python' in PATH.
 */
function resolvePythonExecutable() {
    const repoRoot = path.resolve(__dirname, '..');
    const venvPythonWin = path.join(repoRoot, '.venv', 'Scripts', 'python.exe');
    const venvPythonUnix = path.join(repoRoot, '.venv', 'bin', 'python');

    if (fs.existsSync(venvPythonWin)) {
        return venvPythonWin;
    }
    if (fs.existsSync(venvPythonUnix)) {
        return venvPythonUnix;
    }
    return 'python';
}

/**
 * Resolve the bundled standalone backend executable (packaged mode only).
 */
function resolvePackagedBackendExecutable() {
    const binaryName = process.platform === 'win32'
        ? 'harness-mesh-server.exe'
        : 'harness-mesh-server';
    return path.join(process.resourcesPath, 'backend', binaryName);
}

/**
 * Spawn the Python FastAPI server as a child process.
 */
function spawnPythonServer(repoPath, demoMode, port) {
    let command;
    let args;
    let cwd;

    if (app.isPackaged) {
        command = resolvePackagedBackendExecutable();
        args = [
            '--host', SERVER_HOST,
            '--port', String(port),
            '--repo', repoPath
        ];
        cwd = repoPath;
    } else {
        command = resolvePythonExecutable();
        args = [
            '-m', 'harness_mesh.server.api',
            '--host', SERVER_HOST,
            '--port', String(port),
            '--repo', repoPath
        ];
        cwd = path.resolve(__dirname, '..');
    }

    if (demoMode) {
        args.push('--demo');
    }

    logStartup(`Spawning backend server: ${command} ${args.join(' ')} (port=${port})`);

    const proc = spawn(command, args, {
        cwd,
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
        env: {
            ...process.env,
            PYTHONUNBUFFERED: '1',
            HARNESS_API_TOKEN: API_TOKEN
        }
    });

    proc.stdout.on('data', (data) => {
        logStartup(`[Python stdout] ${data.toString().trim()}`);
    });

    proc.stderr.on('data', (data) => {
        logStartup(`[Python stderr] ${data.toString().trim()}`);
    });

    proc.on('error', (err) => {
        logStartup(`Failed to spawn Python process: ${err.message}`);
    });

    proc.on('exit', (code, signal) => {
        if (!isQuitting) {
            logStartup(`Python server exited: code=${code}, signal=${signal}`);
        }
        pythonProcess = null;
    });

    return proc;
}

/**
 * Poll the health endpoint until server is ready.
 */
function waitForHealth(port) {
    const healthEndpoint = `http://${SERVER_HOST}:${port}/api/health`;
    return new Promise((resolve, reject) => {
        let attempts = 0;

        const checkHealth = () => {
            fetch(healthEndpoint)
                .then(response => {
                    if (response.ok) {
                        logStartup('Server health check passed');
                        resolve();
                    } else {
                        throw new Error(`Health check returned ${response.status}`);
                    }
                })
                .catch(() => {
                    attempts++;
                    if (attempts >= MAX_HEALTH_RETRIES) {
                        reject(new Error(`Server did not become healthy after ${MAX_HEALTH_RETRIES * HEALTH_RETRY_INTERVAL}ms`));
                        return;
                    }
                    setTimeout(checkHealth, HEALTH_RETRY_INTERVAL);
                });
        };

        checkHealth();
    });
}

/**
 * Create the System Tray with context menu.
 */
function showMainWindow() {
    if (!mainWindow) return;
    try {
        if (mainWindow.isMinimized()) mainWindow.restore();
        mainWindow.show();
        mainWindow.focus();
    } catch (e) { /* window may be destroyed */ }
}

function quitApp() {
    isQuitting = true;
    if (pythonProcess) {
        killPythonProcess();
    }
    app.quit();
}

function rebuildTrayMenu() {
    if (!tray) return;
    try {
        const template = [
            {
                label: 'Show HarnessMesh',
                click: () => showMainWindow()
            },
            {
                label: 'Hide HarnessMesh',
                click: () => {
                    if (mainWindow) mainWindow.hide();
                }
            }
        ];
        if (trayBadgeCount > 0) {
            template.push({ type: 'separator' });
            template.push({ label: `${trayBadgeCount} pending approval${trayBadgeCount === 1 ? '' : 's'}`, enabled: false });
        }
        template.push({ type: 'separator' });
        template.push({
            label: 'Quit',
            click: () => quitApp()
        });
        trayContextMenu = Menu.buildFromTemplate(template);
        tray.setContextMenu(trayContextMenu);
    } catch (err) {
        console.warn('[HarnessMesh] Failed to rebuild tray menu:', err.message);
    }
}

/**
 * Update tray tooltip + Windows overlay badge from trayBadgeCount.
 * Safely guarded: never throws if tray/icon/overlay is unavailable.
 */
function updateTrayBadge(count) {
    const n = Math.max(0, Math.floor(Number(count) || 0));
    trayBadgeCount = Number.isFinite(n) ? n : 0;

    if (tray) {
        try {
            tray.setToolTip(trayBadgeCount > 0
                ? `HarnessMesh — ${trayBadgeCount} pending approval${trayBadgeCount === 1 ? '' : 's'}`
                : 'HarnessMesh');
        } catch (e) { /* ignore */ }
        rebuildTrayMenu();
    }

    // Windows / Linux taskbar overlay badge (no-op on platforms without support)
    if (mainWindow && !mainWindow.isDestroyed()) {
        try {
            if (process.platform === 'win32' && typeof mainWindow.setOverlayIcon === 'function') {
                if (trayBadgeCount > 0) {
                    try {
                        if (!trayBaseIcon) {
                            trayBaseIcon = nativeImage.createFromPath(path.join(__dirname, 'renderer', 'icon.png'));
                        }
                        const size = 16;
                        const canvas = Buffer.alloc(size * size * 4);
                        // Red disc with transparent corners (BGRA)
                        const r = 8;
                        for (let y = 0; y < size; y++) {
                            for (let x = 0; x < size; x++) {
                                const dx = x + 0.5 - r;
                                const dy = y + 0.5 - r;
                                const inside = (dx * dx + dy * dy) <= (r * r);
                                const off = (y * size + x) * 4;
                                if (inside) {
                                    canvas[off] = 60;      // B
                                    canvas[off + 1] = 60;  // G
                                    canvas[off + 2] = 220; // R
                                    canvas[off + 3] = 255; // A
                                }
                            }
                        }
                        const overlay = nativeImage.createFromBitmap(canvas, { width: size, height: size });
                        const label = trayBadgeCount > 99 ? '99+' : String(trayBadgeCount);
                        mainWindow.setOverlayIcon(overlay, `${trayBadgeCount} pending approval${trayBadgeCount === 1 ? '' : 's'}`);
                        // Also reflect count in the window title suffix (highest-visibility fallback)
                        try { mainWindow.setTitle(trayBadgeCount > 0 ? `(${label}) HarnessMesh` : 'HarnessMesh'); } catch (e) { /* ignore */ }
                    } catch (e) { /* overlay icon generation failed — ignore */ }
                } else {
                    mainWindow.setOverlayIcon(null, '');
                    try { mainWindow.setTitle('HarnessMesh'); } catch (e) { /* ignore */ }
                }
            }
        } catch (e) { /* overlay unsupported — ignore */ }
    }
}

function createTray() {
    try {
        const iconPath = path.join(__dirname, 'renderer', 'icon.png');
        let trayIcon = nativeImage.createFromPath(iconPath);

        // Resize for tray (16x16 on Windows, 22x22 on macOS, etc.)
        if (trayIcon && !trayIcon.isEmpty() && typeof trayIcon.resize === 'function') {
            trayIcon = trayIcon.resize({ width: 16, height: 16 });
        }
        if (!trayIcon || (typeof trayIcon.isEmpty === 'function' && trayIcon.isEmpty())) {
            logStartup('Tray icon unavailable; skipping tray creation');
            return;
        }

        tray = new Tray(trayIcon);
        updateTrayBadge(trayBadgeCount);

        // Click tray icon toggles window visibility
        tray.on('click', () => {
            if (mainWindow) {
                if (mainWindow.isVisible()) {
                    mainWindow.hide();
                } else {
                    mainWindow.show();
                    mainWindow.focus();
                }
            }
        });
    } catch (err) {
        logStartup(`Tray creation failed (continuing without tray): ${err.message}`);
        tray = null;
    }
}

function destroyTray() {
    if (tray) {
        try { tray.removeAllListeners(); } catch (e) { /* ignore */ }
        try { tray.destroy(); } catch (e) { /* ignore */ }
        tray = null;
    }
    trayContextMenu = null;
}

/**
 * Show a native OS toast notification. Never throws.
 */
function showDesktopNotification(opts) {
    try {
        if (typeof Notification === 'undefined' || !Notification.isSupported || !Notification.isSupported()) {
            return false;
        }
        const title = String((opts && opts.title) || 'HarnessMesh').slice(0, 200);
        const body = String((opts && opts.body) || '').slice(0, 1000);
        const notification = new Notification({
            title,
            body,
            silent: !!(opts && opts.silent),
            urgency: (opts && opts.urgency) || 'normal'
        });
        notification.on('click', () => {
            if (mainWindow) {
                try {
                    if (mainWindow.isMinimized()) mainWindow.restore();
                    mainWindow.show();
                    mainWindow.focus();
                } catch (e) { /* ignore */ }
            }
        });
        notification.show();
        return true;
    } catch (err) {
        logStartup(`Desktop notification failed: ${err.message}`);
        return false;
    }
}

/**
 * Verify that a URL points strictly to the local renderer index.html file.
 */
function isRendererFileUrl(rawUrl) {
    if (typeof rawUrl !== 'string' || !rawUrl.startsWith('file://')) {
        return false;
    }
    try {
        const parsed = new URL(rawUrl);
        if (parsed.protocol !== 'file:' || parsed.hostname !== '') {
            return false;
        }
        const candidatePath = path.resolve(fileURLToPath(parsed));
        if (process.platform === 'win32') {
            return candidatePath.toLowerCase() === RENDERER_INDEX_PATH.toLowerCase();
        }
        return candidatePath === RENDERER_INDEX_PATH;
    } catch {
        return false;
    }
}

/**
 * Validate that an IPC event originated from the trusted local renderer frame.
 */
function isTrustedRendererSender(event) {
    const frame = event && event.senderFrame;
    if (!frame || typeof frame.url !== 'string') {
        return false;
    }
    return isRendererFileUrl(frame.url);
}

/**
 * Create the main BrowserWindow.
 */
function createMainWindow() {
    const preloadPath = path.join(__dirname, 'preload.js');

    // Windows 11 WinUI 3 / Fluent Design native title bar overlay
    const isWin32 = process.platform === 'win32';

    mainWindow = new BrowserWindow({
        width: 1280,
        height: 820,
        minWidth: 1024,
        minHeight: 700,
        title: 'HarnessMesh',
        backgroundColor: '#1c1c1c',
        show: false,
        titleBarStyle: 'hidden',
        titleBarOverlay: {
            color: '#1c1c1c',
            symbolColor: '#e5e5e5',
            height: 36
        },
        autoHideMenuBar: true,
        ...(isWin32 && { backgroundMaterial: 'mica' }),
        webPreferences: {
            contextIsolation: true,
            nodeIntegration: false,
            preload: preloadPath,
            sandbox: true
        },
        icon: path.join(__dirname, 'renderer', 'icon.png')
    });

    // Load the renderer
    mainWindow.loadFile(RENDERER_INDEX_PATH);

    // Show window when ready
    mainWindow.once('ready-to-show', () => {
        mainWindow.show();
    });

    // Block navigations away from the local renderer index.html
    mainWindow.webContents.on('will-navigate', (event, navUrl) => {
        if (!isRendererFileUrl(navUrl)) {
            logStartup(`Blocked navigation to untrusted URL: ${navUrl}`);
            event.preventDefault();
        }
    });

    // Handle external links (strictly http/https only)
    mainWindow.webContents.setWindowOpenHandler(({ url }) => {
        try {
            const parsed = new URL(url);
            if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
                shell.openExternal(parsed.toString());
            }
        } catch (err) {
            logStartup(`Blocked invalid external URL: ${err.message}`);
        }
        return { action: 'deny' };
    });

    // Handle window close - hide to tray instead of closing if tray is active
    mainWindow.on('close', (event) => {
        if (!isQuitting && tray) {
            event.preventDefault();
            mainWindow.hide();
        }
    });

    mainWindow.on('closed', () => {
        mainWindow = null;
    });
}

/**
 * Clean up Python child process on app quit.
 */
function killPythonProcess() {
    if (pythonProcess && !pythonProcess.killed) {
        logStartup('Killing Python server process...');
        // On Windows, use taskkill for process tree; on Unix, SIGTERM
        if (process.platform === 'win32') {
            spawn('taskkill', ['/pid', pythonProcess.pid, '/f', '/t'], { stdio: 'ignore' });
        } else {
            pythonProcess.kill('SIGTERM');
            // Force kill after 2 seconds if still alive
            setTimeout(() => {
                if (pythonProcess && !pythonProcess.killed) {
                    pythonProcess.kill('SIGKILL');
                }
            }, 2000);
        }
        pythonProcess = null;
    }
}

/**
 * App initialization - called after port is allocated.
 */
async function initializeApp(port) {
    serverPort = port;
    const HEALTH_ENDPOINT = `http://${SERVER_HOST}:${port}/api/health`;
    logStartup(`Using server port: ${port}`);

    // Determine initial repo path
    const repoPath = resolveInitialRepoPath();

    // Check for --demo flag
    const demoMode = process.argv.includes('--demo');

    // Spawn backend server
    pythonProcess = spawnPythonServer(repoPath, demoMode, port);

    try {
        await waitForHealth(port);
    } catch (err) {
        logStartup(`Server failed to start: ${err.message}`);
        // Show error dialog and quit
        const { dialog } = require('electron');
        await dialog.showErrorBox(
            'HarnessMesh Server Error',
            `Failed to start the backend server:\n${err.message}\n\nCheck console for details.`
        );
        app.quit();
        return;
    }

    // Create main window after server is ready
    createMainWindow();
    createTray();
    // Re-apply any badge count that arrived before the tray/window existed
    if (trayBadgeCount > 0) updateTrayBadge(trayBadgeCount);
}

// App lifecycle
app.on('second-instance', () => {
    if (mainWindow) {
        if (mainWindow.isMinimized()) mainWindow.restore();
        mainWindow.show();
        mainWindow.focus();
    }
});

app.on('ready', async () => {
    // Find available port before initializing (allow --port=<port> override)
    const preferredPort = parseCliPort('port') ?? 8765;
    const port = await findAvailablePort(preferredPort);
    await initializeApp(port);
});

app.on('window-all-closed', () => {
    if (process.platform !== 'darwin') {
        app.quit();
    }
});

app.on('before-quit', () => {
    isQuitting = true;
    destroyTray();
    killPythonProcess();
});

app.on('will-quit', () => {
    destroyTray();
});

app.on('activate', () => {
    if (mainWindow === null) {
        createMainWindow();
    }
});

// IPC handlers for renderer communication
ipcMain.handle('get-config', (event) => {
    if (!isTrustedRendererSender(event)) {
        throw new Error('Untrusted IPC sender');
    }
    return {
        apiBase: `http://${SERVER_HOST}:${serverPort}`,
        wsUrl: `ws://${SERVER_HOST}:${serverPort}/ws/events`,
        apiToken: API_TOKEN,
        demoMode: process.argv.includes('--demo')
    };
});

ipcMain.handle('pick-workspace-folder', async (event) => {
    if (!isTrustedRendererSender(event)) {
        throw new Error('Untrusted IPC sender');
    }
    const win = mainWindow || BrowserWindow.getFocusedWindow();
    const result = await dialog.showOpenDialog(win || undefined, {
        title: 'Open Git Repository / Workspace',
        properties: ['openDirectory']
    });
    if (result.canceled || !result.filePaths || result.filePaths.length === 0) {
        return null;
    }
    const chosen = result.filePaths[0];
    if (app.isPackaged) {
        addRecentWorkspace(chosen);
    }
    return chosen;
});

ipcMain.handle('get-recent-workspaces', (event) => {
    if (!isTrustedRendererSender(event)) {
        throw new Error('Untrusted IPC sender');
    }
    return getRecentWorkspaces();
});

// Native desktop toast notifications (never throws)
ipcMain.handle('notify-desktop', (event, opts) => {
    if (!isTrustedRendererSender(event)) {
        return { ok: false };
    }
    try {
        const options = (opts && typeof opts === 'object') ? opts : { title: String(opts || 'HarnessMesh') };
        return { ok: showDesktopNotification(options) };
    } catch (err) {
        logStartup(`notify-desktop handler error: ${err.message}`);
        return { ok: false };
    }
});

// Tray badge / tooltip / overlay sync (never throws)
ipcMain.on('set-tray-badge', (event, count) => {
    if (!isTrustedRendererSender(event)) {
        return;
    }
    try {
        updateTrayBadge(count);
    } catch (err) {
        logStartup(`set-tray-badge handler error: ${err.message}`);
    }
});

logStartup('Main process initialized');
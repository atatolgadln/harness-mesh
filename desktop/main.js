/**
 * HarnessMesh Desktop - Electron Main Process
 * Spawns Python FastAPI server, waits for health, opens BrowserWindow.
 */

const { app, BrowserWindow, dialog, ipcMain, shell } = require('electron');
const { spawn } = require('child_process');
const path = require('path');
const fs = require('fs');

// Global references
let mainWindow = null;
let pythonProcess = null;
let isQuitting = false;

// Configuration
const SERVER_HOST = '127.0.0.1';
const SERVER_PORT = 8765;
const HEALTH_ENDPOINT = `http://${SERVER_HOST}:${SERVER_PORT}/api/health`;
const MAX_HEALTH_RETRIES = 60; // 30 seconds at 500ms intervals
const HEALTH_RETRY_INTERVAL = 500;

/**
 * Resolve the Python executable path.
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
 * Spawn the Python FastAPI server as a child process.
 */
function spawnPythonServer(repoPath, demoMode) {
    const pythonExe = resolvePythonExecutable();
    const args = [
        '-m', 'harness_mesh.server.api',
        '--host', SERVER_HOST,
        '--port', String(SERVER_PORT),
        '--repo', repoPath
    ];
    if (demoMode) {
        args.push('--demo');
    }

    console.log(`[HarnessMesh] Spawning Python server: ${pythonExe} ${args.join(' ')}`);

    const proc = spawn(pythonExe, args, {
        cwd: path.resolve(__dirname, '..'),
        stdio: ['ignore', 'pipe', 'pipe'],
        env: { ...process.env, PYTHONUNBUFFERED: '1' }
    });

    proc.stdout.on('data', (data) => {
        console.log(`[Python stdout] ${data.toString().trim()}`);
    });

    proc.stderr.on('data', (data) => {
        console.error(`[Python stderr] ${data.toString().trim()}`);
    });

    proc.on('error', (err) => {
        console.error('[HarnessMesh] Failed to spawn Python process:', err);
    });

    proc.on('exit', (code, signal) => {
        if (!isQuitting) {
            console.log(`[HarnessMesh] Python server exited: code=${code}, signal=${signal}`);
        }
        pythonProcess = null;
    });

    return proc;
}

/**
 * Poll the health endpoint until server is ready.
 */
function waitForHealth() {
    return new Promise((resolve, reject) => {
        let attempts = 0;

        const checkHealth = () => {
            fetch(HEALTH_ENDPOINT)
                .then(response => {
                    if (response.ok) {
                        console.log('[HarnessMesh] Server health check passed');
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
            sandbox: false
        },
        icon: path.join(__dirname, 'renderer', 'icon.png') // optional
    });

    // Load the renderer
    const rendererPath = path.join(__dirname, 'renderer', 'index.html');
    mainWindow.loadFile(rendererPath);

    // Show window when ready
    mainWindow.once('ready-to-show', () => {
        mainWindow.show();
    });

    // Handle external links
    mainWindow.webContents.setWindowOpenHandler(({ url }) => {
        shell.openExternal(url);
        return { action: 'deny' };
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
        console.log('[HarnessMesh] Killing Python server process...');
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
 * App initialization.
 */
async function initializeApp() {
    // Determine repo path (workspace root = parent of desktop/)
    const repoPath = path.resolve(__dirname, '..');

    // Check for --demo flag
    const demoMode = process.argv.includes('--demo');

    // Spawn Python server
    pythonProcess = spawnPythonServer(repoPath, demoMode);

    try {
        await waitForHealth();
    } catch (err) {
        console.error('[HarnessMesh] Server failed to start:', err.message);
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
}

// App lifecycle
app.on('ready', initializeApp);

app.on('window-all-closed', () => {
    if (process.platform !== 'darwin') {
        app.quit();
    }
});

app.on('before-quit', () => {
    isQuitting = true;
    killPythonProcess();
});

app.on('activate', () => {
    if (mainWindow === null) {
        createMainWindow();
    }
});

// IPC handlers for renderer communication
ipcMain.handle('get-config', () => ({
    apiBase: `http://${SERVER_HOST}:${SERVER_PORT}`,
    wsUrl: `ws://${SERVER_HOST}:${SERVER_PORT}/ws/events`,
    demoMode: process.argv.includes('--demo')
}));

ipcMain.handle('pick-workspace-folder', async () => {
    const win = mainWindow || BrowserWindow.getFocusedWindow();
    const result = await dialog.showOpenDialog(win || undefined, {
        title: 'Open Git Repository / Workspace',
        properties: ['openDirectory']
    });
    if (result.canceled || !result.filePaths || result.filePaths.length === 0) {
        return null;
    }
    return result.filePaths[0];
});

// Prevent multiple instances
const gotTheLock = app.requestSingleInstanceLock();
if (!gotTheLock) {
    app.quit();
} else {
    app.on('second-instance', () => {
        if (mainWindow) {
            if (mainWindow.isMinimized()) mainWindow.restore();
            mainWindow.focus();
        }
    });
}
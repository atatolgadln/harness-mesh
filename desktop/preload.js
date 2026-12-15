/**
 * HarnessMesh Desktop - Preload Script
 * Securely exposes configuration to renderer via contextBridge.
 */

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('harnessConfig', {
    apiBase: 'http://127.0.0.1:8765',
    wsUrl: 'ws://127.0.0.1:8765/ws/events',
    getConfig: () => ipcRenderer.invoke('get-config'),
    pickFolder: () => ipcRenderer.invoke('pick-workspace-folder'),
    getRecentWorkspaces: () => ipcRenderer.invoke('get-recent-workspaces'),
    /**
     * Show a native OS toast notification via the main process.
     * @param {{ title?: string, body?: string, urgency?: string, silent?: boolean }} opts
     */
    notifyDesktop: (opts) => {
        try {
            return ipcRenderer.invoke('notify-desktop', opts || {});
        } catch (err) {
            return Promise.resolve({ ok: false });
        }
    },
    /**
     * Sync the tray tooltip / overlay badge with a pending count (0 clears).
     * @param {number} count
     */
    setTrayBadge: (count) => {
        try {
            ipcRenderer.send('set-tray-badge', Number(count) || 0);
        } catch (err) { /* ignore */ }
    }
});

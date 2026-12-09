/**
 * HarnessMesh Desktop - Preload Script
 * Securely exposes configuration to renderer via contextBridge.
 */

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('harnessConfig', {
    apiBase: 'http://127.0.0.1:8765',
    wsUrl: 'ws://127.0.0.1:8765/ws/events',
    pickFolder: () => ipcRenderer.invoke('pick-workspace-folder')
});
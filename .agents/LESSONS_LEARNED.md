# Lessons Learned

### [CLI] Antigravity `agy.exe` vs `google-antigravity` Python SDK (2026-12-09)
- **Belirti / Hata:** `A Gemini API key is required` ve `BuiltinTools` enum'unda `.read_only()` bulunmaması.
- **Kök Neden:** `google-antigravity` Python SDK `GEMINI_API_KEY` gerektirir ve `BuiltinTools` bir `str` Enum'dur; Google hesap oturumu için resmi `agy.exe` (`~/.gemini/bin/agy.exe`) kullanılır.
- **Çözüm / Kural:** `AntigravityAdapter` önce `~/.gemini/bin/agy.exe` / `agy` CLI'yi kullanır; SDK fallback'inde `BuiltinTools.VIEW_FILE` vb. enum üyeleri verilir.
- **İlgili Alan:** `src/harness_mesh/core/adapters/antigravity.py`

### [CLI] GitHub Copilot CLI `--trust-folder` + `--session-id` Çakışması (2026-12-09)
- **Belirti / Hata:** `error: the argument '--trust-folder' cannot be used with '--session-id <id>'`
- **Kök Neden:** GitHub Copilot CLI 1.0.124 aynı çağrıda `--trust-folder` ile `--session-id` bayraklarını kabul etmez.
- **Çözüm / Kural:** Yeni oturumda yalnızca `--trust-folder`, devam eden oturumda yalnızca `--resume=<id>` gönder.
- **İlgili Alan:** `src/harness_mesh/core/adapters/copilot.py`

### [Windows] `opencode.CMD` Çok Satırlı Prompt Takılması (2026-12-09)
- **Belirti / Hata:** `asyncio.create_subprocess_exec("opencode", ...)` ile çok satırlı prompt gönderildiğinde sürecin yanıt vermeden beklemesi.
- **Kök Neden:** Windows'ta `shutil.which("opencode")` npm `.CMD` batch dosyasını döndürür ve `cmd.exe` çok satırlı argümanları bozar.
- **Çözüm / Kural:** Önce `%APPDATA%\npm\node_modules\@opencode\cli\bin\opencode.exe` native binary'sini çözümle ve `stdin=DEVNULL` kullan.
- **İlgili Alan:** `src/harness_mesh/core/adapters/opencode.py`

### [Packaging] PyInstaller `console=False` ve `collect_submodules("mcp")` Hatası (2026-12-10)
- **Belirti / Hata:** `Error: typer is required` (`collect_submodules`) ve derlenen `.exe`'nin `uvicorn`/MCP stdio başlangıcında sessizce çökmesi.
- **Kök Neden:** `mcp.cli` opsiyonel `typer` yoksa `sys.exit(1)` çağırır; Windows'ta `console=False` ise `sys.stderr`/`stdin` akışlarını `None` yaparak `uvicorn` ve stdio MCP'yi bozar.
- **Çözüm / Kural:** `collect_submodules("mcp", filter=lambda n: not n.startswith("mcp.cli"))` ve `console=True` kullan; pencere gizlemeyi Electron `spawn(..., { windowsHide: true })` ile yap.
- **İlgili Alan:** `harness-mesh-server.spec`, `desktop/main.js`


### [Windows / Asyncio] PTY Kapanışında Senkron `taskkill` Event Loop Kilidi (2026-12-14)
- **Belirti / Hata:** `PTYManager.close_session()` çağrısında `pytest` ve FastAPI shutdown'ın 2+ dakika askıda kalması (`asyncio.wait_for` timeout'unu bile aşması).
- **Kök Neden:** `async def` içinde senkron `subprocess.run(["taskkill", "/F", "/T", "/PID", ...])` çağrılması event loop thread'ini bloke eder.
- **Çözüm / Kural:** `stdin` kapatıp `process.terminate()` + `await asyncio.wait_for(process.wait(), 2.0)` ve timeout'ta `process.kill()` kullan; asla event loop üzerinde senkron `subprocess.run` çağırma.
- **İlgili Alan:** `src/harness_mesh/core/pty_manager.py`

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

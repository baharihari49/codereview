# Handover — Runtime per-purpose LLM routing (tahap 2)

## Status

- Baseline tahap 1 tersedia di `feat/llm-routing-config` dan sudah digabung ke branch runtime ini.
- Resolver `mira.llm.routing` sekarang menjadi jalur tunggal pembentukan LLM runtime.
- Tidak ada API persistence baru, UI baru, atau perubahan skema dashboard. Setelan dashboard lama tetap dibaca sebagai `DashboardOverrides`.
- Build image final tetap tugas tahap 5. Dockerfile hanya diubah untuk pin versi Codex.

## Pemetaan pemakaian LLM

| Jalur | Purpose | Titik pembentukan / bukti |
|---|---|---|
| Review otomatis PR/MR | `review` | `platforms/handlers.py::run_pr_review` → `llm_config_for("review")` |
| Review manual `@bot review`, `review-rest` | `review` | `platforms/handlers.py::run_pr_command` |
| Review CLI / local review | `review` | `cli.py` (`review`, `indexing`, `security` dibentuk terpisah) |
| Review chunk, agentic loop, ensemble | `review` | `ReviewEngine.llm` yang sudah di-resolve saat job mulai |
| Walkthrough | `review` | `ReviewEngine.llm.walkthrough()` |
| Resolusi thread dan overlap | `review` | `ReviewEngine.llm` |
| Pertanyaan bebas `@bot <question>` | `review` | `run_pr_command` (bukan indexing) |
| Security pass dan security agentic | `security` | `security_review_pass(..., security_llm=...)` |
| Fallback security | `security` → hanya koneksi yang sama | `_security_scan_once`; tidak pindah provider/akun |
| Initial indexing | `indexing` | `dashboard/api.py::_run_initial_indexing`, `indexer.index_repo` |
| Incremental indexing / push | `indexing` | `platforms/index_handlers.py::run_incremental_index`, `indexer.index_diff` |
| Rebuild/update dari dashboard | `indexing` | `dashboard/routers/repos.py`, `dashboard/api.py` |
| Critic / self-critique | `indexing` | `core/passes.py::self_critique` |
| Dependency-overlap pass | `indexing` | `core/passes.py::dependency_review_pass` |
| Regenerasi summary review | `indexing` | `core/passes.py::regenerate_summary` |
| Summary PR / release notes | `indexing` | `core/passes.py::generate_pr_summary` |
| Ringkasan file/direktori saat indexing | `indexing` | `index/indexer.py` memakai provider indexing yang sama sepanjang job |
| Balasan thread dan sintesis rule saat merge | `indexing` | `platforms/handlers.py::run_thread_reply`, `handle_pr_merged` |
| Fallback model | koneksi purpose yang sama | `fallback_model` hanya diwarisi jika provider/endpoint tidak berubah |

Aturan helper:

- Helper tidak pernah mengkloning provider review untuk menjadi indexing/security.
- `_purpose_llm()` memakai provider yang sudah di-resolve untuk purpose yang sama, atau membentuk provider baru dari resolver. Kegagalan resolusi dicatat dan di-raise, bukan diganti diam-diam dengan provider review.
- Security/dependency hanya boleh retry ke provider review bila provider, endpoint, referensi key, dan API style identik. Bila purpose memakai akun/provider lain, pass gagal dengan metadata kegagalan dan tidak memakai akun lain.

## Isolasi instance dan job

- `create_llm()` menyalin `LLMConfig` secara deep untuk setiap provider. Config yang dipegang pemanggil tidak dipakai bersama.
- `provider_profiles.resolve()` mengembalikan salinan penuh, termasuk `extra_headers` dan payload reasoning. Dua provider tidak berbagi header map mutable.
- Header di-cache per instance dan `_build_headers()` mengembalikan salinan. Mutasi hasil oleh adapter/pemanggil tidak mengubah instance lain.
- Snapshot resolver bersifat terminal (`_resolved_purpose`). Snapshot yang sudah di-resolve tidak bisa di-resolve ulang, sehingga job yang sudah berjalan mempertahankan pilihan model/koneksi/reasoning-nya walau setelan berubah.

## Credential, CLI, dan model

- Untuk snapshot hasil routing, `_get_api_key()` hanya membaca env var yang disebut `api_key_env`. Key provider lain (termasuk fallback legacy `OPENROUTER_API_KEY`/`OPENAI_API_KEY`) tidak dipakai.
- Key yang hilang menghasilkan `no_api_key` sebagai `NonRetriableLLMError`: tidak di-retry dan tidak memicu fallback model.
- Error 4xx provider tetap non-retriable. Retry transient (timeout/network/5xx) tetap memakai koneksi dan model yang sama.
- `codex_home_missing` (tidak ada `llm.codex_home`/`CODEX_HOME`), `codex_command_not_found`, `codex_auth_file_missing`, dan kegagalan login Codex tidak di-retry serta tidak beralih ke provider HTTP. Provider gagal sebelum subprocess dijalankan, bukan menjalankan Codex dengan auth home kosong.
- Model purpose yang eksplisit tapi tidak kompatibel ditolak schema/resolver dengan pesan yang menyebut field dan provider. Model dashboard yang basi untuk provider baru dilewati dengan warning; bila tidak ada kandidat kompatibel, resolver gagal jelas.

## Reasoning per provider

- DeepSeek `off`: snapshot menyimpan `reasoning_effort=None`; profile DeepSeek mengirim `thinking: {"type": "disabled"}`.
- DeepSeek `medium`: profile memetakan ke `reasoning_effort: "high"` plus toggle thinking.
- Codex `off`: tidak ada flag `model_reasoning_effort`; payload thinking HTTP tidak pernah dikirim ke CLI.
- Codex `medium`: dikirim sebagai `-c model_reasoning_effort="medium"`.
- Indexing selalu tanpa effort review; provider yang membutuhkan disable eksplisit tetap mendapat payload off dari profile-nya.

## Kontrak subprocess Codex

- Perintah tetap `codex exec` dengan `--sandbox read-only`, `--ephemeral`, `--ignore-user-config`, `--ignore-rules`, `shell_environment_policy.inherit="none"`, dan prompt via stdin.
- Environment anak hanya berisi allowlist (`PATH`, locale, CA cert, variabel Windows yang relevan) plus `HOME`/`CODEX_HOME` sementara. Secret Go (`OPENCODE_API_KEY`, dll.), webhook, admin, token SCM, dan key LLM tidak diteruskan.
- `CODEX_HOME` runtime bersifat ephemeral dan hanya berisi `auth.json` (mode 0600) yang disalin dari `llm.codex_home`/`CODEX_HOME` sumber. `config.toml` pengguna tidak disalin.
- Workdir anak adalah direktori runtime terpisah, bukan source home atau repo pengguna. Process group dihentikan saat timeout/error.
- Versi Codex yang dibundel dipin ke `0.172.0` di `Dockerfile` (`ARG CODEX_VERSION=0.172.0`), bukan `@latest`. Verifikasi: registry npm mengembalikan `@openai/codex@0.172.0`, host hanya dibaca (`codex-cli 0.172.0`) dan tidak di-update. Flag `exec` di atas diperiksa terhadap versi tersebut.

## Kompatibilitas adapter Go (read-only)

File berikut hanya dibaca, tidak diubah:

- `/opt/mira/integrations/opencode_go.py`
- `/opt/mira/integrations/go-provider-profile.json`

Adapter memasang wrapper pada `OpenAICompatibleProvider._build_headers`, memakai `self.config.base_url`, dan menyimpan sesi per instance. Perubahan runtime tetap kompatibel karena:

- `_build_headers` masih menjadi satu-satunya titik pembentukan header.
- Config/profile tetap per instance, dan wrapper menerima salinan header (bukan cache bersama).
- Profile Go tetap dapat dimuat lewat `MIRA_PROVIDERS_JSON_PATH`; tidak ada field baru yang wajib di adapter.
- Reuse session per instance tetap aman untuk request/retry job yang sama; instance provider berbeda tidak berbagi session.

Pemeriksaan langsung dengan adapter dan profile Go (tanpa mengubah file-nya) menunjukkan `User-Agent: Mira/0.11.1 (OpenCode-Go)`, session per instance berbeda, dan mapping reasoning profile tetap terbaca.

## Bukti uji (stub, tanpa model/login nyata)

Suite penuh (tanpa eval/integration yang membutuhkan jaringan):

```bash
uv run --locked --extra dev --extra serve --extra bedrock pytest -q \
  tests --ignore=tests/evals --ignore=tests/test_integration.py
# 2724 passed, 79 skipped, 1 deselected
```

Fokus routing/runtime:

```bash
uv run --locked --extra dev --extra serve --extra bedrock pytest -q \
  tests/test_llm_runtime_routing.py \
  tests/test_purpose_config.py tests/test_purpose_routing.py \
  tests/test_models_config.py tests/test_models_config_thinking.py \
  tests/test_api_style.py tests/test_models_settings.py \
  tests/test_codex_cli_provider.py tests/test_llm_provider.py \
  tests/test_responses_provider.py
```

Cakupan baru di `tests/test_llm_runtime_routing.py`:

- Routing handler otomatis dan manual membentuk tiga provider purpose yang berbeda.
- Dashboard override basi tidak dikirim ke Codex; model tanpa kandidat kompatibel gagal jelas.
- Snapshot job tidak berubah saat setelan berubah.
- `create_llm`/profile/header tidak berbagi state mutable antar instance.
- Key purpose DeepSeek tidak memakai key OpenRouter; error key tidak di-retry.
- Retry transient tetap pada model/route yang sama.
- Security/dependency tidak fallback lintas provider; engine tidak mengkloning provider Codex review untuk indexing.
- Reasoning DeepSeek vs Codex diuji terpisah.
- Kontrak subprocess Codex (flag sandbox, env allowlist, salinan auth saja, workdir terisolasi, kegagalan login non-retriable) diuji dengan stub.
- Dockerfile mem-pin `0.172.0` dan tidak memakai `@latest`.

## Batas pekerjaan

- Tidak ada endpoint persistence baru, migration, atau komponen UI.
- Tidak ada perubahan file adapter Go.
- Build/push image final dan smoke test container dilakukan pada tahap 5.

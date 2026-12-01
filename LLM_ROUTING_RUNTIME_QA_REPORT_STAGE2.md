# Laporan QA independen — runtime per-purpose LLM routing (tahap 2)

Tanggal: 2026-12-01

## Build yang diuji

| Item | Nilai |
|---|---|
| Branch | `baharihari49/feat/llm-routing-runtime` |
| HEAD | `e496a4a4ff88a00060c0645201761c5a34eff53d` |
| Working tree | **Dirty** — perubahan tahap 2 belum di-commit |
| File berubah (tracked) | `Dockerfile`, `LLM_ROUTING_QA_HANDOVER.md`, `src/mira/core/engine.py`, `src/mira/core/passes.py`, `src/mira/dashboard/models_config.py`, `src/mira/error_messages.py`, `src/mira/llm/__init__.py`, `src/mira/llm/base.py`, `src/mira/llm/codex_cli.py`, `src/mira/llm/provider_profiles.py`, `src/mira/llm/routing.py` |
| File QA baru | `tests/test_llm_runtime_stage2_qa.py` |
| Runtime | Python 3.12.3, pytest 9.0.3, `uv run --locked --extra dev --extra serve --extra bedrock` |
| Isolasi | Config/DB fixture, diff sintetis, temporary directory, stub SCM/HTTP/subprocess; nilai key dummy; tanpa login/model nyata |

Tidak ada perubahan pada source aplikasi, adapter Go, atau file di `/opt/mira/integrations/`. Perubahan QA hanya menambah tes dan artefak laporan.

## Perintah dan hasil regresi

### 1. Matriks fokus baseline (pembanding putaran sebelumnya)

```bash
AWS_EC2_METADATA_DISABLED=true AWS_DEFAULT_REGION=us-east-1 \
  uv run --locked --extra dev --extra serve --extra bedrock pytest -q \
  tests/test_llm_runtime_routing.py tests/test_purpose_config.py \
  tests/test_purpose_routing.py tests/test_models_config.py \
  tests/test_models_config_thinking.py tests/test_api_style.py \
  tests/test_models_settings.py tests/test_codex_cli_provider.py \
  tests/test_llm_provider.py tests/test_responses_provider.py
```

**Hasil:** `360 passed in 61.04s`. Angka 360 dari putaran sebelumnya berhasil direproduksi.

### 2. Matriks fokus diperluas dengan tes QA baru

```bash
AWS_EC2_METADATA_DISABLED=true AWS_DEFAULT_REGION=us-east-1 \
  uv run --locked --extra dev --extra serve --extra bedrock pytest -q \
  tests/test_llm_runtime_routing.py tests/test_llm_runtime_stage2_qa.py \
  tests/test_purpose_config.py tests/test_purpose_routing.py \
  tests/test_models_config.py tests/test_models_config_thinking.py \
  tests/test_api_style.py tests/test_models_settings.py \
  tests/test_codex_cli_provider.py tests/test_llm_provider.py \
  tests/test_responses_provider.py
```

**Hasil:** `390 passed in 76.65s` — 360 baseline + 30 tes QA baru, tanpa kegagalan.

### 3. RT-07 khusus

```bash
# 10 kombinasi yang sudah ada
uv run --locked --extra dev --extra serve pytest -q \
  tests/test_llm_runtime_routing.py -k test_pass_retry_requires_identical_route

# 9 kombinasi resolver-level baru
uv run --locked --extra dev --extra serve pytest -q \
  tests/test_llm_runtime_stage2_qa.py -k ResolverBuiltRetryRoute
```

**Hasil:** `10 passed` dan `9 passed`. Total **19 kombinasi** RT-07.

### 4. Suite penuh (tanpa eval/integration)

```bash
AWS_EC2_METADATA_DISABLED=true AWS_DEFAULT_REGION=us-east-1 \
  uv run --locked --extra dev --extra serve --extra bedrock pytest -q \
  tests --ignore=tests/evals --ignore=tests/test_integration.py
```

**Hasil:** `2764 passed, 79 skipped, 1 deselected, 12 warnings in 378.62s`. Tidak ada kegagalan. Angka handover runtime sebelumnya adalah 2724; hasil aktual 2764, dengan 30 di antaranya berasal dari file QA baru ini. Selisih 10 lainnya sudah ada di working tree yang diuji dan tidak ditelusuri lebih lanjut.

### 5. Hygiene

```bash
uv run --locked --extra dev ruff check \
  tests/test_llm_runtime_stage2_qa.py tests/test_llm_runtime_routing.py
uv run --locked --extra dev ruff format --check \
  tests/test_llm_runtime_stage2_qa.py tests/test_llm_runtime_routing.py
git diff --check
```

**Hasil:** Ruff check `All checks passed!`; Ruff format check `2 files already formatted`; `git diff --check` tanpa output.

## Status per ID

| ID | Status | Bukti utama | Bagian yang terverifikasi | Bagian yang masih terbuka |
|---|---|---|---|---|
| RT-01 | **Passed** | `TestHandlerRouting` (auto + manual), `test_review_rest_builds_routed_providers`, `test_cli_review_builds_three_purpose_providers`, `test_free_form_question_uses_review_provider` | Auto review, `@bot review`, `review-rest`, CLI `review`, pertanyaan bebas masing-masing menerima snapshot `review`; provider indexing/security terpisah dan sesuai konfigurasi. | Tidak ada untuk pemetaan entry point yang diuji. |
| RT-02 | **Passed** | `TestIndexingRouting`, `test_dashboard_initial_indexing_builds_indexing_provider`, `test_incremental_push_builds_indexing_provider` | Initial indexing dan incremental/push membangun provider `indexing`; dashboard initial indexing dan push handler meneruskan snapshot yang sama ke `index_repo`/`index_diff`. | Rebuild/update dari tombol dashboard lain di `routers/repos.py` tidak diuji terpisah; kode memakai `llm_config_for("indexing")` yang sama. |
| RT-03 | **Passed (parsial)** | `test_self_critique_uses_indexing_provider_not_review`, `test_summary_helpers_use_indexing_provider`, `test_thread_reply_uses_indexing_provider`, `test_thread_resolution_uses_review_provider`, `test_merge_rule_synthesis_uses_indexing_provider`, `TestHelperAndFallbackRouting`, `test_engine_keeps_the_review_snapshot_for_chunk_and_walkthrough` | Security/dependency, critic, regenerasi summary, PR/release-notes summary, resolusi thread, balasan thread, sintesis rule merge, pertanyaan bebas; engine mempertahankan `llm` review dan tidak memakai ulang untuk indexing/security. Ringkasan file/direktori memakai provider indexing yang diteruskan ke `_index_repo`. | Matriks end-to-end penuh untuk chunk, agentic loop, ensemble, walkthrough, security agentic, dan ringkasan file/direktori belum dijalankan sebagai satu skenario engine utuh dengan spy routing. Pemetaan jalur sudah diperiksa di source dan tes batas helper. |
| RT-04 | **Passed** | `TestStaleDashboardModels` tahap 1; `test_dashboard_model_is_skipped_when_incompatible_with_purpose_provider`; `test_stale_dashboard_model_warns_and_no_candidate_raises_at_runtime` | Override dashboard DeepSeek basi dilewati dengan warning saat purpose Codex; kandidat Codex valid dipakai dan dinormalisasi; tanpa kandidat kompatibel `llm_config_for` meneruskan `ConfigError`. | Tidak ada. |
| RT-05 | **Passed** | `test_job_snapshot_keeps_its_provider_after_settings_change`; `test_new_job_sees_changed_dashboard_settings_and_old_snapshot_is_stable`; `TestProviderIsolation` | Snapshot job A tetap memakai model/style lama; job B setelah perubahan DB memakai model dan `api_style` baru. Mutasi config/profile/header provider A tidak memengaruhi provider B; header B tetap memakai key dummy yang benar. | Tidak ada. |
| RT-06 | **Passed** | `test_resolved_purpose_does_not_fall_back_to_another_providers_key`, `test_missing_credential_is_not_retried`, `test_transient_failure_still_retries_on_the_same_route` | Key DeepSeek hilang menghasilkan `NonRetriableLLMError("no_api_key")` sebelum POST; key OpenRouter tidak dipakai. Lookup valid memakai key DeepSeek. HTTP 500 lalu 200 menghasilkan dua POST dengan model sama dan respons akhir berhasil. | Tidak ada. |
| RT-07 | **Passed** | `test_pass_retry_requires_identical_route` (10 kombinasi) + `TestResolverBuiltRetryRoute` (9 kombinasi) | Security dan dependency: koneksi identik (model berbeda) memanggil tier review sekali dan berhasil. Perbedaan satu dimensi — provider, endpoint, referensi key, atau API style — menghasilkan metadata kegagalan dan nol panggilan ke tier review. | Tidak ada untuk empat dimensi yang diminta. |
| RT-08 | **Passed** | `test_engine_does_not_clone_a_codex_review_provider_for_indexing`; `test_purpose_helper_raises_resolver_error_instead_of_cloning_review`; `test_engine_construction_raises_when_indexing_purpose_has_no_candidate` | Engine membuat provider indexing sendiri saat review Codex dan indexing OpenRouter. Resolver yang gagal (purpose indexing tanpa kandidat kompatibel) mencatat dan meneruskan `ConfigError`; tidak mengganti dengan provider review. | Tidak ada. |
| RT-09 | **Passed** | `TestReasoningPerProvider`; `test_review_reasoning_effort_applies_to_review_and_security`; `test_indexing_never_uses_review_effort_and_applies_profile_disable`; `test_indexing_codex_omits_reasoning_flag` | DeepSeek `off` mengirim `thinking.type=disabled`; `medium` memetakan `high` + thinking enabled. Codex `off` tanpa flag; `medium` mengirim `model_reasoning_effort="medium"`. Indexing selalu `reasoning_effort=None` dan memakai payload off profil; Codex indexing tanpa flag. | Tidak ada. |
| RT-10 | **Passed** | `test_command_keeps_read_only_sandbox_and_isolation_flags`, `test_environment_excludes_go_webhook_and_admin_secrets`, `test_runtime_home_copies_only_auth_and_runs_outside_source`, `test_runtime_auth_is_mode_0600_and_home_is_private` | `codex exec` read-only, ephemeral, ignore user config/rules, `shell_environment_policy.inherit="none"`, prompt via stdin, cwd terisolasi, env allowlist tanpa secret. Runtime home hanya `auth.json`, mode file 0600, direktori 0700. | Tidak ada. |
| RT-11 | **Passed** | `test_missing_source_auth_fails_before_spawning`, `test_missing_cli_is_non_retriable`, `test_login_failure_is_classified_and_not_retried`, `test_timeout_kills_process_group_and_cleans_each_runtime_dir` | Source tanpa `auth.json`, executable hilang, dan login gagal menghasilkan kode non-retriable tanpa retry. Timeout menghentikan process group (`SIGKILL`) pada setiap percobaan dan membersihkan direktori runtime masing-masing; timeout transient di-retry sekali sesuai kontrak. | Pemeriksaan “tanpa fallback HTTP” bersifat struktural: provider Codex tidak memiliki jalur HTTP; tidak ada panggilan HTTP yang dilakukan. |
| RT-12 | **Passed (parsial)** | `test_codex_version_is_pinned_in_dockerfile` | Dockerfile memakai `ARG CODEX_VERSION=0.172.0`, memasang `@openai/codex@${CODEX_VERSION}`, dan tidak memakai `@openai/codex@latest`. | Build/push image final dan smoke container adalah tahap 5 dan tidak dijalankan pada QA tahap 2 ini; verifikasi isi image terpasang belum dilakukan. |
| RT-13 | **Passed** | `TestGoAdapterSmoke::test_go_adapter_and_profile_are_read_only_and_route_per_instance` | Dalam proses Python terpisah: adapter dimuat read-only, `User-Agent: Mira/0.11.1 (OpenCode-Go)`, session ID stabil per instance dan berbeda antar instance, mapping reasoning profil (`medium`→`high`+thinking enabled, `off`→thinking disabled), profile/config tidak dibagi antar instance, hash file adapter/profile tidak berubah. | Tidak ada. |

## Defect

Tidak ada defect produk yang terkonfirmasi pada build yang diuji.

### Observasi terpisah (bukan pelanggaran kontrak yang terkonfirmasi)

1. **RT-03 masih parsial.** Pemetaan jalur sudah sesuai kontrak dan titik-titik helper utama sudah diuji, tetapi satu eksekusi engine end-to-end yang meng-spy chunk, agentic, ensemble, walkthrough, security agentic, dan ringkasan file/direktori belum dilakukan. Risiko yang tersisa adalah regresi integrasi antar-pass, bukan ketidaksesuaian pemetaan purpose yang terlihat.
2. **RT-12 belum mencakup image.** Pin versi terbukti di Dockerfile, tetapi paket yang benar-benar terpasang di image dan smoke container baru dapat diverifikasi pada tahap 5.
3. **Katalog error `codex_home_missing` belum dipakai.** Saat `llm.codex_home`/`CODEX_HOME` tidak diset, provider membuat runtime home kosong dan kegagalan login kemudian dilaporkan sebagai `codex_auth_failed`. Ini tidak melanggar RT-10/RT-11 (keduanya menggunakan source home), tetapi kode error tersebut saat ini tidak pernah muncul. Tidak dijadikan defect karena tidak ada ekspektasi eksplisit untuk jalur tanpa source home.
   **Tindak lanjut setelah review PR:** provider sekarang melempar `NonRetriableLLMError("codex_home_missing")` sebelum spawn ketika tidak ada source auth home, sehingga miskonfigurasi volume/env tidak lagi berjalan dengan `CODEX_HOME` kosong. Tes regresi ditambahkan di `tests/test_codex_cli_provider.py` dan `tests/test_llm_runtime_routing.py`.
4. **Isolasi environment tes Go.** Pada percobaan awal, subprocess smoke mewarisi `OPENROUTER_API_KEY` dari environment pytest sehingga key dummy Go tidak dipakai. Tes QA diperbaiki dengan menghapus key legacy dari environment subprocess dan menetapkan `api_key_env="OPENCODE_API_KEY"`. Ini masalah harness tes, bukan produk.

## Rekomendasi kesiapan tahap 2

**Siap untuk lanjut ke tahap 5 dengan dua catatan cakupan.**

- Regresi fokus 390 lulus, termasuk 360 baseline yang direproduksi dan 19 kombinasi RT-07; suite penuh 2764 lulus tanpa kegagalan; ruff dan `git diff --check` bersih.
- Semua ID RT-01 sampai RT-13 memiliki bukti lulus untuk cakupan yang diuji. RT-03 dan RT-12 ditandai parsial: RT-03 belum berupa matriks engine end-to-end, dan RT-12 belum mencakup build/image container.
- Tidak ada defect produk yang ditemukan. Keputusan rilis tetap milik pemilik rilis; rekomendasi ini hanya menyatakan kesiapan QA berdasarkan cakupan di atas.
- Langkah tahap 5 yang disarankan: build image dengan `CODEX_VERSION=0.172.0`, verifikasi `codex --version` di dalam image, smoke container dengan config/DB fixture, lalu ulangi smoke adapter Go di dalam container jika adapter ikut dipasang.

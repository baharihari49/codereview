# Skenario QA runtime LLM routing — tahap 2

Target pengujian adalah working tree `baharihari49/feat/llm-routing-runtime` di atas `e496a4a`. Ekspektasi mengikuti [kontrak runtime tahap 2](LLM_ROUTING_RUNTIME_HANDOVER.md) dan kontrak konfigurasi yang tercatat di [handover QA tahap 1](LLM_ROUTING_QA_HANDOVER.md).

Jalankan kasus di checkout uji dengan config dan DB fixture, diff sintetis, direktori sementara untuk Codex, serta stub untuk SCM, HTTP provider dan subprocess. Rekam purpose, model, provider, URL, referensi env key, API style, jumlah panggilan dan kode error di stub. Gunakan nilai key dummy dan jangan rekam nilai kredensial pada bukti. Setiap baris dimulai dengan fixture baru.

| ID | Sumber ekspektasi | Prasyarat, data dan langkah | Hasil yang diharapkan | Tes atau status |
|---|---|---|---|---|
| RT-01 | Pemetaan pemakaian LLM | Siapkan tiga model/rute berbeda dan PR fixture. Jalankan handler review otomatis dan perintah manual terhadap engine stub. | Engine menerima tiga snapshot sesuai purpose; model dan koneksi masing-masing cocok dengan konfigurasi. | `TestHandlerRouting`. Routing `review-rest` dan CLI masih perlu verifikasi terpisah. |
| RT-02 | Pemetaan pemakaian LLM | Siapkan tree sementara berisi satu file dan satu perubahan file. Jalankan initial dan incremental indexing dengan perekam factory. | Kedua jalur meneruskan provider `indexing` ke runner indeks. | `TestIndexingRouting` di entry point indexer. Trigger dashboard dan push belum diverifikasi secara khusus. |
| RT-03 | Pemetaan pemakaian LLM | Gunakan PR sintetis dengan diff, manifest dependensi, walkthrough, thread aktif dan thread berisi koreksi yang dapat disintesis saat merge. Aktifkan pass terkait dan jalankan setiap jalur dengan spy pada provider. | Chunk/agentic/ensemble, walkthrough, resolusi thread, overlap dan pertanyaan bebas memakai `review`. Security dan security agentic memakai `security`. Critic, dependency, regenerasi summary, summary PR/release notes, ringkasan file/direktori, balasan thread dan sintesis rule saat merge memakai `indexing`. | Belum dieksekusi sebagai matriks end-to-end. RT-01, RT-02, RT-07 dan RT-08 memberi bukti pada titik tertentu. |
| RT-04 | Credential, CLI, dan model | Pilih Codex untuk review dan masukkan override dashboard DeepSeek lama. Resolve dengan model Codex kompatibel, lalu ulangi tanpa kandidat kompatibel. | Kandidat basi dilewati dengan warning. Kandidat Codex yang valid dipakai; konfigurasi tanpa kandidat valid menghasilkan `ConfigError`. | `TestRuntimeConfigRouting` dan `TestStaleDashboardModels` pada suite resolver. |
| RT-05 | Isolasi instance dan job | Resolve snapshot job A. Ubah model dashboard, lalu resolve job B. Buat dua provider dan mutasi config/profile/header hasil panggilan pertama. | Snapshot lama stabil; snapshot baru melihat pengaturan baru. Config dan sumber header instance kedua tetap utuh. | `test_job_snapshot_keeps_its_provider_after_settings_change` dan dua kasus pertama `TestProviderIsolation`. Resolusi job B setelah perubahan dashboard belum diasersi oleh kasus snapshot. |
| RT-06 | Credential, CLI, dan model | Resolve rute DeepSeek dengan key OpenRouter dummy saja. Panggil provider memakai HTTP stub dengan retry aktif, lalu pasang key DeepSeek dummy dan uji lookup kembali. Replay HTTP 500 lalu 200 pada rute valid. | Key hilang menghasilkan error non-retriable sebelum POST; lookup valid memakai key DeepSeek. HTTP 500 menghasilkan dua percobaan dengan model sama dan respons akhir berhasil. | `TestProviderIsolation`. Suite provider juga mencakup klasifikasi 4xx. |
| RT-07 | Aturan helper | Untuk security pass dan dependency pass, stub tier dengan timeout. Ulangi dengan koneksi identik tetapi model berbeda, lalu ubah masing-masing satu dari provider, URL, referensi key atau API style. | Koneksi identik memanggil tier review sekali dan berhasil. Tiap perbedaan rute menghasilkan metadata kegagalan dan nol panggilan ke review. | `test_pass_retry_requires_identical_route` (10 kombinasi). |
| RT-08 | Aturan helper | Gunakan review Codex dan indexing OpenRouter. Buat engine, lalu ulangi dengan purpose indexing tanpa kandidat model kompatibel. | Engine membuat provider indexing sendiri. Resolver yang gagal meneruskan error purpose ke pemanggil. | `test_engine_does_not_clone_a_codex_review_provider_for_indexing` mencakup jalur sukses; jalur kegagalan melalui helper belum dieksekusi secara khusus. |
| RT-09 | Reasoning per provider | Resolve DeepSeek dan Codex untuk `off` dan `medium`. Tangkap request body/argv. Aktifkan effort review dan resolve indexing pada provider yang perlu disable eksplisit. | DeepSeek `off` mengirim `thinking.type=disabled`; `medium` memakai mapping `high` dan toggle dari profil. Codex `off` menghilangkan flag effort, sementara `medium` mengirim config CLI `medium`. Indexing memakai mode off dari profil. | `TestReasoningPerProvider` dan `test_review_reasoning_effort_applies_to_review_and_security` pada suite resolver. |
| RT-10 | Kontrak subprocess Codex | Buat source home berisi `auth.json` dummy dan `config.toml`, isi env dengan penanda dummy untuk Go/webhook/admin/SCM/LLM, lalu tangkap spawn dan isi runtime home. | `codex exec` read-only dan ephemeral, mengabaikan user config/rules, mematikan inherit shell, menerima prompt lewat stdin, memakai cwd terisolasi dan env allowlist. Runtime home hanya memuat `auth.json` bermode 0600. | `TestCodexSubprocessContract` memeriksa argumen, env, isi direktori dan cwd. Mode file belum diperiksa pada kasus runtime. |
| RT-11 | Kontrak subprocess dan klasifikasi error Codex | Uji source home tidak diset, source tanpa `auth.json`, executable hilang, login gagal dan proses timeout dengan stub subprocess. Rekam spawn, cleanup dan panggilan provider HTTP. | Source home tidak diset menghasilkan `codex_home_missing` sebelum spawn; kegagalan auth/CLI lain menghasilkan kode yang sesuai tanpa retry, tanpa fallback HTTP. Timeout menghentikan process group dan membersihkan direktori runtime. | `TestCodexSubprocessContract` mencakup source home tidak diset, auth, dan CLI. Terminasi process group saat timeout diverifikasi di `TestCodexRuntimeCleanup`. |
| RT-12 | Pin versi Codex | Baca deklarasi Dockerfile dari checkout yang diuji. | `CODEX_VERSION=0.172.0` dan pemasangan paket memakai versi tersebut. | `test_codex_version_is_pinned_in_dockerfile`. Verifikasi image terpasang dan smoke container pada tahap 5. |
| RT-13 | Kompatibilitas adapter Go | Dalam proses Python terpisah, muat adapter Go dan profile lokal secara read-only. Buat dua instance dengan key dummy; bangun header dua kali per instance dan tangkap payload reasoning. | User-Agent mengikuti adapter, session ID stabil per instance dan berbeda antar instance, mapping reasoning sesuai profil. | Handover runtime mencatat smoke sebelumnya. Belum diulang pada putaran QA ini. |

## Menjalankan tes

Perintah berikut menjalankan suite runtime, kontrak konfigurasi tahap 1, serta regresi model, API style dan provider. Region AWS adalah nilai fixture dan akses EC2 metadata dinonaktifkan.

```bash
AWS_EC2_METADATA_DISABLED=true AWS_DEFAULT_REGION=us-east-1 \
  uv run --locked --extra dev --extra serve --extra bedrock pytest -q \
  tests/test_llm_runtime_routing.py tests/test_purpose_config.py \
  tests/test_purpose_routing.py tests/test_models_config.py \
  tests/test_models_config_thinking.py tests/test_api_style.py \
  tests/test_models_settings.py tests/test_codex_cli_provider.py \
  tests/test_llm_provider.py tests/test_responses_provider.py
```

Jalankan hanya RT-07 dengan perintah berikut.

```bash
uv run --locked --extra dev --extra serve pytest -q \
  tests/test_llm_runtime_routing.py -k test_pass_retry_requires_identical_route
```


## Hasil putaran QA

Perintah regresi terfokus menghasilkan **360 lulus**, termasuk 10 kombinasi RT-07. Ruff untuk file tes runtime dan `git diff --check` lulus. Bukti per kasus merujuk ke tes pada matriks. Bagian yang ditandai belum dieksekusi tetap terbuka. Suite penuh yang tercatat di handover runtime berasal dari putaran implementasi.

Putaran QA lanjutan (2026-12-01) menjalankan matriks yang sama dengan tambahan [tes QA tahap 2](tests/test_llm_runtime_stage2_qa.py): **390 lulus** (360 baseline + 30 tes baru), RT-07 menjadi 19 kombinasi (10 lama + 9 resolver-level), dan suite penuh menghasilkan **2764 lulus, 79 dilewati, 1 tidak dipilih**. Rincian per ID, bukti, dan cakupan yang masih terbuka ada di [laporan QA tahap 2](LLM_ROUTING_RUNTIME_QA_REPORT_STAGE2.md). RT-03 dan RT-12 tetap parsial: RT-03 belum berupa matriks engine end-to-end, dan RT-12 belum mencakup build/image container tahap 5.

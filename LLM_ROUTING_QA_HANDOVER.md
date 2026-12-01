# Handover QA — Per-purpose LLM routing

## Status saat ini

- **Tahap 1 lulus.** Konfigurasi dan resolver per purpose tersedia. FBK-02 lulus di commit `8211162`. ISO-03 lulus di commit `623b27b`.
- **Tahap 2 selesai di branch runtime.** `llm_config_for()` sekarang memakai resolver, lookup API key runtime diisolasi, dan seluruh jalur review/security/indexing/helper memakai snapshot purpose. Lihat [LLM_ROUTING_RUNTIME_HANDOVER.md](LLM_ROUTING_RUNTIME_HANDOVER.md) untuk pemetaan dan bukti uji.

## Titik mulai

- Branch fitur `feat/llm-routing-config`, commit kode terakhir yang diuji `8211162`, commit awal fitur `d18f969`, dan baseline sebelum fitur `54a73f0`.
- Kontrak memakai `llm.purposes.{indexing,review,security}`. Field yang didukung adalah `model`, `fallback_model`, `provider`, `base_url`, `api_key_env`, dan `api_style`.
- Seluruh blok `llm.purposes` hanya bisa diatur melalui konfigurasi deployment. Setelan AWS dan Codex ada di `llm` global. Security mewarisi review sesuai urutan precedence di bawah.
- Tahap 1 mencakup [schema dan config loader](src/mira/config.py), [resolver murni](src/mira/llm/routing.py), dan [contoh YAML](.mira.yaml.example).
- Tahap 2 mencakup wiring ke `llm_config_for` dan caller, serta isolasi lookup API key di [runtime](src/mira/llm/base.py).

## Hasil verifikasi

| Versi yang diuji | Hasil suite tahap 1 |
|---|---|
| `d18f969` | 92 lulus |
| `8211162` | 94 lulus |
| `623b27b` dengan perbaikan ISO-03 | 98 lulus |

```bash
uv run --locked --extra dev --extra serve pytest -q \
  tests/test_purpose_config.py tests/test_purpose_routing.py
```

Suite penuh dengan `--extra dev --extra serve` menghasilkan 2.697 lulus, 82 dilewati, 39 tidak dipilih, dan 1 gagal karena `boto3` belum terpasang. Uji Bedrock yang gagal lulus saat dijalankan ulang secara terpisah dengan perintah berikut.

```bash
AWS_EC2_METADATA_DISABLED=true AWS_DEFAULT_REGION=us-east-1 \
  uv run --locked --extra dev --extra serve --extra bedrock pytest -q \
  tests/test_responses_provider.py::TestCreateLlmDispatch::test_bedrock_ignores_api_style
```

## Checklist kasus uji tahap 1

Bukti berasal dari [suite konfigurasi](tests/test_purpose_config.py), [suite resolver](tests/test_purpose_routing.py), dan pemeriksaan langsung.

Gunakan YAML sementara untuk menguji loader, `LLMConfig` untuk input resolver, `DashboardOverrides` untuk menyimulasikan dashboard, dan `caplog` untuk warning. Gunakan nilai dummy dan periksa snapshot sebelum membuat request ke provider. Kolom ekspektasi menjelaskan skenario yang perlu dipertahankan. Kolom bukti menunjuk tes yang relevan atau hasil pemeriksaan langsung. Tes terkait dapat mencakup sebagian skenario.

| ID | Skenario | Data dan langkah | Hasil yang diharapkan | Bukti uji |
|---|---|---|---|---|
| CFG-01 | Kompatibilitas legacy | Isi tiga field model legacy. Resolve semua purpose dengan `purposes` dihilangkan, lalu dengan `purposes: {}`. Hapus ketiga field legacy dan ulangi. | Model legacy masing-masing dipakai pada dua percobaan awal. Percobaan terakhir memakai `llm.model` untuk semua purpose. Koneksi mengikuti global. | `test_no_purposes_matches_legacy_llm_config_for`, `test_empty_purposes_match_legacy_fallbacks`, `test_legacy_per_purpose_models_still_work`. |
| CFG-02 | Override parsial | Isi hanya `purposes.indexing.model`. Resolve indexing. | Model berasal dari purpose. Koneksi mengikuti global. | `test_partial_purpose_block_only_sets_given_fields`. Prioritas model diuji untuk review di `test_purpose_model_beats_legacy_field`. |
| CFG-03 | Validasi nilai | Uji satu per satu provider `azure`, purpose `audit`, API style `ultra`, URL `ftp://api.example.test/v1`, model kosong, fallback kosong, dan nama env `MY-KEY`. | Setiap input ditolak saat validasi dengan lokasi field terkait. | `TestPurposeSchemaValidation` di suite konfigurasi. |
| CFG-04 | Field global dan kombinasi provider | Tambahkan `region`, `aws_profile`, `codex_home`, atau `api_key` ke blok purpose secara terpisah. Uji juga review Codex dengan `base_url`, `fallback_model`, atau model DeepSeek eksplisit. | Schema menolak setiap input. | `test_secret_field_is_rejected`, `test_invalid_provider_combination_rejected`. |
| TRU-01 | Perlindungan konfigurasi deployment | Tetapkan konfigurasi tepercaya dengan `set_global_defaults()`. Muat overlay repo yang mencoba mengganti `llm.purposes`, `provider`, `base_url`, `api_key_env`, `api_style`, `region`, `aws_profile`, `codex_command`, `codex_home`, `codex_sandbox`, dan `codex_timeout_seconds`. | `load_config()` dan snapshot resolver mempertahankan nilai deployment untuk field yang dilindungi. | `test_repo_overlay_cannot_add_or_change_purposes` memeriksa hasil loader. Assertion untuk `codex_timeout_seconds` dan snapshot resolver belum tercakup oleh tes itu. |
| TRU-02 | Repo menambah purpose baru | Hilangkan blok purpose di deployment. Tambahkan `purposes.review` hanya pada overlay repo dan muat config. | Blok review hasil load tetap kosong. | `test_repo_cannot_create_purposes_when_global_has_none`. |
| MOD-01 | Prioritas model indexing dan review | Untuk tiap purpose, isi empat kandidat kompatibel dan berbeda. Resolve, hapus pemenang, lalu ulangi. | Urutan dashboard → purpose → legacy → global. | `test_dashboard_model_beats_purpose_model`, `test_purpose_model_beats_legacy_field`, `test_legacy_per_purpose_models_still_work`. |
| MOD-02 | Prioritas model security | Isi tujuh kandidat kompatibel dan berbeda. Resolve security lalu hapus pemenang satu per satu. | Urutan DB security → purpose security → legacy security → DB review → purpose review → legacy review → global. Model indexing tidak dipakai. | `test_security_chain_order`, `test_security_uses_dashboard_review_model_before_legacy_review`, `test_security_dashboard_model_beats_every_config_model`, `test_security_never_falls_back_to_indexing`. |
| CON-01 | Routing campuran | Gunakan OpenRouter global dan DeepSeek untuk review. Hilangkan blok security dan resolve ketiganya. | Indexing memakai koneksi global. Review dan security memakai model serta koneksi review. | `test_purpose_connection_is_independent_from_global`. |
| CON-02 | Pergantian endpoint | Set key global `OPENROUTER_API_KEY`, lalu ubah URL review ke `https://api.deepseek.com/v1`. Resolve tanpa key purpose dan ulangi dengan `CUSTOM_API_KEY`. | Percobaan pertama memakai referensi `DEEPSEEK_API_KEY`. Percobaan kedua memakai `CUSTOM_API_KEY`. | `test_changed_endpoint_uses_provider_profile_key` memeriksa referensi dari profil. Contoh override eksplisit ada di `test_security_connection_overrides_review`. |
| CON-03 | Endpoint lokal tanpa auth | Set URL review ke `http://127.0.0.1:11434/v1`. Resolve tanpa key purpose, lalu ulangi dengan `api_key_env: ""`. | Percobaan pertama menghasilkan `ConfigError`. Percobaan kedua menghasilkan referensi key kosong. | `test_changed_unknown_endpoint_requires_explicit_key`, `test_local_no_auth_endpoint_accepts_explicit_empty_key`. |
| CON-04 | Prioritas API style | Set global `chat`, dashboard `responses`, review `chat`, dan security `responses`. Resolve security sambil menghapus override dari security, review, lalu dashboard. Uji ulang dengan nilai dashboard invalid dan override purpose kosong. | Urutan hasil `responses → chat → responses → chat`. Nilai dashboard invalid menghasilkan warning dan memakai nilai global. | **PASS** pada pemeriksaan langsung. Urutan `responses → chat → responses → chat`. Nilai `ultra` memunculkan warning dan hasilnya `chat`. |
| CON-05 | Setelan Codex dan Bedrock | Uji masing-masing provider dengan model kompatibel, dashboard `responses`, dan setelan global AWS serta Codex. | Snapshot memakai `chat`, referensi key HTTP kosong, dan membawa nilai AWS/Codex global. | `test_codex_uses_global_executable_auth_and_sandbox`, `test_bedrock_uses_global_region_and_aws_profile`, `test_codex_forces_chat_even_when_dashboard_says_responses`. |
| FBK-01 | Fallback saat koneksi berubah | Tetapkan fallback global. Resolve review dengan koneksi yang sama, lalu dengan endpoint lain yang punya profil key, lalu dengan fallback purpose eksplisit. Uji juga pergantian provider ke Codex. | Tiga percobaan endpoint menghasilkan fallback global, `None`, dan fallback purpose. Codex menghasilkan `None`. | `test_unchanged_connection_inherits_global_fallback`, `test_changed_connection_drops_global_fallback`, `test_explicit_purpose_fallback_is_kept_on_changed_connection`, `test_codex_drops_inherited_fallback`. |
| MIG-01 | Dashboard menyimpan DeepSeek lama | Pindahkan review ke `codex-cli` dan set purpose model `gpt-5.2-codex`. Pasok `deepseek/deepseek-v4.1-flash` lewat override dashboard review. | Snapshot review memakai Codex dan `gpt-5.2-codex`. Log memuat warning kompatibilitas. | `test_stale_deepseek_dashboard_model_is_not_sent_to_codex`. |
| MIG-02 | Semua model inkompatibel | Ulangi MIG-01 tanpa model purpose dan pastikan seluruh kandidat lain inkompatibel dengan Codex. | Resolver mengembalikan `ConfigError` tanpa perpindahan provider. | `test_stale_deepseek_dashboard_without_purpose_model_fails_loudly`. |
| ISO-01 | Isolasi snapshot | Simpan salinan input, resolve semua purpose, lalu ubah model dan URL di snapshot review. | Input serta snapshot indexing dan security tetap sama. Blok `purposes` pada snapshot hasil kosong. | `test_resolver_does_not_mutate_input`, `test_resolved_snapshots_are_independent`, `test_resolved_snapshot_has_no_routing_block`. |
| ISO-02 | Purpose tidak dikenal | Panggil `resolve_purpose(llm, "audit")`. | `ConfigError` menyebut purpose yang invalid. | `test_unknown_purpose_fails` menggunakan nama purpose `planning`. |

## Status regresi tahap 1

| ID | Cara reproduksi | Aktual di `d18f969` | Aktual setelah perbaikan | Bukti |
|---|---|---|---|---|
| FBK-02 | Isi fallback global dan fallback review yang berbeda. Pertahankan provider dan URL global, lalu resolve review dan security tanpa blok security. | **FAIL**. Review memakai `review-fallback` dan security memakai `global-fallback`. | **PASS** sejak `8211162`. Keduanya memakai `review-fallback`. | `test_security_inherits_review_fallback_on_shared_global_connection` |
| ISO-03 | Isi `llm.review_model=legacy-review` dan `purposes.review.model=purpose-review`, lalu panggil resolver lagi pada snapshot review. | **FAIL**. Pemanggilan kedua mengubah model dari `purpose-review` ke `legacy-review`. | **PASS** sejak `623b27b`. `resolve_purpose()` dan `resolve_purposes()` menolak snapshot dengan `ConfigError`. | `test_resolved_snapshot_is_not_resolved_again_from_legacy_fields`, `test_resolve_purposes_rejects_resolved_snapshot` |

Snapshot yang dikembalikan resolver siap dipakai oleh `create_llm()`. Penanda snapshot ikut terbawa saat `model_copy()` dan tidak disertakan saat snapshot diserialisasi.

## Pekerjaan tahap 2 (selesai)

- [`llm_config_for()`](src/mira/dashboard/models_config.py) dan seluruh caller review/security/indexing/helper memakai resolver per purpose.
- [Lookup API key runtime](src/mira/llm/base.py) mengisolasi snapshot purpose; tidak ada fallback ke key provider lain.
- Pemetaan lengkap, batas kerja, dan bukti uji ada di [LLM_ROUTING_RUNTIME_HANDOVER.md](LLM_ROUTING_RUNTIME_HANDOVER.md).
- Matriks kasus uji, perintah regresi, dan cakupan yang masih perlu diuji ada di [LLM_ROUTING_RUNTIME_QA_SCENARIOS.md](LLM_ROUTING_RUNTIME_QA_SCENARIOS.md).

## Pesan siap kirim ke agen penerus

> Tahap 1 dan 2 per-purpose LLM routing selesai. Lanjutkan dari branch runtime: verifikasi build/push image final, pin Codex yang sudah terpasang, dan smoke test container pada tahap 5. Jangan menambah API persistence atau UI baru di luar lingkup tersebut.

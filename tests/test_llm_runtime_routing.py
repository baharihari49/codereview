"""Runtime integration tests for per-purpose LLM routing.

These tests use stubs only: no real model, login, or Codex invocation. They
cover the entry points (auto/manual review, indexing helpers), provider/config
isolation, credential lookup, retry classification, reasoning per provider,
and the Codex subprocess contract.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mira.config import LLMConfig, MiraConfig
from mira.core.diff_parser import parse_diff
from mira.core.engine import ReviewEngine
from mira.core.passes import dependency_review_pass, security_review_pass
from mira.dashboard.models_config import llm_config_for
from mira.exceptions import ConfigError, NonRetriableLLMError
from mira.llm import create_llm
from mira.llm.codex_cli import CodexCLIProvider
from mira.models import ReviewResult

DEEPSEEK_URL = "https://api.deepseek.com/v1"
OPENROUTER_URL = "https://openrouter.ai/api/v1"

_MANIFEST_DIFF = """diff --git a/package.json b/package.json
index 1111111..2222222 100644
--- a/package.json
+++ b/package.json
@@ -1,6 +1,7 @@
 {
   "dependencies": {
     "react-table": "^7.8.0",
+    "@tanstack/react-table": "^8.10.0",
     "react": "^18.0.0"
   }
 }
"""


def _routed_config() -> LLMConfig:
    return LLMConfig(
        model="anthropic/claude-sonnet-4-6",
        purposes={
            "review": {
                "model": "deepseek/deepseek-v4.1-flash",
                "base_url": DEEPSEEK_URL,
            },
            "indexing": {
                "model": "anthropic/claude-haiku-4-5",
                "base_url": OPENROUTER_URL,
            },
        },
    )


def _routed_provider(purpose: str) -> SimpleNamespace:
    config = _routed_config()
    if purpose == "security":
        config = LLMConfig(
            model=config.model,
            purposes={
                "review": {
                    "model": "deepseek/deepseek-v4.1-flash",
                    "base_url": DEEPSEEK_URL,
                },
                "security": {
                    "model": "anthropic/claude-haiku-4-5",
                    "base_url": OPENROUTER_URL,
                },
            },
        )
    snapshot = llm_config_for(purpose, config, use_dashboard=False)
    return SimpleNamespace(
        config=snapshot,
        complete=AsyncMock(return_value="{}"),
        complete_with_tools=AsyncMock(return_value="{}"),
        count_tokens=MagicMock(return_value=100),
        usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    )


class TestRuntimeConfigRouting:
    def test_purpose_connections_are_resolved_from_config(self):
        base = _routed_config()
        review = llm_config_for("review", base, use_dashboard=False)
        indexing = llm_config_for("indexing", base, use_dashboard=False)

        assert review.model == "deepseek/deepseek-v4.1-flash"
        assert review.base_url == DEEPSEEK_URL
        assert review.api_key_env == "DEEPSEEK_API_KEY"
        assert review._resolved_purpose == "review"

        assert indexing.model == "anthropic/claude-haiku-4-5"
        assert indexing.base_url == OPENROUTER_URL
        assert indexing.api_key_env == "OPENROUTER_API_KEY"
        assert indexing._resolved_purpose == "indexing"

        # The deployment config is untouched and each snapshot is independent.
        assert base.purposes.review is not None
        review.model = "changed"
        assert llm_config_for("review", base, use_dashboard=False).model == (
            "deepseek/deepseek-v4.1-flash"
        )

    def test_dashboard_model_is_skipped_when_incompatible_with_purpose_provider(self):
        class DB:
            settings = {
                "review_model": "deepseek/deepseek-v4.1-flash",
                "indexing_model": "anthropic/claude-haiku-4-5",
            }

            def get_setting(self, key):
                return self.settings.get(key, "")

        base = LLMConfig(purposes={"review": {"provider": "codex-cli", "model": "gpt-5.2-codex"}})
        with patch("mira.dashboard.api._app_db", DB()):
            review = llm_config_for("review", base)
            indexing = llm_config_for("indexing", base)

        assert review.provider == "codex-cli"
        assert review.model == "gpt-5.2-codex"
        assert indexing.model == "anthropic/claude-haiku-4-5"

    def test_job_snapshot_keeps_its_provider_after_settings_change(self):
        class DB:
            review_model = "openai/gpt-5.1"

            def get_setting(self, key):
                return self.review_model if key == "review_model" else ""

        db = DB()
        base = LLMConfig()
        with patch("mira.dashboard.api._app_db", db):
            snapshot = llm_config_for("review", base)
        db.review_model = "openai/gpt-5.1-mini"

        assert snapshot.model == "openai/gpt-5.1"
        assert llm_config_for("review", base, use_dashboard=False).model == base.model

    def test_invalid_routed_model_fails_loudly(self):
        with pytest.raises(ValueError, match="not compatible"):
            LLMConfig(
                provider="codex-cli",
                model="gpt-5.2-codex",
                purposes={"review": {"model": "deepseek/deepseek-v4.1-flash"}},
            )

        # A stale dashboard model is skipped, but no compatible purpose model
        # means the resolver reports the misconfiguration instead of borrowing
        # another account/provider.
        stale = LLMConfig(purposes={"review": {"provider": "codex-cli"}})
        with (
            patch(
                "mira.dashboard.models_config._dashboard_overrides",
                return_value=SimpleNamespace(
                    indexing_model=None,
                    review_model="deepseek/deepseek-v4.1-flash",
                    security_model=None,
                    review_thinking_mode=None,
                    api_style=None,
                    indexing_temperature=None,
                ),
            ),
            pytest.raises(ConfigError, match="No model resolved"),
        ):
            llm_config_for("review", stale)


class TestProviderIsolation:
    def test_create_llm_deep_copies_config_and_profile(self, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        config = LLMConfig()
        first = create_llm(config)
        second = create_llm(config)

        assert first.config is not config
        assert second.config is not config
        assert first.config is not second.config
        assert first.profile is not second.profile

        first.config.model = "changed"
        first.profile["extra_headers"]["X-First"] = "1"
        assert second.config.model == config.model
        assert "X-First" not in second.profile["extra_headers"]

    def test_header_cache_is_per_instance_and_returned_as_a_copy(self, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        first = create_llm(LLMConfig())
        second = create_llm(LLMConfig())

        headers = first._build_headers()
        headers["X-Mutated"] = "yes"
        headers["Authorization"] = "Bearer stolen"

        assert "X-Mutated" not in first._build_headers()
        assert first._build_headers()["Authorization"] == "Bearer test-key"
        assert second._build_headers()["Authorization"] == "Bearer test-key"

    def test_resolved_purpose_does_not_fall_back_to_another_providers_key(self, monkeypatch):
        for name in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-credit")
        snapshot = llm_config_for("review", _routed_config(), use_dashboard=False)
        provider = create_llm(snapshot)

        with pytest.raises(NonRetriableLLMError) as exc:
            provider._build_headers()
        assert exc.value.code == "no_api_key"
        assert "DEEPSEEK_API_KEY" in str(exc.value)

        monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-credit")
        assert provider._build_headers()["Authorization"] == "Bearer deepseek-credit"

    @pytest.mark.asyncio
    async def test_missing_credential_is_not_retried(self, monkeypatch):
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-credit")
        provider = create_llm(llm_config_for("review", _routed_config(), use_dashboard=False))
        calls = MagicMock(wraps=provider._build_headers)
        provider._build_headers = calls  # type: ignore[method-assign]

        post = AsyncMock()
        client = MagicMock()
        client.post = post
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with (
            patch("mira.llm.provider.httpx.AsyncClient", return_value=client),
            pytest.raises(NonRetriableLLMError),
        ):
            await provider.complete([{"role": "user", "content": "hi"}])

        assert calls.call_count == 1
        post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_transient_failure_still_retries_on_the_same_route(self, monkeypatch):
        monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-credit")
        config = llm_config_for("review", _routed_config(), use_dashboard=False)
        config.max_retries = 3
        config.retry_min_wait = 0
        config.retry_max_wait = 0
        provider = create_llm(config)

        responses = [
            httpx_response(500, {"error": "temporary"}),
            httpx_response(200, {"choices": [{"message": {"content": "{}"}}]}),
        ]
        post = AsyncMock(side_effect=responses)
        client = MagicMock()
        client.post = post
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("mira.llm.provider.httpx.AsyncClient", return_value=client):
            assert await provider.complete([{"role": "user", "content": "hi"}]) == "{}"

        assert post.await_count == 2
        assert all(
            call.kwargs["json"]["model"] == "deepseek-v4.1-flash" for call in post.await_args_list
        )


def httpx_response(status: int, data: dict):
    import httpx

    return httpx.Response(status, json=data)


class TestHelperAndFallbackRouting:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("purpose", ["security", "indexing"])
    @pytest.mark.parametrize(
        ("route_field", "route_value", "allows_retry"),
        [
            pytest.param("model", "deepseek-v4.1-pro", True, id="same-route"),
            pytest.param("provider", "bedrock", False, id="different-provider"),
            pytest.param(
                "base_url", "https://other.example.test/v1", False, id="different-endpoint"
            ),
            pytest.param("api_key_env", "OTHER_API_KEY", False, id="different-key-reference"),
            pytest.param("api_style", "responses", False, id="different-api-style"),
        ],
    )
    async def test_pass_retry_requires_identical_route(
        self, purpose, route_field, route_value, allows_retry
    ):
        base = LLMConfig(model="deepseek-v4.1-flash", base_url=DEEPSEEK_URL)
        review = _routed_provider("review")
        review.config = llm_config_for("review", base, use_dashboard=False)
        tier = _routed_provider(purpose)
        tier.config = llm_config_for(purpose, base, use_dashboard=False)
        # Change only one dimension of the route presented to the pass.
        setattr(tier.config, route_field, route_value)
        tier.complete_with_tools.side_effect = TimeoutError("synthetic tier timeout")
        files = parse_diff(_MANIFEST_DIFF).files

        if purpose == "security":
            with patch("mira.core.passes.load_config", return_value=MiraConfig()):
                result = await security_review_pass(
                    review, files, files, "fixture", security_llm=tier
                )
        else:
            result = await dependency_review_pass(
                review, files, ["react-table"], "fixture", indexing_llm=tier
            )

        tier.complete_with_tools.assert_awaited_once()
        if allows_retry:
            review.complete_with_tools.assert_awaited_once()
            assert not result.failures
        else:
            review.complete_with_tools.assert_not_awaited()
            assert result.failures

    @pytest.mark.asyncio
    async def test_security_pass_does_not_fall_back_to_a_different_provider(self, sample_diff_text):
        files = parse_diff(sample_diff_text).files
        security = _routed_provider("security")
        security.complete_with_tools = AsyncMock(
            side_effect=NonRetriableLLMError("no_api_key", api_key_env="DEEPSEEK_API_KEY")
        )
        review = _routed_provider("review")

        with patch("mira.core.passes.load_config", return_value=MiraConfig()):
            result = await security_review_pass(
                review, files, files, "title", security_llm=security
            )

        assert result == []
        assert result.failures
        review.complete_with_tools.assert_not_awaited()
        security.complete_with_tools.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_dependency_pass_does_not_fall_back_to_a_different_provider(self):
        files = parse_diff(_MANIFEST_DIFF).files
        indexing = _routed_provider("indexing")
        indexing.complete_with_tools = AsyncMock(
            side_effect=NonRetriableLLMError("no_api_key", api_key_env="OPENROUTER_API_KEY")
        )
        review = _routed_provider("review")

        result = await dependency_review_pass(
            review,
            files,
            ["react-table"],
            "title",
            indexing_llm=indexing,
        )

        assert result == []
        assert result.failures
        review.complete_with_tools.assert_not_awaited()
        indexing.complete_with_tools.assert_awaited_once()

    def test_engine_does_not_clone_a_codex_review_provider_for_indexing(self):
        config = MiraConfig(llm=_routed_config())
        config.llm.purposes.review.provider = "codex-cli"
        config.llm.purposes.review.model = "gpt-5.2-codex"
        config.llm.purposes.review.base_url = None
        config.llm.purposes.review.api_key_env = None
        review = create_llm(llm_config_for("review", config.llm, use_dashboard=False))

        engine = ReviewEngine(config=config, llm=review)

        assert engine.indexing_llm is not review
        assert engine.indexing_llm.config.model == "anthropic/claude-haiku-4-5"
        assert engine.indexing_llm.config.base_url == OPENROUTER_URL
        assert engine.security_llm.config.provider == "codex-cli"
        assert engine.security_llm.config.model == "gpt-5.2-codex"


class TestIndexingRouting:
    @pytest.mark.asyncio
    async def test_initial_and_incremental_indexing_build_the_indexing_tier(self, monkeypatch):
        from mira.index import indexer

        config = MiraConfig(llm=_routed_config())
        built: list[LLMConfig] = []

        def fake_create_llm(llm_config):
            built.append(llm_config)
            return SimpleNamespace(config=llm_config)

        run = MagicMock()
        run.needs_reconciliation = False
        repo_call = AsyncMock(return_value=1)
        diff_call = AsyncMock(return_value=(1, False, 0))
        monkeypatch.setattr(indexer, "create_llm", fake_create_llm)
        monkeypatch.setattr(indexer, "_index_repo", repo_call)
        monkeypatch.setattr(indexer, "_index_diff", diff_call)
        monkeypatch.setattr(indexer, "_queue_vulnerability_scan", lambda *a: None)

        await indexer.index_repo(
            "owner",
            "repo",
            config=config,
            store=MagicMock(),
            fetcher=MagicMock(),
            run=run,
        )
        await indexer.index_diff(
            "owner",
            "repo",
            config=config,
            store=MagicMock(),
            fetcher=MagicMock(),
            changed_paths=["src/main.py"],
            run=run,
        )

        assert len(built) == 2
        for snapshot in built:
            assert snapshot._resolved_purpose == "indexing"
            assert snapshot.model == "anthropic/claude-haiku-4-5"
            assert snapshot.base_url == OPENROUTER_URL
        assert repo_call.await_args.args[4].config._resolved_purpose == "indexing"
        assert diff_call.await_args.args[4].config._resolved_purpose == "indexing"


class TestReasoningPerProvider:
    def test_deepseek_off_sends_explicit_thinking_disable(self):
        config = _routed_config()
        config.review_reasoning_effort = "off"
        snapshot = llm_config_for("review", config, use_dashboard=False)
        provider = create_llm(snapshot)
        body = {"model": snapshot.model}

        provider._apply_reasoning(body)

        assert body["thinking"] == {"type": "disabled"}
        assert "reasoning_effort" not in body

    def test_deepseek_medium_uses_the_profile_mapping(self):
        config = _routed_config()
        config.review_reasoning_effort = "medium"
        snapshot = llm_config_for("review", config, use_dashboard=False)
        provider = create_llm(snapshot)
        body = {"model": snapshot.model}

        provider._apply_reasoning(body)

        assert body["reasoning_effort"] == "high"
        assert body["thinking"] == {"type": "enabled"}

    def test_codex_off_omits_the_flag_instead_of_emitting_deepseek_payload(self):
        config = LLMConfig(
            provider="codex-cli",
            model="gpt-5.2-codex",
            review_reasoning_effort="off",
            purposes={"review": {"provider": "codex-cli", "model": "gpt-5.2-codex"}},
        )
        snapshot = llm_config_for("review", config, use_dashboard=False)
        provider = create_llm(snapshot)
        cmd = provider._command("/tmp/out.txt")

        assert snapshot.reasoning_effort is None
        assert not any("model_reasoning_effort" in part for part in cmd)
        assert not any("thinking" in part for part in cmd)

    def test_codex_medium_is_a_cli_config_not_an_http_payload(self):
        config = LLMConfig(
            provider="codex-cli",
            model="gpt-5.2-codex",
            review_reasoning_effort="medium",
            purposes={"review": {"provider": "codex-cli", "model": "gpt-5.2-codex"}},
        )
        snapshot = llm_config_for("review", config, use_dashboard=False)
        provider = create_llm(snapshot)

        assert 'model_reasoning_effort="medium"' in provider._command("/tmp/out.txt")


class TestCodexSubprocessContract:
    def test_command_keeps_read_only_sandbox_and_isolation_flags(self):
        provider = CodexCLIProvider(LLMConfig(provider="codex-cli", model="gpt-5.2-codex"))
        cmd = provider._command("/tmp/last.txt")

        assert cmd[0] == "codex"
        assert cmd[1] == "exec"
        assert "--sandbox" in cmd
        assert cmd[cmd.index("--sandbox") + 1] == "read-only"
        assert "--ephemeral" in cmd
        assert "--ignore-user-config" in cmd
        assert "--ignore-rules" in cmd
        assert 'shell_environment_policy.inherit="none"' in cmd
        assert cmd[-1] == "-"

    def test_environment_excludes_go_webhook_and_admin_secrets(self, monkeypatch, tmp_path):
        for name in (
            "OPENCODE_API_KEY",
            "MIRA_GO_API_KEY",
            "MIRA_WEBHOOK_SECRET",
            "MIRA_ADMIN_PASSWORD",
            "MIRA_GITHUB_APP_ID",
            "GITHUB_TOKEN",
            "DATABASE_URL",
            "OPENROUTER_API_KEY",
            "DEEPSEEK_API_KEY",
            "OPENAI_API_KEY",
        ):
            monkeypatch.setenv(name, "must-not-leak")
        monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")
        provider = CodexCLIProvider(LLMConfig(provider="codex-cli"))

        env = provider._env(str(tmp_path), str(tmp_path / "codex-home"))

        assert env["PATH"] == "/usr/local/bin:/usr/bin"
        assert env["HOME"] == str(tmp_path)
        assert env["CODEX_HOME"] == str(tmp_path / "codex-home")
        for leaked in (
            "OPENCODE_API_KEY",
            "MIRA_GO_API_KEY",
            "MIRA_WEBHOOK_SECRET",
            "MIRA_ADMIN_PASSWORD",
            "MIRA_GITHUB_APP_ID",
            "GITHUB_TOKEN",
            "DATABASE_URL",
            "OPENROUTER_API_KEY",
            "DEEPSEEK_API_KEY",
            "OPENAI_API_KEY",
        ):
            assert leaked not in env

    @pytest.mark.asyncio
    async def test_runtime_home_copies_only_auth_and_runs_outside_source(
        self, tmp_path, monkeypatch
    ):
        source = tmp_path / "mounted-codex-home"
        source.mkdir()
        (source / "auth.json").write_text('{"tokens": "secret"}')
        (source / "config.toml").write_text("unsafe = true")
        provider = CodexCLIProvider(LLMConfig(provider="codex-cli", codex_home=str(source)))

        seen: dict = {}
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b'{"ok": true}', b""))

        async def spawn(*cmd, **kwargs):
            seen["cmd"] = cmd
            seen["cwd"] = kwargs["cwd"]
            seen["env"] = kwargs["env"]
            runtime_home = Path(kwargs["env"]["CODEX_HOME"])
            seen["runtime_auth"] = (runtime_home / "auth.json").read_text()
            seen["runtime_files"] = sorted(p.name for p in runtime_home.iterdir())
            return proc

        monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

        assert json.loads(await provider._run_codex("return JSON")) == {"ok": True}
        assert seen["runtime_auth"] == '{"tokens": "secret"}'
        assert seen["runtime_files"] == ["auth.json"]
        assert Path(seen["cwd"]) != source
        assert Path(seen["cwd"]).is_relative_to(Path(seen["env"]["CODEX_HOME"]).parent)
        assert seen["env"]["CODEX_HOME"] != str(source)

    def test_missing_source_auth_fails_before_spawning(self, tmp_path):
        source = tmp_path / "mounted-codex-home"
        source.mkdir()
        provider = CodexCLIProvider(LLMConfig(provider="codex-cli", codex_home=str(source)))

        with pytest.raises(NonRetriableLLMError) as exc:
            provider._prepare_codex_home(str(tmp_path / "invocation"))
        assert exc.value.code == "codex_auth_file_missing"

    @pytest.mark.asyncio
    async def test_missing_cli_is_non_retriable(self, tmp_path, monkeypatch):
        source = tmp_path / "codex-home"
        source.mkdir()
        (source / "auth.json").write_text("{}")
        provider = CodexCLIProvider(
            LLMConfig(
                provider="codex-cli",
                codex_command="/no/such/codex",
                codex_home=str(source),
            )
        )
        spawn = AsyncMock(side_effect=FileNotFoundError)
        monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

        with pytest.raises(NonRetriableLLMError) as exc:
            await provider._run_codex("return JSON")

        assert exc.value.code == "codex_command_not_found"
        assert spawn.await_count == 1

    @pytest.mark.asyncio
    async def test_login_failure_is_classified_and_not_retried(self, tmp_path, monkeypatch):
        source = tmp_path / "mounted-codex-home"
        source.mkdir()
        (source / "auth.json").write_text("{}")
        provider = CodexCLIProvider(LLMConfig(provider="codex-cli", codex_home=str(source)))
        proc = MagicMock()
        proc.returncode = 1
        proc.communicate = AsyncMock(return_value=(b"", b"Not logged in. Run codex login."))
        spawn = AsyncMock(return_value=proc)
        monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

        with pytest.raises(NonRetriableLLMError) as exc:
            await provider._run_codex("return JSON")

        assert exc.value.code == "codex_auth_failed"
        assert spawn.await_count == 1


class TestHandlerRouting:
    @pytest.mark.asyncio
    async def test_auto_review_builds_review_indexing_and_security_providers(self, monkeypatch):
        from mira.platforms import handlers

        config = MiraConfig(llm=_routed_config())
        captured: dict = {}

        class Engine:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            async def review_pr(self, url):
                return ReviewResult(summary="ok")

        class DB:
            def set_repo_visibility(self, *args, **kwargs):
                return None

            def get_repo(self, *args, **kwargs):
                return None

        monkeypatch.setattr(handlers, "load_config", lambda: config)
        monkeypatch.setattr(handlers, "ReviewEngine", Engine)
        monkeypatch.setattr(handlers.review_tracker, "try_start", lambda *a: True)
        monkeypatch.setattr(handlers.review_tracker, "complete", lambda *a: None)
        monkeypatch.setattr("mira.dashboard.api._app_db", DB())

        await handlers.run_pr_review(
            MagicMock(), "owner", "repo", 1, "https://example.test/pr/1", False, "mira"
        )

        assert captured["llm"].config._resolved_purpose == "review"
        assert captured["indexing_llm"].config._resolved_purpose == "indexing"
        assert captured["security_llm"].config._resolved_purpose == "security"
        assert captured["llm"] is not captured["indexing_llm"]
        assert captured["llm"] is not captured["security_llm"]

    @pytest.mark.asyncio
    async def test_manual_review_uses_the_same_routed_providers(self, monkeypatch):
        from mira.platforms import handlers

        config = MiraConfig(llm=_routed_config())
        captured: dict = {}

        class Engine:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            async def review_pr(self, url):
                return ReviewResult(summary="ok")

        class DB:
            def get_repo(self, *args, **kwargs):
                return None

        monkeypatch.setattr(handlers, "load_config", lambda: config)
        monkeypatch.setattr(handlers, "ReviewEngine", Engine)
        monkeypatch.setattr(handlers, "classify_command", lambda *a, **kw: "review")
        monkeypatch.setattr(handlers.review_tracker, "try_start", lambda *a: True)
        monkeypatch.setattr(handlers.review_tracker, "complete", lambda *a: None)
        monkeypatch.setattr(handlers, "is_command_allowed", AsyncMock(return_value=True))
        monkeypatch.setattr("mira.dashboard.api._app_db", DB())

        await handlers.run_pr_command(
            MagicMock(),
            "owner",
            "repo",
            1,
            "https://example.test/pr/1",
            "@mira review",
            "alice",
            "mira",
        )

        assert captured["llm"].config._resolved_purpose == "review"
        assert captured["indexing_llm"].config._resolved_purpose == "indexing"
        assert captured["security_llm"].config._resolved_purpose == "security"


def test_codex_version_is_pinned_in_dockerfile():
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    assert "ARG CODEX_VERSION=0.172.0" in dockerfile
    assert "@openai/codex@${CODEX_VERSION}" in dockerfile
    assert "@openai/codex@latest" not in dockerfile

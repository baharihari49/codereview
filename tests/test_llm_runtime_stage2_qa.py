"""Stage-2 QA coverage for the open LLM-routing runtime matrix cases.

These are QA artifacts only: stubs, synthetic diffs and temporary homes. No
real provider, credential, SCM or Codex process is used. Each test starts from
its own fixture and records the purpose/config passed to the runtime boundary.

Covered here (complements ``test_llm_runtime_routing.py``):
- RT-01/RT-02/RT-03: review-rest, CLI, free-form question, dashboard initial
  indexing and push indexing entry points; helper passes routed to indexing.
- RT-04/RT-05: stale dashboard warning/error propagation; a new job snapshot
  after dashboard settings change; isolation of the old and new provider.
- RT-07: resolver-built route differences (provider, endpoint, key reference,
  API style) block cross-tier retry for security and dependency passes.
- RT-08: resolver failure through the purpose helper and engine construction
  is raised instead of cloning the review provider.
- RT-09: indexing always runs with reasoning off and the profile's explicit
  disable payload.
- RT-10/RT-11: runtime ``auth.json`` is mode 0600; timeout kills the process
  group and removes each attempt's ephemeral runtime directory.
- RT-13: read-only smoke of the Go adapter and profile in a separate process.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mira.config import LLMConfig, MiraConfig
from mira.core.diff_parser import parse_diff
from mira.core.engine import ReviewEngine
from mira.core.passes import (
    dependency_review_pass,
    generate_pr_summary,
    regenerate_summary,
    security_review_pass,
    self_critique,
)
from mira.dashboard.models_config import llm_config_for
from mira.exceptions import ConfigError, LLMError
from mira.llm import create_llm
from mira.llm.codex_cli import CodexCLIProvider
from mira.models import (
    FileChangeType,
    KeyIssue,
    ReviewComment,
    ReviewResult,
    Severity,
    WalkthroughFileEntry,
    WalkthroughResult,
)

DEEPSEEK_URL = "https://api.deepseek.com/v1"
OPENROUTER_URL = "https://openrouter.ai/api/v1"
BEDROCK_MODEL = "us.anthropic.claude-sonnet-4-6-v1:0"
GO_BASE = "https://opencode.ai/inference/go/openai/v1"
GO_ADAPTER = Path("/opt/mira/integrations/opencode_go.py")
GO_PROFILE = Path("/opt/mira/integrations/go-provider-profile.json")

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


def _stub_provider(config: LLMConfig, *, complete: str = "{}") -> SimpleNamespace:
    return SimpleNamespace(
        config=config,
        complete=AsyncMock(return_value=complete),
        complete_with_tools=AsyncMock(return_value="{}"),
        count_tokens=MagicMock(return_value=100),
        usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        supports_temperature=True,
    )


def _comment() -> ReviewComment:
    return ReviewComment(
        path="package.json",
        line=4,
        end_line=4,
        severity=Severity.WARNING,
        category="bug",
        title="Fixture finding",
        body="Synthetic finding for routing assertions.",
        confidence=0.9,
    )


class _FakeStore:
    """Minimal IndexStore replacement shared by the indexing entry points."""

    def __init__(self) -> None:
        self.closed = False

    @classmethod
    def open(cls, *args, **kwargs):
        return cls()

    def claim_index_run(self):
        return SimpleNamespace(needs_reconciliation=False)

    def index_write(self, run):
        return nullcontext()

    def all_paths(self):
        return ["package.json"]

    def close(self) -> None:
        self.closed = True


class TestEntryPointRouting:
    async def test_review_rest_builds_routed_providers(self, monkeypatch):
        from mira.platforms import handlers

        config = MiraConfig(llm=_routed_config())
        captured: dict = {}

        class Engine:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            async def review_pr(self, url):
                return ReviewResult(summary="ok")

        class DB:
            def get_pr_review_progress(self, *args, **kwargs):
                return SimpleNamespace(skipped_paths=["src/rest.py"])

        monkeypatch.setattr(handlers, "load_config", lambda: config)
        monkeypatch.setattr(handlers, "ReviewEngine", Engine)
        monkeypatch.setattr(handlers, "classify_command", lambda *a, **kw: "review_rest")
        monkeypatch.setattr(handlers, "is_command_allowed", AsyncMock(return_value=True))
        monkeypatch.setattr(handlers.review_tracker, "try_start", lambda *a: True)
        monkeypatch.setattr(handlers.review_tracker, "complete", lambda *a: None)
        monkeypatch.setattr(handlers.review_tracker, "fail", lambda *a: None)
        monkeypatch.setattr("mira.dashboard.api._app_db", DB())

        await handlers.run_pr_command(
            MagicMock(),
            "owner",
            "repo",
            1,
            "https://example.test/pr/1",
            "@mira review-rest",
            "alice",
            "mira",
        )

        assert captured["llm"].config._resolved_purpose == "review"
        assert captured["llm"].config.model == "deepseek/deepseek-v4.1-flash"
        assert captured["llm"].config.base_url == DEEPSEEK_URL
        assert captured["indexing_llm"].config._resolved_purpose == "indexing"
        assert captured["indexing_llm"].config.model == "anthropic/claude-haiku-4-5"
        assert captured["security_llm"].config._resolved_purpose == "security"
        assert captured["llm"] is not captured["indexing_llm"]
        assert captured["llm"] is not captured["security_llm"]

    async def test_free_form_question_uses_review_provider(self, monkeypatch):
        from mira.platforms import handlers

        config = MiraConfig(llm=_routed_config())
        built: dict[str, SimpleNamespace] = {}

        def fake_create_llm(snapshot):
            stub = _stub_provider(snapshot, complete="fixture answer")
            built[snapshot._resolved_purpose] = stub
            return stub

        provider = SimpleNamespace(
            get_pr_info=AsyncMock(
                return_value=SimpleNamespace(title="Fixture PR", description="Synthetic")
            ),
            get_pr_diff=AsyncMock(return_value=_MANIFEST_DIFF),
            post_comment=AsyncMock(),
        )
        monkeypatch.setattr(handlers, "load_config", lambda: config)
        monkeypatch.setattr(handlers, "create_llm", fake_create_llm)
        monkeypatch.setattr(handlers, "classify_command", lambda *a, **kw: "ask")
        monkeypatch.setattr(handlers, "is_command_allowed", AsyncMock(return_value=True))

        await handlers.run_pr_command(
            provider,
            "owner",
            "repo",
            1,
            "https://example.test/pr/1",
            "@mira why is this changed?",
            "alice",
            "mira",
        )

        built["review"].complete.assert_awaited_once()
        built["indexing"].complete.assert_not_awaited()
        built["security"].complete.assert_not_awaited()
        provider.post_comment.assert_awaited_once()

    def test_cli_review_builds_three_purpose_providers(self, monkeypatch):
        from click.testing import CliRunner

        from mira import cli

        config = MiraConfig(llm=_routed_config())
        built: list[LLMConfig] = []
        captured: dict = {}

        class Engine:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            async def review_diff(self, diff_text):
                return ReviewResult(summary="cli ok")

        def fake_create_llm(snapshot):
            built.append(snapshot)
            return _stub_provider(snapshot)

        monkeypatch.setattr(cli, "load_config", lambda *a, **kw: config)
        monkeypatch.setattr(cli, "create_llm", fake_create_llm)
        monkeypatch.setattr(cli, "ReviewEngine", Engine)
        monkeypatch.setattr("mira.dashboard.api._app_db", None)

        result = CliRunner().invoke(
            cli.main,
            ["review", "--stdin", "--output", "json"],
            input="diff --git a/f.py b/f.py\n",
        )

        assert result.exit_code == 0, result.output
        assert [c._resolved_purpose for c in built] == ["review", "indexing", "security"]
        assert built[0].model == "deepseek/deepseek-v4.1-flash"
        assert built[1].model == "anthropic/claude-haiku-4-5"
        assert captured["llm"].config._resolved_purpose == "review"
        assert captured["indexing_llm"].config._resolved_purpose == "indexing"
        assert captured["security_llm"].config._resolved_purpose == "security"

    async def test_dashboard_initial_indexing_builds_indexing_provider(self, monkeypatch):
        from mira.dashboard import api

        config = MiraConfig(llm=_routed_config())
        built: list[LLMConfig] = []
        repo = SimpleNamespace(
            owner="owner",
            repo="repo",
            index_mode="full",
            status="pending",
            platform="github",
            installation_id=None,
        )
        db = MagicMock()
        db.list_repos.return_value = [repo]
        db.get_setting.return_value = ""

        def fake_create_llm(snapshot):
            built.append(snapshot)
            return _stub_provider(snapshot)

        index_repo = AsyncMock(return_value=1)
        monkeypatch.setenv("GITHUB_TOKEN", "dummy-token")
        monkeypatch.setattr(api, "_app_db", db)
        monkeypatch.setattr(api, "IndexStore", _FakeStore)
        monkeypatch.setattr("mira.config.load_config", lambda: config)
        monkeypatch.setattr("mira.llm.create_llm", fake_create_llm)
        monkeypatch.setattr("mira.index.indexer.index_repo", index_repo)
        monkeypatch.setattr("mira.platforms.fetch.make_fetcher", lambda *a, **kw: MagicMock())
        monkeypatch.setattr("mira.index.status.tracker.start", lambda *a: object())
        monkeypatch.setattr("mira.index.status.tracker.complete", lambda *a, **kw: None)
        monkeypatch.setattr("mira.outbound_webhooks.dispatch_event", AsyncMock())

        await api._run_initial_indexing("full")

        assert len(built) == 1
        assert built[0]._resolved_purpose == "indexing"
        assert built[0].model == "anthropic/claude-haiku-4-5"
        assert built[0].base_url == OPENROUTER_URL
        passed_llm = index_repo.await_args.kwargs["llm"]
        assert passed_llm.config._resolved_purpose == "indexing"
        assert passed_llm.config.model == "anthropic/claude-haiku-4-5"
        db.set_repo_status.assert_any_call(
            "owner", "repo", "ready", files_indexed=1, bump_last_indexed=True, platform="github"
        )

    async def test_incremental_push_builds_indexing_provider(self, monkeypatch):
        from mira.platforms import index_handlers

        config = MiraConfig(llm=_routed_config())
        built: list[LLMConfig] = []

        def fake_create_llm(snapshot):
            built.append(snapshot)
            return _stub_provider(snapshot)

        db = MagicMock()
        index_diff = AsyncMock(return_value=1)
        monkeypatch.setattr(index_handlers, "load_config", lambda: config)
        monkeypatch.setattr(index_handlers, "create_llm", fake_create_llm)
        monkeypatch.setattr(index_handlers, "IndexStore", _FakeStore)
        monkeypatch.setattr(index_handlers, "index_diff", index_diff)
        monkeypatch.setattr(index_handlers, "_get_app_db", lambda: db)

        await index_handlers.run_incremental_index(
            "owner",
            "repo",
            MagicMock(),
            ["package.json"],
            [],
            "main",
        )

        assert len(built) == 1
        assert built[0]._resolved_purpose == "indexing"
        assert built[0].model == "anthropic/claude-haiku-4-5"
        assert built[0].base_url == OPENROUTER_URL
        passed_llm = index_diff.await_args.kwargs["llm"]
        assert passed_llm.config._resolved_purpose == "indexing"
        assert index_diff.await_args.kwargs["config"] is config
        db.set_repo_status.assert_any_call(
            "owner",
            "repo",
            "ready",
            files_indexed=1,
            bump_last_indexed=True,
            platform="github",
        )

    async def test_thread_reply_uses_indexing_provider(self, monkeypatch):
        from mira.platforms import handlers

        config = MiraConfig(llm=_routed_config())
        built: list[SimpleNamespace] = []

        def fake_create_llm(snapshot):
            stub = _stub_provider(snapshot)
            stub.complete_with_tools = AsyncMock(
                return_value='{"intent": "question", "reply": "Fixture reply"}'
            )
            built.append(stub)
            return stub

        provider = SimpleNamespace(
            reply_to_review_comment=AsyncMock(),
            resolve_threads=AsyncMock(return_value=1),
        )
        pr_info = SimpleNamespace(owner="owner", repo="repo", number=1, url="u")
        monkeypatch.setattr(handlers, "load_config", lambda: config)
        monkeypatch.setattr(handlers, "create_llm", fake_create_llm)
        monkeypatch.setattr(handlers, "is_command_allowed", AsyncMock(return_value=True))

        await handlers.run_thread_reply(
            provider,
            pr_info,
            "Why is this needed?",
            7,
            actor="alice",
        )

        assert len(built) == 1
        assert built[0].config._resolved_purpose == "indexing"
        built[0].complete_with_tools.assert_awaited_once()
        provider.reply_to_review_comment.assert_awaited_once()

    async def test_thread_resolution_uses_review_provider(self):
        from mira.core.threads import resolve_verified_threads
        from mira.models import UnresolvedThread

        provider = SimpleNamespace(
            get_unresolved_bot_threads=AsyncMock(
                return_value=[
                    UnresolvedThread(
                        thread_id="thread-1",
                        path="package.json",
                        line=1,
                        body="fixture thread",
                    )
                ]
            ),
            get_file_content=AsyncMock(return_value='{"dependencies": {}}\n'),
            resolve_threads=AsyncMock(return_value=1),
        )
        pr_info = SimpleNamespace(
            url="https://example.test/pr/1",
            head_branch="main",
            owner="owner",
            repo="repo",
            platform="github",
        )
        review = _stub_provider(
            llm_config_for("review", _routed_config(), use_dashboard=False),
            complete='{"results": [{"id": "thread-1", "fixed": true}]}',
        )
        indexing = _stub_provider(llm_config_for("indexing", _routed_config(), use_dashboard=False))

        checked, resolved, remaining, decisions = await resolve_verified_threads(
            provider, review, pr_info, "mira", False
        )

        assert (checked, resolved) == (1, 1)
        assert remaining == []
        assert [d.fixed for d in decisions] == [True]
        review.complete.assert_awaited_once()
        indexing.complete.assert_not_awaited()
        provider.resolve_threads.assert_awaited_once_with(pr_info, ["thread-1"])

    async def test_merge_rule_synthesis_uses_indexing_provider(self, monkeypatch):
        from mira.platforms import handlers

        config = MiraConfig(llm=_routed_config())
        built: list[SimpleNamespace] = []

        def fake_create_llm(snapshot):
            stub = _stub_provider(snapshot)
            built.append(stub)
            return stub

        store = MagicMock()
        store.list_feedback.return_value = []
        provider = SimpleNamespace(
            get_all_bot_threads=AsyncMock(return_value=[]),
            get_human_review_comments=AsyncMock(
                return_value=[
                    SimpleNamespace(
                        body="Please use the shared helper", path="a.py", line=1, author="alice"
                    )
                ]
            ),
        )
        pr_info = SimpleNamespace(owner="owner", repo="repo", number=1, url="u", author="bob")
        synthesize = AsyncMock(return_value=2)
        monkeypatch.setattr(handlers, "load_config", lambda: config)
        monkeypatch.setattr(handlers, "create_llm", fake_create_llm)
        monkeypatch.setattr(handlers, "_open_store", lambda *a, **kw: store)
        monkeypatch.setattr("mira.analysis.feedback.synthesize_rules", lambda s: 1)
        monkeypatch.setattr("mira.analysis.feedback.synthesize_from_human_reviews", synthesize)

        await handlers.run_pr_merged_learning(provider, pr_info, "mira", "bob")

        assert len(built) == 1
        assert built[0].config._resolved_purpose == "indexing"
        synthesize.assert_awaited_once()
        assert synthesize.await_args.args[1] is built[0]
        store.close.assert_called_once()


class TestEngineReviewContract:
    def test_engine_keeps_the_review_snapshot_for_chunk_and_walkthrough(self, monkeypatch):
        config = MiraConfig(llm=_routed_config())
        review = create_llm(llm_config_for("review", config.llm, use_dashboard=False))
        monkeypatch.setattr("mira.dashboard.api._app_db", None)

        engine = ReviewEngine(config=config, llm=review)

        assert engine.llm is review
        assert engine.llm.config._resolved_purpose == "review"
        assert engine.llm.config.model == "deepseek/deepseek-v4.1-flash"
        assert engine.indexing_llm is not review
        assert engine.indexing_llm.config._resolved_purpose == "indexing"
        assert engine.security_llm is not review
        assert engine.security_llm.config._resolved_purpose == "security"


class TestJobSnapshotRefresh:
    def test_new_job_sees_changed_dashboard_settings_and_old_snapshot_is_stable(self, monkeypatch):
        class DB:
            settings = {
                "review_model": "openai/gpt-5.1",
                "api_style": "chat",
            }

            def get_setting(self, key):
                return self.settings.get(key, "")

        db = DB()
        base = LLMConfig(model="anthropic/claude-sonnet-4-6")
        monkeypatch.setenv("OPENROUTER_API_KEY", "dummy-key")
        with patch("mira.dashboard.api._app_db", db):
            job_a = llm_config_for("review", base)
            provider_a = create_llm(job_a)

        db.settings.update({"review_model": "openai/gpt-5.1-mini", "api_style": "responses"})
        with patch("mira.dashboard.api._app_db", db):
            job_b = llm_config_for("review", base)
            provider_b = create_llm(job_b)

        assert job_a.model == "openai/gpt-5.1"
        assert job_a.api_style == "chat"
        assert job_b.model == "openai/gpt-5.1-mini"
        assert job_b.api_style == "responses"

        provider_a.config.model = "mutated"
        provider_a.profile["extra_headers"]["X-Mutated"] = "yes"
        headers = provider_a._build_headers()
        headers["Authorization"] = "Bearer stolen"
        assert provider_b.config.model == "openai/gpt-5.1-mini"
        assert "X-Mutated" not in provider_b.profile["extra_headers"]
        assert provider_b._build_headers()["Authorization"] == "Bearer dummy-key"
        assert job_a.model == "openai/gpt-5.1"

    def test_review_rest_snapshot_does_not_use_the_new_dashboard_model(self, monkeypatch):
        class DB:
            review_model = "openai/gpt-5.1"

            def get_setting(self, key):
                return self.review_model if key == "review_model" else ""

        db = DB()
        base = LLMConfig()
        with patch("mira.dashboard.api._app_db", db):
            before = llm_config_for("review", base)
        db.review_model = "openai/gpt-5.1-mini"
        with patch("mira.dashboard.api._app_db", db):
            after = llm_config_for("review", base)

        assert before.model == "openai/gpt-5.1"
        assert after.model == "openai/gpt-5.1-mini"
        assert before._resolved_purpose == after._resolved_purpose == "review"


class TestResolverErrorPropagation:
    def test_stale_dashboard_model_warns_and_no_candidate_raises_at_runtime(self, caplog):
        class StaleDB:
            def get_setting(self, key):
                return "deepseek/deepseek-v4.1-flash" if key == "review_model" else ""

        valid = LLMConfig(purposes={"review": {"provider": "codex-cli", "model": "gpt-5.2-codex"}})
        with (
            patch("mira.dashboard.api._app_db", StaleDB()),
            caplog.at_level(logging.WARNING, logger="mira.llm.routing"),
        ):
            snapshot = llm_config_for("review", valid)
        assert snapshot.provider == "codex-cli"
        assert snapshot.model == "gpt-5.2-codex"
        assert "incompatible with provider codex-cli" in caplog.text

        no_candidate = LLMConfig(purposes={"review": {"provider": "codex-cli"}})
        with (
            patch("mira.dashboard.api._app_db", StaleDB()),
            pytest.raises(ConfigError, match="No model resolved for 'review'"),
        ):
            llm_config_for("review", no_candidate)

    def test_purpose_helper_raises_resolver_error_instead_of_cloning_review(self, monkeypatch):
        from mira.core import passes

        config = MiraConfig(
            llm=LLMConfig(
                model="deepseek/deepseek-v4.1-flash",
                base_url=DEEPSEEK_URL,
                purposes={"indexing": {"provider": "codex-cli"}},
            )
        )
        review = _stub_provider(llm_config_for("review", config.llm, use_dashboard=False))
        monkeypatch.setattr(passes, "load_config", lambda: config)
        monkeypatch.setattr("mira.dashboard.api._app_db", None)

        with pytest.raises(ConfigError, match="No model resolved for 'indexing'"):
            passes._purpose_llm("indexing", review)

    def test_engine_construction_raises_when_indexing_purpose_has_no_candidate(self, monkeypatch):
        config = MiraConfig(
            llm=LLMConfig(
                model="deepseek/deepseek-v4.1-flash",
                base_url=DEEPSEEK_URL,
                purposes={
                    "review": {"provider": "codex-cli", "model": "gpt-5.2-codex"},
                    "indexing": {"provider": "codex-cli"},
                },
            )
        )
        review = create_llm(llm_config_for("review", config.llm, use_dashboard=False))
        monkeypatch.setattr("mira.dashboard.api._app_db", None)

        with pytest.raises(ConfigError, match="No model resolved for 'indexing'"):
            ReviewEngine(config=config, llm=review)

    async def test_self_critique_uses_indexing_provider_not_review(self):
        review = _stub_provider(llm_config_for("review", _routed_config(), use_dashboard=False))
        indexing = _stub_provider(llm_config_for("indexing", _routed_config(), use_dashboard=False))
        indexing.complete_with_tools = AsyncMock(return_value='{"verdicts": []}')

        result = await self_critique(review, [_comment()], indexing_llm=indexing)

        assert result == [_comment()]
        indexing.complete_with_tools.assert_awaited_once()
        review.complete_with_tools.assert_not_awaited()

    async def test_summary_helpers_use_indexing_provider(self):
        review = _stub_provider(llm_config_for("review", _routed_config(), use_dashboard=False))
        indexing = _stub_provider(
            llm_config_for("indexing", _routed_config(), use_dashboard=False),
            complete="summary",
        )
        walkthrough = WalkthroughResult(
            summary="Fixture walkthrough",
            file_changes=[
                WalkthroughFileEntry(
                    path="package.json",
                    change_type=FileChangeType.MODIFIED,
                    description="Adds a dependency",
                )
            ],
        )

        regenerated = await regenerate_summary(
            review,
            [_comment()],
            [KeyIssue(issue="fixture", path="package.json", line=4)],
            "Fixture PR",
            "",
            "fallback summary",
            indexing_llm=indexing,
        )
        generated = await generate_pr_summary(
            review,
            walkthrough,
            "Fixture PR",
            "",
            indexing_llm=indexing,
        )

        assert regenerated == "summary"
        assert generated == "summary"
        assert indexing.complete.await_count == 2
        review.complete.assert_not_awaited()


class TestResolverBuiltRetryRoute:
    @pytest.mark.parametrize("purpose", ["security", "indexing"])
    @pytest.mark.parametrize(
        ("dimension", "block"),
        [
            pytest.param(
                "provider",
                {"provider": "bedrock", "model": BEDROCK_MODEL},
                id="different-provider",
            ),
            pytest.param(
                "endpoint",
                {"base_url": OPENROUTER_URL, "model": "anthropic/claude-haiku-4-5"},
                id="different-endpoint",
            ),
            pytest.param(
                "key-reference",
                {
                    "base_url": DEEPSEEK_URL,
                    "model": "deepseek/deepseek-v4.1-flash",
                    "api_key_env": "OTHER_API_KEY",
                },
                id="different-key-reference",
            ),
            pytest.param(
                "api-style",
                {
                    "base_url": DEEPSEEK_URL,
                    "model": "deepseek/deepseek-v4.1-flash",
                    "api_style": "responses",
                },
                id="different-api-style",
            ),
        ],
    )
    async def test_single_resolved_route_difference_blocks_review_fallback(
        self, purpose, dimension, block
    ):
        config = LLMConfig(
            model="deepseek/deepseek-v4.1-flash",
            base_url=DEEPSEEK_URL,
            purposes={purpose: block},
        )
        review_config = llm_config_for("review", config, use_dashboard=False)
        tier_config = llm_config_for(purpose, config, use_dashboard=False)
        assert (
            review_config.provider,
            review_config.base_url,
            review_config.api_key_env,
            review_config.api_style,
        ) != (
            tier_config.provider,
            tier_config.base_url,
            tier_config.api_key_env,
            tier_config.api_style,
        )

        review = _stub_provider(review_config)
        tier = _stub_provider(tier_config)
        tier.complete_with_tools.side_effect = TimeoutError(f"synthetic {dimension} timeout")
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
        review.complete_with_tools.assert_not_awaited()
        assert result.failures

    async def test_same_resolved_route_retries_on_review(self):
        config = LLMConfig(
            model="deepseek/deepseek-v4.1-flash",
            base_url=DEEPSEEK_URL,
            purposes={"security": {"model": "deepseek-v4.1-pro"}},
        )
        review = _stub_provider(llm_config_for("review", config, use_dashboard=False))
        security = _stub_provider(llm_config_for("security", config, use_dashboard=False))
        security.complete_with_tools.side_effect = TimeoutError("synthetic timeout")
        review.complete_with_tools = AsyncMock(return_value="{}")
        files = parse_diff(_MANIFEST_DIFF).files

        with patch("mira.core.passes.load_config", return_value=MiraConfig()):
            result = await security_review_pass(
                review, files, files, "fixture", security_llm=security
            )

        security.complete_with_tools.assert_awaited_once()
        review.complete_with_tools.assert_awaited_once()
        assert not result.failures


class TestIndexingReasoning:
    def test_indexing_never_uses_review_effort_and_applies_profile_disable(self):
        config = LLMConfig(
            model="deepseek/deepseek-v4.1-flash",
            base_url=DEEPSEEK_URL,
            review_reasoning_effort="medium",
            purposes={
                "indexing": {
                    "model": "deepseek/deepseek-v4.1-flash",
                    "base_url": DEEPSEEK_URL,
                }
            },
        )
        snapshot = llm_config_for("indexing", config, use_dashboard=False)
        provider = create_llm(snapshot)
        body = {"model": snapshot.model}

        provider._apply_reasoning(body)

        assert snapshot.reasoning_effort is None
        assert body["thinking"] == {"type": "disabled"}
        assert "reasoning_effort" not in body

    def test_indexing_codex_omits_reasoning_flag(self):
        config = LLMConfig(
            provider="codex-cli",
            model="gpt-5.2-codex",
            review_reasoning_effort="medium",
            purposes={"indexing": {"provider": "codex-cli", "model": "gpt-5.2-codex"}},
        )
        snapshot = llm_config_for("indexing", config, use_dashboard=False)
        cmd = create_llm(snapshot)._command("/tmp/out.txt")

        assert snapshot.reasoning_effort is None
        assert not any("model_reasoning_effort" in part for part in cmd)


class TestCodexRuntimeCleanup:
    def test_runtime_auth_is_mode_0600_and_home_is_private(self, tmp_path):
        source = tmp_path / "mounted-codex-home"
        source.mkdir()
        (source / "auth.json").write_text('{"tokens": "secret"}')
        provider = CodexCLIProvider(LLMConfig(provider="codex-cli", codex_home=str(source)))

        runtime = Path(provider._prepare_codex_home(str(tmp_path / "invocation")))
        runtime_auth = runtime / "auth.json"

        assert runtime_auth.read_text() == '{"tokens": "secret"}'
        assert stat.S_IMODE(runtime_auth.stat().st_mode) == 0o600
        assert stat.S_IMODE(runtime.stat().st_mode) == 0o700
        assert sorted(p.name for p in runtime.iterdir()) == ["auth.json"]

    async def test_timeout_kills_process_group_and_cleans_each_runtime_dir(
        self, tmp_path, monkeypatch
    ):
        source = tmp_path / "mounted-codex-home"
        source.mkdir()
        (source / "auth.json").write_text("{}")
        provider = CodexCLIProvider(
            LLMConfig(
                provider="codex-cli",
                codex_home=str(source),
                codex_timeout_seconds=1,
            )
        )

        spawned: list[dict] = []
        procs: list[SimpleNamespace] = []
        kills: list[tuple[int, int]] = []

        def make_proc() -> SimpleNamespace:
            proc = SimpleNamespace(pid=4100 + len(procs), returncode=None, waited=False)

            async def communicate(prompt):
                raise TimeoutError("synthetic timeout")

            async def wait():
                proc.waited = True
                proc.returncode = -9

            proc.communicate = communicate
            proc.wait = wait
            procs.append(proc)
            return proc

        async def spawn(*cmd, **kwargs):
            spawned.append(kwargs)
            return make_proc()

        monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
        monkeypatch.setattr(
            "mira.llm.codex_cli.os.killpg", lambda pid, sig: kills.append((pid, sig))
        )

        with pytest.raises(LLMError) as exc:
            await provider._run_codex("return JSON")

        assert exc.value.code == "codex_timeout"
        assert len(spawned) == 2  # transient timeout is retried once
        assert len(procs) == 2
        assert [pid for pid, _sig in kills] == [proc.pid for proc in procs]
        assert all(proc.waited for proc in procs)
        for kwargs in spawned:
            assert not Path(kwargs["cwd"]).exists()
            assert not Path(kwargs["env"]["CODEX_HOME"]).exists()


class TestGoAdapterSmoke:
    @pytest.mark.skipif(
        not GO_ADAPTER.is_file() or not GO_PROFILE.is_file(),
        reason="Go adapter/profile not installed on this host",
    )
    def test_go_adapter_and_profile_are_read_only_and_route_per_instance(self):
        before = {
            path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (GO_ADAPTER, GO_PROFILE)
        }
        script = r"""
import importlib.util
import json
import sys

sys.path.insert(0, sys.argv[1])
spec = importlib.util.spec_from_file_location("opencode_go", sys.argv[2])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.install()

from mira.config import LLMConfig
from mira.llm import create_llm

config = LLMConfig(
    model="deepseek/deepseek-v4.1-flash",
    base_url="https://opencode.ai/inference/go/openai/v1",
    api_key_env="OPENCODE_API_KEY",
    reasoning_effort="medium",
)
p1 = create_llm(config)
p2 = create_llm(config)
h1a = p1._build_headers()
h1b = p1._build_headers()
h2 = p2._build_headers()
on_body = {"model": config.model}
p1._apply_reasoning(on_body)
p1.config.reasoning_effort = "off"
off_body = {"model": config.model}
p1._apply_reasoning(off_body)
p1.profile["extra_headers"]["X-QA-Mutated"] = "yes"
p1.config.model = "mutated"
print(json.dumps({
    "user_agents": [h1a.get("User-Agent"), h1b.get("User-Agent"), h2.get("User-Agent")],
    "sessions": [h1a.get("x-opencode-session"), h1b.get("x-opencode-session"), h2.get("x-opencode-session")],
    "authorization": h1a.get("Authorization"),
    "profile_name": p1.profile.get("name"),
    "medium": on_body,
    "off": off_body,
    "second_config_model": p2.config.model,
    "second_profile_mutated": "X-QA-Mutated" in p2.profile.get("extra_headers", {}),
}))
"""
        env = os.environ.copy()
        workspace = Path(__file__).resolve().parents[1]
        env["PYTHONPATH"] = os.pathsep.join(
            [str(workspace / "src"), env.get("PYTHONPATH", "")]
        ).strip(os.pathsep)
        env["MIRA_PROVIDERS_JSON_PATH"] = str(GO_PROFILE)
        env["OPENCODE_API_KEY"] = "dummy-go-key"
        env.pop("OPENROUTER_API_KEY", None)
        env.pop("OPENAI_API_KEY", None)

        result = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                str(workspace / "src"),
                str(GO_ADAPTER),
            ],
            cwd=workspace,
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )

        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout.strip().splitlines()[-1])
        assert data["user_agents"] == ["Mira/0.11.1 (OpenCode-Go)"] * 3
        assert data["sessions"][0] == data["sessions"][1]
        assert data["sessions"][0] != data["sessions"][2]
        assert data["authorization"] == "Bearer dummy-go-key"
        assert data["profile_name"] == "opencode-go-deepseek"
        assert data["medium"]["reasoning_effort"] == "high"
        assert data["medium"]["thinking"] == {"type": "enabled"}
        assert data["off"]["thinking"] == {"type": "disabled"}
        assert "reasoning_effort" not in data["off"]
        assert data["second_config_model"] == "deepseek/deepseek-v4.1-flash"
        assert data["second_profile_mutated"] is False
        after = {
            path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (GO_ADAPTER, GO_PROFILE)
        }
        assert after == before

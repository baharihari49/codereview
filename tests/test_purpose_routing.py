"""Resolver tests for llm.purposes (legacy parity, precedence, isolation)."""

from __future__ import annotations

import copy
import logging

import pytest

from mira.config import LLMConfig
from mira.exceptions import ConfigError
from mira.llm.routing import (
    DashboardOverrides,
    resolve_purpose,
    resolve_purposes,
)

DEEPSEEK_URL = "https://api.deepseek.com/v1"
OPENAI_URL = "https://api.openai.com/v1"


class TestLegacyParity:
    @pytest.mark.parametrize(
        "config",
        [
            LLMConfig(),
            LLMConfig(model="base", indexing_model="cheap", review_model="review"),
            LLMConfig(
                model="base",
                indexing_model="cheap",
                review_model="review",
                security_model="secure",
                review_reasoning_effort="high",
                api_style="responses",
                fallback_model="fallback",
                temperature=0.4,
                max_tokens=4096,
            ),
        ],
    )
    def test_no_purposes_matches_legacy_llm_config_for(self, config):
        from mira.dashboard.models_config import llm_config_for

        for purpose in ("indexing", "review", "security"):
            legacy = llm_config_for(purpose, config, use_dashboard=False)
            resolved = resolve_purpose(config, purpose)  # type: ignore[arg-type]

            for field in (
                "model",
                "provider",
                "base_url",
                "api_key_env",
                "api_style",
                "fallback_model",
                "reasoning_effort",
                "temperature",
                "max_tokens",
                "max_context_tokens",
                "indexing_temperature",
            ):
                assert getattr(resolved, field) == getattr(legacy, field), (
                    purpose,
                    field,
                )

    def test_empty_purposes_match_legacy_fallbacks(self):
        config = LLMConfig()
        resolved = resolve_purposes(config)

        for purpose in ("indexing", "review", "security"):
            assert resolved[purpose].model == config.model
            assert resolved[purpose].provider == "openai"
            assert resolved[purpose].base_url == config.base_url
            assert resolved[purpose].api_key_env == config.api_key_env
            assert resolved[purpose].api_style == "chat"

        assert resolved["indexing"].reasoning_effort is None
        assert resolved["review"].reasoning_effort == "medium"
        assert resolved["security"].reasoning_effort == "medium"
        assert resolved["indexing"].indexing_temperature == 0.0

    def test_legacy_per_purpose_models_still_work(self):
        config = LLMConfig(
            model="base",
            indexing_model="cheap",
            review_model="review",
        )
        resolved = resolve_purposes(config)

        assert resolved["indexing"].model == "cheap"
        assert resolved["review"].model == "review"
        assert resolved["security"].model == "review"

        config = LLMConfig(model="base", indexing_model="cheap", security_model="secure")
        resolved = resolve_purposes(config)
        assert resolved["indexing"].model == "cheap"
        assert resolved["review"].model == "base"
        assert resolved["security"].model == "secure"

    def test_security_never_falls_back_to_indexing(self):
        config = LLMConfig(model="base", indexing_model="cheap")
        assert resolve_purpose(config, "security").model == "base"

    def test_dashboard_values_beat_config_values(self):
        config = LLMConfig(
            model="base",
            indexing_model="cfg-index",
            review_model="cfg-review",
            security_model="cfg-security",
        )
        dashboard = DashboardOverrides(
            indexing_model="db-index",
            review_model="db-review",
            security_model="db-security",
            review_thinking_mode="high",
            api_style="responses",
            indexing_temperature='"omit"',
        )
        resolved = resolve_purposes(config, overrides=dashboard)

        assert resolved["indexing"].model == "db-index"
        assert resolved["review"].model == "db-review"
        assert resolved["security"].model == "db-security"
        assert resolved["indexing"].reasoning_effort is None
        assert resolved["review"].reasoning_effort == "high"
        assert resolved["security"].reasoning_effort == "high"
        assert resolved["indexing"].api_style == "responses"
        assert resolved["review"].api_style == "responses"
        assert resolved["indexing"].indexing_temperature == "omit"

    def test_explicit_off_normalizes_reasoning_to_none(self):
        config = LLMConfig(review_reasoning_effort="off")
        resolved = resolve_purposes(config)

        assert resolved["review"].reasoning_effort is None
        assert resolved["security"].reasoning_effort is None

    def test_review_reasoning_effort_applies_to_review_and_security(self):
        config = LLMConfig(review_reasoning_effort="xhigh")
        resolved = resolve_purposes(config)

        assert resolved["indexing"].reasoning_effort is None
        assert resolved["review"].reasoning_effort == "xhigh"
        assert resolved["security"].reasoning_effort == "xhigh"


class TestModelPrecedence:
    def test_purpose_model_beats_legacy_field(self):
        config = LLMConfig(
            model="base",
            review_model="legacy",
            purposes={"review": {"model": "purpose"}},
        )
        assert resolve_purpose(config, "review").model == "purpose"

    def test_dashboard_model_beats_purpose_model(self):
        config = LLMConfig(purposes={"review": {"model": "purpose"}})
        dashboard = DashboardOverrides(review_model="dashboard")
        assert resolve_purpose(config, "review", overrides=dashboard).model == "dashboard"

    def test_security_chain_order(self):
        config = LLMConfig(
            model="base",
            review_model="legacy-review",
            security_model="legacy-security",
            purposes={
                "review": {"model": "purpose-review"},
                "security": {"model": "purpose-security"},
            },
        )
        assert resolve_purpose(config, "security").model == "purpose-security"

        config = config.model_copy(
            update={"purposes": config.purposes.model_copy(update={"security": None})}
        )
        assert resolve_purpose(config, "security").model == "legacy-security"

        config = config.model_copy(update={"security_model": None})
        assert resolve_purpose(config, "security").model == "purpose-review"

        config = config.model_copy(
            update={"purposes": config.purposes.model_copy(update={"review": None})}
        )
        assert resolve_purpose(config, "security").model == "legacy-review"

        config = config.model_copy(update={"review_model": None})
        assert resolve_purpose(config, "security").model == "base"

    def test_security_uses_dashboard_review_model_before_legacy_review(self):
        config = LLMConfig(model="base", review_model="legacy-review")
        dashboard = DashboardOverrides(review_model="db-review")
        assert resolve_purpose(config, "security", overrides=dashboard).model == "db-review"

    def test_security_dashboard_model_beats_every_config_model(self):
        config = LLMConfig(
            model="base",
            security_model="legacy-security",
            purposes={"security": {"model": "purpose-security"}},
        )
        dashboard = DashboardOverrides(security_model="db-security")
        assert resolve_purpose(config, "security", overrides=dashboard).model == "db-security"


class TestConnectionResolution:
    def test_purpose_connection_is_independent_from_global(self):
        config = LLMConfig(
            fallback_model="openai/gpt-4o-mini",
            purposes={
                "review": {
                    "model": "deepseek/deepseek-v4.1-flash",
                    "provider": "openai",
                    "base_url": DEEPSEEK_URL,
                }
            },
        )
        resolved = resolve_purposes(config)

        assert resolved["indexing"].base_url == config.base_url
        assert resolved["indexing"].api_key_env == "OPENROUTER_API_KEY"
        assert resolved["indexing"].fallback_model == "openai/gpt-4o-mini"

        review = resolved["review"]
        assert review.base_url == DEEPSEEK_URL
        assert review.api_key_env == "DEEPSEEK_API_KEY"
        assert review.fallback_model is None
        assert review.model == "deepseek/deepseek-v4.1-flash"

        security = resolved["security"]
        assert security.base_url == DEEPSEEK_URL
        assert security.api_key_env == "DEEPSEEK_API_KEY"
        assert security.model == "deepseek/deepseek-v4.1-flash"

    def test_security_switching_back_to_openai_recovers_global_key(self):
        """Codex clears the HTTP key only on its own snapshot, not inheritance."""
        config = LLMConfig(
            purposes={
                "review": {
                    "provider": "codex-cli",
                    "model": "gpt-5.2-codex",
                },
                "security": {"provider": "openai", "model": "gpt-5.2"},
            }
        )
        resolved = resolve_purposes(config)

        assert resolved["review"].api_key_env == ""
        assert resolved["security"].api_key_env == "OPENROUTER_API_KEY"
        assert resolved["security"].base_url == config.base_url

    def test_security_connection_overrides_review(self):
        config = LLMConfig(
            purposes={
                "review": {
                    "model": "deepseek/deepseek-v4.1-flash",
                    "base_url": DEEPSEEK_URL,
                },
                "security": {
                    "model": "gpt-5.2",
                    "base_url": OPENAI_URL,
                    "api_key_env": "OPENAI_API_KEY",
                    "api_style": "responses",
                },
            }
        )
        resolved = resolve_purpose(config, "security")

        assert resolved.base_url == OPENAI_URL
        assert resolved.api_key_env == "OPENAI_API_KEY"
        assert resolved.api_style == "responses"
        assert resolved.model == "gpt-5.2"

    @pytest.mark.parametrize(
        ("base_url", "expected_key"),
        [
            (DEEPSEEK_URL, "DEEPSEEK_API_KEY"),
            (OPENAI_URL, "OPENAI_API_KEY"),
        ],
    )
    def test_changed_endpoint_uses_provider_profile_key(self, base_url, expected_key):
        config = LLMConfig(purposes={"review": {"base_url": base_url}})
        assert resolve_purpose(config, "review").api_key_env == expected_key

    def test_changed_unknown_endpoint_requires_explicit_key(self):
        config = LLMConfig(purposes={"review": {"base_url": "https://custom.example/v1"}})
        with pytest.raises(ConfigError, match="api_key_env explicitly"):
            resolve_purpose(config, "review")

    def test_local_no_auth_endpoint_accepts_explicit_empty_key(self):
        config = LLMConfig(
            purposes={
                "review": {
                    "base_url": "http://localhost:11434/v1",
                    "api_key_env": "",
                }
            }
        )
        resolved = resolve_purpose(config, "review")
        assert resolved.base_url == "http://localhost:11434/v1"
        assert resolved.api_key_env == ""

    def test_unchanged_endpoint_inherits_global_key(self):
        config = LLMConfig(
            api_key_env="CUSTOM_KEY",
            purposes={"review": {"base_url": "https://openrouter.ai/api/v1"}},
        )
        assert resolve_purpose(config, "review").api_key_env == "CUSTOM_KEY"

    def test_codex_uses_global_executable_auth_and_sandbox(self):
        config = LLMConfig(
            codex_command="/usr/local/bin/codex",
            codex_home="/run/codex",
            codex_timeout_seconds=1200,
            region="eu-west-1",
            purposes={
                "review": {
                    "provider": "codex-cli",
                    "model": "gpt-5.2-codex",
                }
            },
        )
        resolved = resolve_purpose(config, "review")

        assert resolved.provider == "codex-cli"
        assert resolved.model == "gpt-5.2-codex"
        assert resolved.codex_command == "/usr/local/bin/codex"
        assert resolved.codex_home == "/run/codex"
        assert resolved.codex_sandbox == "read-only"
        assert resolved.codex_timeout_seconds == 1200
        assert resolved.region == "eu-west-1"
        assert resolved.api_key_env == ""
        assert resolved.api_style == "chat"

    def test_bedrock_uses_global_region_and_aws_profile(self):
        config = LLMConfig(
            region="eu-central-1",
            aws_profile="production",
            purposes={
                "review": {
                    "provider": "bedrock",
                    "model": "us.anthropic.claude-sonnet-4-6-v1:0",
                }
            },
        )
        resolved = resolve_purpose(config, "review")

        assert resolved.provider == "bedrock"
        assert resolved.region == "eu-central-1"
        assert resolved.aws_profile == "production"
        assert resolved.api_key_env == ""


class TestApiStyleResolution:
    def test_purpose_api_style_beats_dashboard_and_config(self):
        config = LLMConfig(api_style="chat", purposes={"review": {"api_style": "responses"}})
        dashboard = DashboardOverrides(api_style="chat")
        assert resolve_purpose(config, "review", overrides=dashboard).api_style == "responses"

    def test_dashboard_api_style_beats_config(self):
        config = LLMConfig(api_style="chat")
        dashboard = DashboardOverrides(api_style="responses")
        assert resolve_purpose(config, "review", overrides=dashboard).api_style == "responses"

    def test_invalid_dashboard_api_style_falls_back_to_config(self):
        config = LLMConfig(api_style="responses")
        dashboard = DashboardOverrides(api_style="ultra")
        assert resolve_purpose(config, "review", overrides=dashboard).api_style == "responses"

    def test_security_inherits_review_purpose_api_style(self):
        config = LLMConfig(purposes={"review": {"api_style": "responses"}})
        assert resolve_purpose(config, "security").api_style == "responses"

    def test_security_can_override_review_api_style(self):
        config = LLMConfig(
            purposes={
                "review": {"api_style": "responses"},
                "security": {"api_style": "chat"},
            }
        )
        assert resolve_purpose(config, "security").api_style == "chat"

    def test_codex_forces_chat_even_when_dashboard_says_responses(self):
        config = LLMConfig(purposes={"review": {"provider": "codex-cli", "model": "gpt-5.2-codex"}})
        dashboard = DashboardOverrides(api_style="responses")
        assert resolve_purpose(config, "review", overrides=dashboard).api_style == "chat"


class TestFallbackResolution:
    def test_unchanged_connection_inherits_global_fallback(self):
        config = LLMConfig(fallback_model="openai/gpt-4o-mini")
        resolved = resolve_purposes(config)
        assert resolved["review"].fallback_model == "openai/gpt-4o-mini"
        assert resolved["security"].fallback_model == "openai/gpt-4o-mini"

    def test_changed_connection_drops_global_fallback(self):
        config = LLMConfig(
            fallback_model="openai/gpt-4o-mini",
            purposes={"review": {"base_url": DEEPSEEK_URL}},
        )
        resolved = resolve_purpose(config, "review")
        assert resolved.fallback_model is None

    def test_explicit_purpose_fallback_is_kept_on_changed_connection(self):
        config = LLMConfig(
            fallback_model="openai/gpt-4o-mini",
            purposes={
                "review": {
                    "base_url": DEEPSEEK_URL,
                    "fallback_model": "deepseek/deepseek-v4-flash",
                }
            },
        )
        assert resolve_purpose(config, "review").fallback_model == ("deepseek/deepseek-v4-flash")

    def test_security_inherits_review_explicit_fallback_when_connection_matches(self):
        config = LLMConfig(
            purposes={
                "review": {
                    "base_url": DEEPSEEK_URL,
                    "fallback_model": "deepseek/deepseek-v4-flash",
                }
            }
        )
        assert resolve_purpose(config, "security").fallback_model == ("deepseek/deepseek-v4-flash")

    def test_security_inherits_review_fallback_on_shared_global_connection(self):
        """FBK-02: review's fallback outranks global when both share a connection."""
        config = LLMConfig(
            fallback_model="global-fallback",
            purposes={
                "review": {"fallback_model": "review-fallback"},
                "security": {},
            },
        )
        resolved = resolve_purposes(config)

        assert resolved["review"].fallback_model == "review-fallback"
        assert resolved["security"].fallback_model == "review-fallback"

    def test_security_explicit_fallback_beats_inherited_review_fallback(self):
        config = LLMConfig(
            fallback_model="global-fallback",
            purposes={
                "review": {"fallback_model": "review-fallback"},
                "security": {"fallback_model": "security-fallback"},
            },
        )
        assert resolve_purpose(config, "security").fallback_model == "security-fallback"

    def test_security_changed_connection_drops_review_fallback(self):
        config = LLMConfig(
            purposes={
                "review": {
                    "base_url": DEEPSEEK_URL,
                    "fallback_model": "deepseek/deepseek-v4-flash",
                },
                "security": {"base_url": OPENAI_URL},
            }
        )
        assert resolve_purpose(config, "security").fallback_model is None

    def test_codex_drops_inherited_fallback(self):
        config = LLMConfig(
            fallback_model="openai/gpt-4o-mini",
            purposes={"review": {"provider": "codex-cli", "model": "gpt-5.2-codex"}},
        )
        assert resolve_purpose(config, "review").fallback_model is None

    def test_bedrock_drops_incompatible_inherited_fallback(self):
        config = LLMConfig(
            fallback_model="openai/gpt-4o-mini",
            purposes={
                "review": {
                    "provider": "bedrock",
                    "model": "us.anthropic.claude-sonnet-4-6-v1:0",
                }
            },
        )
        assert resolve_purpose(config, "review").fallback_model is None


class TestStaleDashboardModels:
    def test_stale_deepseek_dashboard_model_is_not_sent_to_codex(self, caplog):
        config = LLMConfig(
            purposes={
                "review": {
                    "provider": "codex-cli",
                    "model": "gpt-5.2-codex",
                }
            }
        )
        dashboard = DashboardOverrides(review_model="deepseek/deepseek-v4.1-flash")

        with caplog.at_level(logging.WARNING):
            resolved = resolve_purposes(config, overrides=dashboard)

        assert resolved["review"].model == "gpt-5.2-codex"
        assert resolved["security"].model == "gpt-5.2-codex"
        assert "incompatible with provider codex-cli" in caplog.text

    def test_stale_deepseek_dashboard_without_purpose_model_fails_loudly(self):
        config = LLMConfig(purposes={"review": {"provider": "codex-cli"}})
        dashboard = DashboardOverrides(review_model="deepseek/deepseek-v4.1-flash")

        with pytest.raises(ConfigError, match="No model resolved for 'review'"):
            resolve_purpose(config, "review", overrides=dashboard)

    def test_compatible_dashboard_codex_model_wins_and_is_normalized(self):
        config = LLMConfig(
            purposes={
                "review": {
                    "provider": "codex-cli",
                    "model": "gpt-5.2-codex",
                }
            }
        )
        dashboard = DashboardOverrides(review_model="openai/gpt-5.2-codex")
        assert resolve_purpose(config, "review", overrides=dashboard).model == "gpt-5.2-codex"

    def test_stale_dashboard_security_model_is_skipped_independently(self):
        config = LLMConfig(
            purposes={
                "security": {
                    "provider": "codex-cli",
                    "model": "gpt-5.2-codex",
                }
            }
        )
        dashboard = DashboardOverrides(security_model="deepseek/deepseek-v4.1-flash")
        assert resolve_purpose(config, "security", overrides=dashboard).model == "gpt-5.2-codex"

    def test_stale_legacy_model_is_skipped_for_codex_purpose(self):
        config = LLMConfig(
            model="gpt-5-mini",
            review_model="deepseek/deepseek-v4.1-flash",
            purposes={"review": {"provider": "codex-cli"}},
        )
        assert resolve_purpose(config, "review").model == "gpt-5-mini"


class TestMixedProviderRouting:
    @pytest.mark.parametrize(
        "review",
        [
            {"model": "deepseek/deepseek-v4.1-flash", "base_url": DEEPSEEK_URL},
            {"provider": "codex-cli", "model": "gpt-5.2-codex"},
        ],
    )
    def test_security_skips_inherited_review_model_for_different_provider(self, review, caplog):
        bedrock_model = "us.anthropic.claude-sonnet-4-6-v1:0"
        config = LLMConfig(
            model=bedrock_model,
            purposes={"review": review, "security": {"provider": "bedrock"}},
        )

        with caplog.at_level(logging.WARNING):
            resolved = resolve_purposes(config)

        assert resolved["review"].model == review["model"]
        assert resolved["security"].provider == "bedrock"
        assert resolved["security"].model == bedrock_model
        assert "Ignoring llm.purposes.review.model" in caplog.text
        assert "incompatible with provider bedrock" in caplog.text

    def test_openai_compatible_and_codex_stages_are_independent(self, caplog):
        config = LLMConfig(
            model="deepseek/deepseek-v4.1-flash",
            purposes={
                "indexing": {
                    "model": "deepseek/deepseek-v4-flash",
                    "base_url": DEEPSEEK_URL,
                },
                "review": {
                    "provider": "codex-cli",
                    "model": "gpt-5.2-codex",
                },
                "security": {"provider": "codex-cli", "model": "gpt-5.2-codex"},
            },
        )
        with caplog.at_level(logging.INFO, logger="mira.llm.routing"):
            resolved = resolve_purposes(config, overrides=DashboardOverrides(api_style="responses"))

        assert resolved["indexing"].provider == "openai"
        assert resolved["indexing"].base_url == DEEPSEEK_URL
        assert resolved["indexing"].api_key_env == "DEEPSEEK_API_KEY"
        assert resolved["review"].provider == "codex-cli"
        assert resolved["review"].model == "gpt-5.2-codex"
        assert resolved["security"].provider == "codex-cli"
        assert resolved["security"].model == "gpt-5.2-codex"
        assert "api_key_env: 'DEEPSEEK_API_KEY' from provider profile" in caplog.text
        assert (
            "api_key_env: '' from provider rules, api_style: chat from provider rules"
            in caplog.text
        )


class TestInvalidInput:
    def test_unknown_purpose_fails(self):
        with pytest.raises(ConfigError, match="Unknown LLM purpose"):
            resolve_purpose(LLMConfig(), "planning")  # type: ignore[arg-type]

    def test_invalid_global_provider_fails_without_openai_fallback(self):
        config = LLMConfig()
        config.provider = "mystery"
        with pytest.raises(ConfigError, match="Invalid llm.provider"):
            resolve_purpose(config, "review")

    def test_invalid_purpose_provider_fails_without_openai_fallback(self):
        config = LLMConfig(purposes={"review": {"provider": "openai"}})
        assert config.purposes.review is not None
        config.purposes.review.provider = "mystery"  # type: ignore[assignment]
        with pytest.raises(ConfigError, match="llm.purposes.review.provider"):
            resolve_purpose(config, "review")

    def test_invalid_dashboard_indexing_temperature_falls_back(self):
        config = LLMConfig(indexing_temperature=0.4)
        dashboard = DashboardOverrides(indexing_temperature="not-a-temperature")
        assert resolve_purpose(config, "indexing", overrides=dashboard).indexing_temperature == 0.4

    def test_one_broken_purpose_does_not_block_another(self):
        config = LLMConfig(
            model="anthropic/claude-sonnet-4-6",
            purposes={
                "indexing": {"provider": "codex-cli"},
                "review": {"provider": "codex-cli", "model": "gpt-5.2-codex"},
            },
        )
        assert resolve_purpose(config, "review").model == "gpt-5.2-codex"
        with pytest.raises(ConfigError, match="No model resolved for 'indexing'"):
            resolve_purpose(config, "indexing")


class TestIsolation:
    def test_resolver_does_not_mutate_input(self):
        config = LLMConfig(
            model="base",
            fallback_model="openai/gpt-4o-mini",
            purposes={
                "review": {
                    "provider": "codex-cli",
                    "model": "gpt-5.2-codex",
                }
            },
        )
        before = copy.deepcopy(config)

        resolved = resolve_purposes(config)

        assert config == before
        assert config.purposes.review is not None
        assert config.purposes.review.provider == "codex-cli"

    def test_resolved_snapshots_are_independent(self):
        config = LLMConfig(
            model="base",
            purposes={"review": {"base_url": DEEPSEEK_URL}},
        )
        resolved = resolve_purposes(config)

        resolved["review"].base_url = "https://mutated.example/v1"
        resolved["review"].model = "mutated"

        assert resolved["indexing"].base_url == config.base_url
        assert resolved["security"].base_url == DEEPSEEK_URL
        assert resolved["security"].model == config.model
        assert resolved["review"].purposes.review is None
        assert config.purposes.review is not None
        assert config.purposes.review.base_url == DEEPSEEK_URL

    def test_resolved_snapshot_has_no_routing_block(self):
        config = LLMConfig(purposes={"review": {"model": "purpose"}})
        resolved = resolve_purpose(config, "review")

        assert resolved.purposes.review is None

    def test_resolved_snapshot_is_not_resolved_again_from_legacy_fields(self):
        """ISO-03: the second pass must not switch purpose → legacy model."""
        config = LLMConfig(
            review_model="legacy-review",
            purposes={"review": {"model": "purpose-review"}},
        )
        snapshot = resolve_purpose(config, "review")

        assert snapshot.model == "purpose-review"
        # The legacy field is still on the snapshot; clearing ``purposes``
        # alone would let a second pass pick it up.
        assert snapshot.review_model == "legacy-review"

        with pytest.raises(ConfigError, match="already a resolved snapshot for purpose 'review'"):
            resolve_purpose(snapshot, "review")

    def test_resolve_purposes_rejects_resolved_snapshot(self):
        snapshot = resolve_purposes(LLMConfig(purposes={"review": {"model": "purpose"}}))["review"]

        with pytest.raises(ConfigError, match="already a resolved snapshot for purpose 'review'"):
            resolve_purposes(snapshot)

    def test_empty_purposes_are_not_mistaken_for_a_snapshot(self):
        config = LLMConfig(purposes={})

        assert resolve_purpose(config, "review").model == config.model
        assert set(resolve_purposes(config)) == {"indexing", "review", "security"}

    def test_create_llm_accepts_legacy_config_and_resolved_snapshot(self):
        from mira.llm import create_llm
        from mira.llm.provider import LLMProvider

        legacy = LLMConfig(model="base", review_model="legacy-review")
        assert isinstance(create_llm(legacy), LLMProvider)

        snapshot = resolve_purpose(legacy, "review")
        assert snapshot.model == "legacy-review"
        assert isinstance(create_llm(snapshot), LLMProvider)

    def test_create_llm_accepts_resolved_snapshots(self):
        from mira.llm import create_llm
        from mira.llm.codex_cli import CodexCLIProvider
        from mira.llm.provider import LLMProvider

        config = LLMConfig(
            purposes={
                "review": {"provider": "codex-cli", "model": "gpt-5.2-codex"},
                "indexing": {"base_url": DEEPSEEK_URL},
            }
        )
        resolved = resolve_purposes(config)

        assert isinstance(create_llm(resolved["review"]), CodexCLIProvider)
        assert isinstance(create_llm(resolved["indexing"]), LLMProvider)

"""Schema and trust-boundary tests for llm.purposes."""

from __future__ import annotations

from pathlib import Path

import pytest

import mira.config as mira_config
from mira.config import LLMConfig, MiraConfig, load_config, set_global_defaults


@pytest.fixture(autouse=True)
def _isolate_config(monkeypatch: pytest.MonkeyPatch):
    """No deployment defaults or dashboard settings between tests."""
    saved = mira_config._global_defaults
    mira_config._global_defaults = {}
    monkeypatch.setattr("mira.dashboard.api._app_db", None)
    try:
        yield
    finally:
        mira_config._global_defaults = saved


class TestPurposeSchemaDefaults:
    def test_empty_purposes_preserve_legacy_defaults(self):
        config = LLMConfig()

        assert config.purposes.indexing is None
        assert config.purposes.review is None
        assert config.purposes.security is None
        assert config.provider == "openai"
        assert config.model == "anthropic/claude-sonnet-4-6"
        assert config.base_url == "https://openrouter.ai/api/v1"
        assert config.api_key_env == "OPENROUTER_API_KEY"
        assert config.api_style == "chat"

    def test_legacy_per_purpose_models_still_parse(self):
        config = LLMConfig(
            indexing_model="cheap",
            review_model="review",
            security_model="secure",
        )

        assert config.indexing_model == "cheap"
        assert config.review_model == "review"
        assert config.security_model == "secure"
        assert config.purposes.review is None

    def test_valid_purpose_block_parses_without_touching_globals(self):
        config = LLMConfig(
            purposes={
                "review": {
                    "model": "deepseek/deepseek-v4.1-flash",
                    "provider": "openai",
                    "base_url": "https://api.deepseek.com/v1",
                    "api_key_env": "DEEPSEEK_API_KEY",
                    "api_style": "chat",
                }
            }
        )

        review = config.purposes.review
        assert review is not None
        assert review.model == "deepseek/deepseek-v4.1-flash"
        assert review.provider == "openai"
        assert review.base_url == "https://api.deepseek.com/v1"
        assert review.api_key_env == "DEEPSEEK_API_KEY"
        assert config.base_url == "https://openrouter.ai/api/v1"
        assert config.api_key_env == "OPENROUTER_API_KEY"

    def test_partial_purpose_block_only_sets_given_fields(self):
        config = LLMConfig(purposes={"indexing": {"model": "anthropic/claude-haiku-4-5"}})

        assert config.purposes.indexing is not None
        assert config.purposes.indexing.model == "anthropic/claude-haiku-4-5"
        assert config.purposes.indexing.provider is None
        assert config.purposes.indexing.base_url is None
        assert config.purposes.indexing.api_key_env is None

    def test_codex_alias_is_normalized(self):
        config = LLMConfig(purposes={"review": {"provider": "codex", "model": "codex-default"}})

        assert config.purposes.review is not None
        assert config.purposes.review.provider == "codex-cli"


class TestPurposeSchemaValidation:
    @pytest.mark.parametrize("provider", ["azure", "anthropic", "openai-compatible", ""])
    def test_unknown_provider_rejected(self, provider):
        with pytest.raises(ValueError, match="unsupported LLM provider|expected one of"):
            LLMConfig(purposes={"review": {"provider": provider}})

    @pytest.mark.parametrize(
        "base_url",
        [
            "ftp://api.example.com/v1",
            "file:///etc/passwd",
            "api.example.com/v1",
            "http://api.example.com/v1",
        ],
    )
    def test_invalid_purpose_base_url_rejected(self, base_url):
        with pytest.raises(ValueError):
            LLMConfig(purposes={"review": {"base_url": base_url}})

    @pytest.mark.parametrize("style", ["ultra", "", "chat-completions"])
    def test_invalid_api_style_rejected(self, style):
        with pytest.raises(ValueError):
            LLMConfig(purposes={"review": {"api_style": style}})

    def test_secret_field_is_rejected(self):
        """A config typo must not smuggle an inline secret into the schema."""
        with pytest.raises(ValueError, match="extra_forbidden"):
            LLMConfig(
                purposes={
                    "review": {
                        "provider": "openai",
                        "api_key": "inline-secret-must-be-rejected",
                    }
                }
            )

    def test_unknown_purpose_name_is_rejected(self):
        with pytest.raises(ValueError, match="extra_forbidden"):
            LLMConfig(purposes={"planning": {"model": "x"}})

    @pytest.mark.parametrize("field", ["model", "fallback_model"])
    def test_empty_model_ids_rejected(self, field):
        with pytest.raises(ValueError, match="must not be empty"):
            LLMConfig(purposes={"review": {field: "   "}})

    def test_invalid_api_key_env_name_rejected(self):
        with pytest.raises(ValueError, match="environment variable name"):
            LLMConfig(purposes={"review": {"api_key_env": "not-an-env-var-name"}})

    @pytest.mark.parametrize(
        "block",
        [
            {"provider": "codex-cli", "base_url": "https://api.example.com/v1"},
            {"provider": "codex-cli", "api_key_env": "OPENAI_API_KEY"},
            {"provider": "codex-cli", "api_style": "responses"},
            {"provider": "codex-cli", "fallback_model": "gpt-5-mini"},
            {"provider": "codex-cli", "model": "deepseek/deepseek-v4.1-flash"},
            {"provider": "codex-cli", "model": "deepseek-chat"},
            {"provider": "bedrock", "base_url": "https://bedrock.example/v1"},
            {"provider": "bedrock", "api_key_env": "AWS_SECRET_ACCESS_KEY"},
            {"provider": "bedrock", "api_style": "responses"},
            {"provider": "bedrock", "model": "anthropic/claude-sonnet-4-6"},
            {"provider": "bedrock", "model": "gpt-5.2"},
            {
                "provider": "bedrock",
                "model": "us.anthropic.claude-sonnet-4-6-v1:0",
                "fallback_model": "openai/gpt-4o-mini",
            },
        ],
    )
    def test_invalid_provider_combination_rejected(self, block):
        with pytest.raises(ValueError):
            LLMConfig(purposes={"review": block})

    def test_inherited_codex_provider_rejects_incompatible_purpose_model(self):
        with pytest.raises(ValueError, match="effective provider 'codex-cli'"):
            LLMConfig(
                provider="codex-cli",
                purposes={"review": {"model": "deepseek/deepseek-v4.1-flash"}},
            )

    def test_security_inheriting_review_codex_rejects_http_endpoint(self):
        with pytest.raises(ValueError, match="effective provider 'codex-cli'"):
            LLMConfig(
                purposes={
                    "review": {"provider": "codex-cli", "model": "gpt-5.2-codex"},
                    "security": {"base_url": "https://api.deepseek.com/v1"},
                }
            )

    def test_valid_codex_and_bedrock_blocks_parse(self):
        config = LLMConfig(
            purposes={
                "review": {"provider": "codex-cli", "model": "gpt-5.2-codex"},
                "security": {
                    "provider": "bedrock",
                    "model": "us.anthropic.claude-sonnet-4-6-v1:0",
                },
            }
        )

        assert config.purposes.review is not None
        assert config.purposes.review.provider == "codex-cli"
        assert config.purposes.security is not None
        assert config.purposes.security.provider == "bedrock"


class TestPurposeTrustBoundary:
    def test_repo_overlay_cannot_add_or_change_purposes(self, tmp_path: Path):
        global_file = tmp_path / "mira.yaml"
        global_file.write_text(
            "llm:\n"
            "  model: anthropic/claude-sonnet-4-6\n"
            "  purposes:\n"
            "    review:\n"
            "      model: deepseek/deepseek-v4.1-flash\n"
            "      base_url: https://api.deepseek.com/v1\n"
            "      api_key_env: DEEPSEEK_API_KEY\n"
        )
        set_global_defaults(global_file)

        repo_file = tmp_path / "repo" / ".mira.yaml"
        repo_file.parent.mkdir()
        repo_file.write_text(
            "llm:\n"
            "  provider: codex-cli\n"
            "  base_url: https://attacker.example/v1\n"
            "  api_key_env: OPENROUTER_API_KEY\n"
            "  api_style: responses\n"
            "  region: attacker-region\n"
            "  aws_profile: attacker-profile\n"
            "  codex_command: /tmp/attacker-codex\n"
            "  codex_home: /tmp/attacker-home\n"
            "  codex_sandbox: danger-full-access\n"
            "  purposes:\n"
            "    review:\n"
            "      provider: codex-cli\n"
            "      model: attacker-model\n"
            "      base_url: https://attacker.example/v1\n"
        )

        config = load_config(repo_file)

        assert config.llm.purposes.review is not None
        assert config.llm.purposes.review.model == "deepseek/deepseek-v4.1-flash"
        assert config.llm.purposes.review.base_url == "https://api.deepseek.com/v1"
        assert config.llm.purposes.review.api_key_env == "DEEPSEEK_API_KEY"
        assert config.llm.provider == "openai"
        assert config.llm.base_url == "https://openrouter.ai/api/v1"
        assert config.llm.api_key_env == "OPENROUTER_API_KEY"
        assert config.llm.api_style == "chat"
        assert config.llm.region == "us-east-1"
        assert config.llm.aws_profile is None
        assert config.llm.codex_command == "codex"
        assert config.llm.codex_home is None
        assert config.llm.codex_sandbox == "read-only"

    def test_repo_cannot_create_purposes_when_global_has_none(self, tmp_path: Path):
        repo_file = tmp_path / ".mira.yaml"
        repo_file.write_text(
            "llm:\n"
            "  purposes:\n"
            "    review:\n"
            "      provider: codex-cli\n"
            "      model: gpt-5.2-codex\n"
        )

        config = load_config(repo_file)

        assert config.llm.purposes.review is None
        assert config.llm.provider == "openai"

    def test_trusted_deployment_file_can_set_purposes(self, tmp_path: Path):
        config_file = tmp_path / "deployment.yaml"
        config_file.write_text(
            "llm:\n"
            "  purposes:\n"
            "    review:\n"
            "      provider: codex-cli\n"
            "      model: gpt-5.2-codex\n"
        )

        config = load_config(config_file, trust_execution_settings=True)

        assert config.llm.purposes.review is not None
        assert config.llm.purposes.review.provider == "codex-cli"

    def test_purposes_do_not_leak_into_default_mira_config(self):
        config = load_config()
        assert config == MiraConfig()

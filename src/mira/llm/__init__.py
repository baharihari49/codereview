"""LLM provider package — factory entry point."""

from __future__ import annotations

from mira.config import LLMConfig
from mira.llm.base import LLMProviderProtocol


def create_llm(config: LLMConfig) -> LLMProviderProtocol:
    """Create the appropriate LLM provider based on config.provider.

    Each provider gets its own deep-copied configuration snapshot. Callers may
    reuse or mutate the config they passed without changing a provider that is
    already serving a job.

    Returns an instance satisfying LLMProviderProtocol.
    """
    provider_config = config.model_copy(deep=True)

    if provider_config.provider == "bedrock":
        from mira.llm.bedrock import BedrockProvider

        return BedrockProvider(provider_config)

    if provider_config.provider in {"codex-cli", "codex_cli", "codex"}:
        from mira.llm.codex_cli import CodexCLIProvider

        return CodexCLIProvider(provider_config)

    if provider_config.api_style == "responses":
        from mira.llm.responses import ResponsesProvider

        return ResponsesProvider(provider_config)

    # Default: OpenAI-compatible endpoint (OpenRouter, vLLM, Ollama, etc.)
    from mira.llm.provider import LLMProvider

    return LLMProvider(provider_config)

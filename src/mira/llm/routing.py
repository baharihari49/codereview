"""Per-purpose LLM routing resolver.

Stage 1 of the per-purpose provider work adds ``llm.purposes`` to the config
schema. This module is the pure resolver for that schema: given one validated
``LLMConfig`` (and optional dashboard values), it returns a detached
``LLMConfig`` snapshot for ``indexing``, ``review`` or ``security``.

The resolver is the single source of truth for runtime routing: every caller
builds a provider through ``dashboard.models_config.llm_config_for()`` (review,
security, indexing, and their helper/fallback/critic/summary/walkthrough
passes). Its contract mirrors the parent's agreed precedence:

Model
    indexing:  DB indexing_model → purposes.indexing.model →
               llm.indexing_model → llm.model
    review:    DB review_model → purposes.review.model →
               llm.review_model → llm.model
    security:  DB security_model → purposes.security.model →
               llm.security_model → DB review_model →
               purposes.review.model → llm.review_model → llm.model

Connection (provider, base_url, api_key_env, api_style, fallback_model)
    purpose → review purpose (security only) → global ``llm`` block.
    ``region``, ``aws_profile`` and every Codex execution/auth field remain
    global: they are not part of a purpose block.

Key safety
    When a purpose changes ``base_url``, it never inherits the global
    ``api_key_env``. The key reference comes from the explicit purpose value
    or from the built-in provider profile for that endpoint; an unknown
    endpoint must state ``api_key_env: ""`` for no auth. At runtime,
    ``mira.llm.base._get_api_key`` treats this snapshot as terminal and reads
    only that named env var — never another provider's key.

Fallback safety
    A purpose whose provider/endpoint differs from the connection it would
    otherwise inherit never inherits that connection's ``fallback_model``.

The returned object is deep-copied; neither ``_global_defaults`` nor the
caller's ``LLMConfig`` is mutated. The snapshot is terminal: it is tagged
with the purpose it resolved and both entry points reject it on a second
call. ``purposes`` is cleared as well, but an empty block by itself does not
identify a snapshot — a plain config may legitimately have no purpose overrides.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from mira.config import (
    IndexingTemperature,
    LLMConfig,
    LLMPurposeConfig,
    LLMPurposesConfig,
    model_matches_provider,
    normalize_purpose_provider,
)
from mira.exceptions import ConfigError
from mira.llm import provider_profiles

logger = logging.getLogger(__name__)

Purpose = Literal["indexing", "review", "security"]
PURPOSES: tuple[Purpose, ...] = ("indexing", "review", "security")

# Same product default as mira.dashboard.models_config; kept here so the
# resolver has no dependency on the dashboard/persistence layer.
DEFAULT_REVIEW_REASONING_EFFORT = "medium"
_KNOWN_REASONING_MODES = frozenset({"off", "low", "medium", "high", "xhigh", "max"})
_INDEXING_TEMPERATURE: TypeAdapter[IndexingTemperature] = TypeAdapter(IndexingTemperature)


@dataclass(frozen=True)
class DashboardOverrides:
    """Legacy dashboard values, passed in by the eventual caller.

    The resolver does not read the DB. ``indexing_temperature`` accepts the
    parsed policy (``0.0`` / ``"omit"``) or the JSON text stored by the
    dashboard (``"0.0"`` / ``'"omit"'``).
    """

    indexing_model: str | None = None
    review_model: str | None = None
    security_model: str | None = None
    review_thinking_mode: str | None = None
    api_style: str | None = None
    indexing_temperature: IndexingTemperature | str | None = None


@dataclass(frozen=True)
class _Connection:
    provider: str
    base_url: str
    api_key_env: str
    api_style: str
    fallback_model: str | None
    provider_source: str
    key_source: str
    style_source: str
    fallback_source: str


def _reject_resolved_snapshot(llm: LLMConfig) -> None:
    """Refuse a resolver output; only the original deployment config may route.

    ``purposes`` is empty on a snapshot, which is also valid on a plain config,
    so the purpose marker set by ``_build_config`` is the discriminator. Passing
    a snapshot back in would otherwise pick up the legacy model fields it still
    carries and silently change the already-resolved model.
    """
    resolved_purpose = llm._resolved_purpose
    if resolved_purpose is not None:
        raise ConfigError(
            f"LLMConfig is already a resolved snapshot for purpose "
            f"{resolved_purpose!r}; pass the original config with llm.purposes "
            "to resolve_purpose()/resolve_purposes(), or pass the snapshot "
            "directly to create_llm()"
        )


def resolve_purposes(
    llm: LLMConfig,
    *,
    overrides: DashboardOverrides | None = None,
) -> dict[Purpose, LLMConfig]:
    """Resolve all three purposes from one detached config snapshot."""
    _reject_resolved_snapshot(llm)
    return {purpose: resolve_purpose(llm, purpose, overrides=overrides) for purpose in PURPOSES}


def resolve_purpose(
    llm: LLMConfig,
    purpose: Purpose,
    *,
    overrides: DashboardOverrides | None = None,
) -> LLMConfig:
    """Resolve one purpose. Invalid purpose names fail; there is no default."""
    if purpose not in PURPOSES:
        expected = ", ".join(PURPOSES)
        raise ConfigError(f"Unknown LLM purpose {purpose!r}; expected one of: {expected}")
    _reject_resolved_snapshot(llm)
    dashboard = overrides or DashboardOverrides()
    # Security inherits the review purpose's connection/model by default.
    parent = (
        _resolve_connection(llm, "review", dashboard, parent=None)
        if purpose == "security"
        else None
    )
    connection = _resolve_connection(llm, purpose, dashboard, parent=parent)
    model, model_source = _resolve_model(llm, purpose, dashboard, connection.provider)
    resolved = _build_config(llm, purpose, dashboard, connection, model)
    logger.info(
        "%s model: %s (source: %s, provider: %s from %s, endpoint: %s, "
        "api_key_env: %r from %s, api_style: %s from %s, fallback_model: %r from %s)",
        purpose.capitalize(),
        resolved.model,
        model_source,
        resolved.provider,
        connection.provider_source,
        resolved.base_url,
        resolved.api_key_env,
        connection.key_source
        if resolved.api_key_env == connection.api_key_env
        else "provider rules",
        resolved.api_style,
        connection.style_source if resolved.api_style == connection.api_style else "provider rules",
        resolved.fallback_model,
        (
            connection.fallback_source
            if resolved.fallback_model == connection.fallback_model
            else "provider rules"
        ),
    )
    return resolved


# ── Model resolution ────────────────────────────────────────────────


def _model_candidates(
    llm: LLMConfig,
    purpose: Purpose,
    overrides: DashboardOverrides,
) -> list[tuple[str | None, str, bool]]:
    """Return ``(model, source, purpose_explicit)`` in precedence order.

    ``purpose_explicit`` marks a model configured on the purpose being
    resolved. Incompatible explicit models raise a configuration error.
    Inherited, dashboard, and legacy candidates that cannot run on the
    purpose's provider are skipped with a warning.
    """
    review = llm.purposes.review
    security = llm.purposes.security
    if purpose == "indexing":
        purpose_block = llm.purposes.indexing
        return [
            (overrides.indexing_model, "dashboard indexing_model", False),
            (
                purpose_block.model if purpose_block else None,
                "llm.purposes.indexing.model",
                True,
            ),
            (llm.indexing_model, "llm.indexing_model", False),
            (llm.model, "llm.model", False),
        ]
    if purpose == "review":
        return [
            (overrides.review_model, "dashboard review_model", False),
            (review.model if review else None, "llm.purposes.review.model", True),
            (llm.review_model, "llm.review_model", False),
            (llm.model, "llm.model", False),
        ]
    return [
        (overrides.security_model, "dashboard security_model", False),
        (security.model if security else None, "llm.purposes.security.model", True),
        (llm.security_model, "llm.security_model", False),
        (overrides.review_model, "dashboard review_model", False),
        (review.model if review else None, "llm.purposes.review.model", False),
        (llm.review_model, "llm.review_model", False),
        (llm.model, "llm.model", False),
    ]


def _resolve_model(
    llm: LLMConfig,
    purpose: Purpose,
    overrides: DashboardOverrides,
    provider: str,
) -> tuple[str, str]:
    for model, source, explicit in _model_candidates(llm, purpose, overrides):
        if not model:
            continue
        if model_matches_provider(model, provider):
            return _normalize_model(model, provider), source
        if explicit:
            raise ConfigError(
                f"llm.purposes.{purpose}.model {model!r} is not compatible with "
                f"provider {provider!r}; set a model that provider can run"
            )
        logger.warning(
            "Ignoring %s model %r for %s: incompatible with provider %s",
            source,
            model,
            purpose,
            provider,
        )
    raise ConfigError(
        f"No model resolved for {purpose!r} on provider {provider!r}; the "
        f"dashboard/config model is incompatible. Set llm.purposes.{purpose}.model."
    )


def _normalize_model(model: str, provider: str) -> str:
    """Normalize ids that the target provider spells differently."""
    if provider == "codex-cli" and model.startswith("openai/"):
        return model[len("openai/") :]
    return model


# ── Connection resolution ───────────────────────────────────────────


def _purpose_block(llm: LLMConfig, purpose: Purpose) -> LLMPurposeConfig | None:
    return getattr(llm.purposes, purpose)


def _global_provider(llm: LLMConfig) -> str:
    try:
        return normalize_purpose_provider(llm.provider)
    except ValueError as exc:
        raise ConfigError(f"Invalid llm.provider: {exc}") from exc


def _config_api_style(llm: LLMConfig) -> str:
    return llm.api_style if llm.api_style in {"chat", "responses"} else "chat"


def _resolve_connection(
    llm: LLMConfig,
    purpose: Purpose,
    overrides: DashboardOverrides,
    *,
    parent: _Connection | None,
) -> _Connection:
    block = _purpose_block(llm, purpose)
    global_provider = _global_provider(llm)
    inherited_base_url = parent.base_url if parent else llm.base_url

    # Provider: purpose → review (security only) → global.
    provider: str
    if block and block.provider is not None:
        try:
            provider = normalize_purpose_provider(block.provider)
        except ValueError as exc:
            raise ConfigError(f"llm.purposes.{purpose}.provider: {exc}") from exc
        provider_source = f"llm.purposes.{purpose}.provider"
    elif parent is not None:
        provider = parent.provider
        provider_source = parent.provider_source
    else:
        provider = global_provider
        provider_source = "llm.provider"

    # Endpoint: purpose → review (security only) → global.
    if block and block.base_url is not None:
        base_url = block.base_url
    elif parent is not None:
        base_url = parent.base_url
    else:
        base_url = llm.base_url

    # API-key reference: explicit purpose value wins. A changed endpoint never
    # inherits the previous endpoint's key; it uses the profile for the new
    # endpoint, or requires an explicit value ("" for no auth).
    if block and block.api_key_env is not None:
        api_key_env = block.api_key_env
        key_source = f"llm.purposes.{purpose}.api_key_env"
    elif base_url != inherited_base_url:
        if provider != "openai":
            api_key_env = ""
            key_source = f"not applicable to {provider}"
        else:
            profile = provider_profiles.resolve(base_url)
            profile_key = profile.get("api_key_env") or ""
            if not profile_key:
                raise ConfigError(
                    f"llm.purposes.{purpose}.base_url {base_url!r} changes the "
                    "endpoint but no built-in provider profile supplies an API-key "
                    f"env name. Set llm.purposes.{purpose}.api_key_env explicitly "
                    '(use "" for a local endpoint with no auth).'
                )
            api_key_env = profile_key
            key_source = f"provider profile for {base_url}"
    else:
        api_key_env = parent.api_key_env if parent else llm.api_key_env
        key_source = parent.key_source if parent else "llm.api_key_env"

    # API style: purpose → review purpose (security only) → DB global →
    # config/global. The DB global value keeps winning over mira.yaml, as it
    # does today.
    api_style: str
    if block and block.api_style is not None:
        api_style = block.api_style
        style_source = f"llm.purposes.{purpose}.api_style"
    elif (
        purpose == "security"
        and llm.purposes.review is not None
        and llm.purposes.review.api_style is not None
    ):
        api_style = llm.purposes.review.api_style
        style_source = "llm.purposes.review.api_style"
    elif overrides.api_style in {"chat", "responses"}:
        api_style = overrides.api_style
        style_source = "dashboard api_style"
    else:
        if overrides.api_style not in (None, ""):
            logger.warning(
                "Ignoring invalid dashboard api_style %r; using config",
                overrides.api_style,
            )
        api_style = _config_api_style(llm)
        style_source = "llm.api_style"

    # Fallback: explicit purpose value wins. Security then inherits review's
    # fallback whenever it keeps the review connection — including when that
    # connection is also the global one. Only a connection that no longer
    # matches its parent may fall back to the global value.
    fallback_model: str | None
    if block and block.fallback_model is not None:
        fallback_model = block.fallback_model
        fallback_source = f"llm.purposes.{purpose}.fallback_model"
    elif parent is not None and provider == parent.provider and base_url == parent.base_url:
        fallback_model = parent.fallback_model
        fallback_source = parent.fallback_source
    elif provider == global_provider and base_url == llm.base_url:
        fallback_model = llm.fallback_model
        fallback_source = "llm.fallback_model"
    else:
        fallback_model = None
        fallback_source = "none (connection changed)"

    return _Connection(
        provider=provider,
        base_url=base_url,
        api_key_env=api_key_env,
        api_style=api_style,
        fallback_model=fallback_model,
        provider_source=provider_source,
        key_source=key_source,
        style_source=style_source,
        fallback_source=fallback_source,
    )


# ── Snapshot construction ──────────────────────────────────────────


def _resolve_reasoning(
    llm: LLMConfig, purpose: Purpose, overrides: DashboardOverrides
) -> str | None:
    if purpose == "indexing":
        return None
    mode = (
        overrides.review_thinking_mode
        or llm.review_reasoning_effort
        or DEFAULT_REVIEW_REASONING_EFFORT
    )
    if mode == "off":
        return None
    if mode not in _KNOWN_REASONING_MODES:
        logger.warning("Unknown review reasoning effort %r; passing it through", mode)
    return mode


def _resolve_indexing_temperature(
    llm: LLMConfig, purpose: Purpose, overrides: DashboardOverrides
) -> IndexingTemperature:
    if purpose != "indexing" or overrides.indexing_temperature is None:
        return llm.indexing_temperature
    raw = overrides.indexing_temperature
    try:
        if isinstance(raw, str):
            try:
                return _INDEXING_TEMPERATURE.validate_json(raw)
            except ValidationError:
                return _INDEXING_TEMPERATURE.validate_python(raw)
        return _INDEXING_TEMPERATURE.validate_python(raw)
    except ValidationError:
        logger.warning("Invalid saved indexing_temperature %r; using deployment config", raw)
        return llm.indexing_temperature


def _build_config(
    llm: LLMConfig,
    purpose: Purpose,
    overrides: DashboardOverrides,
    connection: _Connection,
    model: str,
) -> LLMConfig:
    """Deep-copy the global snapshot, then apply the resolved purpose values."""
    api_style = connection.api_style
    api_key_env = connection.api_key_env
    fallback_model = connection.fallback_model

    # Normalize only the final snapshot for non-HTTP providers. Keeping the
    # inherited key/style on the intermediate connection matters when another
    # purpose (security) switches back to an OpenAI-compatible provider.
    if connection.provider != "openai":
        if api_style == "responses":
            logger.info(
                "Ignoring api_style='responses' for %s: provider %s does not use the Responses API",
                purpose,
                connection.provider,
            )
        api_style = "chat"
        api_key_env = ""
        if connection.provider == "codex-cli":
            # Codex CLI has no fallback-model switch. Explicit values were
            # already rejected by the schema; drop an inherited one.
            if fallback_model is not None:
                logger.info("Ignoring inherited fallback_model for Codex purpose %s", purpose)
            fallback_model = None
        elif fallback_model is not None and not model_matches_provider(
            fallback_model, connection.provider
        ):
            logger.warning(
                "Ignoring fallback_model %r for %s: incompatible with provider %s",
                fallback_model,
                purpose,
                connection.provider,
            )
            fallback_model = None

    resolved = llm.model_copy(deep=True)
    resolved.model = model
    resolved.provider = connection.provider
    resolved.base_url = connection.base_url
    resolved.api_key_env = api_key_env
    resolved.api_style = api_style
    resolved.fallback_model = fallback_model
    resolved.reasoning_effort = _resolve_reasoning(llm, purpose, overrides)
    resolved.indexing_temperature = _resolve_indexing_temperature(llm, purpose, overrides)
    # A resolved snapshot is terminal: never resolve it through purposes again.
    # The private marker survives model_copy (so derived snapshots stay
    # terminal) but is absent from serialized data (so YAML cannot forge it).
    resolved.purposes = LLMPurposesConfig()
    resolved._resolved_purpose = purpose
    return resolved

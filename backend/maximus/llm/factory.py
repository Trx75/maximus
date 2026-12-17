"""Where an engine name in the configuration becomes an object.

One function, because the alternative is the startup path and the settings path each assembling
a provider, and ADR-019's named failure is exactly that: two halves of one sentence disagreeing.
A patch that changes ``llm.engine`` has to produce the same object a ``config.toml`` would have
produced at launch, or the panel reports an engine the process is not talking to.

Nothing here starts or reconfigures an engine (ADR-010). It builds a client that asks an address
someone else decided is up.
"""

from __future__ import annotations

import logging
from typing import Any

from ..config import ENGINE_ENDPOINTS, ENGINE_KEY_ENV, LLMConfig
from .anthropic import AnthropicProvider
from .ollama import OllamaProvider
from .openai import CustomProvider, OpenAIProvider
from .provider import LLMProvider
from .strata import StrataProvider

log = logging.getLogger("maximus.llm")


class EngineConfigError(ValueError):
    """The engine that was chosen cannot be built from the fields that were filled in."""


def check_engine(llm: LLMConfig) -> str:
    """Whether this engine could be built at all, and where it would be asked. No client built.

    The settings layer asks this *before* committing a patch, so a patch that cannot take effect
    is refused rather than stored and echoed back as saved (ADR-019's whole rule). Asking
    ``build_provider`` instead would answer the same question and leave an HTTP client nobody
    closes, once per patch.
    """
    base_url = llm.resolved_base_url
    if not base_url:
        # ``custom`` deliberately has no default endpoint (config.py): guessing one would send the
        # person's prompt, and possibly their key, to an address they never typed.
        raise EngineConfigError(
            f"the {llm.engine!r} engine has no default endpoint — set llm.base_url to the address"
        )
    if llm.engine not in ENGINE_ENDPOINTS:
        raise EngineConfigError(f"unknown engine {llm.engine!r}")
    return base_url


def build_provider(llm: LLMConfig) -> LLMProvider:
    """The provider this configuration asks for. Raises ``EngineConfigError`` when it cannot be."""
    base_url = check_engine(llm)

    key_env = ENGINE_KEY_ENV.get(llm.engine)
    if key_env and not llm.api_key:
        # Not refused: a local proxy in front of a cloud API may add the credential itself, and
        # refusing would make that setup impossible. What is refused is the silence — the first
        # request will answer 401, and the log has to already say why it is plausible.
        log.warning(
            "engine %s is configured with no API key (neither llm.api_key nor %s); requests to %s "
            "will be refused unless something in between adds one",
            llm.engine,
            key_env,
            base_url,
        )

    # Annotated, not inferred: every provider takes a different subset of these, and an inferred
    # ``dict[str, object]`` unpacked with ``**`` is something mypy cannot check against any of
    # them — the one check worth keeping here is that no provider is being handed a keyword it
    # does not take.
    common: dict[str, Any] = {
        "model": llm.model,
        "timeout_s": llm.timeout_s,
        "connect_timeout_s": llm.connect_timeout_s,
        "max_retries": llm.max_retries,
    }
    if llm.engine == "strata":
        return StrataProvider(base_url, **common)
    if llm.engine == "anthropic":
        return AnthropicProvider(base_url, api_key=llm.api_key, **common)
    if llm.engine == "openai":
        return OpenAIProvider(base_url, api_key=llm.api_key, **common)
    if llm.engine == "ollama":
        return OllamaProvider(base_url, api_key=llm.api_key, **common)
    if llm.engine == "custom":
        return CustomProvider(base_url, api_key=llm.api_key, **common)
    raise EngineConfigError(f"unknown engine {llm.engine!r}")

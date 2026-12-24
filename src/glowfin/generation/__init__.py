"""Answer generation: prompt builder, LLM backends, citation validator, grounding scorer.

Public exports are loaded lazily so lightweight submodules do not pull in model dependencies.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

_EXPORTS = {
    "NOT_FOUND_MARKER": "prompt",
    "build_system_prompt": "prompt",
    "build_user_message": "prompt",
    "BaseLLMClient": "llm",
    "create_llm_client": "llm",
    "GroundingResult": "scorer",
    "GroundingScorer": "scorer",
    "Citation": "validator",
    "CitationValidator": "validator",
    "ValidationResult": "validator",
    "parse_citations": "validator",
}

__all__ = [
    "NOT_FOUND_MARKER",
    "BaseLLMClient",
    "Citation",
    "CitationValidator",
    "GroundingResult",
    "GroundingScorer",
    "ValidationResult",
    "build_system_prompt",
    "build_user_message",
    "create_llm_client",
    "parse_citations",
]


def __getattr__(name: str) -> Any:
    """Load a public export only when it is accessed."""
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    module = import_module(f".{module_name}", __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))

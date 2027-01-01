"""A wrong ``[drift]`` value reaches the caller as itself, not as an LLM outage."""

from types import SimpleNamespace

import pytest

from glowfin.api import engine
from glowfin.drift.docset import DriftConfigError


async def test_run_drift_keeps_a_config_error(monkeypatch, tmp_path):
    async def fail(*args, **kwargs):
        raise DriftConfigError(
            "repo/.glowfin.toml: [drift] exclude must be a list of patterns, or one pattern"
        )

    monkeypatch.setattr(engine, "index_problem", lambda state, repo: None)
    monkeypatch.setattr(engine, "redacts_secrets", lambda state: False)
    monkeypatch.setattr(engine, "detect_drift", fail)
    state = SimpleNamespace(
        data_dir=tmp_path,
        config=SimpleNamespace(drift=SimpleNamespace(max_llm_statements=0)),
    )

    with pytest.raises(DriftConfigError) as raised:
        await engine.run_drift(state, SimpleNamespace(id="repo-1"), use_llm=False)

    assert "exclude" in str(raised.value)

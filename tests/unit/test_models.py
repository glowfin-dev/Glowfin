"""The ONNX model wrappers, registry and cache lookup, without any model download."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.pre_tokenizers import Whitespace

from glowfin.models import registry, store
from glowfin.models.onnx import OnnxCrossEncoder, OnnxEmbedder, load_tokenizer

VOCAB = {"[PAD]": 0, "[UNK]": 1, "alpha": 2, "beta": 3, "gamma": 4, "delta": 5}


@pytest.fixture
def tokenizer_files(tmp_path: Path) -> dict[str, Path]:
    tok = Tokenizer(WordLevel(VOCAB, unk_token="[UNK]"))
    tok.pre_tokenizer = Whitespace()
    tok.save(str(tmp_path / "tokenizer.json"))
    (tmp_path / "tokenizer_config.json").write_text(
        json.dumps({"pad_token": {"content": "[PAD]"}}), encoding="utf-8"
    )
    return {
        "tokenizer.json": tmp_path / "tokenizer.json",
        "tokenizer_config.json": tmp_path / "tokenizer_config.json",
    }


class FakeSession:
    """Hidden state for token id ``i`` is ``i`` in every dimension; logits sum the ids."""

    def __init__(self, inputs: tuple[str, ...], labels: int = 0, dim: int = 4) -> None:
        self.inputs, self.labels, self.dim = inputs, labels, dim
        self.feeds: list[dict[str, np.ndarray]] = []

    def get_inputs(self) -> list[Any]:
        return [SimpleNamespace(name=name) for name in self.inputs]

    def get_outputs(self) -> list[Any]:
        return [SimpleNamespace(name="out")]

    def run(self, _names: list[str] | None, feed: dict[str, np.ndarray]) -> list[np.ndarray]:
        self.feeds.append(feed)
        ids = feed["input_ids"].astype(np.float32)
        if self.labels == 0:
            return [np.repeat(ids[:, :, None], self.dim, axis=2)]
        total = (ids * feed["attention_mask"]).sum(axis=1, keepdims=True)
        return [np.hstack([total * (k + 1) for k in range(self.labels)])]


def test_embedder_mean_pools_real_tokens_only(tokenizer_files: dict[str, Path]) -> None:
    tok = load_tokenizer(tokenizer_files, max_length=16)
    model = OnnxEmbedder(FakeSession(("input_ids", "attention_mask")), tok, dimension=4)
    out = model.encode(["alpha", "beta gamma delta"], normalize_embeddings=False)
    # "alpha" is padded to 3 tokens in the batch; padding must not dilute its mean.
    assert out.shape == (2, 4)
    assert out[0] == pytest.approx([2.0] * 4)
    assert out[1] == pytest.approx([4.0] * 4)  # mean of ids 3, 4, 5


def test_embedder_keeps_input_order_and_normalises(tokenizer_files: dict[str, Path]) -> None:
    tok = load_tokenizer(tokenizer_files, max_length=16)
    model = OnnxEmbedder(FakeSession(("input_ids", "attention_mask")), tok, dimension=4)
    texts = ["beta", "alpha beta gamma delta", "gamma delta"]
    out = model.encode(texts, batch_size=2)
    assert np.linalg.norm(out, axis=1) == pytest.approx([1.0, 1.0, 1.0])
    raw = model.encode(texts, batch_size=2, normalize_embeddings=False)
    assert raw[:, 0] == pytest.approx([3.0, 3.5, 4.5])


def test_embedder_handles_empty_input(tokenizer_files: dict[str, Path]) -> None:
    tok = load_tokenizer(tokenizer_files, max_length=16)
    model = OnnxEmbedder(FakeSession(("input_ids", "attention_mask")), tok, dimension=4)
    assert model.encode([]).shape == (0, 4)


def test_truncation_caps_tokens(tokenizer_files: dict[str, Path]) -> None:
    session = FakeSession(("input_ids", "attention_mask"))
    model = OnnxEmbedder(session, load_tokenizer(tokenizer_files, max_length=2), dimension=4)
    model.encode(["alpha beta gamma delta"])
    assert session.feeds[0]["input_ids"].shape == (1, 2)


def test_cross_encoder_single_label_returns_raw_scores(tokenizer_files: dict[str, Path]) -> None:
    session = FakeSession(("input_ids", "attention_mask"), labels=1)
    model = OnnxCrossEncoder(session, load_tokenizer(tokenizer_files, max_length=16))
    scores = model.predict([["alpha", "beta"], ["gamma", "delta"]])
    assert scores.shape == (2,)
    assert scores == pytest.approx([5.0, 9.0])
    assert "token_type_ids" not in session.feeds[0]


def test_cross_encoder_softmax_and_token_types(tokenizer_files: dict[str, Path]) -> None:
    session = FakeSession(("input_ids", "attention_mask", "token_type_ids"), labels=3)
    model = OnnxCrossEncoder(session, load_tokenizer(tokenizer_files, max_length=16))
    probs = model.predict([["alpha", "beta"]], apply_softmax=True)
    assert probs.shape == (1, 3)
    assert probs.sum() == pytest.approx(1.0)
    assert probs[0].argmax() == 2
    assert "token_type_ids" in session.feeds[0]


def test_pad_token_defaults_when_configs_are_missing(tokenizer_files: dict[str, Path]) -> None:
    files = {"tokenizer.json": tokenizer_files["tokenizer.json"]}
    tok = load_tokenizer(files, max_length=8)
    encodings = tok.encode_batch(["alpha", "alpha beta"])
    assert encodings[0].ids == [2, 0]


def test_resolve_known_and_custom_models() -> None:
    assert registry.resolve(registry.EMBEDDER.name, "embedder") is registry.EMBEDDER
    custom = registry.resolve("org/model@abc123", "cross-encoder")
    assert (custom.repo_id, custom.revision, custom.kind) == (
        "org/model",
        "abc123",
        "cross-encoder",
    )
    assert registry.resolve("org/model", "embedder").revision == "main"


def test_every_named_model_is_pinned_to_a_commit() -> None:
    for name, spec in registry._KNOWN.items():
        assert registry.resolve(name, spec.kind) is spec
        assert re.fullmatch(r"[0-9a-f]{40}", spec.revision), name


def test_resolve_alternative_onnx_file() -> None:
    full = registry.resolve(f"{registry.EMBEDDER.name}#onnx/model.onnx", "embedder")
    assert full.repo_id == registry.EMBEDDER.repo_id
    assert full.revision == registry.EMBEDDER.revision
    assert full.max_length == registry.EMBEDDER.max_length
    assert full.onnx_file == "onnx/model.onnx"
    assert registry.fingerprint(full) != registry.fingerprint(registry.EMBEDDER)


def test_embedder_cls_pooling_takes_the_first_token(tokenizer_files: dict[str, Path]) -> None:
    tok = load_tokenizer(tokenizer_files, max_length=16)
    model = OnnxEmbedder(
        FakeSession(("input_ids", "attention_mask")), tok, dimension=4, pooling="cls"
    )
    out = model.encode(["beta gamma delta"], normalize_embeddings=False)
    assert out[0] == pytest.approx([3.0] * 4)  # id of "beta", not the mean of 3, 4, 5


def test_locate_without_download_reports_missing_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("huggingface_hub.try_to_load_from_cache", lambda *a, **k: None)
    with pytest.raises(store.ModelNotAvailableError, match="glowfin models pull"):
        store.locate(registry.RERANKER, allow_download=False)


def test_locate_uses_cache_without_network(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def cached(repo_id: str, filename: str, revision: str | None = None) -> str | None:
        path = tmp_path / filename.replace("/", "_")
        path.write_text("x", encoding="utf-8")
        return str(path)

    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("locate() must not download cached models")

    monkeypatch.setattr("huggingface_hub.try_to_load_from_cache", cached)
    monkeypatch.setattr("huggingface_hub.snapshot_download", no_network)
    files = store.locate(registry.NLI)
    assert set(registry.NLI.required_files) <= set(files)


def test_preload_skips_models_that_are_not_downloaded(monkeypatch: pytest.MonkeyPatch) -> None:
    import glowfin.models as models

    loaded: list[str] = []
    monkeypatch.setattr(models, "is_cached", lambda spec: spec.name == registry.RERANKER.name)
    monkeypatch.setattr(models, "load_embedder", lambda name, dimension=768: loaded.append(name))
    monkeypatch.setattr(models, "load_cross_encoder", lambda name: loaded.append(name))
    thread = models.preload(registry.EMBEDDER.name, [registry.RERANKER.name, registry.NLI.name])
    thread.join(timeout=5)
    assert loaded == [registry.RERANKER.name]
    assert not thread.daemon


def test_embedder_takes_its_width_from_the_model(tokenizer_files: dict[str, Path]) -> None:
    tok = load_tokenizer(tokenizer_files, max_length=16)
    session = FakeSession(("input_ids", "attention_mask"), dim=3)
    session.get_outputs = lambda: [SimpleNamespace(name="out", shape=["batch", "seq", 3])]  # type: ignore[method-assign]
    model = OnnxEmbedder(session, tok, dimension=768)
    assert model.dimension == 3
    assert model.encode(["alpha"]).shape == (1, 3)
    unknown = OnnxEmbedder(FakeSession(("input_ids", "attention_mask"), dim=5), tok, dimension=768)
    assert unknown.encode(["alpha"]).shape == (1, 5)  # learnt from the first output
    assert unknown.dimension == 5


def test_queries_get_the_prefix_the_model_wants(tokenizer_files: dict[str, Path]) -> None:
    from glowfin.ingestion.embedder import CodeEmbedder

    tok = load_tokenizer(tokenizer_files, max_length=16)
    session = FakeSession(("input_ids", "attention_mask"))
    model = OnnxEmbedder(session, tok, dimension=4, query_prefix="alpha ")
    embedder = CodeEmbedder(dimension=4, model=model)
    embedder.embed_query("beta")
    assert session.feeds[-1]["input_ids"].shape[1] == 2  # "alpha beta"


def _fake_hub_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, present: set[str]) -> None:
    """Pretend only ``present`` files are in the Hugging Face cache (no network, no disk)."""

    def cached(repo_id: str, filename: str, revision: str | None = None) -> str | None:
        if filename not in present:
            return None
        path = tmp_path / filename.replace("/", "_")
        path.write_text("x", encoding="utf-8")
        return str(path)

    monkeypatch.setattr("huggingface_hub.try_to_load_from_cache", cached)


def test_half_downloaded_model_is_not_cached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_hub_cache(monkeypatch, tmp_path, {"tokenizer.json"})  # the weights never arrived
    assert store.is_cached(registry.NLI) is False


def test_locate_fetches_only_when_a_required_file_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    present = {"tokenizer.json"}  # half-downloaded: the ONNX weights are missing
    _fake_hub_cache(monkeypatch, tmp_path, present)
    calls: list[dict[str, Any]] = []

    def snapshot(repo_id: str, **kwargs: Any) -> None:
        calls.append({"repo_id": repo_id, **kwargs})
        present.add(registry.NLI.onnx_file)

    monkeypatch.setattr("huggingface_hub.snapshot_download", snapshot)
    files = store.locate(registry.NLI)
    assert len(calls) == 1
    assert calls[0]["repo_id"] == registry.NLI.repo_id
    assert calls[0]["revision"] == registry.NLI.revision
    assert set(calls[0]["allow_patterns"]) >= set(registry.NLI.required_files)
    assert set(calls[0]["allow_patterns"]) >= set(registry.OPTIONAL_FILES)
    assert set(registry.NLI.required_files) <= set(files)


def test_locate_without_download_refuses_a_half_downloaded_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_hub_cache(monkeypatch, tmp_path, {"tokenizer.json"})

    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("allow_download=False must not touch the network")

    monkeypatch.setattr("huggingface_hub.snapshot_download", no_network)
    with pytest.raises(store.ModelNotAvailableError, match="glowfin models pull"):
        store.locate(registry.NLI, allow_download=False)


def test_locate_names_the_files_a_download_did_not_provide(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_hub_cache(monkeypatch, tmp_path, set())
    monkeypatch.setattr("huggingface_hub.snapshot_download", lambda *a, **k: None)
    with pytest.raises(store.ModelNotAvailableError, match="onnx/model.onnx") as info:
        store.locate(registry.NLI)
    assert "tokenizer.json" in str(info.value)


def test_failed_download_becomes_a_user_facing_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_hub_cache(monkeypatch, tmp_path, set())

    def offline(*args: object, **kwargs: object) -> None:
        raise OSError("network unreachable")

    monkeypatch.setattr("huggingface_hub.snapshot_download", offline)
    with pytest.raises(store.ModelNotAvailableError, match="glowfin models pull") as info:
        store.locate(registry.NLI)
    assert isinstance(info.value.__cause__, OSError)
    assert "network unreachable" in str(info.value)

"""The ONNX model wrappers, registry and cache lookup, without any model download."""

from __future__ import annotations

import json
import re
from dataclasses import replace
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


@pytest.mark.parametrize("spec", [registry.EMBEDDER, registry.GTE_EMBEDDER], ids=lambda s: s.name)
def test_resolve_known_model_pinned_to_its_own_commit(spec: registry.ModelSpec) -> None:
    name = f"{spec.name}@{spec.revision}"
    assert registry.resolve(name, "embedder") == replace(spec, name=name)


def test_resolve_pin_changes_only_the_revision_of_a_known_model() -> None:
    name = f"{registry.GTE_EMBEDDER.name}@abc123"
    assert registry.resolve(name, "embedder") == replace(
        registry.GTE_EMBEDDER, name=name, revision="abc123"
    )


def test_resolve_pinned_known_model_with_another_onnx_file() -> None:
    name = f"{registry.EMBEDDER.name}@abc123#onnx/model.onnx"
    assert registry.resolve(name, "embedder") == replace(
        registry.EMBEDDER, name=name, revision="abc123", onnx_file="onnx/model.onnx"
    )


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


def test_is_cached_requires_every_required_file(monkeypatch: pytest.MonkeyPatch) -> None:
    cached: dict[str, Path] = {}
    monkeypatch.setattr(store, "cached_files", lambda spec: dict(cached))
    assert not store.is_cached(registry.EMBEDDER)
    cached[registry.EMBEDDER.required_files[0]] = Path("model.onnx")
    assert not store.is_cached(registry.EMBEDDER)
    cached[registry.EMBEDDER.required_files[1]] = Path("tokenizer.json")
    assert store.is_cached(registry.EMBEDDER)


def test_download_requests_required_and_optional_files(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_snapshot(repo_id: str, **kwargs: Any) -> str:
        calls.append((repo_id, kwargs))
        return "/cache"

    monkeypatch.setattr("huggingface_hub.snapshot_download", fake_snapshot)
    store.download(registry.NLI)
    assert len(calls) == 1
    repo_id, kwargs = calls[0]
    assert repo_id == registry.NLI.repo_id
    assert kwargs["revision"] == registry.NLI.revision
    assert set(kwargs["allow_patterns"]) == {
        *registry.NLI.required_files,
        *registry.OPTIONAL_FILES,
    }


def test_download_wraps_snapshot_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise ConnectionError("offline")

    monkeypatch.setattr("huggingface_hub.snapshot_download", fail)
    with pytest.raises(store.ModelNotAvailableError, match="ConnectionError: offline") as exc_info:
        store.download(registry.NLI)
    assert "glowfin models pull" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, ConnectionError)


def test_locate_downloads_missing_files_then_returns_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first_file = registry.NLI.required_files[0]
    first_path = tmp_path / first_file
    first_path.parent.mkdir(parents=True, exist_ok=True)
    first_path.write_text("x", encoding="utf-8")
    available: dict[str, Path] = {first_file: first_path}
    downloads: list[str] = []

    def try_cache(repo_id: str, filename: str, revision: str | None = None) -> str | None:
        path = available.get(filename)
        return str(path) if path is not None else None

    def fake_snapshot(repo_id: str, **kwargs: Any) -> str:
        downloads.append(repo_id)
        for name in (*registry.NLI.required_files, *registry.OPTIONAL_FILES):
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x", encoding="utf-8")
            available[name] = path
        return str(tmp_path)

    monkeypatch.setattr("huggingface_hub.try_to_load_from_cache", try_cache)
    monkeypatch.setattr("huggingface_hub.snapshot_download", fake_snapshot)
    files = store.locate(registry.NLI)
    assert downloads == [registry.NLI.repo_id]
    assert set(registry.NLI.required_files) <= set(files)


def test_locate_reports_missing_files_after_download(monkeypatch: pytest.MonkeyPatch) -> None:
    downloads: list[str] = []

    def fake_snapshot(repo_id: str, **kwargs: Any) -> str:
        downloads.append(repo_id)
        return "/cache"

    monkeypatch.setattr("huggingface_hub.try_to_load_from_cache", lambda *a, **k: None)
    monkeypatch.setattr("huggingface_hub.snapshot_download", fake_snapshot)
    with pytest.raises(store.ModelNotAvailableError) as exc_info:
        store.locate(registry.NLI)
    message = str(exc_info.value)
    assert registry.NLI.repo_id in message
    assert registry.NLI.revision in message
    assert all(name in message for name in registry.NLI.required_files)
    assert downloads == [registry.NLI.repo_id]

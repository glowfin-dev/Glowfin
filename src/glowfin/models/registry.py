"""The local models Glowfin runs, pinned to exact Hugging Face revisions.

Every default model is an official ONNX export published in the model's own repository, so
inference needs only ``onnxruntime`` and ``tokenizers``: no PyTorch, and no
``trust_remote_code``. Revisions are pinned commits, which keeps the vectors behind an index
reproducible and lets loading skip the network entirely once the files are cached.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

ModelKind = Literal["embedder", "cross-encoder"]
Pooling = Literal["mean", "cls"]

# Fetched alongside the required files when present; tokenizer settings live in them.
OPTIONAL_FILES: tuple[str, ...] = (
    "tokenizer_config.json",
    "special_tokens_map.json",
    "config.json",
)


@dataclass(frozen=True)
class ModelSpec:
    """Where a model's files come from and how Glowfin runs it.

    Attributes:
        name: The id used in configuration and logs.
        repo_id: Hugging Face repository holding the files.
        revision: Pinned commit of that repository (or a branch for custom models).
        kind: ``embedder`` (sentence vectors) or ``cross-encoder`` (pair scores).
        role: What Glowfin uses the model for, shown by ``glowfin models list``.
        onnx_file: Path of the ONNX graph inside the repository.
        max_length: Token cap per input (per pair for cross-encoders).
        labels: Output labels of a multi-class cross-encoder, in column order.
        pooling: How an embedder turns token vectors into one vector (``mean`` or ``cls``).
        query_prefix: Text an embedder wants before a search query (not before documents).
        relevance_threshold: For a reranker, the score above which a passage counts as related
            to the query (drift checks drop evidence below it). Scores are model-specific.
    """

    name: str
    repo_id: str
    revision: str
    kind: ModelKind
    role: str
    onnx_file: str = "onnx/model.onnx"
    max_length: int = 512
    labels: tuple[str, ...] = ()
    pooling: Pooling = "mean"
    query_prefix: str = ""
    relevance_threshold: float = -1.0

    @property
    def required_files(self) -> tuple[str, ...]:
        return (self.onnx_file, "tokenizer.json")


EMBEDDER = ModelSpec(
    name="jinaai/jina-embeddings-v2-small-en",
    repo_id="jinaai/jina-embeddings-v2-small-en",
    revision="44e7d1d6caec8c883c2d4b207588504d519788d0",
    kind="embedder",
    role="embeds code and text for semantic search",
    # Same 8192-token architecture as the code model below (ALiBi attention, memory grows with
    # the square of the length); 1024 leaves headroom above the 512-token chunk budget.
    max_length=1024,
    # The repository's only ONNX export (full precision, 130 MB). Chosen over the code model on
    # the retrieval benchmark (tests/eval: 8 repositories, 184 questions): the right code reaches
    # the LLM for 156 questions vs 159 (4 gained, 7 lost), lands in the top 3 as often (144 both)
    # and ranks a little lower (MRR 0.648 vs 0.665), while indexing 3.1x faster (the same 1,217
    # chunks of cobra, Glowfin, ky and requests: 62 s vs 192 s). Questions naming an identifier
    # don't depend on it: the keyword and symbol channels find those.
    onnx_file="model.onnx",
)

RERANKER = ModelSpec(
    name="cross-encoder/ms-marco-MiniLM-L-6-v2",
    # The repository was renamed upstream; the old id still redirects, the new one is direct.
    repo_id="cross-encoder/ms-marco-MiniLM-L6-v2",
    revision="233902d25c440f23af6f7d6e94d2946bac0bee0a",
    kind="cross-encoder",
    role="reranks search results",
    # O2 = transformer-fused graph: same scores as the plain export, about 1.5x faster on CPU.
    onnx_file="onnx/model_O2.onnx",
)

NLI = ModelSpec(
    name="cross-encoder/nli-deberta-v3-small",
    repo_id="cross-encoder/nli-deberta-v3-small",
    revision="fa2804872c3b4bd748f38c0185cc85775361e735",
    kind="cross-encoder",
    role="checks answers and doc claims against the code",
    labels=("contradiction", "entailment", "neutral"),
    # O2 matches the plain export exactly; the 8-bit export disagreed on 1 in 4 labels.
    onnx_file="onnx/model_O2.onnx",
)

# Alternatives that can be chosen in configuration by name. All Apache-2.0 with official ONNX
# exports; the website's models reference lists them with their roles.
GTE_EMBEDDER = ModelSpec(
    name="Alibaba-NLP/gte-modernbert-base",
    repo_id="Alibaba-NLP/gte-modernbert-base",
    revision="e7f32e3c00f91d699e8c43b53106206bcc72bb22",
    kind="embedder",
    role="embeds code and text for semantic search",
    max_length=1024,
    pooling="cls",
)
CODE_EMBEDDER = ModelSpec(
    name="jinaai/jina-embeddings-v2-base-code",
    repo_id="jinaai/jina-embeddings-v2-base-code",
    revision="516f4baf13dec4ddddda8631e019b5737c8bc250",
    kind="embedder",
    role="embeds code for semantic search (larger, slower)",
    max_length=1024,
    # 8-bit export: matches the full-precision export on the benchmark (MRR 0.613 vs 0.615)
    # while indexing 1.4x faster in 0.6 GB less memory. "#onnx/model.onnx" selects full
    # precision. The default before v0.2: finds the right code slightly more often (see the
    # default above) at about three times the indexing time.
    onnx_file="onnx/model_quantized.onnx",
)
PRECISE_RERANKER = ModelSpec(
    name="Alibaba-NLP/gte-reranker-modernbert-base",
    repo_id="Alibaba-NLP/gte-reranker-modernbert-base",
    revision="f7481e6055501a30fb19d090657df9ec1f79ab2c",
    kind="cross-encoder",
    role="re-scores the best search results (trained on code as well as text)",
    # 8-bit export: 0.23 s per pair on 1,000 characters vs 0.30 s at full precision.
    onnx_file="onnx/model_int8.onnx",
)
DEFAULT_MODELS: tuple[ModelSpec, ...] = (EMBEDDER, RERANKER, PRECISE_RERANKER, NLI)
_KNOWN = {spec.name: spec for spec in (*DEFAULT_MODELS, CODE_EMBEDDER, GTE_EMBEDDER)}


def resolve(name: str, kind: ModelKind) -> ModelSpec:
    """Return the spec for ``name``.

    Unknown names are treated as Hugging Face repositories that publish ``onnx/model.onnx``
    and ``tokenizer.json``. Append ``@<commit>`` to pin one (``org/model@abc123``); without a
    pin the latest revision on ``main`` is used. Append ``#<path>`` to run another ONNX file
    from the same repository, such as an 8-bit export (``org/model#onnx/model_int8.onnx``).

    Pinning a model Glowfin knows changes only its revision; its other settings stay.
    """
    base, _, onnx_file = name.partition("#")
    repo_id, _, revision = base.partition("@")
    known = _KNOWN.get(repo_id)
    if known is None:
        known = ModelSpec(
            name=base,
            repo_id=repo_id,
            revision=revision or "main",
            kind=kind,
            role="custom model",
        )
    elif revision:
        known = replace(known, name=base, revision=revision)
    return replace(known, name=name, onnx_file=onnx_file) if onnx_file else known


def fingerprint(spec: ModelSpec) -> str:
    """Identity of the exact weights behind an index: name, revision and ONNX file.

    Vectors from different fingerprints are not comparable, so an index records the
    fingerprint of the embedder that built it.
    """
    return f"{spec.name}@{spec.revision}#{spec.onnx_file}"

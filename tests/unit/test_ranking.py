"""Unit tests for the final ranking after the reranker: priors and the supporting-chunk cap."""

from __future__ import annotations

from glowfin.api.engine import (
    MAX_NEIGHBOUR_PARTS,
    _apply_prior,
    _keep_exact_match,
    _with_neighbour_parts,
)
from glowfin.ingestion.chunker import IndexChunk
from glowfin.retrieval.router import plan_query


def _chunk(path: str, language: str = "python") -> IndexChunk:
    return IndexChunk(path, path, "function", "", "", "", 1, 2, language, 3, chunk_id=path)


def test_code_questions_keep_most_of_the_context_for_code() -> None:
    docs = [_chunk(f"docs/guide{i}.md", "markdown") for i in range(4)]
    tests = [_chunk(f"tests/test_{i}.py") for i in range(4)]
    code = [_chunk("src/retry.py")]
    # The reranker loves the docs and tests; code scores lowest.
    scored = [(c, 9.0) for c in docs] + [(c, 8.0) for c in tests] + [(c, 1.0) for c in code]
    chosen = _apply_prior(scored, plan_query("how are retries scheduled"), top_k=5)
    assert sum(c.category == "docs" for c in chosen) == 2
    assert sum(c.file_path.startswith("tests/") for c in chosen) == 2
    assert code[0] in chosen


def test_setup_questions_are_not_capped() -> None:
    docs = [_chunk(f"docs/install{i}.md", "markdown") for i in range(4)]
    scored = [(c, 5.0) for c in docs] + [(_chunk("src/cli.py"), 1.0)]
    chosen = _apply_prior(scored, plan_query("how do I install it"), top_k=4)
    assert all(c.category == "docs" for c in chosen)


def test_prior_reorders_close_scores() -> None:
    test_chunk, code_chunk = _chunk("tests/test_retry.py"), _chunk("src/retry.py")
    chosen = _apply_prior(
        [(test_chunk, 2.0), (code_chunk, 1.5)], plan_query("how are retries scheduled"), top_k=2
    )
    assert chosen == [code_chunk, test_chunk]


def test_the_parts_next_to_a_chosen_part_go_to_the_precise_reranker_too() -> None:
    def part(name: str, n: int, total: int) -> IndexChunk:
        chunk = _chunk(f"db.go#{name}{n}", "go")
        chunk.file_path, chunk.symbol_name, chunk.parent = "db.go", name, "DB"
        chunk.part, chunk.part_total = n, total
        return chunk

    setup, loop, end = part("Compact", 0, 3), part("Compact", 1, 3), part("Compact", 2, 3)
    other = _chunk("compact.go", "go")
    head, tail = _with_neighbour_parts([setup, other], [end, other, loop])
    # The part after the chosen one goes along; the head keeps every chunk it had.
    assert head == [setup, other, loop] and tail == [end, other]

    middle = part("Eval", 4, 9)
    neighbours = [part("Eval", n, 9) for n in (0, 3, 5, 6)]
    head, _ = _with_neighbour_parts([middle], neighbours)
    assert head == [middle, neighbours[1], neighbours[2]]
    many = [part(f"F{i}", 0, 2) for i in range(5)]
    head, _ = _with_neighbour_parts(many, [part(f"F{i}", 1, 2) for i in range(5)])
    assert len(head) == len(many) + MAX_NEIGHBOUR_PARTS


def test_the_code_holding_quoted_text_is_kept_after_reranking() -> None:
    plan = plan_query("Where is the handler for /federate?")
    handler, test, routes = _chunk("federate.go"), _chunk("tests/test_web.py"), _chunk("web.go")
    test.body, routes.body = 'get("/federate")', 'router.Get("/federate", h.federation)'
    others = [_chunk(f"other{i}.go") for i in range(3)]
    kept = _keep_exact_match([handler, *others], [handler, *others, test, routes], plan, 4)
    assert kept == [handler, routes, *others[:2]]
    # Nothing changes when the chosen code already holds the text, or the question quotes none.
    assert _keep_exact_match([routes, handler], [routes, handler], plan, 4) == [routes, handler]
    no_text = plan_query("Where is the federation handler?")
    assert _keep_exact_match([handler], [handler, routes], no_text, 4) == [handler]
    # In a longer list, a match below the usual cut moves up and is not listed twice.
    longer = [handler, *others, routes]
    kept = _keep_exact_match(longer, longer, plan, 20, within=4)
    assert kept == [handler, routes, *others]
    assert _keep_exact_match(longer, longer, plan, 20, within=5) == longer


def test_starter_questions_skip_private_and_nested_helpers() -> None:
    from glowfin.api.code import suggestions_from_map
    from glowfin.retrieval.repomap import MapFile, MapSymbol, RepoMap

    repo_map = RepoMap(
        files=[
            MapFile(
                "src/app/tours.py",
                1.0,
                [
                    MapSymbol("_linked.replace", "function", 9, "def replace(m)", 51),
                    MapSymbol("useQuery.update", "function", 12, "const update", 20),
                    MapSymbol("Tour", "class", 20, "class Tour", 7),
                ],
            ),
            MapFile("src/app/cache.py", 0.5, [MapSymbol("_hidden", "function", 3, "", 9)]),
        ]
    )
    titles = [s["title"] for s in suggestions_from_map(repo_map)]
    assert titles == ["How does the `Tour` class work?"]


def test_starter_questions_prefer_the_projects_core_types_over_plumbing() -> None:
    from glowfin.api.code import suggestions_from_map
    from glowfin.retrieval.repomap import MapFile, MapSymbol, RepoMap

    repo_map = RepoMap(
        files=[
            # Everything logs and reads config: central, but not where to start.
            MapFile(
                "src/app/utils/logger.py", 3.0, [MapSymbol("get_logger", "function", 1, "", 90, 8)]
            ),
            MapFile(
                "src/app/internal/streams.py",
                2.0,
                [
                    MapSymbol("Streams.Writer.length", "method", 9, "", 78, 3),  # nested member
                    MapSymbol("Glob.as_ref", "method", 20, "", 60, 4),  # a standard trait
                ],
            ),
            MapFile("src/app/engine.py", 1.0, [MapSymbol("Engine", "class", 5, "", 40, 300)]),
            MapFile("src/app/routing.py", 0.9, [MapSymbol("Router", "class", 3, "", 25, 120)]),
            MapFile("src/app/alias.py", 0.8, [MapSymbol("SeriesRef", "type", 3, "", 200, 1)]),
            MapFile("examples/demo.py", 0.7, [MapSymbol("Demo", "class", 1, "", 50, 80)]),
        ]
    )
    titles = [s["title"] for s in suggestions_from_map(repo_map)]
    assert titles[:2] == ["How does the `Engine` class work?", "How does the `Router` class work?"]
    assert not any("length" in t or "as_ref" in t or "Demo" in t for t in titles)

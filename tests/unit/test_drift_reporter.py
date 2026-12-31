"""Tests for drift report formats and finding fingerprints."""

from __future__ import annotations

from glowfin.drift.findings import DriftFinding, fingerprint
from glowfin.drift.reporter import DriftReporter


def _findings() -> list[DriftFinding]:
    return [
        DriftFinding(
            claim="| `timeout` | `60` |",
            doc_file="docs/config.md",
            doc_line=12,
            status="contradicted",
            score=1.0,
            code_file="src/config.py",
            code_start=40,
            code_end=40,
            code_symbol="Settings",
            code_excerpt="timeout: int = 30",
            reason="The docs say `timeout` is `60`; the code says `30`.",
            kind="value",
            suggestion="30",
            subject="timeout",
        ),
        DriftFinding(
            claim="Run `tool serv`.",
            doc_file="README.md",
            doc_line=7,
            status="stale",
            score=1.0,
            reason="The command `serv` doesn't exist in the code. Did you mean `serve`?",
            kind="reference",
            suggestion="serve",
            subject="serv",
        ),
        DriftFinding("It is fast.", "README.md", 3, "not_found", 0.0),
        DriftFinding("It returns a list.", "README.md", 4, "supported", 1.0, kind="claim"),
    ]


def test_counts_and_problems() -> None:
    report = DriftReporter(_findings(), "demo")
    assert report.counts() == {
        "contradicted": 1,
        "stale": 1,
        "not_found": 1,
        "supported": 1,
        "suppressed": 0,
        "hidden": 0,
        "high": 2,
        "medium": 0,
        "low": 0,
    }
    # Most certain first, then in the order of the docs.
    assert [f.status for f in report.problems] == ["stale", "contradicted"]
    assert report.has_contradictions()


def test_baseline_removes_known_findings() -> None:
    report = DriftReporter(_findings(), "demo")
    known = {f.fingerprint for f in report.problems}
    remaining = report.without(known)
    assert not remaining.has_contradictions()
    assert remaining.counts()["supported"] == 1


def test_suppressed_findings_are_listed_but_not_problems() -> None:
    findings = _findings()
    report = DriftReporter(findings).suppress({findings[1].fingerprint})
    assert [f.status for f in report.problems] == ["contradicted"]
    assert report.counts()["stale"] == 0 and report.counts()["suppressed"] == 1
    assert "`tool serv`" not in report.to_markdown()
    assert "- Dismissed: **1**" in report.to_markdown()
    assert len(report.to_sarif()["runs"][0]["results"]) == 1
    restored = DriftReporter.from_json(report.to_json()).suppress(set())
    assert len(restored.problems) == 2


def test_findings_the_repository_dismissed_stay_dismissed_with_the_reason() -> None:
    findings = _findings()
    fid = findings[0].fingerprint
    report = DriftReporter(findings).suppress(set(), {fid: "Kept on purpose."})
    assert findings[0].suppressed and findings[0].repo_dismissal == "Kept on purpose."
    report.suppress({findings[1].fingerprint})  # a later dismissal in the app
    assert findings[0].suppressed and findings[1].suppressed
    again = DriftReporter.from_json(report.to_json()).suppress(set())
    assert [f.suppressed for f in again.findings[:2]] == [True, False]
    assert again.findings[0].repo_dismissal == "Kept on purpose."


def test_fingerprint_ignores_line_and_spacing_but_not_text() -> None:
    a = DriftFinding("Run  `tool serv`.", "README.md", 7, "stale", 1.0, kind="reference")
    b = DriftFinding("run `tool serv`.", "README.md", 90, "stale", 1.0, kind="reference")
    assert a.fingerprint == b.fingerprint
    assert fingerprint("README.md", "reference", "Run `tool serve`.") != a.fingerprint
    assert fingerprint("docs/a.md", "reference", "Run `tool serv`.") != a.fingerprint


def test_markdown_lists_problems_with_code() -> None:
    text = DriftReporter(_findings(), "demo").to_markdown()
    assert text.startswith("# Documentation drift: demo\n")
    assert "- Contradicted by the code or another page: **1**" in text
    assert "## Stale or contradicted (2)" in text
    assert "- **Fix:** use `serve` instead." in text
    assert "- **Code:** `src/config.py:40` (`Settings`)" in text
    assert "timeout: int = 30" in text
    assert "It is fast." not in text  # only problems are shown in full
    assert f"- **ID:** `{_findings()[0].fingerprint}`" in text
    assert "`[drift.dismissed]`" in text and "/glowfin dismiss <ID> <reason>" in text


def test_markdown_when_clean() -> None:
    text = DriftReporter(_findings()[2:]).to_markdown()
    assert "No stale or contradicted documentation found." in text
    assert "/glowfin dismiss" not in text


def test_broken_links_have_their_own_sarif_rule() -> None:
    link = DriftFinding(
        claim="See [the guide](docs/old.md).",
        doc_file="README.md",
        doc_line=3,
        status="stale",
        score=1.0,
        kind="reference",
        subject="docs/old.md",
        evidence={"mention": "link", "target": "docs/old.md"},
    )
    sarif = DriftReporter([link]).to_sarif()
    (run,) = sarif["runs"]
    assert [r["id"] for r in run["tool"]["driver"]["rules"]] == ["broken-link"]
    assert run["results"][0]["ruleId"] == "broken-link"


def test_sarif_has_rules_locations_and_fingerprints() -> None:
    findings = _findings()
    sarif = DriftReporter(findings).to_sarif("0.2.0")
    assert sarif["version"] == "2.1.0"
    (run,) = sarif["runs"]
    assert run["tool"]["driver"]["version"] == "0.2.0"
    assert {r["id"] for r in run["tool"]["driver"]["rules"]} == {
        "contradicted-value",
        "stale-reference",
    }
    stale, value = run["results"]
    assert value["ruleId"] == "contradicted-value"
    region = value["locations"][0]["physicalLocation"]["region"]
    assert region == {"startLine": 12, "endLine": 12}
    related = value["relatedLocations"][0]["physicalLocation"]
    assert related["artifactLocation"]["uri"] == "src/config.py"
    assert value["partialFingerprints"]["glowfinFindingHash/v1"] == findings[0].fingerprint
    assert "relatedLocations" not in stale


def test_github_annotations_escape_properties_and_data() -> None:
    finding = DriftFinding(
        "a", "docs/a,b:c.md", 5, "stale", 1.0, reason="Line one\nline two 100%", kind="reference"
    )
    out = DriftReporter([finding, *_findings()[2:]]).to_github()
    assert out == (
        "::warning file=docs/a%2Cb%3Ac.md,line=5,title=Stale documentation::"
        "Line one%0Aline two 100%25\n"
    )


def test_github_annotations_are_capped() -> None:
    many = [
        DriftFinding(f"x{n}", "README.md", n, "stale", 1.0, reason="r", kind="reference")
        for n in range(80)
    ]
    assert DriftReporter(many).to_github().count("::warning") == 50
    assert DriftReporter([]).to_github() == ""


def _levels() -> list[DriftFinding]:
    def stale(name: str, confidence: str, **extra: object) -> DriftFinding:
        return DriftFinding(
            f"Call `{name}()`.",
            "README.md",
            len(name),
            "stale",
            1.0,
            reason=f"`{name}` is no longer in the code.",
            kind="reference",
            subject=name,
            confidence=confidence,  # type: ignore[arg-type]
            **extra,  # type: ignore[arg-type]
        )

    return [
        stale(
            "old_helper",
            "high",
            suggestion="new_helper()",
            evidence={"before": [["pkg/cli.py", 5, "def old_helper():"]], "commit": "abc"},
        ),
        stale("maybe_gone", "medium"),
        stale("other_lib_kwarg", "low"),
    ]


def test_confidence_decides_what_is_listed_and_what_fails() -> None:
    report = DriftReporter(_levels(), "demo")
    assert [f.subject for f in report.problems] == ["old_helper", "maybe_gone"]
    assert [f.subject for f in report.hidden] == ["other_lib_kwarg"]
    assert report.counts()["hidden"] == 1 and report.counts()["stale"] == 2
    assert [f.subject for f in report.failing()] == ["old_helper"]
    assert len(report.failing("medium")) == 2 and len(report.failing("low")) == 3
    everything = DriftReporter(_levels(), min_confidence="low")
    assert len(everything.problems) == 3 and not everything.hidden
    strict = DriftReporter(_levels(), min_confidence="high")
    assert [f.subject for f in strict.problems] == ["old_helper"]


def test_markdown_groups_by_confidence_with_evidence() -> None:
    text = DriftReporter(_levels(), "demo").to_markdown()
    assert "## Stale or contradicted (1)" in text
    assert "## Probably stale (please check) (1)" in text
    assert "other_lib_kwarg" not in text
    assert "1 less certain finding not shown (`--min-confidence low` lists them)." in text
    assert "- **Fix:** use `new_helper()` instead." in text
    assert "pkg/cli.py:5: def old_helper():" in text
    assert text.index("old_helper") < text.index("maybe_gone")


def test_skipped_docs_and_notes_are_reported_and_kept() -> None:
    report = DriftReporter(
        _levels(),
        "demo",
        skipped_docs={"translation": 12, "history": 3},
        notes=["This is a shallow clone: removed names can't be traced."],
    )
    text = report.to_markdown()
    assert "> **Note:** This is a shallow clone" in text
    assert "Not checked, since they aren't meant to describe the current code: " in text
    assert "12 translations, 3 changelogs and migration guides." in text
    restored = DriftReporter.from_json(report.to_json())
    assert restored.skipped_docs == report.skipped_docs and restored.notes == report.notes
    assert restored.min_confidence == "medium"
    assert DriftReporter.from_json(report.to_json(), min_confidence="low").hidden == []


def test_sarif_and_annotations_follow_confidence() -> None:
    report = DriftReporter(_levels())
    results = report.to_sarif()["runs"][0]["results"]
    assert [r["level"] for r in results] == ["warning", "note"]
    assert [r["properties"]["confidence"] for r in results] == ["high", "medium"]
    lines = report.to_github().splitlines()
    assert lines[0].startswith("::warning ") and lines[1].startswith("::notice ")


def _agent_finding(confidence: str = "high") -> DriftFinding:
    return DriftFinding(
        claim="Run `make lint`.",
        doc_file="AGENTS.md",
        doc_line=5,
        status="stale",
        score=1.0,
        reason="`make lint` was removed.",
        kind="reference",
        subject="make lint",
        confidence=confidence,  # type: ignore[arg-type]
        doc_role="agent",
    )


def test_agent_instructions_are_listed_first_under_their_own_heading() -> None:
    report = DriftReporter([*_findings(), _agent_finding(), _agent_finding("medium")], "demo")
    text = report.to_markdown()
    assert text.index("## Agent instructions (2)") < text.index("## Stale or contradicted")
    agent_section = text[text.index("## Agent instructions") : text.index("## Stale or")]
    assert "`AGENTS.md:5`" in agent_section and "README.md" not in agent_section
    assert "**Confidence:** medium (please check)" in agent_section
    assert agent_section.count("**Confidence:**") == 1  # a high one needs no label
    assert "`AGENTS.md:5`" not in text[text.index("## Stale or contradicted") :]


def test_a_report_without_agent_findings_has_no_agent_heading() -> None:
    assert "Agent instructions" not in DriftReporter(_findings(), "demo").to_markdown()


def test_github_annotations_name_agent_instructions() -> None:
    out = DriftReporter([_agent_finding()], "demo").to_github()
    assert out.startswith("::warning file=AGENTS.md,line=5,title=Stale agent instructions::")


def test_agent_instructions_are_listed_most_certain_first() -> None:
    report = DriftReporter([_agent_finding("medium"), _agent_finding()], "demo")
    text = report.to_markdown()
    assert text.index("**Confidence:** medium") > text.index("### `AGENTS.md:5`")
    first, second = text.split("### `AGENTS.md:5`")[1:3]
    assert "**Confidence:**" not in first  # the high one comes first, with no label
    assert "**Confidence:** medium" in second

"""Drift reports: Markdown for people, JSON for tools, SARIF for code scanning, GitHub annotations.

Every finding has a confidence (see :mod:`glowfin.drift.references`): reports show ``high`` and
``medium`` ones by default and count the rest, and ``--ci`` fails on ``high`` ones only, so a
gate never blocks a pull request on a guess.

* **Markdown**: the problems (stale references and contradictions) in full, each with the doc
  line, why it is wrong (the commit that removed the name, the lines it was on), the code that
  disagrees and a suggestion; then what wasn't checked (translations, versioned docs...).
* **JSON**: every finding, for the web app, baselines and scripts.
* **SARIF 2.1.0**: for GitHub code scanning (``upload-sarif``) and other tools. Each problem is a
  result on its doc line, with the code location as a related location and a line-independent
  fingerprint, so a finding keeps its identity when lines move.
* **GitHub annotations**: ``::warning file=...,line=...::`` workflow commands that put each problem
  on the pull request's diff (GitHub shows at most 50 per job, so the first 50 are written).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from glowfin.drift.docset import DocRole, role_label
from glowfin.drift.findings import CONFIDENCE_RANK, PROBLEMS, DriftFinding, at_least

_STATUS_ORDER = ("contradicted", "stale", "not_found", "supported")
_STATUS_HEADING = {
    "contradicted": "Contradicted by the code or another page",
    "stale": "Names something that isn't in the code",
    "not_found": "Couldn't be checked",
    "supported": "Supported",
}
_RULES = {
    ("stale", "reference"): ("stale-reference", "Docs name something that isn't in the code"),
    ("stale", "link"): ("broken-link", "Docs link to a page or heading that was moved or removed"),
    ("contradicted", "value"): ("contradicted-value", "Documented value differs from the code"),
    ("contradicted", "page"): ("contradicting-pages", "Two docs pages give different values"),
    ("contradicted", "claim"): ("contradicted-claim", "Docs contradict the code"),
}
_MAX_ANNOTATIONS = 50
_AGENT_HEADING = "Agent instructions"
_AGENT_NOTE = (
    "Coding agents read these files and follow them, so a stale line misleads every agent "
    "working on the project."
)
_LEVEL_HEADING = {
    "high": "Stale or contradicted",
    "medium": "Probably stale (please check)",
    "low": "Possibly stale (low confidence)",
}


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


class DriftReporter:
    """Formats drift findings."""

    def __init__(
        self,
        findings: list[DriftFinding],
        repo_name: str = "",
        *,
        min_confidence: str = "medium",
        skipped_docs: dict[str, int] | None = None,
        notes: list[str] | None = None,
        statements: int | None = None,
    ) -> None:
        self.findings = findings
        self.statements = statements  # documentation statements read (None: not known)
        self.repo_name = repo_name
        self.min_confidence = min_confidence if min_confidence in CONFIDENCE_RANK else "medium"
        self.skipped_docs = dict(skipped_docs or {})  # doc role -> files not checked
        self.notes = list(notes or [])  # how the run went (shallow clone, no git, ...)
        self.usage: dict[str, int] | None = None
        self.notice: str | None = None  # something that went differently (e.g. no LLM)
        # ID -> reason, for the findings the repository dismissed (see suppress)
        self.in_repo: dict[str, str] = {
            f.fingerprint: f.repo_dismissal for f in findings if f.repo_dismissal is not None
        }

    @property
    def problems(self) -> list[DriftFinding]:
        """Stale or contradicted docs at the report's confidence or above: most certain first,
        then in the order of the docs."""
        found = [f for f in self._open() if at_least(f, self.min_confidence)]
        return sorted(
            found, key=lambda f: (-CONFIDENCE_RANK.get(f.confidence, 2), f.doc_file, f.doc_line)
        )

    @property
    def hidden(self) -> list[DriftFinding]:
        """Problems below the report's confidence: listed only with ``--min-confidence low``."""
        return [f for f in self._open() if not at_least(f, self.min_confidence)]

    def failing(self, level: str = "high") -> list[DriftFinding]:
        """The problems a CI gate fails on: those at ``level`` or above."""
        return [f for f in self._open() if at_least(f, level)]

    def _open(self) -> list[DriftFinding]:
        return [f for f in self.findings if f.status in PROBLEMS and not f.suppressed]

    def counts(self) -> dict[str, int]:
        """Findings per status (suppressed ones counted apart, under ``suppressed``; problems
        below the report's confidence under ``hidden`` instead of their status)."""
        counts = dict.fromkeys((*_STATUS_ORDER, "suppressed", "hidden"), 0)
        hidden = {id(f) for f in self.hidden}
        for finding in self.findings:
            if finding.suppressed:
                counts["suppressed"] += 1
            elif id(finding) in hidden:
                counts["hidden"] += 1
            else:
                counts[finding.status] += 1
        for level in CONFIDENCE_RANK:
            counts[level] = sum(1 for f in self._open() if f.confidence == level)
        return counts

    def suppress(
        self, fingerprints: set[str], in_repo: Mapping[str, str] | None = None
    ) -> DriftReporter:
        """Mark the findings a person dismissed (they stay listed, but aren't problems):
        ``fingerprints`` in the app or for one run, ``in_repo`` (ID -> reason) in the
        repository's ``.glowfin.toml``, kept for later calls that don't pass it."""
        if in_repo is not None:
            self.in_repo = dict(in_repo)
        for finding in self.findings:
            finding.repo_dismissal = self.in_repo.get(finding.fingerprint)
            finding.suppressed = (
                finding.fingerprint in fingerprints or finding.repo_dismissal is not None
            )
        return self

    @classmethod
    def from_json(cls, data: dict[str, Any], min_confidence: str | None = None) -> DriftReporter:
        findings = [DriftFinding.from_dict(f) for f in data.get("findings", [])]
        report = cls(
            findings,
            str(data.get("repo", "")),
            min_confidence=min_confidence or str(data.get("min_confidence") or "medium"),
            skipped_docs=data.get("skipped_docs") or {},
            notes=data.get("notes") or [],
            statements=data.get("statements"),
        )
        report.notice = data.get("notice") or None
        return report

    def has_contradictions(self) -> bool:
        """True if the report shows any stale or contradicted statement."""
        return bool(self.problems)

    def without(self, fingerprints: set[str]) -> DriftReporter:
        """The report minus findings already known (a baseline)."""
        kept = [f for f in self.findings if f.fingerprint not in fingerprints]
        report = DriftReporter(
            kept,
            self.repo_name,
            min_confidence=self.min_confidence,
            skipped_docs=self.skipped_docs,
            notes=self.notes,
            statements=self.statements,
        )
        report.usage, report.notice = self.usage, self.notice
        return report

    def to_json(self) -> dict[str, object]:
        data: dict[str, object] = {
            "repo": self.repo_name,
            "counts": self.counts(),
            "has_contradictions": self.has_contradictions(),
            "min_confidence": self.min_confidence,
            "skipped_docs": self.skipped_docs,
            "notes": self.notes,
            "statements": self.statements,
            "findings": [f.to_dict() for f in self.findings],
        }
        if self.notice:
            data["notice"] = self.notice
        return data

    def to_markdown(self) -> str:
        counts = self.counts()
        title = f"# Documentation drift{f': {self.repo_name}' if self.repo_name else ''}"
        lines = [
            title,
            "",
            f"- Contradicted by the code or another page: **{counts['contradicted']}**",
            f"- Names something that isn't in the code: **{counts['stale']}**",
            f"- Supported: **{counts['supported']}**",
            f"- Couldn't be checked: **{counts['not_found']}**",
        ]
        if counts["suppressed"]:
            lines.append(f"- Dismissed: **{counts['suppressed']}**")
        lines.append("")
        if self.notice:
            lines += [f"> **Note:** {self.notice}", ""]
        for note in self.notes:
            lines += [f"> **Note:** {note}", ""]
        if not self.problems:
            lines.append("No stale or contradicted documentation found.")
            lines.append("")
        problems = self.problems
        agent = [f for f in problems if f.doc_role == DocRole.AGENT.value]
        if agent:  # first: every agent that works on the project follows these
            lines += [f"## {_AGENT_HEADING} ({len(agent)})", "", _AGENT_NOTE, ""]
            for finding in agent:
                lines.extend(self._render_finding(finding, show_level=True))
        other = [f for f in problems if f.doc_role != DocRole.AGENT.value]
        for level in ("high", "medium", "low"):
            group = [f for f in other if f.confidence == level]
            if not group:
                continue
            lines += [f"## {_LEVEL_HEADING[level]} ({len(group)})", ""]
            for finding in group:
                lines.extend(self._render_finding(finding))
        if counts["hidden"]:
            lines += [
                f"{_plural(counts['hidden'], 'less certain finding')} not shown "
                "(`--min-confidence low` lists them).",
                "",
            ]
        skipped = self._skipped_line()
        if skipped:
            lines += [skipped, ""]
        if self.problems:
            lines += [
                "To dismiss a finding you have looked at, add its ID to `[drift.dismissed]` in "
                "`.glowfin.toml` with the reason, or, on a pull request the Glowfin Action "
                "checks, comment `/glowfin dismiss <ID> <reason>`.",
                "",
            ]
        return "\n".join(lines).rstrip() + "\n"

    def _skipped_line(self) -> str:
        parts = [
            role_label(role, n)
            for role, n in sorted(self.skipped_docs.items(), key=lambda item: -item[1])
            if n
        ]
        if not parts:
            return ""
        return (
            "Not checked, since they aren't meant to describe the current code: "
            + ", ".join(parts)
            + "."
        )

    @staticmethod
    def _render_finding(finding: DriftFinding, *, show_level: bool = False) -> list[str]:
        block = [f"### `{finding.doc_file}:{finding.doc_line}`", "", f"> {finding.claim}", ""]
        if show_level and finding.confidence != "high":  # not under a heading that says so
            block.append(f"- **Confidence:** {finding.confidence} (please check)")
        if finding.reason:
            block.append(f"- **Why:** {finding.reason}")
        if finding.suggestion and finding.status == "stale":
            block.append(f"- **Fix:** use `{finding.suggestion}` instead.")
        elif finding.suggestion and finding.kind == "value":
            block.append(f"- **Fix:** the code's default is `{finding.suggestion}`.")
        if finding.fix:
            block += ["", "```diff"]
            for edit in finding.fix:
                block += [f"-{edit['before']}", f"+{edit['after']}"]
            block += ["```"]
        evidence = finding.evidence or {}
        before = evidence.get("before") or []
        if before:
            block.append("- **Where it was, before the change:**")
            block += ["", "```"]
            block += [f"{path}:{line}: {text}" for path, line, text in before[:3]]
            block += ["```"]
        if "target_claim" in evidence:
            block.append(f"- **Other page:** `{evidence['target']}:{evidence['target_line']}`")
            block += ["", f"> {evidence['target_claim']}", ""]
        if finding.code_file is not None:
            span = f"{finding.code_start}-{finding.code_end}"
            if finding.code_start == finding.code_end:
                span = str(finding.code_start)
            symbol = f" (`{finding.code_symbol}`)" if finding.code_symbol else ""
            block.append(f"- **Code:** `{finding.code_file}:{span}`{symbol}")
            if finding.code_excerpt:
                block += ["", "```", finding.code_excerpt.strip(), "```"]
        block += [f"- **ID:** `{finding.fingerprint}`", ""]
        return block

    def to_sarif(self, tool_version: str = "") -> dict[str, Any]:
        used = {_rule(f) for f in self.problems}
        rules = [
            {
                "id": rule_id,
                "name": rule_id.replace("-", " ").title().replace(" ", ""),
                "shortDescription": {"text": text},
                "defaultConfiguration": {"level": "warning"},
                "properties": {"precision": "high", "tags": ["documentation"]},
            }
            for (rule_id, text) in sorted(set(_RULES.values()))
            if rule_id in used
        ]
        results = []
        for finding in self.problems:
            result: dict[str, Any] = {
                "ruleId": _rule(finding),
                "level": "warning" if finding.confidence == "high" else "note",
                "message": {"text": f"{finding.reason or 'Documentation drift.'}"},
                "locations": [_location(finding.doc_file, finding.doc_line, finding.doc_line)],
                "partialFingerprints": {"glowfinFindingHash/v1": finding.fingerprint},
                "properties": {"confidence": finding.confidence, "kind": finding.kind},
            }
            if finding.code_file and finding.code_start:
                related = _location(
                    finding.code_file, finding.code_start, finding.code_end or finding.code_start
                )
                related["id"] = 1
                related["message"] = {"text": "The code"}
                result["relatedLocations"] = [related]
            evidence = finding.evidence or {}
            if "target_claim" in evidence:
                line = evidence["target_line"]
                related = _location(evidence["target"], line, line)
                related["id"] = 1
                related["message"] = {"text": "The other page"}
                result["relatedLocations"] = [related]
            results.append(result)
        driver: dict[str, Any] = {"name": "Glowfin", "rules": rules}
        if tool_version:
            driver["version"] = tool_version
        return {
            "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
            "version": "2.1.0",
            "runs": [{"tool": {"driver": driver}, "results": results}],
        }

    def to_github(self) -> str:
        """GitHub Actions workflow commands that annotate each problem on its doc line."""
        lines = []
        for finding in self.problems[:_MAX_ANNOTATIONS]:
            title = "Stale documentation" if finding.status == "stale" else "Documentation drift"
            if finding.doc_role == DocRole.AGENT.value:
                title = "Stale agent instructions"
            message = finding.reason or finding.claim
            if finding.code_file and finding.code_start:
                message += f" (code: {finding.code_file}:{finding.code_start})"
            command = "warning" if finding.confidence == "high" else "notice"
            lines.append(
                f"::{command} file={_escape_property(finding.doc_file)},line={finding.doc_line},"
                f"title={_escape_property(title)}::{_escape_data(message)}"
            )
        return "\n".join(lines) + ("\n" if lines else "")


def _rule(finding: DriftFinding) -> str:
    kind: str = finding.kind
    if (finding.evidence or {}).get("mention") in ("link", "anchor"):
        kind = "link"
    elif "target_claim" in (finding.evidence or {}):
        kind = "page"
    return _RULES.get((finding.status, kind), ("contradicted-claim", ""))[0]


def _location(path: str, start: int, end: int) -> dict[str, Any]:
    return {
        "physicalLocation": {
            "artifactLocation": {"uri": path, "uriBaseId": "%SRCROOT%"},
            "region": {"startLine": start, "endLine": max(start, end)},
        }
    }


def _escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")

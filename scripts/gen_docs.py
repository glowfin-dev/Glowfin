"""Keep the website's reference pages in step with the code.

Writes the parts of the docs that come straight from the code (the CLI reference, the MCP
tools, the supported languages and the local models) between ``<!-- generated:NAME -->`` and
``<!-- /generated -->`` markers, and copies the changelog, security policy and contributing
guide from the repository root. It also checks the hand-written settings and environment
variable tables: every key and variable the code reads must be documented, with its default. It also checks that
``.glowfin.toml.example`` lists the default languages.

    python scripts/gen_docs.py           # update the pages
    python scripts/gen_docs.py --check   # exit 1 when a page is out of date (CI)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "website" / "src" / "content" / "docs" / "docs"
REPO = "https://github.com/glowfin-dev/Glowfin"
REGION_RE = re.compile(
    r"(<!-- generated:(?P<name>[\w-]+) -->\n)(?P<body>.*?)(<!-- /generated -->)", re.S
)
# Rich markup in help texts ("[bold]glowfin ask[/bold]") becomes inline code or plain text.
_MARKUP_RE = re.compile(r"\[(/?)(bold|dim|italic|cyan|green|red|yellow)\]")


# --- generated regions --------------------------------------------------------------------


def _plain(text: str) -> str:
    text = re.sub(r"\[bold\](.+?)\[/bold\]", r"`\1`", text)
    return _MARKUP_RE.sub("", text).strip()


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def _commands(group: Any, prefix: str) -> Iterator[tuple[str, Any]]:
    import click

    ctx = click.Context(group)
    for name in group.list_commands(ctx):
        command = group.get_command(ctx, name)
        if command is None or command.hidden:
            continue
        if hasattr(command, "commands"):
            yield from _commands(command, f"{prefix} {name}")
        else:
            yield f"{prefix} {name}", command


def _param_rows(command: Any) -> list[str]:
    import click

    rows = []
    for param in command.params:
        if param.name == "help" or getattr(param, "hidden", False):
            continue
        if isinstance(param, click.Argument) or param.param_type_name == "argument":
            name = f"`{(param.metavar or param.name).upper()}`"
            if not param.required:
                name += " (optional)"
        else:
            names = sorted(param.opts, key=lambda o: (not o.startswith("--"), o))
            name = ", ".join(f"`{n}`" for n in names)
            if param.secondary_opts:
                name += ", " + ", ".join(f"`{n}`" for n in param.secondary_opts)
        text = _plain(getattr(param, "help", "") or "")
        choices = getattr(getattr(param, "type", None), "choices", None)  # typer 0.29 has no .type
        if choices:
            text += " One of " + ", ".join(f"`{c}`" for c in choices) + "."
        default = param.default
        shown = ""
        if getattr(param, "show_default", True) is not False and default not in (
            None,
            False,
            (),
            [],
        ):
            if not callable(default) and not (
                getattr(param, "is_flag", False) and default is False
            ):
                shown = f"`{default}`" if default is not True else "on"
        rows.append(f"| {name} | {_cell(text)} | {shown} |")
    return rows


def cli_reference() -> str:
    import typer

    from glowfin.cli import app

    root = typer.main.get_command(app)
    panels: dict[str, list[tuple[str, Any]]] = {}
    for path, command in _commands(root, "glowfin"):
        panel = getattr(command, "rich_help_panel", None) or "Setup"
        panels.setdefault(panel, []).append((path, command))
    out: list[str] = ["Every command, generated from `glowfin --help`.", ""]
    globals_ = _param_rows(root)
    if globals_:
        out += ["## Options for every command", "", "| Option | What it does | Default |",
                "|---|---|---|", *globals_, ""]  # fmt: skip
    for panel, commands in panels.items():
        out += [f"## {panel}", ""]
        for path, command in commands:
            out += [f"### `{path}`", ""]
            help_text = _plain(command.help or "")
            paragraphs = [" ".join(p.split()) for p in help_text.split("\n\n") if p.strip()]
            out += [*(p + "\n" for p in paragraphs)]
            usage = " ".join(command.collect_usage_pieces(__import__("click").Context(command)))
            out += ["```sh", f"{path} {usage}".rstrip(), "```", ""]
            rows = _param_rows(command)
            if rows:
                out += [
                    "| Argument or option | What it does | Default |",
                    "|---|---|---|",
                    *rows,
                    "",
                ]
    return "\n".join(out).rstrip() + "\n"


def mcp_tools() -> str:
    from glowfin.mcp.tools import Engine, build

    out: list[str] = []
    for tool in build(Engine()):  # the engine loads nothing until a tool runs
        out += [
            f"### `{tool.name}`",
            "",
            f"**{tool.title}.** " + " ".join(tool.description.split()),
            "",
        ]
        effects = []
        if tool.open_world:
            effects.append("can reach outside your machine, as its description says")
        if not tool.read_only:
            effects.append("changes Glowfin's own data (an index)")
        if effects:
            out += [f"This tool {' and '.join(effects)}.", ""]
        schema = tool.input_schema
        props: dict[str, Any] = schema.get("properties", {})
        required = set(schema.get("required", []))
        if props:
            out += ["| Argument | Type | What it is |", "|---|---|---|"]
            for name, spec in props.items():
                kind = spec.get("type", "")
                if "enum" in spec:
                    kind = " \\| ".join(f"`{v}`" for v in spec["enum"])
                elif kind:
                    kind = f"`{kind}`"
                text = _cell(spec.get("description", ""))
                if "default" in spec:
                    text += f" Default `{json.dumps(spec['default'])}`."
                flag = "" if name in required else " (optional)"
                out.append(f"| `{name}`{flag} | {kind} | {text} |")
            out.append("")
        else:
            out += ["No arguments.", ""]
    return "\n".join(out).rstrip() + "\n"


def languages() -> str:
    from glowfin.ingestion.walker import DOC_EXTENSIONS
    from glowfin.languages import EXTENSION_LANGUAGES

    names = {
        "python": "Python", "go": "Go", "javascript": "JavaScript", "typescript": "TypeScript",
        "rust": "Rust", "c": "C", "cpp": "C++", "java": "Java", "ruby": "Ruby", "php": "PHP",
        "csharp": "C#", "kotlin": "Kotlin", "swift": "Swift", "objc": "Objective-C",
        "bash": "Bash", "ocaml": "OCaml", "sql": "SQL", "dart": "Dart", "perl": "Perl", "julia": "Julia", "lua": "Lua",
        "solidity": "Solidity", "scala": "Scala", "zig": "Zig", "elixir": "Elixir",
        "markdown": "Markdown", "rst": "reStructuredText", "toml": "TOML", "yaml": "YAML",
        "json": "JSON", "ini": "INI",
    }  # fmt: skip

    def table(mapping: dict[str, str], header: str) -> list[str]:
        by_language: dict[str, list[str]] = {}
        for ext, lang in mapping.items():
            by_language.setdefault(lang, []).append(f"`{ext}`")
        rows = [f"| {header} | Config name | File extensions |", "|---|---|---|"]
        rows += [
            f"| {names.get(lang, lang)} | `{lang}` | {', '.join(exts)} |"
            for lang, exts in by_language.items()
        ]
        return rows

    return (
        "\n".join(
            [
                *table(EXTENSION_LANGUAGES, "Language"),
                "",
                "Documentation, configuration and build files:",
                "",
                *table(DOC_EXTENSIONS, "Format"),
            ]
        )
        + "\n"
    )


def models() -> str:
    from glowfin.models.registry import _KNOWN, DEFAULT_MODELS

    def row(spec: Any) -> str:
        link = f"https://huggingface.co/{spec.repo_id}/tree/{spec.revision}"
        return f"| [`{spec.name}`]({link}) | {spec.role} | `{spec.onnx_file}` |"

    defaults = {spec.name for spec in DEFAULT_MODELS}
    out = ["| Model | What Glowfin uses it for | File |", "|---|---|---|"]
    out += [row(spec) for spec in DEFAULT_MODELS]
    others = [spec for name, spec in _KNOWN.items() if name not in defaults]
    if others:
        out += [
            "",
            "Alternatives you can choose by name:",
            "",
            "| Model | What it does | File |",
            "|---|---|---|",
        ]
        out += [row(spec) for spec in others]
    return "\n".join(out) + "\n"


REGIONS: dict[str, Callable[[], str]] = {
    "cli": cli_reference,
    "mcp-tools": mcp_tools,
    "languages": languages,
    "models": models,
}


def fill_regions(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match["name"]
        if name not in REGIONS:
            raise SystemExit(f"unknown generated region {name!r}")
        return f"{match.group(1)}\n{REGIONS[name]()}\n{match.group(4)}"

    return REGION_RE.sub(replace, text)


# --- copies of root files -----------------------------------------------------------------

# Links in the root files that point into the old docs folder, as site paths.
_DOC_LINKS = {
    "docs/quickstart.md": "/docs/getting-started/quickstart/",
    "docs/configuration.md": "/docs/reference/configuration/",
    "docs/drift.md": "/docs/concepts/drift/",
    "docs/mcp.md": "/docs/tutorials/coding-agents/",
    "docs/github-bot.md": "/docs/guides/github-bot/",
    "docs/api-reference.md": "/docs/reference/http-api/",
    "docs/ARCHITECTURE.md": "/docs/project/architecture/",
    "CONTRIBUTING.md": "/docs/project/contributing/",
    "SECURITY.md": "/docs/project/security/",
    "GOVERNANCE.md": "/docs/project/governance/",
    "CHANGELOG.md": "/docs/project/changelog/",
}


def _site_links(text: str) -> str:
    def link(match: re.Match[str]) -> str:
        label, target = match.group(1), match.group(2)
        path, _, anchor = target.partition("#")
        clean = path.removeprefix("./")
        if clean in _DOC_LINKS:
            return f"[{label}]({_DOC_LINKS[clean]}{'#' + anchor if anchor else ''})"
        if re.match(r"^[\w./-]+$", clean) and not clean.startswith(("http", "/", "#", "mailto")):
            kind = "tree" if clean.endswith("/") or "." not in clean.rsplit("/", 1)[-1] else "blob"
            return f"[{label}]({REPO}/{kind}/main/{clean}{'#' + anchor if anchor else ''})"
        return match.group(0)

    return re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, text)


def copied_page(source: str, title: str, description: str, order: int) -> str:
    text = (ROOT / source).read_text(encoding="utf-8")
    text = re.sub(r"\A# .*\n+", "", text)  # the page title comes from the front matter
    front = (
        f"---\ntitle: {title}\ndescription: {description}\n"
        f"sidebar:\n  order: {order}\n"
        f"editUrl: {REPO}/edit/main/{source}\n---\n\n"
        f"<!-- Copied from {source} by scripts/gen_docs.py; edit that file instead. -->\n\n"
    )
    return front + _site_links(text).rstrip() + "\n"


COPIES = {
    "project/changelog.md": ("CHANGELOG.md", "Changelog", "Every change to Glowfin, release by release.", 90),
    "project/security.md": ("SECURITY.md", "Security policy", "Supported versions, how to report a vulnerability, and the threat model.", 80),
    "project/contributing.md": ("CONTRIBUTING.md", "Contributing", "Set up a development checkout, the quality gates, and how changes are reviewed.", 10),
    "project/governance.md": ("GOVERNANCE.md", "Governance", "Who decides what, how decisions are made, and how contributors become reviewers and maintainers.", 12),
}  # fmt: skip


# --- checks of hand-written tables --------------------------------------------------------


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return f'"{value}"'
    if value is None:
        return "none"
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    return str(value)


def check_configuration() -> list[str]:
    """Every settings key appears in its section of the configuration page with its default."""
    from glowfin.config import Config

    page = (DOCS / "reference" / "configuration.md").read_text(encoding="utf-8")
    problems = []
    defaults = Config.model_construct()
    for section in ("index", "retrieval", "generation", "drift", "server", "ui", "links"):
        heading = re.search(rf"^### `\[{section}\]`\n(.*?)(?=^### |^## |\Z)", page, re.S | re.M)
        if heading is None:
            problems.append(f"configuration.md: no section for [{section}]")
            continue
        body = heading.group(1)
        model = getattr(defaults, section)
        for key, value in type(model)().model_dump().items():
            row = re.search(rf"^\| `{key}` \| (.*?) \|", body, re.M)
            if row is None:
                problems.append(f"configuration.md: [{section}] {key} is not documented")
                continue
            if isinstance(value, list) and len(value) > 4:
                continue  # long lists are described in words
            if value is None:
                continue  # "none", "provider default", ...: described in words
            want = _toml_value(value).strip('"')
            have = row.group(1).strip().strip("`").strip('"')
            if have != want:
                problems.append(
                    f"configuration.md: [{section}] {key} default is {want}, the page says {have}"
                )
    return problems


_ENV_RE = re.compile(r"\"((?:GLOWFIN|OLLAMA|GROQ|OPENAI|ANTHROPIC)_[A-Z_]+)\"")


def check_environment() -> list[str]:
    """Every variable the code reads is in the environment variable table."""
    page = (DOCS / "reference" / "environment.md").read_text(encoding="utf-8")
    used: set[str] = set()
    for path in (ROOT / "src" / "glowfin").rglob("*.py"):
        used.update(_ENV_RE.findall(path.read_text(encoding="utf-8")))
    return [
        f"environment.md: {var} is read by the code but not documented"
        for var in sorted(used)
        if f"`{var}`" not in page
    ]


# --- main ---------------------------------------------------------------------------------


def expected() -> dict[Path, str]:
    pages: dict[Path, str] = {}
    for path in sorted(DOCS.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        if "<!-- generated:" in text:
            pages[path] = fill_regions(text)
    for target, (source, title, description, order) in COPIES.items():
        pages[DOCS / target] = copied_page(source, title, description, order)
    return pages


def check_example(path: Path | None = None) -> list[str]:
    """``.glowfin.toml.example`` lists the default languages, in order."""
    from glowfin.config import IndexConfig

    example = path or ROOT / ".glowfin.toml.example"
    try:
        with example.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [f"{example.name}: cannot read example config ({exc})"]
    index = data.get("index")
    languages = index.get("languages") if isinstance(index, dict) else None
    if not isinstance(languages, list) or not all(
        isinstance(language, str) for language in languages
    ):
        return [f"{example.name}: [index] languages must be a list of strings"]
    defaults = IndexConfig().languages
    if languages == defaults:
        return []
    problems: list[str] = []
    missing = [language for language in defaults if language not in languages]
    extra = [language for language in languages if language not in defaults]
    if missing:
        problems.append(f"{example.name}: missing default languages: {', '.join(missing)}")
    if extra:
        problems.append(f"{example.name}: languages that are not defaults: {', '.join(extra)}")
    if not missing and not extra:
        problems.append(
            f"{example.name}: languages are out of order: "
            f"expected {', '.join(defaults)}, found {', '.join(languages)}"
        )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="report stale pages, change nothing")
    args = parser.parse_args(argv)
    stale = []
    for path, text in expected().items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current != text:
            stale.append(path.relative_to(ROOT))
            if not args.check:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
    problems = check_configuration() + check_environment() + check_example()
    for problem in problems:
        print(problem, file=sys.stderr)
    if args.check and stale:
        print("Out of date (run python scripts/gen_docs.py):", file=sys.stderr)
        for path in stale:
            print(f"  {path}", file=sys.stderr)
    elif stale:
        for path in stale:
            print(f"Updated {path}")
    return 1 if problems or (args.check and stale) else 0


if __name__ == "__main__":
    raise SystemExit(main())

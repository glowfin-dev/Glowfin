"""Tests for the zero-token value check (documented defaults vs the code's default bindings)."""

from __future__ import annotations

from pathlib import Path

import pytest

from glowfin.drift.docset import Tree
from glowfin.drift.statements import read_statements
from glowfin.drift.values import ValueIndex, agree, check_values, readings, value_claims

CONFIG_PY = """\
import argparse
import os

from pydantic import BaseModel, Field

DEFAULT_WORKERS = 4


class GenerationConfig(BaseModel):
    max_retries: int = 2
    timeout: float = Field(default=30.0, ge=0)
    model: str = "small"
    budget: int | None = None


class IndexConfig(BaseModel):
    max_retries: int = 5
    cache: list[str] = Field(default_factory=list)


def connect(host, port_number=8080):
    return os.getenv("APP_HOME", "~/.app")


parser = argparse.ArgumentParser()
parser.add_argument("--batch-size", type=int, default=32)
"""

MAIN_GO = """\
package main

import (
\t"flag"
\t"time"
)

type ServerOptions struct {
\t// +kubebuilder:default=60
\tTimeoutSeconds int32 `json:"timeoutSeconds,omitempty"`
}

const DefaultResyncPeriod = 10 * time.Minute

func main() {
\tflag.IntVar(&port, "listen-port", 9090, "port to listen on")
\tcmd.Flags().StringVarP(&ns, "namespace", "n", "default", "namespace")
}
"""

MAKEFILE = "KIND_CLUSTER_NAME ?= kind\n"
SCRIPT = 'IMAGE_TAG="${IMAGE_TAG:-latest}"\n'


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("values")
    files = {
        "pkg/config.py": CONFIG_PY,
        "cmd/server/main.go": MAIN_GO,
        "Makefile": MAKEFILE,
        "hack/build.sh": SCRIPT,
        "tests/test_config.py": "class GenerationConfig:\n    max_retries = 99\n",
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def _verdicts(root: Path, doc: str, doc_file: str = "docs/config.md") -> list[tuple]:
    claims = value_claims(read_statements(doc_file, doc))
    tree = Tree.of([p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()])
    index = ValueIndex.build(root, tree, claims)
    return [
        (v.claim.key, v.claim.value, v.supported, v.evidence.value)
        for v in check_values(claims, index)
    ]


@pytest.mark.parametrize(
    ("documented", "code", "same"),
    [
        ("30", "30.0", True),
        ("30s", "30", True),
        ("1m", "60", True),
        ("10m", "10m", True),
        ("500ms", "0.5", True),
        ("512MB", "512", True),
        ("1Gi", "1073741824", True),
        ("3,000", "3000", True),
        ("true", "True", True),
        ("enabled", "true", True),
        ("null", "None", True),
        ("~/.app/", "~/.app", True),
        ("IfNotPresent", "ifnotpresent", True),
        ("30", "31", False),
        ("small", "large", False),
        ("5 minutes", "300", True),
        ("10 MB", "10485760", True),
        ("2 hours", "7200", True),
        ("30 seconds", "30000", True),
        ("30s", "30m", False),
        ("5m", "5h", False),
        ("10MB", "10GB", False),
        ("30s", "30000ms", True),
        ("1024KB", "1MiB", True),
        ("10,000 ms", "10s", True),
        ("10,000ms", "10s", True),
        ("10 megabytes", "10MB", True),
        ("2 TB", "2048GB", True),
        ("1 TiB", "1024GiB", True),
        ("2 weeks", "14 days", True),
    ],
)
def test_readings_compare_units_and_spellings(documented: str, code: str, same: bool) -> None:
    assert agree(documented, code) is same


def test_prose_captures_following_unit_words() -> None:
    doc = (
        "`cache_ttl` defaults to 5 minutes.\n"
        "`max_upload` defaults to 10 MB.\n"
        "`session_life` defaults to 2 hours.\n"
        "`poll_delay` defaults to 30 seconds.\n"
    )
    claims = {(c.key, c.value) for c in value_claims(read_statements("docs/config.md", doc))}
    assert ("cache_ttl", "5 minutes") in claims
    assert ("max_upload", "10 MB") in claims
    assert ("session_life", "2 hours") in claims
    assert ("poll_delay", "30 seconds") in claims


def test_prose_unit_word_matches_bare_code_default(tmp_path: Path) -> None:
    (tmp_path / "settings.py").write_text(
        "class Settings:\n    cache_ttl: int = 300\n    max_upload: int = 10485760\n"
    )
    verdicts = _verdicts(
        tmp_path,
        "`cache_ttl` defaults to 5 minutes. `max_upload` defaults to 10 MB.",
    )
    assert ("cache_ttl", "5 minutes", True, "300") in verdicts
    assert ("max_upload", "10 MB", True, "10485760") in verdicts


def test_comma_unit_and_name_suffix_units(tmp_path: Path) -> None:
    (tmp_path / "settings.py").write_text(
        "class Settings:\n"
        "    ttl_minutes: int = 60\n"
        "    request_timeout_ms: int = 10000\n"
        "    max_cache_mb: int = 10\n"
    )
    doc = (
        "`ttl_minutes` defaults to 1 hour. "
        "`request_timeout_ms` defaults to 10,000 ms. "
        "`max_cache_mb` defaults to 10 megabytes."
    )
    verdicts = _verdicts(tmp_path, doc)
    assert ("ttl_minutes", "1 hour", True, "60") in verdicts
    assert ("request_timeout_ms", "10,000 ms", True, "10000") in verdicts
    assert ("max_cache_mb", "10 megabytes", True, "10") in verdicts


def test_readings_of_a_duration() -> None:
    assert {"90", "90000", "90s"} <= readings("1m30s")


def test_table_with_default_column(repo: Path) -> None:
    doc = """\
## `[generation]`

| Key | Default | Purpose |
|---|---|---|
| `max_retries` | `3` | Retries. |
| `model` | `small` | Model. |
| `timeout` | 30 | Seconds. |
"""
    assert sorted(_verdicts(repo, doc)) == [
        ("max_retries", "3", False, "2"),
        ("model", "small", True, "small"),
        ("timeout", "30", True, "30.0"),
    ]


def test_value_column_is_not_a_default(repo: Path) -> None:
    doc = """\
| Variable | Value | Why |
|---|---|---|
| `max_retries` | `7` | An example. |
"""
    assert _verdicts(repo, doc) == []


def test_prose_forms(repo: Path) -> None:
    doc = """\
# Generation

Set `max_retries` (default 4) to retry. The `--batch-size` flag defaults to `32`.
`KIND_CLUSTER_NAME` is `kueue` by default. `IMAGE_TAG`, default `latest`.
"""
    assert sorted(_verdicts(repo, doc)) == [
        ("IMAGE_TAG", "latest", True, "latest"),
        ("KIND_CLUSTER_NAME", "kueue", False, "kind"),
        ("batch-size", "32", True, "32"),
        ("max_retries", "4", False, "2"),
    ]


def test_numbers_with_grouped_thousands(repo: Path) -> None:
    doc = "Requests use `port_number` (default 8,080), then `--batch-size`, defaults to 3,200, …\n"
    assert sorted(_verdicts(repo, doc)) == [
        ("batch-size", "3,200", False, "32"),
        ("port_number", "8,080", True, "8080"),
    ]


def test_prose_needs_the_default_next_to_the_name(repo: Path) -> None:
    doc = "Each request consumes `max_retries` units of this quota (default 1 when omitted).\n"
    assert _verdicts(repo, doc) == []


def test_go_flags_markers_and_constants(repo: Path) -> None:
    doc = """\
## Server options

| Flag | Default | Description |
|---|---|---|
| `--listen-port` | `8080` | Port. |
| `-n`, `--namespace` | `default` | Namespace. |
| `timeoutSeconds` | `60` | Timeout. |
| `resyncPeriod` | `5m` | Resync. |
"""
    assert sorted(_verdicts(repo, doc)) == [
        ("listen-port", "8080", False, "9090"),
        ("namespace", "default", True, "default"),
        ("resyncPeriod", "5m", False, "10m"),
        ("timeoutSeconds", "60", True, "60"),
    ]


def test_ambiguous_bindings_are_left_alone(repo: Path) -> None:
    # Two classes set max_retries (2 and 5) and no heading says which one is meant.
    assert _verdicts(repo, "`max_retries` defaults to 9.\n") == []


def test_heading_picks_the_class(repo: Path) -> None:
    doc = "## Index settings\n\n`max_retries` defaults to 9.\n"
    assert _verdicts(repo, doc) == [("max_retries", "9", False, "5")]


@pytest.mark.parametrize(
    ("rel", "text"),
    [
        ("scripts/py2.py", "MAX_RETRIES = 5 / print 'max_retries'\n"),
        ("scripts/template.py", "from {{ cookiecutter.package }} import x\nmax_retries = 5\n"),
        ("scripts/broken.py", "max_retries = (\n"),
    ],
)
def test_unparseable_python_files_are_skipped(tmp_path: Path, rel: str, text: str) -> None:
    for name, content in {"pkg/config.py": CONFIG_PY, rel: text}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(content)
    doc = "## Generation\n\n`max_retries` defaults to 9.\n"
    assert _verdicts(tmp_path, doc) == [("max_retries", "9", False, "2")]


def test_unset_sentinels_never_contradict(repo: Path) -> None:
    # budget = None means "computed elsewhere": a documented number can't be checked.
    assert _verdicts(repo, "## Generation\n\n`budget` defaults to 1000.\n") == []


def test_one_word_names_need_a_heading(repo: Path) -> None:
    assert _verdicts(repo, "`timeout` defaults to 45.\n") == []
    assert _verdicts(repo, "## Generation\n\n`timeout` defaults to 45.\n") == [
        ("timeout", "45", False, "30.0")
    ]


def test_tests_are_not_bindings(repo: Path) -> None:
    doc = "## Generation\n\n`max_retries` defaults to 99.\n"
    assert _verdicts(repo, doc) == [("max_retries", "99", False, "2")]


def test_config_block_line_needs_a_default_comment(repo: Path) -> None:
    doc = """\
## Generation

```toml
max_retries = 3  # default
model = "large"
```
"""
    assert _verdicts(repo, doc) == [("max_retries", "3", False, "2")]


@pytest.mark.parametrize(
    ("line", "claimed"),
    [
        ("max_retries = 10  # default: 2", "2"),
        ("max_retries: 7  # the default is 2.", "2"),
        ("max_retries = 10  # retries per request (default 2)", "2"),
        ("max_retries = 10  # defaults to `2`, raise it on slow networks", "2"),
        ('model = "large"  # default: "small"', "small"),
        ("model = large  # default: small", "small"),
        ("port_number = 80  # default: 8,080", "8,080"),
        ("timeout = 300  # default: 30 seconds", "30 seconds"),
        ("timeout = 300  # default 0.5 minutes, per request", "0.5 minutes"),
        ("max_retries = 2  # the default", "2"),
        ("max_retries = 2  # default for local runs", "2"),
    ],
)
def test_config_comment_that_gives_the_default(repo: Path, line: str, claimed: str) -> None:
    doc = f"## Generation\n\n```toml\n{line}\n```\n"
    key = line.split()[0].rstrip(":")
    assert [v[:3] for v in _verdicts(repo, doc)] == [(key, claimed, True)]


def test_config_comment_with_a_stale_default(repo: Path) -> None:
    doc = "## Generation\n\n```toml\nmax_retries = 10  # default: 3\n```\n"
    assert _verdicts(repo, doc) == [("max_retries", "3", False, "2")]


def test_config_comment_that_describes_the_default_is_no_claim(repo: Path) -> None:
    doc = '## Generation\n\n```toml\nmodel = "large"  # default: see the model list\n```\n'
    assert _verdicts(repo, doc) == []


@pytest.mark.parametrize(
    "sentence",
    [
        "Since 2.0 `max_retries` no longer defaults to 3.",
        "Before 2.0, `max_retries` defaults to 3.",
        "`max_retries` does not default to 3.",
        "`max_retries` never defaults to 3.",
    ],
)
def test_old_and_denied_defaults_are_no_claims(repo: Path, sentence: str) -> None:
    assert _verdicts(repo, f"# Generation\n\n{sentence}\n") == []


def test_a_new_default_given_instead_of_the_old_one_is_checked(repo: Path) -> None:
    doc = "# Generation\n\n`max_retries` defaults to 4 instead of 3.\n"
    assert _verdicts(repo, doc) == [("max_retries", "4", False, "2")]


def test_a_table_row_that_mentions_the_past_is_checked(repo: Path) -> None:
    doc = """\
## Generation

| Setting | Default | Description |
|---|---|---|
| `max_retries` | `3` | Attempts per request. Replaces the deprecated `retries`. |
"""
    assert _verdicts(repo, doc) == [("max_retries", "3", False, "2")]


def test_helm_values_and_release_managed_keys(tmp_path: Path) -> None:
    chart = tmp_path / "charts/app"
    chart.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("name: app\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text(
        "app:\n  image:\n    tag: main\n  replicas: 2\n  queue:\n    name: default\n"
    )
    doc = """\
| Key | Type | Default | Description |
|---|---|---|---|
| `image.tag` | string | `null` | Image tag. |
| `replicas` | int | `3` | Replicas. |
| `queue.name` | string | `default` | Queue. |
"""
    assert sorted(_verdicts(tmp_path, doc, "charts/app/README.md")) == [
        ("queue.name", "default", True, "default"),
        ("replicas", "3", False, "2"),
    ]


def test_helm_removed_key(tmp_path: Path) -> None:
    chart = tmp_path / "charts/app"
    chart.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("name: app\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text("app:\n  replicas: 2\n")
    doc = """\
| Key | Type | Default | Description |
|---|---|---|---|
| `replicas` | int | `2` | Replicas. |
| `oldSetting` | bool | `false` | Removed key. |
"""
    assert sorted(_verdicts(tmp_path, doc, "charts/app/README.md")) == [
        ("oldSetting", "false", False, "<missing>"),
        ("replicas", "2", True, "2"),
    ]


def test_helm_nested_lists_and_empty_containers(tmp_path: Path) -> None:
    chart = tmp_path / "charts/app"
    chart.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("name: app\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text(
        "global:\n  labels: {}\n  env: []\n  args:\n    - --verbose\n"
    )
    doc = """\
| Key | Type | Default | Description |
|---|---|---|---|
| global.labels | object | `{}` | Labels. |
| global.env | list | `[]` | Env vars. |
| global.args | list | `["--verbose"]` | Args. |
| global.removedNested.key | string | `"foo"` | Gone. |
"""
    assert sorted(_verdicts(tmp_path, doc, "charts/app/README.md")) == [
        ("global.env", "[]", True, "[]"),
        ("global.removedNested.key", "foo", False, "<missing>"),
    ]


def test_helm_quoted_vs_unquoted_defaults(tmp_path: Path) -> None:
    chart = tmp_path / "charts/app"
    chart.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("name: app\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text('app:\n  mode: "fast"\n  retries: 3\n  enabled: true\n')
    doc = """\
| Key | Type | Default | Description |
|---|---|---|---|
| app.mode | string | `"fast"` | Quoted string. |
| app.retries | int | 3 | Unquoted int. |
| app.enabled | bool | true | Unquoted bool. |
"""
    assert sorted(_verdicts(tmp_path, doc, "charts/app/README.md")) == [
        ("app.enabled", "true", True, "true"),
        ("app.mode", "fast", True, "fast"),
        ("app.retries", "3", True, "3"),
    ]


def _bindings(rel: str, text: str) -> list[tuple[str, str, str]]:
    from glowfin.drift.values import _scanner

    scanner = _scanner(rel)
    assert scanner is not None
    return sorted((b.name, b.value, b.kind) for b in scanner(rel, text))


def test_go_kingpin_chains_and_urfave_flags() -> None:
    text = """\
package main

func flags(a *kingpin.Application) {
\ta.Flag("config.file", "Configuration file path.").
\t\tDefault("prometheus.yml").StringVar(&cfg.configFile)
\tserverOnlyFlag(a, "web.max-limit", "Upper bound on the \\"limit\\" parameter.").
\t\tHidden().Default("10000").IntVar(&cfg.limit)
}

var app = &cli.App{Flags: []cli.Flag{
\t&cli.IntFlag{Name: "port", Usage: "listen port", Value: 8080},
}}
"""
    assert _bindings("cmd/main.go", text) == [
        ("config.file", "prometheus.yml", "flag"),
        ("port", "8080", "flag"),
        ("web.max-limit", "10000", "flag"),
    ]


def test_go_defaults_inside_env_helpers_and_named_constants(tmp_path: Path) -> None:
    files = {
        "cmd/server/main.go": (
            "package main\n\nfunc init() {\n"
            '\tcmd.Flags().BoolVar(&insecure, "insecure", env.ParseBoolFromEnv("APP_INSECURE", '
            'false), "Run without TLS")\n'
            '\tcmd.Flags().StringVar(&v, "tls-max-version", env.StringFromEnv("APP_TLS_MAX", '
            'tlsutil.DefaultMaxVersion), "Max TLS")\n'
            '\tcmd.Flags().IntVar(&n, "workers", defaultWorkers, "Workers")\n}\n'
        ),
        "cmd/server/defaults.go": "package main\n\nconst defaultWorkers = 4\n",
        "pkg/tlsutil/tls.go": 'package tlsutil\n\nconst (\n\tDefaultMaxVersion = "1.3"\n)\n',
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    doc = """\
| Flag | Default |
|---|---|
| `--insecure` | `false` |
| `--tls-max-version` | `1.2` |
| `--workers` | `4` |
"""
    assert sorted(_verdicts(tmp_path, doc)) == [
        ("insecure", "false", True, "false"),
        ("tls-max-version", "1.2", False, "1.3"),
        ("workers", "4", True, "4"),
    ]


def test_rust_default_impl_and_ruby_env() -> None:
    rust = """\
impl Default for BuildConfig {
    fn default() -> BuildConfig {
        BuildConfig {
            build_dir: PathBuf::from("book"),
            create_missing: true,
            extra: Extra { depth: 3 },
            use_default_preprocessors: true,
        }
    }
}
"""
    assert _bindings("src/config.rs", rust) == [
        ("build_dir", "book", "field"),
        ("create_missing", "true", "field"),
        ("use_default_preprocessors", "true", "field"),
    ]
    ruby = 'ENV["JEKYLL_ENV"] || "development"\nENV.fetch("PORT", 4000)\n'
    assert _bindings("lib/env.rb", ruby) == [
        ("JEKYLL_ENV", "development", "env"),
        ("PORT", "4000", "env"),
    ]


def test_a_definition_bullet_default_belongs_to_its_term(repo: Path) -> None:
    doc = "- `IMAGE_TAG`: tag for the `max_retries` image (default: `latest`)\n"
    assert _verdicts(repo, doc) == [("IMAGE_TAG", "latest", True, "latest")]


SERVE_CLI = """\
import typer

app = typer.Typer()


@app.command()
def serve(port: int = typer.Option(8000, "--port", "-p")) -> None:
    \"\"\"Start the dashboard.\"\"\"


@app.command()
def proxy(port: int = typer.Option(9000, "--port")) -> None:
    \"\"\"Forward requests.\"\"\"
"""


def test_a_served_url_is_the_commands_port_default(tmp_path: Path) -> None:
    from glowfin.drift.project import Project
    from glowfin.drift.values import served_port_claims

    files = {
        "pyproject.toml": '[project]\nname = "jobs"\n\n[project.scripts]\njobs = "jobs.cli:app"\n',
        "jobs/cli.py": SERVE_CLI,
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    tree = Tree.of(list(files))
    project = Project.read(tmp_path, tree)
    doc = (
        "Run `jobs serve` and open http://localhost:8000 in a browser.\n\n"
        "Run `jobs serve`, then open http://localhost:8080.\n\n"
        "Run `jobs serve --port 8080` and open http://localhost:8080.\n\n"
        "Run `jobs status` and open http://localhost:3000.\n\n"
        "Start Grafana and open http://localhost:3000.\n"
    )
    claims = served_port_claims(read_statements("README.md", doc), project)
    assert [(c.command, c.value) for c in claims] == [
        ("serve", "8000"), ("serve", "8080"), ("status", "3000")
    ]  # fmt: skip
    verdicts = check_values(claims, ValueIndex.build(tmp_path, tree, claims))
    # `status` has no --port of its own, and the project has two: nothing to compare with.
    assert [(v.claim.value, v.supported, v.evidence.value, v.confidence) for v in verdicts] == [
        ("8000", True, "8000", "high"),
        ("8080", False, "8000", "high"),
    ]


def test_python_file_with_utf8_bom_is_read(tmp_path: Path) -> None:
    path = tmp_path / "pkg/config.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\ufeff" + CONFIG_PY, encoding="utf-8")
    doc = "## Generation\n\n`max_retries` defaults to 9.\n"
    assert _verdicts(tmp_path, doc) == [("max_retries", "9", False, "2")]


def test_form_feed_inside_a_line_does_not_shift_bindings(tmp_path: Path) -> None:
    from glowfin.drift.values import _python

    bindings = list(_python("config.py", "# before\x0cstill line one\nDEFAULT_TIMEOUT = 42\n"))
    binding = next(b for b in bindings if b.name == "DEFAULT_TIMEOUT")
    assert binding.line == 2


def test_helm_missing_key_message_and_empty_fix() -> None:
    from glowfin.drift.runner import _value_reason
    from glowfin.drift.statements import Statement
    from glowfin.drift.values import Binding, ValueClaim, ValueVerdict

    stmt = Statement(
        doc_file="charts/app/README.md",
        line=10,
        text="| old.key | `1` |",
        context="",
        columns=("old.key", "`1`"),
    )
    claim = ValueClaim(stmt, "old.key", "1", "table")
    binding = Binding(
        "key", "charts/app/values.yaml", 1, "", "<missing>", "values", "app", ("old", "key")
    )
    verdict = ValueVerdict(claim, False, binding, "high", 0)
    message = _value_reason(verdict, claim.key)
    assert "not in values.yaml" in message
    assert "<missing>" not in message


def test_helm_skips_commented_block_and_empty_object(tmp_path: Path) -> None:
    from glowfin.drift.docset import Tree
    from glowfin.drift.statements import Statement
    from glowfin.drift.values import ValueClaim, ValueIndex, check_values

    chart = tmp_path / "charts" / "app"
    chart.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("name: app\nversion: 1.0.0\n", encoding="utf-8")
    (chart / "values.yaml").write_text(
        "# lifecycle:\n#   postStartCommand: []\nconfig: {}\n", encoding="utf-8"
    )
    tree = Tree(files=("charts/app/Chart.yaml", "charts/app/values.yaml"))
    claims = [
        ValueClaim(
            Statement(
                doc_file="charts/app/README.md",
                line=1,
                text="",
                context="columns: Key, Default",
                columns=("lifecycle.postStartCommand", "[]"),
            ),
            "lifecycle.postStartCommand",
            "[]",
            "table",
        ),
        ValueClaim(
            Statement(
                doc_file="charts/app/README.md",
                line=2,
                text="",
                context="columns: Key, Default",
                columns=("config.foo", "bar"),
            ),
            "config.foo",
            "bar",
            "table",
        ),
    ]
    index = ValueIndex.build(tmp_path, tree, claims)
    assert check_values(claims, index) == []


def test_helm_subchart_readme_and_requirements_yaml(tmp_path: Path) -> None:
    from glowfin.drift.docset import Tree
    from glowfin.drift.statements import Statement
    from glowfin.drift.values import ValueClaim, ValueIndex, check_values

    parent = tmp_path / "charts" / "parent"
    sub = parent / "charts" / "sub"
    sub.mkdir(parents=True)
    (parent / "Chart.yaml").write_text("name: parent\n", encoding="utf-8")
    (parent / "requirements.yaml").write_text(
        "dependencies:\n  - name: mariadb\n", encoding="utf-8"
    )
    (parent / "values.yaml").write_text("replicaCount: 1\n", encoding="utf-8")
    (sub / "Chart.yaml").write_text("name: sub\n", encoding="utf-8")
    (sub / "values.yaml").write_text("subKey: true\n", encoding="utf-8")
    tree = Tree(
        files=(
            "charts/parent/Chart.yaml",
            "charts/parent/requirements.yaml",
            "charts/parent/values.yaml",
            "charts/parent/charts/sub/Chart.yaml",
            "charts/parent/charts/sub/values.yaml",
        )
    )
    claims = [
        ValueClaim(
            Statement(
                doc_file="charts/parent/README.md",
                line=1,
                text="",
                context="columns: Key, Default",
                columns=("mariadb.auth.rootPassword", "x"),
            ),
            "mariadb.auth.rootPassword",
            "x",
            "table",
        ),
        ValueClaim(
            Statement(
                doc_file="charts/parent/charts/sub/README.md",
                line=1,
                text="",
                context="columns: Key, Default",
                columns=("subKey", "false"),
            ),
            "subKey",
            "false",
            "table",
        ),
    ]
    index = ValueIndex.build(tmp_path, tree, claims)
    verdicts = check_values(claims, index)
    assert len(verdicts) == 1
    assert verdicts[0].evidence.file == "charts/parent/charts/sub/values.yaml"


def test_helm_unreadable_values_and_invalid_app_version(tmp_path: Path) -> None:
    from glowfin.drift.docset import Tree
    from glowfin.drift.statements import Statement
    from glowfin.drift.values import ValueClaim, ValueIndex, check_values

    chart = tmp_path / "charts" / "app"
    chart.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("name: app\nappVersion: 2024-02-30\n", encoding="utf-8")
    (chart / "values.yaml").write_text(":\n  - [unclosed\n", encoding="utf-8")
    tree = Tree(files=("charts/app/Chart.yaml", "charts/app/values.yaml"))
    claims = [
        ValueClaim(
            Statement(
                doc_file="charts/app/README.md",
                line=1,
                text="",
                context="columns: Key, Default",
                columns=("foo.bar", "1"),
            ),
            "foo.bar",
            "1",
            "table",
        )
    ]
    index = ValueIndex.build(tmp_path, tree, claims)
    assert check_values(claims, index) == []


def test_helm_commented_key_at_left_margin_after_another_key(tmp_path: Path) -> None:
    chart = tmp_path / "charts" / "app"
    chart.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("name: app\nversion: 0.1.0\n", encoding="utf-8")
    (chart / "values.yaml").write_text(
        "replicaCount: 1\n# logLevel: info\n",
        encoding="utf-8",
    )
    readme = "| Key | Default |\n| --- | --- |\n| logLevel | info |\n"
    statements = read_statements("charts/app/README.md", readme)
    claims = value_claims(statements)
    tree = Tree.of(["charts/app/Chart.yaml", "charts/app/values.yaml", "charts/app/README.md"])
    index = ValueIndex.build(tmp_path, tree, claims)
    assert check_values(claims, index) == []


def test_helm_template_parent_prefix_matches_nested_key(tmp_path: Path) -> None:
    chart = tmp_path / "charts" / "app"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("name: app\nversion: 0.1.0\n", encoding="utf-8")
    (chart / "values.yaml").write_text("replicaCount: 1\n", encoding="utf-8")
    (chart / "templates" / "deploy.yaml").write_text(
        "{{ toYaml .Values.podSecurity }}\n",
        encoding="utf-8",
    )
    readme = "| Key | Default |\n| --- | --- |\n| podSecurity.runAsUser | 1000 |\n"
    statements = read_statements("charts/app/README.md", readme)
    claims = value_claims(statements)
    tree = Tree.of(
        [
            "charts/app/Chart.yaml",
            "charts/app/values.yaml",
            "charts/app/templates/deploy.yaml",
            "charts/app/README.md",
        ]
    )
    index = ValueIndex.build(tmp_path, tree, claims)
    assert check_values(claims, index) == []


def test_table_unbackticked_key_requires_key_or_parameter_header() -> None:
    readme = (
        "| Setting | Default |\n"
        "| --- | --- |\n"
        "| Notifications | true |\n"
        "\n"
        "| Parameter | Default |\n"
        "| --- | --- |\n"
        "| replicaCount | 1 |\n"
    )
    claims = value_claims(read_statements("README.md", readme))
    assert [c.key for c in claims] == ["replicaCount"]

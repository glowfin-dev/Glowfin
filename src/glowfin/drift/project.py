"""What a repository owns: its programs, Make targets, package scripts and naming prefix.

A flag or subcommand in the docs is only checked when it belongs to one of the project's own
programs (``kueuectl --flag``), never another tool's (``kubectl --namespace``). The programs are
read from the build files of every common ecosystem:

* Python: ``[project.scripts]`` / Poetry scripts in ``pyproject.toml``, ``console_scripts`` in
  ``setup.cfg`` / ``setup.py``, and packages with a ``__main__.py`` (``python -m pkg``);
* JavaScript: ``bin`` in every ``package.json``;
* Rust: ``[[bin]]`` and binary packages in every ``Cargo.toml``;
* Go: ``main`` packages under ``cmd/<name>/`` (and kubectl/git plugins named ``kubectl-x``);
* C and C++: ``add_executable`` (CMake), ``bin_PROGRAMS`` (Automake), ``executable`` (Meson);
* Ruby and others: executables in a top-level ``exe/`` or ``bin/``.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from glowfin.drift.docset import Tree
from glowfin.utils.files import repo_file
from glowfin.utils.logger import get_logger

logger = get_logger("drift.project")

_SKIP_DIRS = re.compile(
    r"(^|/)(node_modules|vendor|third_party|testdata|fixtures?|tests?|examples?|e2e|"
    r"\.github|docs?|site)/"
)
_MAKE_TARGET_RE = re.compile(
    r"^([A-Za-z0-9_./%${}()-]+(?:\s+[A-Za-z0-9_./%${}()-]+)*)\s*::?(?!=)", re.M
)
_MAKEFILE_NAMES = ("Makefile", "makefile", "GNUmakefile")


def _dune_programs(text: str) -> set[str]:
    programs: set[str] = set()
    stack: list[list[str]] = []
    for token in re.findall(r';[^\n]*|"(?:\\.|[^"\\])*"|[()]|[^\s();]+', text):
        if token.startswith(";"):
            continue
        if token == "(":
            stack.append([])
        elif token == ")":
            if len(stack) == 2 and stack[0][:1] in (["executable"], ["executables"]):
                field = stack[-1]
                if field[:1] in (["public_name"], ["public_names"]):
                    names = (n.removeprefix('"').removesuffix('"') for n in field[1:])
                    programs.update(n for n in names if re.fullmatch(r"[A-Za-z][\w.-]*", n))
            if stack:
                stack.pop()
        elif stack:
            stack[-1].append(token)
    return programs


@dataclass
class Project:
    programs: set[str] = field(default_factory=set)  # names typed at a shell prompt
    modules: set[str] = field(default_factory=set)  # python -m <module>
    make_targets: set[str] = field(default_factory=set)
    make_patterns: list[re.Pattern[str]] = field(default_factory=list)
    has_makefile: bool = False
    scripts: set[str] = field(default_factory=set)  # package.json scripts
    has_package_json: bool = False
    prefixes: set[str] = field(default_factory=set)  # env var prefixes: KUEUE, GLOWFIN

    @classmethod
    def read(cls, root: Path, tree: Tree) -> Project:
        project = cls()
        for rel in sorted(tree.files):
            name = PurePosixPath(rel).name
            if _SKIP_DIRS.search("/" + rel) and name not in _MAKEFILE_NAMES:
                continue
            try:
                if name == "pyproject.toml":
                    project._pyproject(repo_file(root, rel))
                elif name == "setup.cfg":
                    project._setup_cfg(repo_file(root, rel))
                elif name == "setup.py":
                    project._setup_py(repo_file(root, rel))
                elif name == "package.json":
                    project._package_json(repo_file(root, rel))
                elif name == "Cargo.toml":
                    project._cargo(repo_file(root, rel))
                elif name == "CMakeLists.txt":
                    text = repo_file(root, rel).read_text(encoding="utf-8", errors="replace")
                    project.programs.update(
                        re.findall(r"add_executable\(\s*([A-Za-z][\w-]*)", text)
                    )
                elif name == "Makefile.am":
                    text = repo_file(root, rel).read_text(encoding="utf-8", errors="replace")
                    for line in re.findall(r"^\s*bin_PROGRAMS\s*\+?=\s*(.+)$", text, re.M):
                        project.programs.update(
                            w for w in line.split() if re.match(r"^[A-Za-z][\w-]*$", w)
                        )
                elif name == "meson.build":
                    text = repo_file(root, rel).read_text(encoding="utf-8", errors="replace")
                    project.programs.update(
                        re.findall(r"executable\(\s*['\"]([A-Za-z][\w-]*)['\"]", text)
                    )
                elif name == "dune":
                    text = repo_file(root, rel).read_text(encoding="utf-8", errors="replace")
                    project.programs.update(_dune_programs(text))
                elif name in _MAKEFILE_NAMES or name.endswith(".mk"):
                    if not _SKIP_DIRS.search("/" + rel) or name in _MAKEFILE_NAMES:
                        project._makefile(repo_file(root, rel), top=rel.count("/") <= 2)
                elif name == "__main__.py":
                    parent = PurePosixPath(rel).parent
                    if (
                        parent.name
                        and f"{parent}/__init__.py" in tree.files
                        and not _SKIP_DIRS.search("/" + rel)
                    ):
                        project.modules.add(parent.name)
            except (OSError, ValueError, tomllib.TOMLDecodeError, AttributeError) as exc:
                logger.debug("Couldn't read %s: %s", rel, exc)
        project._go_commands(root, tree)
        project._build_outputs(root, tree)
        for rel in tree.files:  # Cargo binaries by convention: src/bin/<name>.rs
            match = re.match(r"^(?:.*/)?src/bin/([A-Za-z][\w-]*)(?:\.rs|/main\.rs)$", rel)
            if match and not _SKIP_DIRS.search("/" + rel):
                project.programs.add(match.group(1))
        for top in ("exe", "bin"):
            for rel in tree.files:
                parts = rel.split("/")
                if (
                    len(parts) == 2
                    and parts[0] == top
                    and parts[1] != "dune"
                    and re.match(r"^[A-Za-z][\w-]*$", parts[1])
                ):
                    project.programs.add(parts[1])
        for program in list(project.programs):
            for host in ("kubectl", "git", "docker", "gh", "helm", "cargo"):
                if program.startswith(f"{host}-"):
                    project.programs.add(f"{host} {program[len(host) + 1 :]}")
        project.prefixes = {
            re.sub(r"[^A-Z0-9]", "_", p.split()[-1].upper())
            for p in project.programs | project.modules
            if len(p) > 1
        }
        return project

    # --- ecosystems --------------------------------------------------------------------------

    def _pyproject(self, path: Path) -> None:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        self.programs.update(data.get("project", {}).get("scripts", {}) or {})
        self.programs.update(data.get("project", {}).get("gui-scripts", {}) or {})
        self.programs.update(data.get("tool", {}).get("poetry", {}).get("scripts", {}) or {})

    def _setup_cfg(self, path: Path) -> None:
        text = path.read_text(encoding="utf-8", errors="replace")
        block = re.search(r"console_scripts\s*=\s*\n((?:[ \t]+.+\n?)+)", text)
        if block:
            self.programs.update(re.findall(r"^\s*([A-Za-z][\w.-]*)\s*=", block.group(1), re.M))

    def _setup_py(self, path: Path) -> None:
        text = path.read_text(encoding="utf-8", errors="replace")
        self.programs.update(re.findall(r"['\"]([A-Za-z][\w.-]*)\s*=\s*[\w.]+:[\w.]+['\"]", text))

    def _package_json(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        self.has_package_json = True
        scripts = data.get("scripts")
        if isinstance(scripts, dict):
            self.scripts.update(str(k) for k in scripts)
        bin_field = data.get("bin")
        if isinstance(bin_field, dict):
            self.programs.update(str(k) for k in bin_field)
        elif isinstance(bin_field, str) and data.get("name"):
            self.programs.add(str(data["name"]).rsplit("/", 1)[-1])

    def _cargo(self, path: Path) -> None:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        self.programs.update(
            b["name"] for b in data.get("bin", []) if isinstance(b, dict) and b.get("name")
        )
        package = data.get("package", {})
        if package.get("name") and (path.parent / "src" / "main.rs").is_file():
            self.programs.add(str(package["name"]))

    def _makefile(self, path: Path, top: bool) -> None:
        text = path.read_text(encoding="utf-8", errors="replace")
        self.has_makefile = self.has_makefile or top
        for match in _MAKE_TARGET_RE.finditer(text):
            for target in match.group(1).split():
                if target.startswith(".") and target.isupper():
                    continue
                if "%" in target:
                    self.make_patterns.append(
                        re.compile("^" + re.escape(target).replace("%", ".+") + "$")
                    )
                elif "$" in target:
                    self.make_patterns.append(re.compile(r"^.+$"))  # computed targets: anything
                else:
                    self.make_targets.add(target)
        for line in re.findall(r"^\.PHONY\s*:\s*(.+)$", text, re.M):
            self.make_targets.update(line.split())

    def _go_commands(self, root: Path, tree: Tree) -> None:
        """``cmd/<name>/`` directories holding a ``main`` package."""
        dirs: dict[str, list[str]] = {}
        for rel in tree.files:
            match = re.match(r"^((?:.*/)?cmd/([A-Za-z][\w-]*))/[^/]+\.go$", rel)
            if match and not rel.endswith("_test.go") and not _SKIP_DIRS.search("/" + rel):
                dirs.setdefault(match.group(2), []).append(rel)
        for name, files in dirs.items():
            for rel in sorted(files, key=lambda f: not f.endswith("/main.go"))[:3]:
                try:
                    head = repo_file(root, rel).read_text(encoding="utf-8", errors="replace")[:4000]
                except OSError:
                    continue
                if re.search(r"^package main\b", head, re.M):
                    self.programs.add(name)
                    break

    def _build_outputs(self, root: Path, tree: Tree) -> None:
        """Binaries named by build scripts: ``go build -o bin/name``, goreleaser ``binary:``."""
        for rel in tree.files:
            name = PurePosixPath(rel).name
            if not (
                name in _MAKEFILE_NAMES
                or name.endswith(".mk")
                or name.startswith((".goreleaser", ".krew"))
                or rel.startswith("plugins/")
                or (rel.startswith(("hack/", "scripts/", "build/")) and name.endswith(".sh"))
            ):
                continue
            try:
                text = repo_file(root, rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                if "go build" in line or "cargo build" in line:
                    found = re.search(
                        r"\s-o\s+[\"']?(?:\S*/)?([A-Za-z][\w.-]*?)(?:\$\(\w+\)|\$\{\w+\})?[\"']?(?:\s|$)",
                        line,
                    )
                    if found and not found.group(1).endswith((".go", ".exe")):
                        self.programs.add(found.group(1))
            self.programs.update(re.findall(r"^\s*binary:\s*([A-Za-z][\w-]*)\s*$", text, re.M))
            # krew plugin manifests: bin: kubectl-<name>
            self.programs.update(
                re.findall(r"^\s*bin:\s*[\"']?(kubectl-[A-Za-z][\w-]*)[\"']?\s*$", text, re.M)
            )

    # --- questions ---------------------------------------------------------------------------

    def make_target_exists(self, target: str) -> bool:
        return target in self.make_targets or any(p.match(target) for p in self.make_patterns)

    def owns(self, program: str) -> bool:
        return program in self.programs

"""Unit tests for how drift discovers a repository's own programs and targets."""

from __future__ import annotations

from pathlib import Path

from glowfin.drift.docset import Tree
from glowfin.drift.project import Project


def _read_project(root: Path, files: dict[str, str]) -> Project:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    tree = Tree.of([p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()])
    return Project.read(root, tree)


def test_python_packaging_and_main_modules(tmp_path: Path) -> None:
    project = _read_project(
        tmp_path,
        {
            "pyproject.toml": (
                "[project.scripts]\n"
                'glow = "glowfin.cli:main"\n'
                "[project.gui-scripts]\n"
                'glow-gui = "glowfin.gui:main"\n'
                "[tool.poetry.scripts]\n"
                'glow-poetry = "glowfin.cli:poetry"\n'
            ),
            "setup.cfg": (
                "[options.entry_points]\n"
                "console_scripts =\n"
                "    cfg-cli = pkg.cli:run\n"
                "    cfg.tool = pkg.tool:run\n"
            ),
            "setup.py": (
                "from setuptools import setup\n"
                "setup(entry_points={'console_scripts': ['py-cli = pkg.main:app']})\n"
            ),
            "mypkg/__init__.py": "",
            "mypkg/__main__.py": "print('hi')\n",
            "tests/ignored/__init__.py": "",
            "tests/ignored/__main__.py": "",
            "bad/pyproject.toml": "not = [valid toml\n",
        },
    )
    assert {"glow", "glow-gui", "glow-poetry", "cfg-cli", "cfg.tool", "py-cli"} <= project.programs
    assert project.owns("cfg-cli")
    assert not project.owns("kubectl")
    assert project.modules == {"mypkg"}
    assert "MYPKG" in project.prefixes
    assert "GLOW" in project.prefixes


def test_node_package_json_scripts_and_bins(tmp_path: Path) -> None:
    project = _read_project(
        tmp_path,
        {
            "package.json": (
                '{"name": "@scope/web-cli", "bin": "./bin/cli.js", '
                '"scripts": {"build": "vite build", "test": "vitest"}}\n'
            ),
            "packages/sub/package.json": '{"bin": {"sub-tool": "./index.js"}}\n',
            "packages/array/package.json": "[]\n",
        },
    )
    assert project.has_package_json
    assert project.scripts == {"build", "test"}
    assert {"web-cli", "sub-tool"} <= project.programs


def test_rust_cargo_binaries_and_conventions(tmp_path: Path) -> None:
    project = _read_project(
        tmp_path,
        {
            "Cargo.toml": (
                '[package]\nname = "rustapp"\n[[bin]]\nname = "cargo-myext"\npath = "src/ext.rs"\n'
            ),
            "src/main.rs": "fn main() {}\n",
            "src/bin/extra.rs": "fn main() {}\n",
            "src/bin/nested/main.rs": "fn main() {}\n",
        },
    )
    assert {"rustapp", "cargo-myext", "cargo myext", "extra", "nested"} <= project.programs


def test_go_cmd_packages_and_build_outputs(tmp_path: Path) -> None:
    project = _read_project(
        tmp_path,
        {
            "cmd/apiserver/main.go": "package main\nfunc main() {}\n",
            "cmd/apiserver/main_test.go": "package main\n",
            "cmd/libonly/util.go": "package util\n",
            "scripts/build.sh": (
                "#!/bin/sh\n"
                "go build -o bin/custom-go ./cmd/apiserver\n"
                "cargo build -o target/custom-rust\n"
            ),
            ".goreleaser.yml": "builds:\n  - id: app\n    binary: release-bin\n",
            ".krew.yaml": "spec:\n  platforms:\n    - selector: {}\n      bin: kubectl-myplugin\n",
            "exe/ruby-cli": "#!/usr/bin/env ruby\n",
            "bin/shell-helper": "#!/bin/sh\n",
        },
    )
    assert {
        "apiserver",
        "custom-go",
        "custom-rust",
        "release-bin",
        "kubectl-myplugin",
        "kubectl myplugin",
        "ruby-cli",
        "shell-helper",
    } <= project.programs
    assert "libonly" not in project.programs


def test_c_and_cpp_build_systems(tmp_path: Path) -> None:
    project = _read_project(
        tmp_path,
        {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\nadd_executable(cmake-app main.c)\n",
            "Makefile.am": "bin_PROGRAMS = auto-one auto-two\n",
            "meson.build": "project('demo', 'c')\nexecutable('meson-app', 'main.c')\n",
        },
    )
    assert {"cmake-app", "auto-one", "auto-two", "meson-app"} <= project.programs


def test_makefile_targets_and_patterns(tmp_path: Path) -> None:
    project = _read_project(
        tmp_path,
        {
            "Makefile": (
                ".DEFAULT:\n"
                ".PHONY: clean deploy\n"
                "build: deps\n"
                "\t@echo building\n"
                "test lint:\n"
                "\t@echo checking\n"
                "image-%:\n"
                "\t@echo $@\n"
            ),
        },
    )
    assert project.has_makefile
    assert {"clean", "deploy", "build", "test", "lint"} <= project.make_targets
    assert ".DEFAULT" not in project.make_targets
    assert project.make_target_exists("build")
    assert project.make_target_exists("image-linux")
    assert not project.make_target_exists("nonexistent")


def test_makefile_computed_targets_match_any_name(tmp_path: Path) -> None:
    project = _read_project(
        tmp_path,
        {
            "build.mk": "$(TARGET):\n\t@echo ok\n",
        },
    )
    assert project.make_target_exists("anything")

"""Tests for how drift finds a project's own programs, Make targets and scripts.

Drift only checks a documented flag or command when it belongs to one of the project's own
programs, so a wrong answer from ``Project.read`` means missed stale docs or false alarms.
Every test builds a tiny project in ``tmp_path`` and asserts on exactly what is found: a
positive case, plus the near-misses that must not be reported.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from glowfin.drift.docset import Tree
from glowfin.drift.project import Project


def _read(root: Path, files: dict[str, str], newline: str = "\n") -> Project:
    """Write ``files`` under ``root`` and read them as a project.

    Bytes are written so the line endings are the same on every platform.
    """
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.replace("\n", newline).encode("utf-8"))
    return Project.read(root, Tree.of(list(files)))


def test_dune_executable_public_names_are_programs(tmp_path: Path) -> None:
    project = _read(
        tmp_path,
        {
            "bin/dune": """\
; (executable (public_name commented))
(library (name lib) (public_name library))
(executable (name main) (public_name tool))
(executables (names a b c) (public_names worker - %{dynamic}))
(executable (name main) (public_name "quoted"))
"""
        },
    )
    assert project.programs == {"tool", "worker", "quoted"}


# --- C and C++ -----------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["server", "Server", "data-worker", "app_2"])
def test_cmake_add_executable_names_are_programs(tmp_path: Path, name: str) -> None:
    project = _read(tmp_path, {"CMakeLists.txt": f"add_executable({name} main.cpp)\n"})
    assert project.programs == {name}


def test_cmake_reads_every_executable_in_the_file(tmp_path: Path) -> None:
    text = "add_executable(server main.cpp)\nadd_executable(worker worker.cpp)\n"
    assert _read(tmp_path, {"CMakeLists.txt": text}).programs == {"server", "worker"}


@pytest.mark.parametrize(
    "line",
    [
        "add_executable(${APP_NAME} main.cpp)",
        "add_executable(2fast main.cpp)",
        "add_library(core core.cpp)",
    ],
)
def test_cmake_unresolved_names_and_libraries_are_not_programs(tmp_path: Path, line: str) -> None:
    assert _read(tmp_path, {"CMakeLists.txt": line + "\n"}).programs == set()


def test_meson_executables_with_either_quote_style(tmp_path: Path) -> None:
    text = "executable('single-app', 'main.c')\nexecutable(\"double-app\", 'main.c')\n"
    assert _read(tmp_path, {"meson.build": text}).programs == {"single-app", "double-app"}


def test_meson_libraries_are_not_programs(tmp_path: Path) -> None:
    text = "shared_library('core', 'core.c')\nproject('demo', 'c')\n"
    assert _read(tmp_path, {"meson.build": text}).programs == set()


def test_automake_bin_programs_assign_and_append(tmp_path: Path) -> None:
    text = "bin_PROGRAMS = foo bar\nbin_PROGRAMS += baz\n"
    assert _read(tmp_path, {"Makefile.am": text}).programs == {"foo", "bar", "baz"}


def test_automake_libraries_are_not_programs(tmp_path: Path) -> None:
    text = "lib_LTLIBRARIES = libcore.la\nfoo_SOURCES = foo.c\n"
    assert _read(tmp_path, {"Makefile.am": text}).programs == set()


# --- Python --------------------------------------------------------------------------------


@pytest.mark.parametrize("table", ["project.scripts", "project.gui-scripts", "tool.poetry.scripts"])
def test_pyproject_script_tables_are_programs(tmp_path: Path, table: str) -> None:
    project = _read(tmp_path, {"pyproject.toml": f'[{table}]\ntool = "pkg.cli:main"\n'})
    assert project.programs == {"tool"}


def test_pyproject_other_tables_are_not_programs(tmp_path: Path) -> None:
    project = _read(tmp_path, {"pyproject.toml": '[tool.other.scripts]\ntool = "x"\n'})
    assert project.programs == set()


def test_setup_cfg_console_scripts_are_programs(tmp_path: Path) -> None:
    text = (
        "[options.entry_points]\nconsole_scripts =\n    tool = pkg.cli:main\n    other = pkg.x:y\n"
    )
    assert _read(tmp_path, {"setup.cfg": text}).programs == {"tool", "other"}


def test_setup_cfg_without_console_scripts_finds_nothing(tmp_path: Path) -> None:
    text = "[metadata]\nname = pkg\n\n[options]\npackages = find:\n"
    assert _read(tmp_path, {"setup.cfg": text}).programs == set()


@pytest.mark.parametrize(
    "entry", ["'tool = pkg.cli:main'", '"tool = pkg.cli:main"', "'tool=pkg.cli:main'"]
)
def test_setup_py_entry_points_are_programs(tmp_path: Path, entry: str) -> None:
    text = f"setup(entry_points={{'console_scripts': [{entry}]}})\n"
    assert _read(tmp_path, {"setup.py": text}).programs == {"tool"}


def test_setup_py_without_entry_points_finds_nothing(tmp_path: Path) -> None:
    assert _read(tmp_path, {"setup.py": "setup(name='pkg')\n"}).programs == set()


def test_main_module_needs_a_sibling_init_file(tmp_path: Path) -> None:
    project = _read(tmp_path, {"pkg/__main__.py": "", "pkg/__init__.py": ""})
    assert project.modules == {"pkg"}
    assert project.programs == set()


@pytest.mark.parametrize(
    "files",
    [
        {"pkg/__main__.py": ""},  # no __init__.py: not a package
        {"__main__.py": ""},  # no package directory
        {"tests/pkg/__main__.py": "", "tests/pkg/__init__.py": ""},  # inside a skipped folder
    ],
)
def test_main_files_that_are_not_runnable_packages(tmp_path: Path, files: dict[str, str]) -> None:
    assert _read(tmp_path, files).modules == set()


# --- JavaScript ----------------------------------------------------------------------------


def test_package_json_scripts_are_recorded(tmp_path: Path) -> None:
    text = '{"scripts": {"build": "vite build", "test": "vitest"}}'
    project = _read(tmp_path, {"package.json": text})
    assert project.has_package_json
    assert project.scripts == {"build", "test"}
    assert project.programs == set()


def test_package_json_bin_dict_names_are_programs(tmp_path: Path) -> None:
    project = _read(tmp_path, {"package.json": '{"bin": {"one": "a.js", "two": "b.js"}}'})
    assert project.programs == {"one", "two"}


@pytest.mark.parametrize("name, program", [("cli", "cli"), ("@org/cli", "cli")])
def test_package_json_string_bin_is_named_after_the_package(
    tmp_path: Path, name: str, program: str
) -> None:
    project = _read(tmp_path, {"package.json": f'{{"name": "{name}", "bin": "cli.js"}}'})
    assert project.programs == {program}


def test_package_json_string_bin_without_a_name_is_ignored(tmp_path: Path) -> None:
    assert _read(tmp_path, {"package.json": '{"bin": "cli.js"}'}).programs == set()


def test_package_json_that_is_not_an_object_is_ignored(tmp_path: Path) -> None:
    project = _read(tmp_path, {"package.json": "[]"})
    assert not project.has_package_json
    assert project.scripts == set()


# --- Rust ----------------------------------------------------------------------------------


def test_cargo_bin_tables_are_programs(tmp_path: Path) -> None:
    text = (
        '[[bin]]\nname = "one"\npath = "src/one.rs"\n\n[[bin]]\nname = "two"\npath = "src/two.rs"\n'
    )
    assert _read(tmp_path, {"Cargo.toml": text}).programs == {"one", "two"}


def test_cargo_package_with_main_rs_is_a_program(tmp_path: Path) -> None:
    files = {"Cargo.toml": '[package]\nname = "app"\n', "src/main.rs": "fn main() {}\n"}
    assert _read(tmp_path, files).programs == {"app"}


def test_cargo_library_crate_is_not_a_program(tmp_path: Path) -> None:
    """Without ``src/main.rs`` the package name is a library, not a command."""
    files = {"Cargo.toml": '[package]\nname = "lib"\n', "src/lib.rs": ""}
    assert _read(tmp_path, files).programs == set()


def test_cargo_src_bin_conventions(tmp_path: Path) -> None:
    files = {
        "src/bin/single.rs": "",
        "src/bin/folder/main.rs": "",
        "src/bin/folder/helper.rs": "",
        "crates/member/src/bin/nested.rs": "",
    }
    assert _read(tmp_path, files).programs == {"single", "folder", "nested"}


# --- Go ------------------------------------------------------------------------------------


def test_go_main_package_under_cmd_is_a_program(tmp_path: Path) -> None:
    files = {"cmd/server/main.go": "package main\n\nfunc main() {}\n"}
    assert _read(tmp_path, files).programs == {"server"}


def test_go_main_package_may_be_in_any_file_of_the_directory(tmp_path: Path) -> None:
    files = {"cmd/tool/run.go": "package main\n", "cmd/tool/util.go": "package main\n"}
    assert _read(tmp_path, files).programs == {"tool"}


def test_go_cmd_directory_below_a_module_folder(tmp_path: Path) -> None:
    assert _read(tmp_path, {"tools/cmd/gen/main.go": "package main\n"}).programs == {"gen"}


@pytest.mark.parametrize(
    "files",
    [
        {"cmd/lib/util.go": "package util\n"},  # not a main package
        {"cmd/tool/main_test.go": "package main\n"},  # test files do not count
        {"cmd/tool/sub/main.go": "package main\n"},  # must sit directly in cmd/<name>/
        {"vendor/dep/cmd/tool/main.go": "package main\n"},  # third-party code
    ],
)
def test_go_files_that_do_not_make_a_program(tmp_path: Path, files: dict[str, str]) -> None:
    assert _read(tmp_path, files).programs == set()


def test_go_package_clause_must_start_a_line(tmp_path: Path) -> None:
    assert _read(tmp_path, {"cmd/x/main.go": "// package main\n"}).programs == set()


# --- executables by folder name and plugin naming ------------------------------------------


def test_top_level_exe_and_bin_files_are_programs(tmp_path: Path) -> None:
    files = {"exe/rubycli": "#!/usr/bin/env ruby\n", "bin/helper": "#!/bin/sh\n"}
    assert _read(tmp_path, files).programs == {"rubycli", "helper"}


@pytest.mark.parametrize("path", ["tools/bin/helper", "bin/sub/helper"])
def test_nested_bin_files_are_not_programs(tmp_path: Path, path: str) -> None:
    assert _read(tmp_path, {path: ""}).programs == set()


@pytest.mark.parametrize("host", ["kubectl", "git", "docker", "gh", "helm", "cargo"])
def test_plugin_programs_also_get_their_spaced_command(tmp_path: Path, host: str) -> None:
    project = _read(tmp_path, {"pyproject.toml": f'[project.scripts]\n{host}-foo = "p:m"\n'})
    assert project.programs == {f"{host}-foo", f"{host} foo"}


def test_other_hyphenated_programs_get_no_alias(tmp_path: Path) -> None:
    project = _read(tmp_path, {"pyproject.toml": '[project.scripts]\nmy-tool = "p:m"\n'})
    assert project.programs == {"my-tool"}


def test_env_prefixes_come_from_programs_and_modules(tmp_path: Path) -> None:
    files = {
        "pyproject.toml": '[project.scripts]\nmy-tool = "p:m"\nx = "p:m"\n',
        "pkg/__main__.py": "",
        "pkg/__init__.py": "",
    }
    # One-character names are too ambiguous to be a prefix.
    assert _read(tmp_path, files).prefixes == {"MY_TOOL", "PKG"}


def test_owns_matches_whole_program_names_only(tmp_path: Path) -> None:
    project = _read(tmp_path, {"pyproject.toml": '[project.scripts]\ntool = "p:m"\n'})
    assert project.owns("tool")
    assert not project.owns("tool-extra")
    assert not project.owns("kubectl")


# --- Makefiles -----------------------------------------------------------------------------


def test_make_literal_and_phony_targets(tmp_path: Path) -> None:
    text = ".PHONY: build lint\nbuild:\n\ttrue\ntest:\n\ttrue\n"
    project = _read(tmp_path, {"Makefile": text})
    assert project.has_makefile
    assert project.make_targets == {"build", "lint", "test"}


def test_make_rule_with_several_targets(tmp_path: Path) -> None:
    project = _read(tmp_path, {"Makefile": "test lint: deps\n\ttrue\n"})
    assert project.make_targets == {"test", "lint"}


def test_make_special_targets_and_variables_are_not_targets(tmp_path: Path) -> None:
    text = ".DEFAULT:\n\ttrue\nCC := gcc\nbuild:\n\ttrue\n"
    assert _read(tmp_path, {"Makefile": text}).make_targets == {"build"}


def test_make_pattern_target_matches_by_shape(tmp_path: Path) -> None:
    project = _read(tmp_path, {"Makefile": "image-%:\n\ttrue\n"})
    assert project.make_targets == set()
    assert project.make_target_exists("image-linux")
    assert not project.make_target_exists("docker-linux")


def test_make_computed_target_matches_any_name(tmp_path: Path) -> None:
    project = _read(tmp_path, {"rules.mk": "$(TARGET):\n\ttrue\n"})
    assert project.make_target_exists("anything")


def test_make_target_exists_is_false_for_unknown_names(tmp_path: Path) -> None:
    project = _read(tmp_path, {"Makefile": "build:\n\ttrue\n"})
    assert project.make_target_exists("build")
    assert not project.make_target_exists("deploy")


def test_deeply_nested_makefile_is_read_but_is_not_the_project_makefile(tmp_path: Path) -> None:
    project = _read(tmp_path, {"a/b/c/Makefile": "deep:\n\ttrue\n"})
    assert project.make_targets == {"deep"}
    assert not project.has_makefile


def test_shallow_makefile_is_the_project_makefile(tmp_path: Path) -> None:
    assert _read(tmp_path, {"sub/Makefile": "x:\n\ttrue\n"}).has_makefile


# --- binaries named by build scripts -------------------------------------------------------


@pytest.mark.parametrize("command", ["go build", "cargo build"])
def test_build_output_names_a_program(tmp_path: Path, command: str) -> None:
    text = f"build:\n\t{command} -o bin/myapp ./cmd/myapp\n"
    assert _read(tmp_path, {"Makefile": text}).programs == {"myapp"}


@pytest.mark.parametrize("output", ["tool.go", "tool.exe"])
def test_build_output_that_is_a_source_or_exe_file_is_not_a_program(
    tmp_path: Path, output: str
) -> None:
    assert _read(tmp_path, {"Makefile": f"build:\n\tgo build -o {output}\n"}).programs == set()


def test_only_go_and_cargo_builds_name_programs(tmp_path: Path) -> None:
    assert _read(tmp_path, {"Makefile": "build:\n\tgcc -o prog main.c\n"}).programs == set()


def test_build_script_under_scripts_names_a_program(tmp_path: Path) -> None:
    text = "#!/bin/sh\ngo build -o dist/tool ./cmd/tool\n"
    assert _read(tmp_path, {"scripts/build.sh": text}).programs == {"tool"}


def test_goreleaser_binary_is_a_program(tmp_path: Path) -> None:
    text = "builds:\n  - id: app\n    binary: relbin\n"
    assert _read(tmp_path, {".goreleaser.yaml": text}).programs == {"relbin"}


def test_krew_plugin_binary_is_a_program_and_a_kubectl_command(tmp_path: Path) -> None:
    text = "spec:\n  platforms:\n  - selector: {}\n    bin: kubectl-foo\n"
    project = _read(tmp_path, {".krew.yaml": text})
    assert project.programs == {"kubectl-foo", "kubectl foo"}


# --- folders that are skipped --------------------------------------------------------------


@pytest.mark.parametrize("folder", ["tests", "examples", "vendor", "node_modules", "docs"])
@pytest.mark.parametrize(
    "name, text",
    [
        ("Cargo.toml", '[[bin]]\nname = "demo"\n'),
        ("CMakeLists.txt", "add_executable(demo main.c)\n"),
        ("setup.cfg", "[options.entry_points]\nconsole_scripts =\n    demo = p:m\n"),
    ],
)
def test_build_files_in_skipped_folders_are_ignored(
    tmp_path: Path, folder: str, name: str, text: str
) -> None:
    assert _read(tmp_path, {f"{folder}/{name}": text}).programs == set()


def test_makefile_in_a_skipped_folder_is_still_read(tmp_path: Path) -> None:
    assert _read(tmp_path, {"tests/Makefile": "check:\n\ttrue\n"}).make_targets == {"check"}


def test_mk_include_in_a_skipped_folder_is_ignored(tmp_path: Path) -> None:
    assert _read(tmp_path, {"tests/rules.mk": "check:\n\ttrue\n"}).make_targets == set()


# --- files that cannot be read -------------------------------------------------------------


@pytest.mark.parametrize(
    "name, text",
    [
        ("pyproject.toml", "[project\n"),
        ("Cargo.toml", "[[bin\n"),
        ("package.json", '{"bin": '),
    ],
)
def test_malformed_files_are_skipped_without_crashing(tmp_path: Path, name: str, text: str) -> None:
    files = {name: text, "CMakeLists.txt": "add_executable(still-found main.c)\n"}
    assert _read(tmp_path, files).programs == {"still-found"}


def test_a_file_in_the_tree_that_is_missing_on_disk_is_skipped(tmp_path: Path) -> None:
    (tmp_path / "CMakeLists.txt").write_text("add_executable(real main.c)\n")
    tree = Tree.of(["setup.cfg", "Makefile", "package.json", "CMakeLists.txt"])
    assert Project.read(tmp_path, tree).programs == {"real"}


@pytest.mark.parametrize(
    "name",
    [
        "pyproject.toml",
        "setup.cfg",
        "setup.py",
        "package.json",
        "Cargo.toml",
        "CMakeLists.txt",
        "Makefile.am",
        "meson.build",
        "Makefile",
    ],
)
def test_empty_build_files_find_nothing(tmp_path: Path, name: str) -> None:
    project = _read(tmp_path, {name: ""})
    assert project.programs == set()
    assert project.modules == set()
    assert project.scripts == set()
    assert project.make_targets == set()


# --- Windows line endings ------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, text, expected",
    [
        ("setup.cfg", "[options.entry_points]\nconsole_scripts =\n    tool = p:m\n", {"tool"}),
        ("Makefile.am", "bin_PROGRAMS = foo bar\n", {"foo", "bar"}),
        ("Makefile", "build:\n\tgo build -o bin/app ./cmd/app\n", {"app"}),
        (".goreleaser.yaml", "builds:\n  - id: a\n    binary: relbin\n", {"relbin"}),
        ("cmd/srv/main.go", "package main\n", {"srv"}),
    ],
)
def test_crlf_files_are_read_like_lf_files(
    tmp_path: Path, name: str, text: str, expected: set[str]
) -> None:
    assert _read(tmp_path, {name: text}, newline="\r\n").programs == expected

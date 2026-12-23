"""Objective-C files are recognised everywhere code paths are parsed from text."""

from glowfin.drift.evidence import _CODE_SUFFIXES
from glowfin.drift.mentions import _PATH_EXT_RE
from glowfin.drift.references import _CODE_FILE_RE
from glowfin.drift.runner import _FILE_NAME_RE
from glowfin.explore.issues import _PATH_LINE_RE, _PATH_RE


def test_objective_c_extension_is_recognised_by_explore_and_drift() -> None:
    assert "m" in _CODE_SUFFIXES
    assert _PATH_EXT_RE.search("App/Worker.m")
    assert _CODE_FILE_RE.search("App/Worker.m")
    assert _FILE_NAME_RE.search("App/Worker.m")
    assert _PATH_LINE_RE.search("App/Worker.m:42")
    assert _PATH_RE.search("App/Worker.m")

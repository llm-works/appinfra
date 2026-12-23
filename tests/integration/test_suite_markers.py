# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""appinfra.pytest_suites: a test under a suite directory runs in that suite unless it names
another; a test elsewhere names its suite; collection stops on a test that names none."""

from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

_SUITES = ("unit", "integration", "e2e", "security", "performance")

_PLAIN = "def test_plain():\n    pass\n"


@pytest.fixture(autouse=True)
def _own_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fixture projects take nothing from the surrounding make, nor any installed plugin."""
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    # They bind no suite unless a test says so
    monkeypatch.delenv("APPINFRA_PYTEST_BOUND_SUITES", raising=False)
    # Where make check has each process report on its suites: a run in this process would
    # write to the file of the pytest running this test
    monkeypatch.delenv("_APPINFRA_CHECK_SUITE_HEALTH_DIR", raising=False)


def _marked(suite: str) -> str:
    return f"import pytest\n\n\n@pytest.mark.{suite}\ndef test_marked():\n    pass\n"


def _run(
    pytester: pytest.Pytester,
    layout: dict[str, str],
    *args: str,
    in_process: bool = True,
) -> pytest.RunResult:
    """Collect the tests of a layout with the plugin, in this process unless told otherwise:
    starting pytest anew takes far longer than the collection."""
    for path, source in layout.items():
        target = pytester.path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)
    run = pytester.runpytest_inprocess if in_process else pytester.runpytest_subprocess
    # Without faulthandler: as it ends, it would redirect this process's crash dumps
    plugins = ("-p", "no:faulthandler", "-p", "appinfra.pytest_suites")
    return run(*plugins, "--collect-only", "-q", *args)


def _ids(result: pytest.RunResult) -> set[str]:
    return {line for line in result.outlines if "::" in line}


_DIRECTORY_LAYOUT = {
    f"tests/{suite}/sub/test_{suite}_plain.py": _PLAIN for suite in _SUITES
} | {"tests/mixed/test_mixed_marked.py": _marked("integration")}


@pytest.mark.parametrize("suite", _SUITES)
def test_a_test_runs_in_the_suite_of_its_directory(
    pytester: pytest.Pytester, suite: str
) -> None:
    expected = {f"tests/{suite}/sub/test_{suite}_plain.py::test_plain"}
    if suite == "integration":
        expected.add("tests/mixed/test_mixed_marked.py::test_marked")
    assert _ids(_run(pytester, _DIRECTORY_LAYOUT, "-m", suite)) == expected


def test_a_marker_matching_the_directory_is_accepted(pytester: pytest.Pytester) -> None:
    layout = {"tests/unit/test_unit_marked.py": _marked("unit")}
    result = _run(pytester, layout, "-m", "unit")
    assert _ids(result) == {"tests/unit/test_unit_marked.py::test_marked"}


@pytest.mark.parametrize(
    ("suite", "expected"), [("integration", True), ("unit", False)]
)
def test_a_marker_naming_another_suite_overrides_the_directory(
    pytester: pytest.Pytester, suite: str, expected: bool
) -> None:
    layout = {"tests/unit/test_unit_overridden.py": _marked("integration")}
    result = _run(pytester, layout, "-m", suite)
    nodeid = "tests/unit/test_unit_overridden.py::test_marked"
    assert result.ret != pytest.ExitCode.USAGE_ERROR
    assert (nodeid in _ids(result)) is expected


_CLASS_DEFAULT = (
    "import pytest\n\n\n@pytest.mark.unit\nclass TestMixed:\n"
    "    def test_default(self):\n        pass\n\n"
    "    @pytest.mark.integration\n    def test_override(self):\n        pass\n"
)

_MODULE_DEFAULT = (
    "import pytest\n\npytestmark = pytest.mark.unit\n\n\n"
    "def test_default():\n    pass\n\n\n"
    "@pytest.mark.integration\ndef test_override():\n    pass\n"
)


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("unit", {"TestMixed::test_default"}),
        ("integration", {"TestMixed::test_override"}),
        ("not unit", {"TestMixed::test_override"}),
        (
            "unit or integration",
            {"TestMixed::test_default", "TestMixed::test_override"},
        ),
    ],
)
def test_a_marker_on_the_test_overrides_its_class(
    pytester: pytest.Pytester, expr: str, expected: set[str]
) -> None:
    layout = {"tests/cli/test_cli_mixed.py": _CLASS_DEFAULT}
    result = _run(pytester, layout, "-m", expr)
    assert result.ret == pytest.ExitCode.OK
    assert _ids(result) == {f"tests/cli/test_cli_mixed.py::{t}" for t in expected}


@pytest.mark.parametrize(
    ("expr", "expected"), [("unit", "test_default"), ("integration", "test_override")]
)
def test_a_marker_on_the_test_overrides_its_module(
    pytester: pytest.Pytester, expr: str, expected: str
) -> None:
    layout = {"tests/cli/test_cli_module.py": _MODULE_DEFAULT}
    result = _run(pytester, layout, "-m", expr)
    assert result.ret == pytest.ExitCode.OK
    assert _ids(result) == {f"tests/cli/test_cli_module.py::{expected}"}


def test_two_suite_markers_on_one_test_stop_collection(
    pytester: pytest.Pytester,
) -> None:
    source = (
        "import pytest\n\n\n@pytest.mark.unit\n@pytest.mark.integration\n"
        "def test_both():\n    pass\n"
    )
    layout = {"tests/unit/test_unit_both.py": source}
    result = _run(pytester, layout)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "tests/unit/test_unit_both.py::test_both" in result.stderr.str()


def test_the_suite_markers_are_registered(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a process of its own: pytest keeps the markers it has seen registered for as long as
    its process runs, and this one's are."""
    monkeypatch.setenv("PYTHONPATH", str(_REPO_ROOT))
    layout = {"tests/unit/test_unit_marked.py": _marked("unit")}
    unknown_fails = ("-W", "error::pytest.PytestUnknownMarkWarning")
    result = _run(pytester, layout, *unknown_fails, in_process=False)
    assert result.ret == pytest.ExitCode.OK


def test_a_test_outside_the_rootdir_must_name_its_suite(
    pytester: pytest.Pytester,
) -> None:
    layout = {
        "proj/tests/unit/test_unit_plain.py": _PLAIN,
        "other/test_other_plain.py": _PLAIN,
    }
    result = _run(pytester, layout, "--rootdir", "proj", "proj", "other")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "test_other_plain.py::test_plain" in result.stderr.str()


def test_a_test_outside_the_suite_directories_must_name_its_suite(
    pytester: pytest.Pytester,
) -> None:
    layout = {"tests/cli/test_cli_plain.py": _PLAIN}
    result = _run(pytester, layout)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "tests/cli/test_cli_plain.py::test_plain" in result.stderr.str()


_BOUND_LAYOUT = {
    "tests/e2e/test_e2e_plain.py": _PLAIN,
    "tests/cli/test_cli_marked.py": _marked("e2e"),
}


def test_a_bound_suite_test_outside_its_directory_stops_collection(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bound suite's run collects only its directory: a test of that suite elsewhere would
    never run, so collection stops on it instead of leaving it out."""
    monkeypatch.setenv("APPINFRA_PYTEST_BOUND_SUITES", "e2e security")
    result = _run(pytester, _BOUND_LAYOUT, "-m", "unit")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "tests/cli/test_cli_marked.py::test_marked" in result.stderr.str()


def test_an_unbound_suite_may_be_marked_outside_its_directory(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APPINFRA_PYTEST_BOUND_SUITES", "security")
    result = _run(pytester, _BOUND_LAYOUT, "-m", "e2e")
    assert result.ret == pytest.ExitCode.OK
    assert "tests/cli/test_cli_marked.py::test_marked" in _ids(result)


def test_a_bound_suite_name_must_be_a_suite(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APPINFRA_PYTEST_BOUND_SUITES", "e2e smoke")
    result = _run(pytester, {"tests/e2e/test_e2e_plain.py": _PLAIN})
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "smoke" in result.stderr.str()

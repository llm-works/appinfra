# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The make deps / make deps.deep report, from the script loaded as a module."""

from __future__ import annotations

import re
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from packaging.version import Version

from tests.helpers.deps_report import V, load_deps_report, v


@pytest.fixture
def dr(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The script, loaded as a module."""
    return load_deps_report(monkeypatch)


class TestReport:
    PROJECT = {
        "name": "proj",
        "dependencies": ["web<2", "lib>=1"],
        "optional-dependencies": {"x": ["gone", "offline", "local", "proj[x]"]},
    }
    INSTALLED = {
        "web": "1.9",
        "lib": "1.0",
        "core": "2.0",
        "offline": "1.0",
        "local": "0.1",
        "appinfra": "0.13.0",
    }
    REQUIRES = {"web": ["lib>=1", "core<3"], "lib": ["core>=2"]}
    INDEX = {
        "web": V("1.9", "2.0"),
        "lib": V("1.0", "1.1"),
        "core": V("2.0"),
        "appinfra": V("0.13.0"),
        "local": V("9.9"),  # never asked: a direct install
    }

    def run(
        self,
        dr: ModuleType,
        deep: bool,
        color: bool = False,
        requires: dict[str, list[str]] | None = None,
        asked: list[str] | None = None,
        project: dict[str, Any] | None = None,
        ci_extras: list[str] | None = None,
    ) -> list[str]:
        asked = [] if asked is None else asked
        project = self.PROJECT if project is None else project
        groups = list(project.get("optional-dependencies", {}))
        ci_extras = groups if ci_extras is None else ci_extras

        def versions(name: str) -> list[Version] | None:
            asked.append(name)
            return self.INDEX.get(name)

        with (
            patch.object(dr, "_installed_version", lambda n: v(self.INSTALLED.get(n))),
            patch.object(dr, "_installed_requires", (requires or self.REQUIRES).get),
            patch.object(dr, "_direct_install", lambda n: n == "local"),
            # the framework's tools without install_deps' floor, so the fixture's
            # appinfra versions do not follow it
            patch.dict(dr.collect_deps.__globals__, FRAMEWORK_TOOLS="appinfra[check]"),
        ):
            text = dr.report(project, ci_extras, deep, False, color, versions)
        assert "local" not in asked  # a direct install is not looked up
        return text.splitlines()

    def table(self, lines: list[str]) -> list[list[str]]:
        """Each line cut at the header's column starts."""
        header = lines[0]
        starts = [header.index(h) for h in header.split()]
        ends = starts[1:] + [None]
        rows = []
        for line in lines[1:]:
            if not line.strip():
                break
            rows.append([line[s:e].strip() for s, e in zip(starts, ends, strict=True)])
        return rows

    def test_a_package_only_in_a_group_ci_skips_is_not_in_ci(
        self, dr: ModuleType
    ) -> None:
        """CI installs no optional group here: x's packages show "-", the rest as before."""
        cols = {
            row[0]: row[1:] for row in self.table(self.run(dr, False, ci_extras=[]))
        }
        # floor, ceil, installed, ci, available, status
        assert cols["gone"][3] == "-" and cols["offline"][3] == "-"
        assert cols["local"][3] == "-"  # not in CI: no "?" either
        assert cols["lib"][3] == "1.1" and cols["web"][3] == "✓"

    def test_ci_resolves_within_its_own_ranges(self, dr: ModuleType) -> None:
        """A group CI skips cannot cap what CI installs: lib<1.1 is in gpu only."""
        project = {
            "name": "proj",
            "dependencies": ["lib>=1,<1.2"],
            "optional-dependencies": {"gpu": ["lib<1.1"]},
        }
        with patch.dict(self.INDEX, {"lib": V("1.0", "1.1", "1.2")}):
            every = self.table(self.run(dr, False, project=project))
            ci_only = self.table(self.run(dr, False, project=project, ci_extras=[]))
        # with gpu, a fresh install keeps lib 1.0, and the cap is the project's own;
        # without it, CI gets 1.1, which the range shown does not explain. Both limits
        # hold 1.2 back
        assert {r[0]: r[4:] for r in every}["lib"] == ["✓", "1.2", "capped (2 minors)"]
        assert {r[0]: r[4:] for r in ci_only}["lib"] == [
            "1.1*",
            "1.2",
            "capped by proj, proj[gpu] (2 minors)",
        ]

    @pytest.mark.parametrize(
        ("own", "web", "expected"),
        [
            ("lib>=1", "lib<1.1", ["1.2*", "1.2", "capped by web (2 minors)"]),
            # web allows 1.2, so only the project caps
            (
                "lib<1.2",
                "lib!=1.1",
                ["1.1*", "1.2", "capped (2 minors), limited by web"],
            ),
        ],
    )
    def test_a_package_ci_skips_is_named_as_the_limit(
        self, dr, own, web, expected
    ) -> None:  # type: ignore[no-untyped-def]
        """web, which only the gpu group brings in, excludes the version CI gets."""
        project = {
            "name": "proj",
            "dependencies": [own],
            "optional-dependencies": {"gpu": ["web"]},
        }
        args = {"project": project, "requires": {"web": [web]}, "ci_extras": []}
        with patch.dict(self.INDEX, {"lib": V("1.0", "1.1", "1.2")}):
            cols = {row[0]: row[1:] for row in self.table(self.run(dr, False, **args))}
        assert cols["lib"][3:] == expected
        assert cols["web"][3] == "-"

    def test_a_project_required_back_is_still_itself(self, dr: ModuleType) -> None:
        """web requires the project, whose installed copy still requires old."""
        project = {"name": "My_Proj", "dependencies": ["lib<1.1", "web"]}
        requires = {"web": ["my-proj"], "my-proj": ["lib<1.1", "old"]}
        lines = self.run(dr, False, project=project, requires=requires)
        cols = {row[0]: row[1:] for row in self.table(lines)}
        assert cols["lib"][5] == "capped (1 minor)" and "old" not in cols

    def test_the_limit_is_named_for_a_package_that_is_not_capped(
        self, dr: ModuleType
    ) -> None:
        """Not installed, or installed past the limit: CI's version still needs its reason."""
        project = {
            "name": "proj",
            "dependencies": ["gone", "lib"],
            "optional-dependencies": {"gpu": ["gone<4", "lib<1.1"]},
        }
        with (
            patch.dict(self.INDEX, {"gone": V("3.0", "4.2")}),
            patch.dict(self.INSTALLED, {"lib": "1.1"}),
        ):
            lines = self.run(dr, False, project=project, ci_extras=[])
        cols = {row[0]: row[1:] for row in self.table(lines)}
        assert cols["gone"][3:] == ["4.2*", "", "missing, limited by proj[gpu]"]
        assert cols["lib"][3:] == ["✓*", "", "out of range, limited by proj[gpu]"]

    def test_a_cap_from_another_dependency_counts_without_deep(
        self, dr: ModuleType
    ) -> None:
        """web caps lib below 1.1, so a fresh install (CI) gets lib 1.0 too: capped, not behind."""
        asked: list[str] = []
        requires = {"web": ["lib<1.1", "core<3"], "lib": ["core>=2"]}
        lines = self.run(dr, deep=False, requires=requires, asked=asked)
        cols = {row[0]: row[1:] for row in self.table(lines)}
        # floor, ceil, installed, ci, available, status: the flat list shows the
        # combined range, so web's cap is the ceil, and CI gets 1.0 as installed
        assert cols["lib"][:4] == ["1", "<1.1", "1.0", "✓"]
        assert cols["lib"][4:] == ["1.1", "capped by web (1 minor)"]
        # only the lines shown are looked up
        assert "core" not in asked and "lib" in asked

    def test_direct_dependencies_with_their_status(self, dr: ModuleType) -> None:
        cols = {row[0]: row[1:] for row in self.table(self.run(dr, deep=False))}
        # floor, ceil, installed, ci, available, status
        assert cols["web"] == ["", "<2", "1.9", "✓", "2.0", "capped (1 major)"]
        assert cols["lib"] == ["1", "", "1.0", "1.1", "1.1", "behind (1 minor)"]
        assert cols["gone"] == ["", "", "-", "?", "", "missing"]
        assert cols["offline"][3:] == ["?", "", "unknown"]
        assert cols["local"][3:] == ["?", "", "local"]  # what CI installs is not known
        # the framework's check tools, which make setup adds to every other project
        assert cols["appinfra"][3:] == ["✓", "", "✓"]  # CI matches, up to date
        assert "proj" not in cols and "core" not in cols

    def test_installed_without_the_local_label(self, dr: ModuleType) -> None:
        """A build's local label (+g<sha>.d<date>) is not shown; it is on no index."""
        with patch.dict(self.INSTALLED, {"local": "0.1.dev29+ga47dbd027.d20261031"}):
            cols = {row[0]: row[1:] for row in self.table(self.run(dr, deep=False))}
        assert cols["local"][2] == "0.1.dev29"

    def test_ci_shows_what_a_missing_package_gets(self, dr: ModuleType) -> None:
        with patch.dict(self.INDEX, {"gone": V("4.2")}):
            cols = {row[0]: row[1:] for row in self.table(self.run(dr, deep=False))}
        assert cols["gone"][2:] == ["-", "4.2", "", "missing"]

    def test_deep_shows_the_tree(self, dr: ModuleType) -> None:
        rows = self.table(self.run(dr, deep=True))
        names = [row[0] for row in rows]
        lib = names.index("lib")
        assert names[lib + 1] == "└── core" and rows[lib + 1][3] == "2.0"
        web = names.index("web")
        assert rows[web + 1][0] == "├── core" and rows[web + 1][3] == "(above)"
        assert rows[web + 2][0] == "└── lib" and rows[web + 2][3] == "(top level)"

    def test_header_and_legend(self, dr: ModuleType) -> None:
        lines = self.run(dr, deep=False)
        assert lines[0].split() == [
            "package",
            "floor",
            "ceil",
            "installed",
            "ci",
            "available",
            "status",
        ]
        assert lines[-5:] == [
            "ci: ✓ = CI installs the same version, - = CI does not install it, else "
            "the version it installs",
            "    ? = not known, * = outside a limit CI does not have, which the status "
            "names (capped/limited by)",
            "available: newest release, if newer than the installed one",
            "status: ✓ = nothing to do, behind = upgrade the installed version, capped = "
            "raise the ceil,",
            "    capped by a package = that package has to allow it first",
        ]

    def test_color_keeps_the_columns_aligned(self, dr: ModuleType) -> None:
        plain = self.run(dr, deep=True)
        colored = self.run(dr, deep=True, color=True)
        assert any("\033[" in line for line in colored)
        assert [re.sub(r"\033\[[0-9;]*m", "", line) for line in colored] == plain

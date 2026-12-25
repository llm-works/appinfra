#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Report how far the installed dependencies are from their newest releases.

Reads the dependencies and every optional-dependency group of ./pyproject.toml
(as ``make setup`` installs them, see install_deps.py), the versions installed
in the running interpreter, and the releases pip finds for each: ``pip index
versions`` asks the indexes pip itself installs from (index-url,
extra-index-url, find-links, credentials), skipping yanked releases and
releases for other Python versions. Each package gets a line: required range,
installed version, the version CI installs, the newest release if newer than
the installed one, and a status:

- ✓: up to date, the newest release within the range is installed
- behind: a newer release within the range is not installed
- capped: a newer release exists outside the range. "capped by web" names who
  excludes the newest one; without a name only the project does
- limited by web: CI installs a release web's range excludes, and capped does
  not name web already
- out of range: the installed version does not satisfy the range
- no release fits: no known release satisfies the range, as when two requirers'
  ranges exclude each other; a fresh install fails
- pre-release: the installed version is a pre-release
- local: installed from a local path, or a URL, not an index (PEP 610); not
  looked up. "local pre-release" when that version is a pre-release too
- missing: not installed
- unknown: pip found no release (index unreachable, or a pip without --json)

Behind and capped say how far that release is: "(3 majors)", "(2 minors)" or
"(patch)"; below 1.0 the minor counts as the major.

The column to change has the color of the status: installed when behind, missing
or out of range; ceil, or floor for a pin, when only the project's own range
excludes the newest release.

``--deep`` shows the whole tree of installed dependencies; a package's range
on each line is what its parent requires, its status uses every requirer's
range combined. Pre-releases count only with ``--include-pre``. Ends with
``pip check``'s conflicts. Read-only: nothing is installed.

The ci column assumes CI installs every optional-dependency group, as ``make
setup`` does. ``--ci-extras dev,test`` names the groups it does install: a
package it then does not need shows "-", and the rest resolve within the
ranges of what CI installs. A version outside every requirer's combined range
gets a "*", and the status names what CI lacks: a package, or ``proj[gpu]``.
"?" is not known: a local install, or no release found.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from importlib import metadata
from typing import Any

from install_deps import collect_deps
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import Specifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

UP_TO_DATE = "✓"  # the status when nothing else applies
NO_FIT = "no release fits"  # no known release satisfies every requirer's range
CAPPED, LIMITED = "capped", "limited"  # labels naming who sets the limit
_TIMEOUT_S = 60.0
_WORKERS = 16

# Lookups by canonical distribution name
RequiresLookup = Callable[[str], list[str] | None]
VersionsLookup = Callable[[str], list[Version] | None]


@dataclass
class Dependency:
    """A distribution the project needs: the range every requirer allows, and its extras."""

    spec: SpecifierSet = field(default_factory=SpecifierSet)
    extras: set[str] = field(default_factory=set)


@dataclass
class Graph:
    """Who requires what: the project at ``root``, then each installed distribution.

    ``own`` splits the project's requirements by where it declares them, see own_ranges().
    """

    root: str
    deps: dict[str, Dependency] = field(default_factory=dict)
    edges: dict[str, dict[str, SpecifierSet]] = field(default_factory=dict)
    own: dict[str, dict[str, SpecifierSet]] = field(default_factory=dict)

    def add(self, req: Requirement, requirer: str) -> str:
        """Record that ``requirer`` requires ``req``; returns the canonical name."""
        name = canonicalize_name(req.name)
        dep = self.deps.setdefault(name, Dependency())
        dep.spec &= req.specifier
        dep.extras |= req.extras
        edges = self.edges.setdefault(requirer, {})
        edges[name] = edges.get(name, SpecifierSet()) & req.specifier
        return name

    def excluding(self, name: str, release: Version | None) -> list[str]:
        """Who requires ``name`` in a range without ``release``, by distribution or ``own`` key."""
        if release is None:
            return []
        # own has the root's key too: its base dependencies, in place of all it requires
        return sorted(
            who
            for who, ranges in {**self.edges, **self.own}.items()
            if name in ranges and not ranges[name].contains(release, prereleases=True)
        )


@dataclass(frozen=True)
class Row:
    """What is known about one distribution."""

    installed: Version | None
    in_range: Version | None
    newest: Version | None
    status: list[str]  # its labels, see status() and name_limiters()
    ci: str  # what a fresh install resolves when it differs, see ci_version()
    ci_outside: bool  # CI gets a release outside the range every requirer here allows
    own_limit: bool  # nobody but the project excludes the newest release


# -- the dependency graph ----------------------------------------------------


def _applies(req: Requirement, extra: str = "") -> bool:
    """Whether the requirement's marker holds in this interpreter for ``extra``."""
    return req.marker is None or req.marker.evaluate({"extra": extra})


def declared(requirements: Iterable[str], project: str) -> Graph:
    """The project's own requirements whose marker applies."""
    graph = Graph(root=project)
    for text in requirements:
        req = Requirement(text)
        if _applies(req):
            graph.add(req, project)
    return graph


def own_ranges(project: dict[str, Any]) -> dict[str, dict[str, SpecifierSet]]:
    """What the project requires by where it says so: ``proj``, or ``proj[group]``."""
    root = canonicalize_name(project["name"])
    declarations = {root: project.get("dependencies", [])}
    for group, requirements in project.get("optional-dependencies", {}).items():
        declarations[f"{root}[{group}]"] = requirements
    return {
        where: declared(requirements, where).edges.get(where, {})
        for where, requirements in declarations.items()
    }


def _child_requirements(
    name: str, extras: set[str], requires: RequiresLookup
) -> list[Requirement]:
    """The requirements of an installed distribution that apply for its extras."""
    out: list[Requirement] = []
    for text in requires(name) or []:
        try:
            req = Requirement(text)
        except InvalidRequirement:
            continue
        if any(_applies(req, extra) for extra in {"", *extras}):
            out.append(req)
    return out


def transitive(graph: Graph, requires: RequiresLookup) -> Graph:
    """Extend ``graph`` with what the installed distributions require, recursively."""
    queue = list(graph.deps)
    walked: dict[str, frozenset[str]] = {}
    while queue:
        name = queue.pop()
        if name == graph.root:
            continue  # what it declares counts, not what an installed copy requires
        extras = frozenset(graph.deps[name].extras)
        if walked.get(name) == extras:
            continue
        walked[name] = extras
        for req in _child_requirements(name, set(extras), requires):
            child = graph.add(req, name)
            if walked.get(child) != frozenset(graph.deps[child].extras):
                queue.append(child)
    return graph


# -- versions ----------------------------------------------------------------


def pip_versions(name: str, include_pre: bool) -> list[Version] | None:
    """The releases pip can install for ``name``; None if pip cannot tell."""
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "--disable-pip-version-check",
        "index",
        "versions",
        name,
        "--json",
    ]
    if include_pre:
        cmd.append("--pre")
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=_TIMEOUT_S, check=False
        )
        found = (
            json.loads(result.stdout)["versions"] if result.returncode == 0 else None
        )
    except (subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None
    if not isinstance(found, list):
        return None
    versions = []
    for text in found:
        try:
            versions.append(Version(str(text)))
        except InvalidVersion:
            continue
    return versions


def lookup_all(
    names: Iterable[str], versions: VersionsLookup
) -> dict[str, list[Version] | None]:
    """Look up every name, in parallel."""
    names = list(names)
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        return dict(zip(names, pool.map(versions, names), strict=True))


def newest(
    versions: Iterable[Version], spec: SpecifierSet | None, include_pre: bool
) -> Version | None:
    """The newest version, within ``spec`` if one is given; pre-releases with ``include_pre``."""
    candidates = [v for v in versions if include_pre or not v.is_prerelease]
    if spec is not None:
        candidates = [v for v in candidates if spec.contains(v, prereleases=True)]
    return max(candidates, default=None)


def status(
    installed: Version | None,
    spec: SpecifierSet,
    in_range: Version | None,
    latest: Version | None,
    direct: bool,
) -> list[str]:
    """The status labels that apply."""
    # releases are known, none counted satisfies the combined range. Not for an exact
    # pin: the index lists no yanked release, which pip installs pinned
    unseen = not direct and latest is not None and in_range is None
    pinned = _exact_pin(spec)
    unfit = unseen and not pinned
    if installed is None:
        return ["missing", NO_FIT] if unfit else ["missing"]
    labels = []
    if installed.is_prerelease and not direct:
        labels.append("pre-release")
    if unfit:
        labels.append(NO_FIT)
    elif not spec.contains(installed, prereleases=True):
        labels.append("out of range")
    if direct:
        labels.append("local pre-release" if installed.is_prerelease else "local")
    elif latest is None or (unseen and pinned):
        labels.append("unknown")
    elif not unfit:
        if in_range is not None and in_range > installed:
            labels.append(_with_gap("behind", installed, in_range))
        if latest > max(in_range or installed, installed) and not spec.contains(
            latest, prereleases=True
        ):
            labels.append(_with_gap(CAPPED, installed, latest))
    return labels or [UP_TO_DATE]


def name_limiters(labels: list[str], by: list[str], ci_by: list[str]) -> list[str]:
    """``labels`` with who sets the limit: "capped by web (1 major)" for ``by``.

    "limited by web" is added for ``ci_by``, who excludes the version CI installs,
    without those a capped label names.
    """
    if any(label.startswith(CAPPED) for label in labels):
        capped = f"{CAPPED} by {', '.join(by)}" if by else CAPPED
        labels = [
            capped + label.removeprefix(CAPPED) if label.startswith(CAPPED) else label
            for label in labels
        ]
        ci_by = [who for who in ci_by if who not in by]
    return [*labels, f"{LIMITED} by {', '.join(ci_by)}"] if ci_by else labels


def _exact_pin(spec: SpecifierSet) -> bool:
    """Whether ``spec`` pins one version exactly (``==1.5``, ``===1.5``; not ``==1.*``)."""
    return any(
        s.operator in ("==", "===") and not s.version.endswith("*") for s in spec
    )


def _with_gap(label: str, installed: Version, newer: Version) -> str:
    """``label`` with how far ``newer`` is: "(3 majors)", "(2 minors)" or "(patch)"."""
    level, steps = distance(installed, newer)
    if level == PATCH:
        return f"{label} (patch)"
    unit = "major" if level == MAJOR else "minor"
    return f"{label} ({steps} {unit}{'s' if steps != 1 else ''})"


def build_rows(
    graph: Graph,
    ci_graph: Graph,
    names: Iterable[str],
    installed: Callable[[str], Version | None],
    available: dict[str, list[Version] | None],
    direct: set[str],
    include_pre: bool,
) -> dict[str, Row]:
    """A row per name; its range is every requirer's in ``graph``, as pip resolves it.

    The ci value comes from ``ci_graph``, what CI installs: a name not in it gets
    NOT_IN_CI, the others the newest release within CI's own range.
    """
    return {
        name: _row(
            name,
            graph,
            ci_graph,
            installed(name),
            available.get(name) or [],
            name in direct,
            include_pre,
        )
        for name in names
    }


def _row(
    name: str,
    graph: Graph,
    ci_graph: Graph,
    installed: Version | None,
    versions: list[Version],
    direct: bool,
    include_pre: bool,
) -> Row:
    """The row of ``name``, whose known releases are ``versions``."""
    spec = graph.deps[name].spec
    in_range = newest(versions, spec, include_pre)
    latest = newest(versions, None, include_pre)
    labels = status(installed, spec, in_range, latest, direct)
    ci_dep = ci_graph.deps.get(name)
    if ci_dep is None:
        ci, resolved = NOT_IN_CI, None
    else:
        resolved = newest(versions, ci_dep.spec, include_pre)
        ci = ci_version(installed, resolved)
    by, ci_by = graph.excluding(name, latest), graph.excluding(name, resolved)
    own_limit = set(by) <= {graph.root, *graph.own}
    # the project's own limit needs no name, unless CI installs past it
    named = by if {*by} & {*ci_by} or not own_limit else []
    labels = name_limiters(labels, named, ci_by)
    return Row(installed, in_range, latest, labels, ci, bool(ci_by), own_limit)


CI_SAME = "✓"
NOT_IN_CI = "-"  # CI does not install the package, see ci_project()
CI_UNKNOWN = "?"
CI_OUTSIDE = "*"  # after a version outside the range, see Row.ci_outside


def ci_version(installed: Version | None, in_range: Version | None) -> str:
    """What a fresh install (CI) resolves when it is not what is installed; CI_SAME when it is.

    The newest release within every requirer's range: a different version for a
    package behind, out of range or on a pre-release, the version a missing one
    gets. CI_UNKNOWN when no release within the range is known, as for a direct
    install, which is not looked up.
    """
    if in_range is None:
        return CI_UNKNOWN
    return CI_SAME if in_range == installed else str(in_range)


# -- rendering ---------------------------------------------------------------

_LOWER, _UPPER = (">=", ">"), ("<=", "<")

# A cell is text in styled pieces; the palette matches scripts/_ui.sh
Cell = list[tuple[str, str]]
_STYLES = {
    "bold": "\033[1m",
    "red": "\033[0;31m",
    "green": "\033[0;32m",
    "blue": "\033[0;34m",
    "gray": "\033[0;90m",
    # how far a newer release is from the installed one, see gap()
    "gap0": "\033[0;93m",  # bright yellow: within the same major
    "gap1": "\033[1;93m",  # bright bold yellow: one major behind
    "gap2": "\033[1;91m",  # bright bold red: two majors or more
    "ci": "\033[1;95m",  # bright bold magenta: CI resolves another version
    "muted": "\033[22;2m",  # dims the color before it, or the terminal's own
}
_RESET = "\033[0m"
_STATUS_STYLES = {
    UP_TO_DATE: "green",
    "out of range": "red",
    NO_FIT: "red",
    "missing": "red",
    "unknown": "gray",
    "local": "blue",
    "local pre-release": "blue",
    "pre-release": "blue",
}
# The ci column: green when CI installs what is installed, gray when nothing or not known
_CI_STYLES = {CI_SAME: "green", NOT_IN_CI: "gray", CI_UNKNOWN: "gray"}


MAJOR, MINOR, PATCH = 0, 1, 2


def distance(installed: Version, newer: Version) -> tuple[int, int]:
    """Where ``newer`` first differs from ``installed``, and by how many steps there.

    The level is MAJOR, MINOR or PATCH (any later component), counted from the
    first release component that is not zero: below 1.0 the minor is the major
    (0.5 to 0.6 is a major step), as semver treats it.
    """
    size = max(len(installed.release), len(newer.release), 3)
    a = (*installed.release, *(0,) * size)[:size]
    b = (*newer.release, *(0,) * size)[:size]
    lead: int | None = None
    for i, (x, y) in enumerate(zip(a, b, strict=True)):
        if lead is None and (x or y):
            lead = i
        if x != y:
            return min(i - (lead if lead is not None else i), PATCH), max(y - x, 0)
    return PATCH, 0  # same release, e.g. a post release


def gap(installed: Version, newer: Version) -> int:
    """Major steps from ``installed`` to ``newer``: 0 within the same major."""
    level, steps = distance(installed, newer)
    return steps if level == MAJOR else 0


def _gap_style(installed: Version, newer: Version) -> str:
    """gap0, gap1 or gap2 (two majors or more)."""
    return f"gap{min(gap(installed, newer), 2)}"


def _tightest(specs: list[Specifier], upper: bool) -> Specifier | None:
    """The strictest bound: highest lower or lowest upper; on a tie, the exclusive one."""
    if not specs:
        return None

    def key(s: Specifier) -> tuple[Version, bool]:
        """Order by version, then the exclusive bound as the stricter one."""
        exclusive = s.operator in (">", "<")
        return Version(s.version), (not exclusive if upper else exclusive)

    return min(specs, key=key) if upper else max(specs, key=key)


def _compatible(spec: Specifier) -> list[Specifier]:
    """``~=X.Y`` as its bounds, ``>=X.Y,<X+1`` (PEP 440); other specifiers as they are."""
    if spec.operator != "~=":
        return [spec]
    head = list(Version(spec.version).release[:-1])
    head[-1] += 1
    return [Specifier(f">={spec.version}"), Specifier(f"<{'.'.join(map(str, head))}")]


def bounds(spec: SpecifierSet) -> tuple[str, str]:
    """The floor and ceiling, with their operators; a ``>=`` floor is the bare version.

    An exact pin is the whole range: the floor shows it with its operator
    (``==2.13.0``) and the ceiling is empty; pins that differ, which cannot all
    hold, show each once. A wildcard pin (``==2.*``) is a range, so the bounds
    narrowing it stay: floor ``==2.*,2.10``, ceil ``<2.13``. ``!=`` exclusions are
    no bound and are left out (the ci and available columns still honour them).
    """
    try:
        specs = [s for each in spec for s in _compatible(each)]
        lower = _tightest([s for s in specs if s.operator in _LOWER], upper=False)
        upper = _tightest([s for s in specs if s.operator in _UPPER], upper=True)
    except InvalidVersion:
        return str(spec), ""
    pins = sorted({str(s) for s in specs if s.operator in ("==", "===")})
    if pins and _exact_pin(spec):
        return ",".join(pins), ""
    floor = (lower.version if lower.operator == ">=" else str(lower)) if lower else ""
    return ",".join(pins + ([floor] if floor else [])), str(upper) if upper else ""


# the local label setuptools-scm gives a build: g<sha>, .d<date> when dirty
_BUILD_LABEL = re.compile(r"(g[0-9a-f]+)?(\.?d\d{8})?")


def shown_version(version: Version) -> str:
    """The version as shown: without a build's local label, which is on no index.

    Other local labels stay: ``2.13.0+cu124`` and ``2.13.0+cpu`` are different builds.
    """
    if version.local is not None and _BUILD_LABEL.fullmatch(version.local):
        return version.public
    return str(version)


def _capped(row: Row) -> Version | None:
    """The newest release when it is outside the range and newer than the installed one."""
    if row.installed is None or row.newest is None:
        return None
    if row.newest > max(row.in_range or row.installed, row.installed):
        return row.newest
    return None


def available(row: Row) -> Cell:
    """The newest release if newer than the installed one: green when CI installs it,
    else colored by how far it is."""
    if row.installed is None or row.newest is None or row.newest <= row.installed:
        return []
    newest = str(row.newest)
    in_ci = row.ci == newest
    return [(newest, "green" if in_ci else _gap_style(row.installed, row.newest))]


def _label_style(row: Row, label: str) -> str:
    """The style of a status label: the color of the column it refers to.

    behind and limited are about the ci column, so they are in the ci color; capped
    is about available, so it is colored by the distance to that release.
    """
    kind = label.split(" ")[0]  # "capped by web (3 majors)" is a capped label
    if kind in ("behind", LIMITED):
        return "ci"
    capped = _capped(row)
    if kind == CAPPED and capped is not None and row.installed is not None:
        return _gap_style(row.installed, capped)
    return _STATUS_STYLES.get(label, "")


def _status_cell(row: Row) -> Cell:
    """The status, each label in its color."""
    cell: Cell = []
    for label in row.status:
        cell += [(", ", "")] if cell else []
        cell.append((label, _label_style(row, label)))
    return cell


def _to_change(row: Row, *labels: str) -> str:
    """The style of a column ``labels`` ask to change: the label's, if the row has one."""
    return next((_label_style(row, x) for x in row.status if x.startswith(labels)), "")


def _limit_styles(row: Row, spec: SpecifierSet) -> tuple[str, str]:
    """The styles of the floor and ceil of ``spec``: a pin is in the floor column.

    Only a limit that is the project's own and excludes the newest release has one.
    """
    if not row.own_limit or row.newest is None:
        return "", ""
    style = _to_change(row, CAPPED)
    blocking = {
        s.operator
        for each in spec
        for s in _compatible(each)
        if not s.contains(row.newest, prereleases=True)
    }
    return (
        style if blocking & {"==", "==="} else "",
        style if blocking & {*_UPPER} else "",
    )


_OPERATORS = re.compile(r"([<>=]+)")


def _bound_cell(bound: str, style: str) -> Cell:
    """A floor or ceil: its versions in ``style``, their operators in a muted shade of it."""
    muted = f"{style} muted".strip()
    parts = [part for part in _OPERATORS.split(bound) if part]
    return [(p, muted if _OPERATORS.fullmatch(p) else style) for p in parts]


class _Tree:
    """Lines of the report: the project's requirements, with their subtrees if deep."""

    def __init__(self, graph: Graph, rows: dict[str, Row], deep: bool) -> None:
        self.graph, self.rows, self.deep = graph, rows, deep
        self.roots = sorted(graph.edges.get(graph.root, {}).items())
        self.shown = {name for name, _ in self.roots}
        self.lines: list[list[Cell]] = []

    def build(self) -> list[list[Cell]]:
        """The cells of every line: package, floor, ceil, installed, ci, available, status.

        In the tree a line's range is what its parent requires, which shows where a
        cap comes from; the flat list shows every requirer's range combined, the one
        its status and ci value come from.
        """
        for name, spec in self.roots:
            self._line(name, spec if self.deep else self.graph.deps[name].spec, "", "")
        return self.lines

    def _range(
        self,
        lead: str,
        name: str,
        spec: SpecifierSet,
        top: bool,
        styles: tuple[str, str],
    ) -> list[Cell]:
        """The package and floor / ceil cells of a line, the bounds in ``styles``."""
        return [
            [(lead, "gray"), (name, "bold" if top else "")],
            *map(_bound_cell, bounds(spec), styles),
        ]

    def _line(self, name: str, spec: SpecifierSet, lead: str, indent: str) -> None:
        """A package's line, then its children under ``indent`` if deep."""
        row = self.rows[name]
        installed = shown_version(row.installed) if row.installed is not None else "-"
        mark = CI_OUTSIDE if row.ci_outside else ""
        self.lines.append(
            self._range(lead, name, spec, not lead, _limit_styles(row, spec))
            + [
                [(installed, _to_change(row, "missing", "out of range", "behind"))],
                [(row.ci, _CI_STYLES.get(row.ci, "ci")), (mark, "ci")],
                available(row),
                _status_cell(row),
            ]
        )
        if self.deep:
            self._children(name, indent)

    def _children(self, name: str, indent: str) -> None:
        """A package's requirements; one shown before is referred to, not expanded again."""
        children = sorted(self.graph.edges.get(name, {}).items())
        for i, (child, spec) in enumerate(children):
            last = i == len(children) - 1
            lead = indent + ("└── " if last else "├── ")
            if child in self.shown:
                where = "(top level)" if child in dict(self.roots) else "(above)"
                self.lines.append(
                    self._range(lead, child, spec, False, ("", ""))
                    + [[(where, "gray")], [], [], []]
                )
                continue
            self.shown.add(child)
            self._line(child, spec, lead, indent + ("    " if last else "│   "))


_HEADER = ["package", "floor", "ceil", "installed", "ci", "available", "status"]
_LEGEND = """\
ci: ✓ = CI installs the same version, - = CI does not install it, else the version it installs
    ? = not known, * = outside a limit CI does not have, which the status names (capped/limited by)
available: newest release, if newer than the installed one
status: ✓ = nothing to do, behind = upgrade the installed version, capped = raise the ceil,
    capped by a package = that package has to allow it first"""


def _plain(cell: Cell) -> str:
    """The cell's text, without styles."""
    return "".join(text for text, _ in cell)


def _paint(cell: Cell, color: bool) -> str:
    """The cell's text, with its styles when ``color``; "ci muted" is two of them."""
    return "".join(
        f"{''.join(_STYLES[s] for s in style.split())}{text}{_RESET}"
        if color and style and text
        else text
        for text, style in cell
    )


def render(graph: Graph, rows: dict[str, Row], deep: bool, color: bool) -> str:
    """The report as aligned columns, then the legend."""
    table = [[[(h, "bold")] for h in _HEADER], *_Tree(graph, rows, deep).build()]
    widths = [
        max(len(_plain(line[i])) for line in table) for i in range(len(_HEADER) - 1)
    ]
    lines = []
    for line in table:
        cells = [
            _paint(cell, color) + " " * (width - len(_plain(cell)))
            for cell, width in zip(line[:-1], widths, strict=True)
        ]
        lines.append(("  ".join(cells) + "  " + _paint(line[-1], color)).rstrip())
    return "\n".join(lines) + "\n\n" + _paint([(_LEGEND, "gray")], color)


# -- main --------------------------------------------------------------------


def _installed_version(name: str) -> Version | None:
    """The version installed in this interpreter; None if not installed."""
    try:
        return Version(metadata.version(name))
    except (metadata.PackageNotFoundError, InvalidVersion):
        return None


def _installed_requires(name: str) -> list[str] | None:
    """The installed distribution's Requires-Dist; None if not installed."""
    try:
        return metadata.requires(name)
    except metadata.PackageNotFoundError:
        return None


def _direct_install(name: str) -> bool:
    """Installed from a URL or local path (PEP 610), not from an index."""
    try:
        return metadata.distribution(name).read_text("direct_url.json") is not None
    except metadata.PackageNotFoundError:
        return False


def _own_extras(requirements: Iterable[str], own_name: str) -> set[str]:
    """The extras named by requirements on the project itself: ``proj[a,b]`` gives a and b."""
    extras: set[str] = set()
    for line in requirements:
        try:
            requirement = Requirement(line)
        except InvalidRequirement:
            continue
        if canonicalize_name(requirement.name) == own_name:
            extras |= {canonicalize_name(extra) for extra in requirement.extras}
    return extras


def _installed_groups(project: dict[str, Any], named: list[str]) -> set[str]:
    """``named`` and every group they or the base dependencies require through the
    project's own name, recursively, as pip expands ``proj[...]``. An extra the project
    does not declare is skipped, as pip skips it."""
    groups = project.get("optional-dependencies", {})
    by_extra = {canonicalize_name(name): name for name in groups}
    own_name = canonicalize_name(project["name"])
    pending = list(named) + [
        by_extra[extra]
        for extra in _own_extras(project.get("dependencies", []), own_name)
        if extra in by_extra
    ]
    found: set[str] = set()
    while pending:
        name = pending.pop()
        if name in found:
            continue
        found.add(name)
        pending += [
            by_extra[extra]
            for extra in _own_extras(groups[name], own_name)
            if extra in by_extra
        ]
    return found


def ci_project(project: dict[str, Any], ci_extras: list[str]) -> dict[str, Any]:
    """The [project] table as CI installs it: the optional groups in ``ci_extras``
    and those they bring in through the project's own extras.

    Raises ValueError for a named group the project does not declare.
    """
    groups = dict(project.get("optional-dependencies", {}))
    unknown = [name for name in ci_extras if name not in groups]
    if unknown:
        raise ValueError(
            f"no such optional-dependency group: {', '.join(map(repr, unknown))}"
        )
    installed = _installed_groups(project, ci_extras)
    return {
        **project,
        "optional-dependencies": {
            name: deps for name, deps in groups.items() if name in installed
        },
    }


def _graph(project: dict[str, Any]) -> tuple[Graph, list[str]]:
    """The project's requirements and the installed tree under them; and the direct ones."""
    graph = declared(collect_deps(project), canonicalize_name(project["name"]))
    graph.own = own_ranges(project)
    roots = list(graph.deps)
    return transitive(graph, _installed_requires), roots


def report(
    project: dict[str, Any],
    ci_extras: list[str],
    deep: bool,
    include_pre: bool,
    color: bool,
    versions: VersionsLookup,
) -> str:
    """The report for a loaded [project] table, CI installing the groups in ``ci_extras``.

    The whole installed tree is read either way (local metadata only), so a
    range is every requirer's, as a fresh install (CI) resolves it; only the
    lines shown are looked up on the index.
    """
    graph, roots = _graph(project)
    ci_graph, _ = _graph(ci_project(project, ci_extras))
    shown = list(graph.deps) if deep else roots
    direct = {name for name in shown if _direct_install(name)}
    # missing packages too: the ci column shows what a fresh install gets for them
    wanted = [n for n in shown if n not in direct]
    rows = build_rows(
        graph,
        ci_graph,
        shown,
        _installed_version,
        lookup_all(wanted, versions),
        direct,
        include_pre,
    )
    return render(graph, rows, deep, color)


def use_color(no_color: bool) -> bool:
    """Color on a terminal unless --no-color or NO_COLOR (https://no-color.org/)."""
    return not no_color and not os.environ.get("NO_COLOR") and sys.stdout.isatty()


def _groups(value: str) -> list[str]:
    """argparse type for --ci-extras: comma-separated group names; empty for none."""
    return [name.strip() for name in value.split(",") if name.strip()]


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """--deep, --include-pre, --no-color and --ci-extras."""
    parser = argparse.ArgumentParser(
        description="Report installed versus newest dependencies."
    )
    parser.add_argument(
        "--deep", action="store_true", help="show the whole dependency tree"
    )
    parser.add_argument("--include-pre", action="store_true", help="count pre-releases")
    parser.add_argument("--no-color", action="store_true", help="plain text, no colors")
    parser.add_argument(
        "--ci-extras",
        type=_groups,
        metavar="GROUPS",
        help="the optional-dependency groups CI installs, comma-separated "
        "(default: every group)",
    )
    return parser.parse_args(argv)


def _load_project() -> dict[str, Any]:
    """The [project] table of ./pyproject.toml."""
    with open("pyproject.toml", "rb") as f:
        project: dict[str, Any] = tomllib.load(f)["project"]
    return project


def _pip_check() -> str:
    """What ``pip check`` says about the installed packages."""
    result = subprocess.run(
        [sys.executable, "-m", "pip", "--disable-pip-version-check", "check"],
        capture_output=True,
        text=True,
        check=False,
    )
    return (result.stdout or result.stderr).rstrip()


def main(argv: list[str] | None = None) -> int:
    """Print the report for ./pyproject.toml; 2 if it cannot be read."""
    args = _parse_args(argv)
    color = use_color(args.no_color)
    try:
        project = _load_project()
    except (OSError, tomllib.TOMLDecodeError, KeyError) as e:
        print(f"deps: cannot read pyproject.toml: {e!r}", file=sys.stderr)
        return 2
    groups = list(project.get("optional-dependencies", {}))
    try:
        text = report(
            project,
            groups if args.ci_extras is None else args.ci_extras,
            args.deep,
            args.include_pre,
            color,
            lambda name: pip_versions(name, args.include_pre),
        )
    except (KeyError, InvalidRequirement) as e:
        print(f"deps: cannot read pyproject.toml: {e!r}", file=sys.stderr)
        return 2
    except ValueError as e:  # a --ci-extras group the project does not declare
        print(f"deps: --ci-extras: {e}", file=sys.stderr)
        return 2
    print(text)
    check = _pip_check()
    style = "green" if check.startswith("No broken requirements") else "red"
    print("\npip check: " + _paint([(check, style)], color))
    return 0


if __name__ == "__main__":
    sys.exit(main())

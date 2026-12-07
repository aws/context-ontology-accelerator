#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fail if a connector's shaded jar embeds jackson-databind or guava below its advisory floor.

Maven's dependency tree and the enforcer's `bannedDependencies` rule see declared
dependencies only. A dependency that shades its own copy (the Databricks JDBC driver
relocates Jackson and Guava under com.databricks.internal) is invisible to both, but
jar-content scanners still report it. This reads what those scanners read: every
embedded pom.properties and every Jackson databind PackageVersion class, relocated or not.

usage: connector_jar_advisory_check.py <shaded jar or target dir>...

Run from connectors/ after `mvn clean package`. A target dir means its one shaded jar
(the shade plugin's original-*.jar is skipped).
"""

from __future__ import annotations

import re
import sys
import zipfile
from pathlib import Path
from typing import NamedTuple

# Lowest fixed release per release line, then per major version for lines not listed (2.19,
# 2.20 and 3.0 got no fixed release). A major above every listed one takes the highest floor.
# jackson-databind: CVE-2026-110879 (#6287 in Jackson's VERSION-2.x and 3.x release notes; the
# pom.properties and PackageVersion patterns match 3.x's tools.jackson coordinates too).
# guava: CVE-2026-102554 (GHSA-xxph-c9ww-hj94).
_Floors = tuple[dict[tuple[int, int], tuple[int, ...]], dict[int, tuple[int, ...]]]
_FLOORS: dict[str, _Floors] = {
    "jackson-databind": (
        {(2, 18): (2, 18, 12), (2, 21): (2, 21, 8), (2, 22): (2, 22, 4), (3, 1): (3, 1, 8), (3, 2): (3, 2, 4)},
        {2: (2, 23, 0), 3: (3, 3, 0)},
    ),
    "guava": ({}, {33: (33, 7, 2)}),
}

_RELOCATED_DATABRICKS_JACKSON = (
    "#1489: the Databricks JDBC driver bundles its own jackson-databind and no driver release "
    "bundles a fixed one yet. Drop these entries when a driver bump brings one."
)

# (jar name prefix, entry, exact version) -> reason. Exact, so a driver change that moves the
# bundled version either clears the finding or fails here until someone re-decides.
EXCEPTIONS: dict[tuple[str, str, str], str] = {
    (
        "databricks-connector-",
        "com/databricks/internal/fasterxml/jackson/databind/cfg/PackageVersion.class",
        "2.18.11",
    ): _RELOCATED_DATABRICKS_JACKSON,
    # The driver's pom.properties wins the shade merge over the connector's own Jackson, which
    # the enforcer and the unrelocated PackageVersion class cover.
    (
        "databricks-connector-",
        "META-INF/maven/com.fasterxml.jackson.core/jackson-databind/pom.properties",
        "2.18.11",
    ): _RELOCATED_DATABRICKS_JACKSON,
}

_POM_PROPERTIES = re.compile(r"META-INF/maven/[^/]+/(?P<artifact>[^/]+)/pom\.properties")
_PACKAGE_VERSION = re.compile(r"(?:.+/)?jackson/databind/cfg/PackageVersion\.class")
_CLASS_VERSION = re.compile(rb"(?<![0-9.])(\d+\.\d+\.\d+)(?![0-9])")


class Embedded(NamedTuple):
    entry: str
    artifact: str
    version: str


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version.split("-")[0]))


def below_floor(artifact: str, version: str) -> bool:
    per_line, per_major = _FLOORS[artifact]
    key = version_key(version)
    floor = per_line.get(key[:2]) or per_major.get(key[0]) or max(per_major.values())
    return key < floor


def _pom_version(data: bytes) -> str:
    for line in data.decode("utf-8", "replace").splitlines():
        if line.startswith("version="):
            version = line.partition("=")[2].strip()
            return version if re.match(r"\d", version) else "unknown"
    return "unknown"


def _class_version(data: bytes) -> str:
    found = {match.decode() for match in _CLASS_VERSION.findall(data)}
    return found.pop() if len(found) == 1 else "unknown"


def embedded_versions(jar: zipfile.ZipFile) -> list[Embedded]:
    found = []
    for info in jar.infolist():
        pom = _POM_PROPERTIES.fullmatch(info.filename)
        if pom and pom["artifact"] in _FLOORS:
            found.append(Embedded(info.filename, pom["artifact"], _pom_version(jar.read(info))))
        elif _PACKAGE_VERSION.fullmatch(info.filename):
            found.append(Embedded(info.filename, "jackson-databind", _class_version(jar.read(info))))
    return found


def check_jar(path: Path) -> list[str]:
    """Return the errors for one jar: findings below a floor, and exceptions no longer needed."""
    applicable = {key: reason for key, reason in EXCEPTIONS.items() if path.name.startswith(key[0])}
    used = set()
    errors = []
    with zipfile.ZipFile(path) as jar:
        for item in embedded_versions(jar):
            key = next((k for k in applicable if k[1:] == (item.entry, item.version)), None)
            if key:
                used.add(key)
                print(f"{path.name}: {item.entry} {item.artifact} {item.version} EXCEPTION ({applicable[key]})")
            elif item.version == "unknown" or below_floor(item.artifact, item.version):
                errors.append(f"{path.name}: {item.entry} embeds {item.artifact} {item.version}, below its floor")
    errors.extend(f"{path.name}: stale exception, {k[1]} {k[2]} not found" for k in applicable if k not in used)
    return errors


def _shaded_jars(arg: str) -> list[Path]:
    path = Path(arg)
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise SystemExit(f"ERROR: {path} is neither a jar nor a target dir; build the connectors first")
    jars = sorted(p for p in path.glob("*.jar") if not p.name.startswith("original-"))
    if len(jars) != 1:
        raise SystemExit(f"ERROR: expected exactly one shaded jar in {path}, found {[p.name for p in jars]}")
    return jars


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    errors = [error for arg in argv for jar in _shaded_jars(arg) for error in check_jar(jar)]
    for error in errors:
        print(f"ERROR: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

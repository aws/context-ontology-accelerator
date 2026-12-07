# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The connector jar advisory check reads embedded Jackson/Guava versions, relocated copies included."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "connector_jar_advisory_check.py"
_spec = importlib.util.spec_from_file_location("connector_jar_advisory_check", _SCRIPT)
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

_DATABIND = "com/fasterxml/jackson/databind/cfg/PackageVersion.class"
_RELOCATED = "com/databricks/internal/fasterxml/jackson/databind/cfg/PackageVersion.class"
_DATABIND_POM = "META-INF/maven/com.fasterxml.jackson.core/jackson-databind/pom.properties"
_GUAVA_POM = "META-INF/maven/com.google.guava/guava/pom.properties"


def _package_version(version: str) -> bytes:
    # The constant-pool strings javac emits for Jackson's generated PackageVersion.
    strings = [version, "com.fasterxml.jackson.core", "jackson-databind", "com/fasterxml/jackson/core/Versioned"]
    return b"\xca\xfe\xba\xbe" + b"".join(b"\x01" + len(s).to_bytes(2, "big") + s.encode() for s in strings)


def _pom(version: str) -> bytes:
    return f"artifactId=x\ngroupId=y\nversion={version}\n".encode()


def _jar(path: Path, entries: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as jar:
        for name, data in entries.items():
            jar.writestr(name, data)
    return path


def _run(*args: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(_SCRIPT), *map(str, args)], capture_output=True, text=True, check=False)


def _clean(**extra: bytes) -> dict[str, bytes]:
    clean = {_DATABIND: _package_version("2.22.4"), _DATABIND_POM: _pom("2.22.4"), _GUAVA_POM: _pom("33.7.2-jre")}
    return {**clean, **extra}


def _databricks_exceptions() -> dict[str, str]:
    return {entry: version for prefix, entry, version in check.EXCEPTIONS if prefix == "databricks-connector-"}


@pytest.mark.parametrize(
    ("artifact", "version", "below"),
    [
        ("jackson-databind", "2.18.11", True),
        ("jackson-databind", "2.18.12", False),
        ("jackson-databind", "2.21.7", True),
        ("jackson-databind", "2.21.8", False),
        ("jackson-databind", "2.22.3", True),
        ("jackson-databind", "2.22.4", False),
        # 2.19 and 2.20 got no fixed release: only the default floor applies.
        ("jackson-databind", "2.20.2", True),
        ("jackson-databind", "2.23.0", False),
        ("jackson-databind", "3.0.4", True),
        ("jackson-databind", "3.1.7", True),
        ("jackson-databind", "3.1.8", False),
        ("jackson-databind", "3.2.3", True),
        ("jackson-databind", "3.2.4", False),
        ("jackson-databind", "3.3.0", False),
        ("jackson-databind", "4.0.0", False),
        ("jackson-databind", "1.9.13", True),
        ("guava", "33.0.0-jre", True),
        ("guava", "33.7.1-jre", True),
        ("guava", "33.7.2-jre", False),
        ("guava", "33.7.2-android", False),
    ],
)
def test_floors_are_per_release_line(artifact, version, below):
    assert check.below_floor(artifact, version) is below


def test_clean_jar_passes(tmp_path):
    result = _run(_jar(tmp_path / "example-connector-1.0.0.jar", _clean()))

    assert result.returncode == 0, result.stderr


def test_relocated_jackson_below_the_floor_fails(tmp_path):
    jar = _jar(tmp_path / "example-connector-1.0.0.jar", _clean(**{_RELOCATED: _package_version("2.18.8")}))

    result = _run(jar)

    assert result.returncode == 1
    assert f"{_RELOCATED} embeds jackson-databind 2.18.8" in result.stderr


def test_relocated_guava_pom_below_the_floor_fails(tmp_path):
    jar = _jar(tmp_path / "example-connector-1.0.0.jar", _clean(**{_GUAVA_POM: _pom("33.0.0-jre")}))

    result = _run(jar)

    assert result.returncode == 1
    assert "guava 33.0.0-jre" in result.stderr


def test_artifacts_without_a_floor_are_ignored(tmp_path):
    # jackson-datatype-guava's directory name ends in "guava" but it is not Guava.
    pom = "META-INF/maven/com.fasterxml.jackson.datatype/jackson-datatype-guava/pom.properties"
    jar = _jar(tmp_path / "example-connector-1.0.0.jar", _clean(**{pom: _pom("2.18.6")}))

    assert _run(jar).returncode == 0


def test_unreadable_package_version_fails(tmp_path):
    jar = _jar(tmp_path / "example-connector-1.0.0.jar", _clean(**{_RELOCATED: b"no version here"}))

    result = _run(jar)

    assert result.returncode == 1
    assert "jackson-databind unknown" in result.stderr


def test_databricks_exception_applies_only_at_its_exact_version(tmp_path):
    exceptions = _databricks_exceptions()
    assert set(exceptions) == {_RELOCATED, _DATABIND_POM}
    excepted = {_RELOCATED: _package_version(exceptions[_RELOCATED]), _DATABIND_POM: _pom(exceptions[_DATABIND_POM])}
    passing = _jar(tmp_path / "a" / "databricks-connector-1.0.0.jar", _clean(**excepted))
    other = _jar(
        tmp_path / "b" / "databricks-connector-1.0.0.jar",
        _clean(**{**excepted, _RELOCATED: _package_version("2.18.7")}),
    )

    assert _run(passing).returncode == 0, _run(passing).stderr
    result = _run(other)
    assert result.returncode == 1
    assert f"{_RELOCATED} embeds jackson-databind 2.18.7" in result.stderr


def test_databricks_exception_does_not_cover_other_jars(tmp_path):
    version = _databricks_exceptions()[_RELOCATED]
    jar = _jar(tmp_path / "example-connector-1.0.0.jar", _clean(**{_RELOCATED: _package_version(version)}))

    assert _run(jar).returncode == 1


def test_stale_exception_fails(tmp_path):
    # A driver that bundles a fixed (or different) copy must clear the exception, not keep it.
    jar = _jar(tmp_path / "databricks-connector-1.0.0.jar", _clean())

    result = _run(jar)

    assert result.returncode == 1
    assert "stale exception" in result.stderr


def test_target_dir_means_its_shaded_jar(tmp_path):
    target = tmp_path / "target"
    _jar(target / "original-example-connector-1.0.0.jar", {_DATABIND: _package_version("2.18.8")})
    _jar(target / "example-connector-1.0.0.jar", _clean())

    assert _run(target).returncode == 0


def test_target_dir_with_two_shaded_jars_fails(tmp_path):
    target = tmp_path / "target"
    _jar(target / "a-1.0.0.jar", _clean())
    _jar(target / "b-1.0.0.jar", _clean())

    result = _run(target)

    assert result.returncode != 0
    assert "expected exactly one shaded jar" in result.stderr


def test_missing_path_fails_with_a_message(tmp_path):
    result = _run(tmp_path / "databricks" / "target")

    assert result.returncode != 0
    assert "neither a jar nor a target dir" in result.stderr


def test_unresolved_pom_version_fails(tmp_path):
    jar = _jar(tmp_path / "example-connector-1.0.0.jar", _clean(**{_GUAVA_POM: _pom("${revision}")}))

    result = _run(jar)

    assert result.returncode == 1
    assert "guava unknown" in result.stderr

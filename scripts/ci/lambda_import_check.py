# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fail when a Python Lambda's handler cannot be imported from its own bundle's dependencies.

Usage: python scripts/ci/lambda_import_check.py CDK_OUT_DIR BUNDLE_MANIFEST

Run after ``COA_PYTHON_BUNDLE_MANIFEST=BUNDLE_MANIFEST cdk synth -o CDK_OUT_DIR`` with bundling
off. Each Python function in the templates whose code ``bundlePython`` built is matched to its bundle
inputs by S3 key. For each lock file a clean venv is built from that lock alone, plus the boto3 the
Lambda runtime provides, and each handler is imported as a cold start does: the bundle's source dirs
on the path and the function's environment, with CloudFormation references replaced by placeholders.

The handler's lazy imports are checked too: ``scripts/image_import_check.py`` lists the third-party
modules reachable from it, including imports inside functions, and each top-level package the venv
cannot import must be in ``ci/lambda-import-baseline.json`` for that lock. Those entries were
recorded when the check was added and are not known to be reachable at run time.

The dev venv has every workspace dependency, so unit tests cannot catch a module missing from one
bundle's lock: on Nov 20 the metric Lambda failed on a request path that reached pyshacl, which only
libs/common declared. These fail the check: an ImportError at cold start, a handler the module does
not define, a probe that crashes or times out, and a new unimportable package. Any other import-time
error, usually from a placeholder value, is reported without failing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
BASELINE = ROOT / "ci" / "lambda-import-baseline.json"
RUNTIME_CONSTRAINTS = ROOT / "infra" / "lib" / "utils" / "lambda-runtime-constraints.txt"
# The Lambda runtime provides these; bundlePython deletes them from every bundle.
RUNTIME_PACKAGES = ["boto3", "botocore", "s3transfer", "jmespath", "urllib3"]
PLACEHOLDER = "placeholder-from-lambda-import-check"
PROBE_TIMEOUT_SECONDS = 120
# Exit codes of the cold-start probe below. Any other code (a signal, a crash) is a failure.
IMPORTED, IMPORT_FAILED, OTHER_ERROR, HANDLER_MISSING = 0, 3, 4, 5
PROBE = f"""
import importlib, sys, traceback
module, _, attr = sys.argv[1].rpartition(".")
try:
    loaded = importlib.import_module(module)
except ImportError:
    traceback.print_exc()
    sys.exit({IMPORT_FAILED})
except BaseException:
    traceback.print_exc()
    sys.exit({OTHER_ERROR})
if not callable(getattr(loaded, attr, None)):
    print(f"{{module}} defines no callable {{attr!r}}", file=sys.stderr)
    sys.exit({HANDLER_MISSING})
"""

# Prints, as JSON, the top-level packages the handler's import closure names that this venv cannot
# import, and the modules that raised something else on import.
CLOSURE_PROBE = """
import importlib, json, sys
sys.path.insert(0, sys.argv[2])
from image_import_check import third_party_imports
missing, errored = set(), {}
for module in third_party_imports([sys.argv[1].rpartition(".")[0]]):
    try:
        importlib.import_module(module)
    except ImportError:
        missing.add(module.split(".")[0])
    except BaseException as exc:
        errored[module] = f"{type(exc).__name__}: {exc}"[:200]
print(json.dumps({"missing": sorted(missing), "errored": errored}))
"""


class Function(NamedTuple):
    name: str
    handler: str
    environment: dict[str, str]
    src_dirs: tuple[str, ...]


class Probe(NamedTuple):
    """What the two probes found for one function."""

    cold_status: str
    cold_detail: str
    missing: frozenset[str]
    errored: dict[str, str]


def python_functions(cdk_out: Path) -> list[tuple[str, str, dict, str]]:
    """(stack/logical id, handler, environment, S3 key) of every Python function deployed from an S3 asset."""
    found = []
    for template in sorted(cdk_out.glob("*.template.json")):
        for logical_id, resource in json.loads(template.read_text()).get("Resources", {}).items():
            props = resource.get("Properties", {})
            is_python = str(props.get("Runtime", "")).startswith("python")
            if resource.get("Type") != "AWS::Lambda::Function" or not is_python:
                continue
            key = props.get("Code", {}).get("S3Key")
            if isinstance(key, str):
                variables = (props.get("Environment") or {}).get("Variables") or {}
                name = f"{template.name.removesuffix('.template.json')}/{logical_id}"
                found.append((name, props["Handler"], variables, key))
    return found


def environment(variables: dict) -> dict[str, str]:
    """The function's environment, with each CloudFormation reference replaced by a placeholder."""
    return {k: v if isinstance(v, str) else PLACEHOLDER for k, v in variables.items()}


def functions_by_lock(cdk_out: Path, manifest: Path) -> tuple[dict[str | None, list[Function]], list[str]]:
    inputs = {entry["objectKey"]: entry for entry in map(json.loads, manifest.read_text().splitlines())}
    by_lock: dict[str | None, list[Function]] = defaultdict(list)
    unmatched = []
    for name, handler, variables, key in python_functions(cdk_out):
        entry = inputs.get(key)
        if entry is None:
            unmatched.append(name)
            continue
        function = Function(name, handler, environment(variables), tuple(entry["srcDirs"]))
        by_lock[entry["requirementsFile"]].append(function)
    return by_lock, unmatched


def build_venv(requirements: str | None, venv: Path) -> None:
    subprocess.run(["uv", "venv", "--quiet", "--python", "3.12", str(venv)], check=True)  # noqa: S603, S607
    # As bundlePython installs: --no-config keeps the workspace's `>=` constraint floors out of hash mode.
    install = ["uv", "pip", "install", "--quiet", "--no-config", "--only-binary", ":all:"]
    install += ["--python", str(venv / "bin" / "python")]
    if requirements:
        pinning = ["--require-hashes"] if requirements.endswith(".lock.txt") else ["-c", str(RUNTIME_CONSTRAINTS)]
        subprocess.run([*install, *pinning, "-r", requirements], check=True)  # noqa: S603
    subprocess.run([*install, "-c", str(RUNTIME_CONSTRAINTS), *RUNTIME_PACKAGES], check=True)  # noqa: S603


def probe_env(function: Function) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        # bundlePython copies the src dirs into one root in order, so a later dir's file wins.
        "PYTHONPATH": os.pathsep.join(reversed(function.src_dirs)),
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_REGION": "us-east-1",
        "AWS_EC2_METADATA_DISABLED": "true",
        **function.environment,
    }


def _run(python: Path, function: Function, code: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [str(python), "-c", code, function.handler, *args],
        env=probe_env(function),
        cwd=python.parent,
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT_SECONDS,
        check=False,
    )


def cold_status(returncode: int) -> str:
    """``ok``, ``warning`` (an import-time error other than ImportError) or ``FAILED`` (anything else)."""
    return {IMPORTED: "ok", OTHER_ERROR: "warning"}.get(returncode, "FAILED")


def probe(python: Path, function: Function) -> Probe:
    try:
        result = _run(python, function, PROBE)
        closure = _run(python, function, CLOSURE_PROBE, str(ROOT / "scripts"))
    except subprocess.TimeoutExpired:
        return Probe("FAILED", f"import timed out after {PROBE_TIMEOUT_SECONDS}s", frozenset(), {})
    status, detail = cold_status(result.returncode), "\n    ".join(result.stderr.strip().splitlines()[-6:])
    if closure.returncode != 0:
        tail = "\n    ".join(closure.stderr.strip().splitlines()[-6:])
        return Probe("FAILED", f"closure probe failed\n    {tail}", frozenset(), {})
    found = json.loads(closure.stdout)
    return Probe(status, detail, frozenset(found["missing"]), found["errored"])


def verdict(found: Probe, allowed: set[str]) -> tuple[str, list[str]]:
    """The function's status and the lines explaining it."""
    status, lines = found.cold_status, [found.cold_detail] if found.cold_status != "ok" else []
    if new := sorted(found.missing - allowed):
        status = "FAILED"
        lines.insert(0, f"reaches packages this bundle does not ship: {', '.join(new)}")
    if found.errored and status == "ok":
        status = "warning"
    lines += [f"import of {module} raised {error}" for module, error in sorted(found.errored.items())]
    return status, lines


def check_lock(functions: list[Function], python: Path, allowed: set[str]) -> tuple[int, set[str]]:
    """Failures among the lock's functions, and the unimportable packages their closures name."""
    failed, seen = 0, set()
    for function in functions:
        found = probe(python, function)
        seen |= found.missing
        status, lines = verdict(found, allowed)
        failed += status == "FAILED"
        print(f"[{status}] {function.name}: {function.handler}")
        for line in lines:
            print(f"    {line}")
    return failed, seen


def main() -> int:
    cdk_out, manifest = Path(sys.argv[1]), Path(sys.argv[2])
    by_lock, unmatched = functions_by_lock(cdk_out, manifest)
    baseline = json.loads(BASELINE.read_text())
    failed = 0
    for n, (lock, functions) in enumerate(sorted(by_lock.items(), key=lambda item: str(item[0]))):
        lock_name = str(Path(lock).relative_to(ROOT)) if lock else "none"
        print(f"== {lock_name}")
        allowed = set(baseline.get(lock_name, []))
        venv = cdk_out / "lambda-import-venvs" / str(n)
        build_venv(lock, venv)
        lock_failed, seen = check_lock(functions, venv / "bin" / "python", allowed)
        failed += lock_failed
        if stale := allowed - seen:
            print(f"    no longer reached, remove from {BASELINE.name}: {', '.join(sorted(stale))}")
    checked = sum(map(len, by_lock.values()))
    print(f"{checked} functions checked, {failed} failed")
    print("not built by bundlePython, not checked:", ", ".join(unmatched) or "none")
    if not checked:
        print(f"no function matched {manifest}: was COA_PYTHON_BUNDLE_MANIFEST set for the synth?")
        return 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

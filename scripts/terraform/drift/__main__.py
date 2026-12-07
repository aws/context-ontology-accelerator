# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Run the drift check: synth, convert, mock-apply both sides of every root, compare, report.

  PYTHONPATH=scripts/terraform python3 -m drift [--case dev] [--root sources] [--cdk-tf "cdk-tf"] [--report FILE]

Exit 0 when nothing drifted, 1 on drift (or a stale or invalid allowlist or map entry), 2 when the check
could not run.

With one or more cases split across CI jobs via --case, no single job's run sees enough of what was
used to call anything stale; a later run reconciles across every job's --report output instead:

  PYTHONPATH=scripts/terraform python3 -m drift --reconcile-stale a.json --reconcile-stale b.json
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

from drift.allow import AllowError, Entry, explain, load_allow, load_map
from drift.cases import Case, CaseError, load_cases, terraform_roots
from drift.compare import Difference, compare
from drift.mockrun import (
    MockRunError,
    copy_outside,
    create_placeholders,
    declared_variables,
    external_inputs,
    filter_tfvars,
    lambda_zip_names,
    mock_region,
    mock_root,
    plugin_cache,
)
from drift.normalize import TokenRef, normalize
from drift.pair import PairingError, pair

REPO = Path(__file__).resolve().parents[3]
DRIFT = REPO / "terraform/drift"
# A hung synth, convert or terraform init (a stalled provider download) must not hold a run for
# an hour: the case-start print below names which case and stage was running, but only a timeout
# turns "stuck" into a diagnosable CouldNotRun instead of silence until the job's own timeout.
INIT_TIMEOUT_S = 600


def _compare_pool_size() -> int:
    """Workers for the compare step's ThreadPoolExecutor.

    os.cpu_count() reads the node's core count, not a Kubernetes pod's CPU limit (a CFS quota
    throttles execution without changing /proc/cpuinfo), so on ci/merge-request.yml's
    .resources-large tier (4 CPUs) it returned 48 on the runner node, launching every root's mock
    apply at once instead of in batches the pod can actually run concurrently; confirmed the likely
    cause of one observed OOM kill (job 26782751). KUBERNETES_CPU_LIMIT is that tier's own variable
    (.gitlab-ci.yml), already exposed as an env var in the job; read it when present, since it is
    the one number that reflects what this process can really use. Off CI, with no such limit, fall
    back to the node's own count.
    """
    if limit := os.environ.get("KUBERNETES_CPU_LIMIT"):
        try:
            return max(1, int(float(limit.removesuffix("m")) / (1000 if limit.endswith("m") else 1)))
        except ValueError:
            pass
    return os.cpu_count() or 4


# Local untracked files that would change what the hand side applies.
HAND_IGNORE = shutil.ignore_patterns(
    ".terraform", "build", "*_override.tf", "*.tfstate*", "terraform.tfvars", "*.auto.tfvars"
)


class CouldNotRun(RuntimeError):
    pass


def _clear(path: Path) -> None:
    # No ignore_errors: a directory that cannot be cleared must stop the run, not leave stale output.
    if path.exists():
        shutil.rmtree(path)


def _clean_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_") and k != "CDK_DEFAULT_ACCOUNT"}
    env.update(
        {
            "AWS_CONFIG_FILE": "/nonexistent",
            "AWS_SHARED_CREDENTIALS_FILE": "/nonexistent",
            "AWS_EC2_METADATA_DISABLED": "true",
        }
    )
    env.update(extra)
    return env


# The aws-cdk CLI whose injected context keys synth reproduces (captured with `cdk synth --app 'env > file'`).
CLI_CONTEXT_FROM = "2.1127.0"


def synth(case: Case, out: Path) -> None:
    # The app itself, not `cdk synth`: the CLI sets aws:cdk:bundling-stacks to ["**"] over any -c flag, so every
    # asset would be bundled. The other keys are the ones the CLI_CONTEXT_FROM CLI injects.
    infra = REPO / "infra"
    installed = json.loads((infra / "node_modules/aws-cdk/package.json").read_text())["version"]
    if installed != CLI_CONTEXT_FROM:
        raise CouldNotRun(
            f"aws-cdk {installed} is installed but synth injects the context keys of {CLI_CONTEXT_FROM}: "
            "recapture the keys the CLI passes the app and update CLI_CONTEXT_FROM"
        )
    cdk_json = json.loads((infra / "cdk.json").read_text())
    context = {
        **cdk_json.get("context", {}),
        **case.context,
        "aws:cdk:enable-path-metadata": True,
        "aws:cdk:enable-asset-metadata": True,
        "aws:cdk:version-reporting": True,
        "aws:cdk:bundling-stacks": [],
    }
    env = _clean_env(
        {
            "CDK_OUTDIR": str(out),
            "CDK_CONTEXT_JSON": json.dumps(context),
            "CDK_DEFAULT_REGION": "us-east-1",
            "AWS_REGION": "us-east-1",
            "CDK_DISABLE_CLI_TELEMETRY": "true",
        }
    )
    cmd = shlex.split(cdk_json["app"])
    if cmd[0] == "npx":
        # The local install only: npx would fetch a missing tool from the registry.
        cmd = [str(infra / "node_modules/.bin" / cmd[1]), *cmd[2:]]
    try:
        proc = subprocess.run(
            cmd, cwd=infra, env=env, capture_output=True, text=True, check=False, timeout=INIT_TIMEOUT_S
        )
    except subprocess.TimeoutExpired as exc:
        raise CouldNotRun(f"case {case.name}: cdk synth timed out after {INIT_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        raise CouldNotRun(f"case {case.name}: cdk synth failed:\n{proc.stdout[-2000:]}{proc.stderr[-4000:]}")
    manifest = out / "manifest.json"
    if not manifest.is_file():
        raise CouldNotRun(f"case {case.name}: the app wrote no {manifest}")
    # A lookup (Vpc.fromLookup) the CLI would perform and synthesize again; run directly, nothing does.
    if missing := json.loads(manifest.read_text()).get("missing"):
        keys = ", ".join(m.get("key", "?") for m in missing)
        raise CouldNotRun(f"case {case.name}: synth needs a context lookup, which needs credentials: {keys}")
    stage_skipped_assets(out)


def stage_skipped_assets(out: Path) -> None:
    """Point each asset whose bundling was skipped at a placeholder in the assembly.

    Skipped, its source is the bundling input (an absolute path, often the repo root), which cdk-tf refuses to
    publish. The mock apply uploads nothing and the code itself is not compared, so a placeholder serves.
    """
    for manifest in out.glob("*.assets.json"):
        doc = json.loads(manifest.read_text())
        changed = False
        for asset_hash, asset in doc.get("files", {}).items():
            source = asset.get("source", {})
            if Path(source.get("path", "")).is_absolute():
                placeholder = out / f"asset.{asset_hash}"
                placeholder.mkdir(exist_ok=True)
                (placeholder / "PLACEHOLDER").write_text("drift check: bundling skipped\n")
                source["path"] = placeholder.name
                changed = True
        if changed:
            manifest.write_text(json.dumps(doc, indent=2))


def convert(case: Case, cdk_tf: str, cdk_out: Path, out: Path) -> None:
    cmd = [
        *shlex.split(cdk_tf),
        "convert",
        "--cdk-out",
        str(cdk_out),
        "--all-stacks",
        "--no-llm-fallback",
        "--fail-on-blockers",
        "--output",
        str(out),
    ]
    try:
        proc = subprocess.run(
            cmd, env=_clean_env({}), capture_output=True, text=True, check=False, timeout=INIT_TIMEOUT_S
        )
    except subprocess.TimeoutExpired as exc:
        raise CouldNotRun(f"case {case.name}: cdk-tf convert timed out after {INIT_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        raise CouldNotRun(f"case {case.name}: cdk-tf convert failed:\n{proc.stdout[-4000:]}{proc.stderr[-4000:]}")


def _init(root: Path, terraform: str) -> None:
    cmd = [terraform, "init", "-backend=false", "-input=false", "-no-color"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=root,
            env=_clean_env({"TF_PLUGIN_CACHE_DIR": str(plugin_cache())}),
            capture_output=True,
            text=True,
            check=False,
            timeout=INIT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise CouldNotRun(f"terraform init timed out after {INIT_TIMEOUT_S}s in {root}") from exc
    if proc.returncode != 0:
        raise CouldNotRun(f"terraform init failed in {root}:\n{proc.stdout[-2000:]}{proc.stderr[-2000:]}")


@dataclass(frozen=True)
class Prepared:
    """A root whose two sides are copied, given their inputs and initialized, ready for the mock applies."""

    root: str
    gen_dir: Path
    hand: Path
    var_files: list[Path]
    gen_inputs: Path
    input_refs: dict[str, TokenRef]


def prepare_root(
    case: Case, root: str, gen_dir: Path, scratch: Path, terraform: str, tree: Path | None = None
) -> Prepared:
    _clear(scratch)  # a reused --work directory
    hand_tree = scratch / "hand" / "terraform"
    # The whole tree, so a root's relative paths to shared files resolve.
    shutil.copytree(REPO / "terraform", hand_tree, ignore=HAND_IGNORE)
    hand = hand_tree / root
    copy_outside(REPO / "terraform" / root, hand)
    create_placeholders(hand, lambda_zip_names(tree, gen_dir.name) if tree else [])
    vars_dir = scratch / "vars"
    vars_dir.mkdir()
    declared = declared_variables(hand)
    var_files: list[Path] = []
    for i, src in enumerate([REPO / "terraform/envs/dev.tfvars", DRIFT / "inputs.tfvars", *case.tfvars]):
        dst = vars_dir / f"{i}.tfvars"
        try:
            dst.write_text(filter_tfvars(src.read_text(), declared))
        except MockRunError as exc:
            raise CouldNotRun(f"{src}: {exc}") from exc
        var_files.append(dst)
    # The hand root's provider versions on both sides: a newer provider's extra attributes would differ.
    lock = hand / ".terraform.lock.hcl"
    if not lock.is_file():
        raise CouldNotRun(f"case {case.name}: hand root {root} has no .terraform.lock.hcl")
    shutil.copyfile(lock, gen_dir / ".terraform.lock.hcl")
    for side in (gen_dir, hand):
        _init(side, terraform)
    inputs_text, input_refs = external_inputs(gen_dir, mock_region(DRIFT / "mock-defaults"))
    gen_inputs = vars_dir / "generated-inputs.tfvars"
    gen_inputs.write_text(inputs_text)
    return Prepared(root, gen_dir, hand, var_files, gen_inputs, input_refs)


def compare_root(case: Case, p: Prepared, terraform: str, entries: list[Entry]) -> tuple[list[Difference], set[Entry]]:
    root = p.root
    where = f"case {case.name}, root {root}"
    try:
        g = mock_root(p.gen_dir, [p.gen_inputs], None, DRIFT / "mock-defaults", terraform, p.input_refs)
        h = mock_root(p.hand, p.var_files, DRIFT / "data" / f"{root}.hcl", DRIFT / "mock-defaults", terraform)
    except MockRunError as exc:
        raise CouldNotRun(f"{where}: {exc}") from exc
    try:
        gr = normalize(g.resources, g.repeat, g.token_refs, "generated")
        hr = normalize(h.resources, h.repeat, h.token_refs, "hand")
    except ValueError as exc:
        raise CouldNotRun(f"{where}: the mock runs disagree: {exc}") from exc
    pairing = pair(gr, hr, load_map(REPO / "terraform" / root / "drift-map.json"))
    mine = [
        e
        for e in entries
        if e.side != "map" and (Path(e.source).name == "allow-common.json" or Path(e.source).parent.name == root)
    ]
    diffs, used = explain(compare(gr, hr, pairing), mine)
    return diffs, used | set(map_entries(root, pairing.mapped))


def map_entries(root: str, pairs: dict[str, str]) -> list[Entry]:
    """drift-map.json pairs as entries, so a pair applied in no case is stale like an unused allowlist entry."""
    source = f"terraform/{root}/drift-map.json"
    return [Entry("map", f"{g} -> {h}", "drift-map.json pair", source=source) for g, h in sorted(pairs.items())]


def stale_entries(entries: list[Entry], used: set[Entry]) -> list[Entry]:
    return [e for e in entries if e not in used]


def _load_entries(roots_seen: set[str]) -> list[Entry]:
    entries = load_allow(
        [DRIFT / "allow-common.json", *(REPO / f"terraform/{r}/drift-allow.json" for r in sorted(roots_seen))]
    )
    entries += [e for r in sorted(roots_seen) for e in map_entries(r, load_map(REPO / f"terraform/{r}/drift-map.json"))]
    return entries


def reconcile_stale(paths: list[str]) -> list[Entry]:
    """Stale entries across every split job's share of the cases, from each job's own --report JSON.

    A split job's own `used` set only reflects the cases it ran; checking staleness against just
    one job's `used` would flag every entry another job's cases actually used. Reloads the full,
    unfiltered case list (no --case here) so `roots_seen`, and so `entries`, matches what a real
    full run would see, regardless of how the cases happen to be split across jobs. The drift and
    no-hand-root findings in each input report already stand on their own and are not touched here.
    """
    cases, _ = load_cases(REPO)
    entries = _load_entries({r for c in cases for r in c.roots})
    used: set[Entry] = set()
    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_file():
            raise CouldNotRun(f"{path}: no such report (did that job fail before writing one?)")
        doc = json.loads(path.read_text())
        if "used" not in doc:
            raise CouldNotRun(f"{path}: no 'used' field (was it written by a plain drift run, not --reconcile-stale?)")
        used |= {Entry(**e) for e in doc["used"]}
    return stale_entries(entries, used)


def run(args: argparse.Namespace) -> tuple[list[tuple[str, str, Difference]], list[Entry], set[Entry]]:
    cases, uncovered = load_cases(REPO)
    if unknown := [c for c in args.case if c not in {k.name for k in cases}]:
        raise CouldNotRun(f"no case {', '.join(unknown)}")
    cases = [c for c in cases if not args.case or c.name in args.case]
    roots_seen = {r for c in cases for r in c.roots}
    if unknown := [r for r in args.root if r not in roots_seen]:
        raise CouldNotRun(f"no root {', '.join(unknown)} in the selected cases")
    entries = _load_entries(roots_seen)
    if args.work:
        work = Path(args.work).resolve()
        print(f"work directory: {work}", file=sys.stderr)
        return _run_in(args, cases, uncovered, entries, work)
    work = Path(tempfile.mkdtemp(prefix="tf-drift-"))
    try:
        return _run_in(args, cases, uncovered, entries, work)
    finally:
        # Several GB per run. ignore_errors: a failed cleanup must not turn the result into exit 2.
        shutil.rmtree(work, ignore_errors=True)


def _run_in(
    args: argparse.Namespace, cases: list[Case], uncovered: dict[str, str], entries: list[Entry], work: Path
) -> tuple[list[tuple[str, str, Difference]], list[Entry], set[Entry]]:
    # A single job's `used` only reflects the cases it ran, so the stale check (which needs to know
    # an entry is unused across every case, not just this job's share) stays gated on a true full run.
    # --case narrowing is how a split-across-jobs setup divides the cases (see reconcile_stale), so
    # it must not suppress the orphan check below, which is already per-case and doesn't need the
    # other cases to have run; only --root narrowing (ad hoc single-root local debugging) does.
    full = not args.case and not args.root
    check_orphans = not args.root
    found: list[tuple[str, str, Difference]] = []
    used: set[Entry] = set()
    for case in cases:
        roots = [r for r in case.roots if not args.root or r in args.root]
        if not roots:
            continue
        case_dir = work / case.name
        for stale_output in (case_dir / "cdk.out", case_dir / "gen"):
            _clear(stale_output)
        # Nothing prints until the final report (see _report), so a run that is merely slow looks
        # identical to one that is stuck; this line, printed before synth/convert/compare run, is
        # the only thing that names which case is the one currently running if one of them hangs
        # or raises CouldNotRun before the timing line below ever prints.
        print(f"case {case.name}: starting ({len(roots)} roots)", file=sys.stderr)
        case_start = time.monotonic()
        synth(case, case_dir / "cdk.out")
        synth_done = time.monotonic()
        convert(case, args.cdk_tf, case_dir / "cdk.out", case_dir / "gen")
        convert_done = time.monotonic()
        prefix = f"{case.context['resource_prefix']}-{case.context['env']}-"
        if check_orphans:
            # Against every hand root, not the case's: a flag case lists only the roots its switch changes,
            # while cdk-tf writes every stack. A stack directory is one holding .tf files.
            hand_roots = set(terraform_roots(REPO)) | set(uncovered)
            for d in sorted((case_dir / "gen").iterdir()):
                name = d.name.removeprefix(prefix)
                if d.is_dir() and any(d.glob("*.tf")) and name not in hand_roots:
                    found.append((case.name, name, Difference("no-hand-root", d.name, None)))

        prepared: list[Prepared] = []
        # Serially, every init before any mock apply: an init that rewrites a provider binary in the shared
        # plugin cache while another root's apply runs it fails on Linux (text file busy).
        for root in roots:
            gen_dir = case_dir / "gen" / f"{prefix}{root}"
            if not gen_dir.is_dir():
                raise CouldNotRun(f"case {case.name}: cdk-tf wrote no {gen_dir.name}")
            scratch, tree = case_dir / "roots" / root, case_dir / "cdk.out" / "tree.json"
            prepared.append(prepare_root(case, root, gen_dir, scratch, args.terraform, tree))
        prepare_done = time.monotonic()

        def one(p: Prepared, case: Case = case):
            return compare_root(case, p, args.terraform, entries)

        with ThreadPoolExecutor(max_workers=_compare_pool_size()) as pool:
            for root, (diffs, u) in zip(roots, pool.map(one, prepared), strict=True):
                found += [(case.name, root, d) for d in diffs]
                used |= u
        compare_done = time.monotonic()
        print(
            f"case {case.name} ({len(roots)} roots): synth={synth_done - case_start:.1f}s "
            f"convert={convert_done - synth_done:.1f}s prepare={prepare_done - convert_done:.1f}s "
            f"compare={compare_done - prepare_done:.1f}s total={compare_done - case_start:.1f}s",
            file=sys.stderr,
        )
    return found, (stale_entries(entries, used) if full else []), used


def _report(
    found: list[tuple[str, str, Difference]], stale: list[Entry], used: set[Entry] | None, path: str | None
) -> None:
    for case, root, d in found:
        detail = ""
        if d.kind in ("attribute", "type"):
            gv, hv = json.dumps(d.generated_value, default=str), json.dumps(d.hand_value, default=str)
            detail = f" {d.attribute or 'type'}: generated={gv} hand={hv}"
        print(f"DRIFT [{case}/{root}] {d.kind} {d.generated or '-'} -> {d.hand or '-'}{detail}"[:2000])
    for e in stale:
        kind = "map pair" if e.side == "map" else "allowlist entry"
        print(f"STALE {kind} in {e.source}: {e.side} {e.match} ({e.reason})")
    if path:
        doc = {
            "drift": [dict(case=c, root=r, **asdict(d)) for c, r, d in found],
            "stale": [asdict(e) for e in stale],
        }
        # Only a plain run (not --reconcile-stale) has a `used` set worth keeping: it is what lets a
        # later `--reconcile-stale` across this job and its siblings compute the global stale list.
        if used is not None:
            doc["used"] = [asdict(e) for e in sorted(used, key=lambda e: (e.side, e.match, e.source))]
        Path(path).write_text(json.dumps(doc, indent=2, default=str))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="drift")
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--root", action="append", default=[])
    parser.add_argument("--cdk-tf", default=os.environ.get("CDK_TF", "cdk-tf"))
    parser.add_argument("--terraform", default=shutil.which("terraform") or "terraform")
    parser.add_argument("--work")
    parser.add_argument("--report")
    parser.add_argument(
        "--reconcile-stale",
        action="append",
        default=[],
        metavar="REPORT_JSON",
        help="Read 'used' entries from these --report outputs and report what stayed unused across "
        "all of them combined, instead of running the check itself. For a case split across jobs, "
        "where no single job's own run sees enough of 'used' to call anything stale on its own.",
    )
    args = parser.parse_args(argv)
    if args.reconcile_stale and (args.case or args.root or args.work):
        parser.error("--reconcile-stale replaces a run entirely; it takes no --case, --root or --work")
    try:
        if args.reconcile_stale:
            found, stale, used = [], reconcile_stale(args.reconcile_stale), None
        else:
            found, stale, used = run(args)
        _report(found, stale, used, args.report)
    # AllowError and PairingError are ValueErrors too, so they are caught first.
    except (AllowError, PairingError) as exc:
        print(f"DRIFT CONFIG: {exc}", file=sys.stderr)
        return 1
    except (CouldNotRun, CaseError, MockRunError, ValueError, OSError) as exc:
        print(f"COULD NOT RUN: {exc}", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - a tool fault must not exit 1, which reads as drift
        traceback.print_exc()
        print("COULD NOT RUN: unexpected error (traceback above)", file=sys.stderr)
        return 2
    if found or stale:
        print(f"{len(found)} unexplained difference(s), {len(stale)} stale allowlist entr(y/ies).")
        return 1
    print("No drift.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

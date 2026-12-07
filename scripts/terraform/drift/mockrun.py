# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Mock-apply one Terraform root three times with terraform test; return its state and token map."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from drift.normalize import TokenRef
from drift.tokens import TOKEN, same_as, token, token_value

STUB_DIR = Path(__file__).resolve().parent / "stub"
TEST_FILE = "tests/drift.tftest.hcl"
_ZIP_DIR = re.compile(r'\bzip_dir\s*=\s*"\$\{path\.module\}/([^"]+)"')
_ZIP_FILE = re.compile(r'"\$\{local\.zip_dir\}/([A-Za-z0-9_.-]+\.zip)"')
# A path a root reads from outside terraform/, relative to the repository root.
_OUTSIDE = re.compile(r'"\$\{path\.module\}/\.\./\.\./([^"$]+)"')
_SITE_DIR = re.compile(r'site_dir\s*=\s*"\$\{path\.module\}/([^"]+)"')
_LOCK_PROVIDER = re.compile(r'provider "registry\.terraform\.io/hashicorp/([a-z0-9]+)"')
# A top-level block runs to the first `}` in column 0, so nested blocks do not end it; `{}` is an empty block.
_PROVIDER_BLOCK = re.compile(r'^provider\s+"([a-z0-9]+)"\s*\{(\s*\}|.*?\n\})', re.M | re.S)
_VARIABLE_BLOCK = re.compile(r'^variable\s+"([A-Za-z0-9_]+)"\s*\{(\s*\}|.*?\n\})', re.M | re.S)
_DEFAULT_TAGS = re.compile(r"^\s*default_tags\s*\{\s*tags\s*=\s*(.+?)\s*\n\s*\}", re.M | re.S)
DEFAULT_TAGS_OUTPUT = "drift_default_tags"
_ALIAS = re.compile(r'^\s*alias\s*=\s*"([A-Za-z0-9_]+)"', re.M)
_MOCK_DATA = re.compile(r'mock_data\s+"([a-z0-9_]+)"')
_TARGET = re.compile(r"target\s*=\s*(\S+)")
_ASSIGNMENT = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")
_RESOURCE_BLOCK = re.compile(r'^resource\s+"[^"]+"\s+"[^"]+"\s*\{(\s*\}|.*?\n\})', re.M | re.S)
# terraform fmt puts a resource's own arguments at two spaces; a dynamic block's for_each sits deeper.
_CONDITIONAL = re.compile(r"^  (count|for_each)\s*=", re.M)
_BLOCK = re.compile(r'^(resource|data)\s+"([a-z0-9_]+)"\s+"([A-Za-z0-9_-]+)"', re.M)
_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
# A string never spans lines, so a stray quote in a # comment cannot swallow the lines after it.
_STRING_OR_COMMENT = re.compile(r'"(?:[^"\\\n]|\\.)*"|/\*.*?\*/', re.S)
_HEREDOC = re.compile(r"<<-?([A-Za-z_][A-Za-z0-9_]*)")
_VARIABLE = re.compile(r'^variable\s+"([A-Za-z0-9_]+)"', re.M)
# A CIDR cannot hold a token, so it gets a fixed placeholder; data fixtures use the same one.
_INPUT_SHAPES = (("cidrblock", "10.0.0.0/16"), ("subnet", "subnet-{}"))
# cdk-tf's input for an imported root's provider_region output.
_REGION_INPUT = "region_of_"
_MOCK_REGION = re.compile(r'mock_data\s+"aws_region"\s*\{[^}]*?\bregion\s*=\s*"([^"]+)"', re.S)


class MockRunError(RuntimeError):
    pass


@dataclass(frozen=True)
class MockState:
    resources: list[dict]
    repeat: list[dict]
    token_refs: dict[str, TokenRef]


def filter_tfvars(text: str, declared: set[str]) -> str:
    """The assignments of declared variables, each of which must fit on one line.

    A declared value that spans lines (an unclosed bracket or a heredoc) raises MockRunError rather than being cut
    to its first line. The lines inside an undeclared multi-line value and `/* */` comments are skipped, never read
    as assignments. A stray closing bracket, or a bracket, heredoc or comment still open at the end, raises.
    """
    # Each block comment becomes its newlines, so line numbers hold; strings are kept as they are.
    text = _STRING_OR_COMMENT.sub(lambda m: m[0] if m[0][0] == '"' else "\n" * m[0].count("\n"), text)
    out: list[str] = []
    depth, heredoc = 0, None
    for n, line in enumerate(text.splitlines(keepends=True), 1):
        if heredoc:
            heredoc = None if line.strip() == heredoc else heredoc
            continue
        code = re.split(r"#|//", _STRING.sub('""', line))[0]
        if "/*" in code:
            raise MockRunError(f"line {n}: unclosed /* comment")
        m = _ASSIGNMENT.match(line) if depth == 0 else None
        depth += sum(map(code.count, "[{(")) - sum(map(code.count, "]})"))
        if depth < 0:
            raise MockRunError(f"line {n}: unbalanced closing bracket")
        heredoc = h.group(1) if (h := _HEREDOC.search(code)) else None
        if m and m.group(1) in declared:
            if depth or heredoc:
                raise MockRunError(f"line {n}: {m.group(1)} spans lines; the drift check reads one-line values only")
            out.append(line)
    if depth or heredoc:
        raise MockRunError("a bracket or heredoc is still unclosed at the end of the file")
    return "".join(out)


def declared_variables(root: Path) -> set[str]:
    return {v for tf in root.glob("*.tf") for v in _VARIABLE.findall(tf.read_text())}


def providers(root: Path) -> list[tuple[str, str | None]]:
    names = sorted(set(_LOCK_PROVIDER.findall((root / ".terraform.lock.hcl").read_text())))
    aliases = {
        (name, alias.group(1))
        for tf in root.glob("*.tf")
        for name, body in _PROVIDER_BLOCK.findall(tf.read_text())
        if (alias := _ALIAS.search(body))
    }
    return [(n, None) for n in names] + sorted(aliases)


def defaulted_types(defaults: dict[str, str]) -> set[str]:
    """Data-source types the mock defaults give meaningful values; overriding them with tokens would hide those."""
    return {t for text in defaults.values() for t in _MOCK_DATA.findall(text)}


def render_test(
    providers: list[tuple[str, str | None]], defaults: dict[str, str], overrides: str, command: str = "apply"
) -> str:
    out: list[str] = []
    for name, alias in providers:
        out.append(f'mock_provider "{name}" {{')
        if alias:
            out.append(f'  alias = "{alias}"')
        if defaults.get(name):
            out.append(defaults[name].rstrip("\n"))
        out.append("}")
    if overrides:
        out.append(overrides.rstrip("\n"))
    out.append(f'run "mock" {{\n  command = {command}\n}}')
    return "\n".join(out) + "\n"


def _computed_strings(schemas: dict, resource: dict) -> list[str]:
    kind = "resource_schemas" if resource["mode"] == "managed" else "data_source_schemas"
    schema = schemas.get(resource["provider_name"], {}).get(kind, {}).get(resource["type"])
    attrs = schema["block"].get("attributes", {}) if schema else {}
    # Optional+computed ones too: a configured value wins over an override, so only an unset one gets a token.
    return sorted(a for a, s in attrs.items() if s.get("computed") and s.get("type") == "string")


def render_overrides(
    resources: list[dict], schemas: dict, skip_targets: set[str], skip_data_types: set[str] = frozenset()
) -> tuple[str, dict[str, TokenRef]]:
    blocks: list[str] = []
    refs: dict[str, TokenRef] = {}
    for res in resources:
        address = res["address"]
        # A fixture target without an instance key covers every instance of it.
        fixed = address in skip_targets or address.split("[", 1)[0] in skip_targets
        if fixed or (res["mode"] == "data" and res["type"] in skip_data_types):
            continue
        attrs = _computed_strings(schemas, res)
        if not attrs:
            continue
        configured = res.get("values") or {}
        values = ", ".join(f"{a} = {json.dumps(token_value(res['type'], address, a, configured))}" for a in attrs)
        for a in attrs:
            canonical = same_as(res["type"], a)
            refs[token(address, canonical)] = TokenRef(res["mode"], address, canonical)
        kind = "override_resource" if res["mode"] == "managed" else "override_data"
        blocks.append(f"{kind} {{\n  target = {address}\n  values = {{ {values} }}\n}}")
    return "\n".join(blocks), refs


def copy_outside(src_root: Path, dst_root: Path) -> list[Path]:
    """Copy what a root reads from outside terraform/ (seed files, Lambda sources, VERSION) next to its scratch copy.

    Copied, never linked: the mock apply and the placeholders must not write into the repo.
    """
    text = "\n".join(tf.read_text() for tf in src_root.glob("*.tf"))
    made: list[Path] = []
    for rel in sorted(set(_OUTSIDE.findall(text))):
        if rel.startswith("/") or ".." in rel.split("/"):
            raise MockRunError(f"{src_root}: a path outside terraform/ must stay in the repo (no '..', no '/'): {rel}")
        src, dst = (src_root / "../.." / rel).resolve(), (dst_root / "../.." / rel).resolve()
        if dst.exists() or not src.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst)
        made.append(dst)
    return made


def lambda_zip_names(tree: Path, stack: str) -> list[str]:
    """The zips build-lambda-assets.mjs writes for a stack: one per Lambda function or layer, named by construct id.

    A root that names its zips by for_each key (`${each.key}.zip`) needs them all, not only the literal names.
    """
    found: list[str] = []
    todo = [json.loads(tree.read_text())["tree"]]
    while todo:
        node = todo.pop()
        todo += (node.get("children") or {}).values()
        cfn = (node.get("attributes") or {}).get("aws:cdk:cloudformation:type")
        segments = node.get("path", "").split("/")
        if cfn in ("AWS::Lambda::Function", "AWS::Lambda::LayerVersion") and segments[0] == stack:
            # A construct's L1 child is "Resource": the zip takes its parent's id.
            found.append(f"{segments[-2] if segments[-1] == 'Resource' else segments[-1]}.zip")
    return sorted(set(found))


def create_placeholders(root: Path, zip_names: list[str] = ()) -> list[Path]:
    """Stand-ins for build outputs a root reads: Lambda zips and the web site directory."""
    text = "\n".join(tf.read_text() for tf in root.glob("*.tf"))
    made: list[Path] = []
    for rel in _ZIP_DIR.findall(text):
        for name in sorted({*_ZIP_FILE.findall(text), *zip_names}):
            path = (root / rel / name).resolve()
            if path.exists():
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("index.js", "// drift check placeholder\n")
            made.append(path)
    for rel in _SITE_DIR.findall(text):
        index = (root / rel / "index.html").resolve()
        if index.exists():
            continue
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text("<!-- drift check placeholder -->\n")
        made.append(index)
    return made


def mock_region(defaults_dir: Path) -> str:
    """The region the aws_region mock default gives data.aws_region.current."""
    m = _MOCK_REGION.search((defaults_dir / "aws.hcl").read_text())
    if not m:
        raise MockRunError(f"{defaults_dir}/aws.hcl: no mock_data aws_region with a region default")
    return m[1]


def external_inputs(root: Path, region: str | None = None) -> tuple[str, dict[str, TokenRef]]:
    """Tokens for the variables a root requires (cdk-tf's cross-stack imports); they normalize to <external>.

    A `region_of_<stack>` input gets `region` instead: cdk-tf checks it at plan against the root's own region.
    """
    lines: list[str] = []
    refs: dict[str, TokenRef] = {}
    for tf in sorted(root.glob("*.tf")):
        for name, body in _VARIABLE_BLOCK.findall(tf.read_text()):
            if re.search(r"^\s*default\s*=", body, re.M):
                continue
            if region is not None and name.startswith(_REGION_INPUT):
                lines.append(f"{name} = {json.dumps(region)}")
                continue
            tok = token(f"var.{name}", "value")
            refs[tok] = TokenRef("data", f"var.{name}", "value")
            # cdk-tf names an import after the output it reads; a value the provider validates gets its shape.
            shape = next((s for key, s in _INPUT_SHAPES if key in name), "{}")
            value = json.dumps(shape.format(tok))
            is_list = re.search(r"^\s*type\s*=\s*(list|set)\(", body, re.M)
            lines.append(f"{name} = [{value}]" if is_list else f"{name} = {value}")
    return "".join(f"{line}\n" for line in lines), refs


def fixture_refs(fixture: str) -> dict[str, TokenRef]:
    """A token written in a data fixture stands for an external value, as a minted data-source token does."""
    return {t: TokenRef("data", "fixture", "value") for t in TOKEN.findall(fixture)}


def plugin_cache() -> Path:
    """TF_PLUGIN_CACHE_DIR when set (CI), else ~/.terraform.d/plugin-cache; created, as Terraform needs it to exist."""
    cache = Path(os.environ.get("TF_PLUGIN_CACHE_DIR") or Path.home() / ".terraform.d/plugin-cache")
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def _env(home: Path, root: Path) -> dict[str, str]:
    # No AWS credentials, a scratch HOME and PATH = the stub dir: a provisioner finds no program by name but the
    # stub tools and no real ~/.aws. A program called by absolute path is not blocked. The stub rm and chmod act
    # only under DRIFT_SCRATCH (the root's scratch copy) and TMPDIR (inside the scratch HOME). The stub guards
    # against accidents only: an absolute-path program, an inline `DRIFT_SCRATCH=` override or a shell redirect
    # can still write outside scratch; true confinement would need an OS sandbox (follow-up).
    return {
        "PATH": str(STUB_DIR),
        "HOME": str(home),
        "TMPDIR": str(home / "tmp"),
        "DRIFT_SCRATCH": str(root),
        "TF_PLUGIN_CACHE_DIR": str(plugin_cache()),
        "TF_IN_AUTOMATION": "1",
        "AWS_CONFIG_FILE": "/nonexistent",
        "AWS_SHARED_CREDENTIALS_FILE": "/nonexistent",
        "AWS_EC2_METADATA_DISABLED": "true",
    }


def _message(event: dict) -> str:
    diag = event.get("diagnostic") or {}
    return ": ".join(filter(None, [event.get("@message", ""), diag.get("detail", "").strip()]))


def declared_blocks(root: Path, schemas: dict) -> list[dict]:
    """Every resource and data block of a root, addressed without an instance key, as render_overrides reads it."""
    blocks: list[dict] = []
    for tf in sorted(root.glob("*.tf")):
        for kind, rtype, name in _BLOCK.findall(tf.read_text()):
            mode, key = ("managed", "resource_schemas") if kind == "resource" else ("data", "data_source_schemas")
            provider = next((p for p, s in schemas.items() if rtype in s.get(key, {})), None)
            if provider:
                address = f"{rtype}.{name}" if mode == "managed" else f"data.{rtype}.{name}"
                blocks.append({"address": address, "mode": mode, "type": rtype, "provider_name": provider})
    return blocks


def _test(root: Path, var_files: list[Path], terraform: str, want: str) -> tuple[dict, list[dict]]:
    """Run the test file; return its `want` event (test_state or test_plan) and every event."""
    args = [
        terraform,
        "test",
        "-json",
        "-verbose",
        "-no-color",
        f"-filter={TEST_FILE}",
        *(f"-var-file={v}" for v in var_files),
    ]
    with tempfile.TemporaryDirectory(prefix="drift-home-") as home:
        (Path(home) / "tmp").mkdir()
        proc = subprocess.run(args, cwd=root, env=_env(Path(home), root), capture_output=True, text=True, check=False)
    try:
        events = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
    except ValueError as err:
        raise MockRunError(f"mock apply in {root} printed a line that is not JSON: {err}") from err
    found = next((e[want] for e in events if e.get("type") == want), None)
    if proc.returncode != 0 or found is None:
        errors = [_message(e) for e in events if e.get("@level") == "error"] or [proc.stderr.strip()]
        if proc.returncode == 0:
            errors.append(f"exit 0 but no {want} event")
        raise MockRunError(f"mock {want.removeprefix('test_')} failed in {root}:\n" + "\n".join(filter(None, errors)))
    return found, events


def _plan_schemas(root: Path, var_files: list[Path], terraform: str) -> dict:
    plan, _ = _test(root, var_files, terraform, "test_plan")
    if not plan.get("provider_schemas"):
        raise MockRunError(f"mock plan in {root} printed no provider schemas; overrides cannot be derived")
    return plan["provider_schemas"]


def _run(root: Path, var_files: list[Path], terraform: str) -> tuple[list[dict], dict]:
    state, events = _test(root, var_files, terraform, "test_state")
    # Terraform 1.17 puts the schemas in test_state; older releases may only print them with test_plan.
    plan = next((e["test_plan"] for e in events if e.get("type") == "test_plan"), {})
    schemas = state.get("provider_schemas") or plan.get("provider_schemas")
    if not schemas:
        raise MockRunError(f"mock apply in {root} printed no provider schemas; overrides cannot be derived")
    if "root_module" not in state:
        raise MockRunError(f"mock apply in {root} printed a state without root_module")
    resources: list[dict] = []
    stack = [state["root_module"]]
    while stack:
        module = stack.pop()
        resources += module.get("resources", [])
        stack += module.get("child_modules", [])
    # An empty state on both sides would compare equal and hide all drift. Only a resource without count or
    # for_each must exist; one that the tfvars switch off may leave the state empty.
    bodies = [b for tf in root.glob("*.tf") for b in _RESOURCE_BLOCK.findall(tf.read_text())]
    if not resources and any(not _CONDITIONAL.search(b) for b in bodies):
        raise MockRunError(f"mock apply in {root} left no resources, yet the root declares unconditional ones")
    if DEFAULT_TAGS_OUTPUT in (state.get("outputs") or {}):
        apply_default_tags(resources, state["outputs"][DEFAULT_TAGS_OUTPUT]["value"])
    return resources, schemas


def default_tags_expr(root: Path) -> str | None:
    """The expression the unaliased aws provider's default_tags block sets, if any."""
    for tf in sorted(root.glob("*.tf")):
        for name, body in _PROVIDER_BLOCK.findall(tf.read_text()):
            if name == "aws" and not _ALIAS.search(body) and (m := _DEFAULT_TAGS.search(body)):
                return m.group(1).strip()
    return None


def apply_default_tags(resources: list[dict], tags: dict) -> None:
    """A mocked provider does not merge default_tags into a resource's tags; the real one does at apply."""
    for res in resources:
        values = res.get("values") or {}
        if res["mode"] == "managed" and res["provider_name"].endswith("/hashicorp/aws") and "tags" in values:
            values["tags"] = {**tags, **(values["tags"] or {})}


def mock_root(
    root: Path,
    var_files: list[Path],
    data_fixture: Path | None,
    defaults_dir: Path,
    terraform: str,
    extra_refs: dict[str, TokenRef] | None = None,
) -> MockState:
    defaults = {p.stem: p.read_text() for p in defaults_dir.glob("*.hcl")}
    fixture = data_fixture.read_text() if data_fixture and data_fixture.exists() else ""
    provs = providers(root)
    test_file = root / TEST_FILE
    test_file.parent.mkdir(exist_ok=True)

    skip, skip_data = set(_TARGET.findall(fixture)), defaulted_types(defaults)
    # Without overrides the mock gives a computed ARN or id a random string, which a resource that reads it
    # may reject at apply. A plan, where those values are still unknown, gives the schemas; the first apply
    # then overrides each block as a whole, the later applies each instance.
    if expr := default_tags_expr(root):
        (root / "drift_default_tags.tf").write_text(f'output "{DEFAULT_TAGS_OUTPUT}" {{\n  value = {expr}\n}}\n')
    test_file.write_text(render_test(provs, defaults, fixture, "plan"))
    known = _plan_schemas(root, var_files, terraform)
    whole, _ = render_overrides(declared_blocks(root, known), known, skip, skip_data)
    test_file.write_text(render_test(provs, defaults, "\n".join(filter(None, [fixture, whole]))))
    first, schemas = _run(root, var_files, terraform)
    overrides, refs = render_overrides(first, schemas, skip, skip_data)
    test_file.write_text(render_test(provs, defaults, "\n".join(filter(None, [fixture, overrides]))))
    resources, _ = _run(root, var_files, terraform)
    repeat, _ = _run(root, var_files, terraform)
    return MockState(resources, repeat, {**refs, **fixture_refs(fixture), **(extra_refs or {})})

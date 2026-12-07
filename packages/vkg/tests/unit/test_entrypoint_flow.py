# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Behavioural tests for entrypoint.sh, run with stub binaries (no AWS, no Ontop).

packages/vkg has no container harness that runs locally without AWS (``tests/integ``
is empty), so exit criteria (b) and (c) of the finding are covered
here at the shell level: the REAL entrypoint.sh is executed with stub ``aws`` /
``load-schema`` / ``check-mapping`` / ``ontop`` / ``curl`` so the control flow —
what is fetched, what is screened, whether Ontop is started and on which file,
and what ontop.properties ends up containing — is asserted directly.

What is NOT covered here (needs real H2 + Ontop, called out in the task): that H2
actually refuses an admin-only statement on the read-only connection, and that
Ontop runs a meta-mapping expansion query for a template-valued property. The
privilege SQL and the properties file are asserted instead.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PACKAGE = Path(__file__).resolve().parents[2]
_ENTRYPOINT = _PACKAGE / "entrypoint.sh"


def _write(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


def _harness(
    tmp_path: Path,
    *,
    present_keys: str,
    check_exit: int = 0,
    loader_exit: int = 0,
    schema_head_error: bool = False,
):
    """Build the stub env and a patched copy of entrypoint.sh. Returns (script, env, dirs)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    artifact_dir = tmp_path / "ontology"
    aws_keylog = tmp_path / "aws_keys"
    ontop_record = tmp_path / "ontop_args"
    loader_record = tmp_path / "loader_args"
    check_record = tmp_path / "check_args"

    # aws stub: handles both `aws s3api head-object --bucket B --key K` (exit 0 if
    # the key is present; a 404 message + non-zero if not; a 5xx message for a
    # simulated transient fault on schema.sql) and `aws s3 cp SRC DEST` (writes
    # DEST and succeeds only for present keys). Only `cp` appends to the key log.
    schema_head_err = "1" if schema_head_error else "0"
    _write(
        bin_dir / "aws",
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "s3api" ] && [ "$2" = "head-object" ]; then\n'
        '  key=""\n'
        '  while [ "$#" -gt 0 ]; do\n'
        '    if [ "$1" = "--key" ]; then key="${2##*/}"; fi\n'
        "    shift\n"
        "  done\n"
        f'  if [ "$key" = "schema.sql" ] && [ "{schema_head_err}" = "1" ]; then\n'
        '    echo "An error occurred (500) when calling the HeadObject operation: Internal Server Error" >&2\n'
        "    exit 254\n"
        "  fi\n"
        f"  for k in {present_keys}; do\n"
        '    if [ "$k" = "$key" ]; then exit 0; fi\n'
        "  done\n"
        '  echo "An error occurred (404) when calling the HeadObject operation: Not Found" >&2\n'
        "  exit 255\n"
        "fi\n"
        'src="$3"; dest="$4"; key="${src##*/}"\n'
        f'echo "$key" >> "{aws_keylog}"\n'
        f"for k in {present_keys}; do\n"
        '  if [ "$k" = "$key" ]; then printf "sample %s" "$key" > "$dest"; exit 0; fi\n'
        "done\n"
        "exit 1\n",
    )
    # sleep: no-op so fetch retries are instant.
    _write(bin_dir / "sleep", "#!/usr/bin/env bash\nexit 0\n")
    # curl: Ontop health probe always healthy.
    _write(bin_dir / "curl", "#!/usr/bin/env bash\nexit 0\n")
    # python3 dispatch: check-mapping copies input->output (exit check_exit);
    # translate-server is the degraded/facade server.
    _write(
        bin_dir / "python3",
        "#!/usr/bin/env bash\n"
        'case "$1" in\n'
        "  */check-mapping.py)\n"
        f'    echo "$@" >> "{check_record}"\n'
        f'    if [ {check_exit} -eq 0 ]; then cp "$2" "$3"; fi\n'
        f"    exit {check_exit} ;;\n"
        "  */translate-server.py)\n"
        '    echo "FACADE $*"; exit 0 ;;\n'
        '  *) echo "py $*"; exit 0 ;;\n'
        "esac\n",
    )
    # load-schema stub: record args, exit loader_exit.
    _write(
        bin_dir / "load-schema-stub",
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" >> "{loader_record}"\nexit {loader_exit}\n',
    )
    # ontop stub: record args, then stay alive (real sleep) with fds detached so
    # the readiness loop sees a live PID and the test does not hang on the pipe.
    _write(
        bin_dir / "ontop-stub",
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" >> "{ontop_record}"\nexec /bin/sleep 3 >/dev/null 2>&1 </dev/null\n',
    )

    patched = _ENTRYPOINT.read_text()
    patched = patched.replace("/app/ontology", str(artifact_dir))
    patched = patched.replace("/app/load-schema.sh", str(bin_dir / "load-schema-stub"))
    patched = patched.replace("/opt/ontop/ontop endpoint", str(bin_dir / "ontop-stub") + " endpoint")
    script = tmp_path / "entrypoint.sh"
    script.write_text(patched)

    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "ONTOLOGY_BUCKET": "b",
        "NAMESPACE": "ns",
        "VERSION": "latest",
    }
    dirs = {
        "artifact_dir": artifact_dir,
        "aws_keylog": aws_keylog,
        "ontop_record": ontop_record,
        "loader_record": loader_record,
        "check_record": check_record,
    }
    return script, env, dirs


def _run(script: Path, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)


class TestHappyPath:
    def test_fetches_exact_keys_checks_mapping_and_starts_ontop_on_checked_file(self, tmp_path: Path):
        script, env, d = _harness(tmp_path, present_keys="ontology.ttl mappings.r2rml schema.sql")
        result = _run(script, env)
        assert result.returncode == 0, result.stderr + result.stdout

        # Step 3: only the three exact keys were fetched, no recursive copy.
        keys = d["aws_keylog"].read_text().split()
        assert keys == ["ontology.ttl", "mappings.r2rml", "schema.sql"]

        # Step 5: H2 was initialised via load-schema with the read-only user.
        loader_args = d["loader_record"].read_text().split("\n")
        assert "VKG_ONTOP" in loader_args

        # Step 4: the mapping was checked, and Ontop was started on the CHECKED file.
        assert d["check_record"].exists()
        ontop_args = d["ontop_record"].read_text()
        assert f"--mapping={d['artifact_dir']}/mappings.checked.ttl" in ontop_args
        assert f"--ontology={d['artifact_dir']}/ontology.ttl" in ontop_args

        # Step 5: ontop.properties uses the non-admin user and pins the view flag.
        props = (d["artifact_dir"] / "ontop.properties").read_text()
        assert "jdbc.user=VKG_ONTOP" in props
        assert "jdbc.user=sa" not in props
        assert "ontop.allowRetrievingBlackBoxViewMetadataFromDB=false" in props
        assert "DB_CLOSE_DELAY" not in props

        assert "FACADE" in result.stdout


class TestDegradedPaths:
    def test_missing_ontology_degrades_and_never_starts_ontop(self, tmp_path: Path):
        script, env, d = _harness(tmp_path, present_keys="")
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert "degraded mode" in result.stdout
        assert not d["ontop_record"].exists()

    def test_missing_mapping_degrades(self, tmp_path: Path):
        script, env, d = _harness(tmp_path, present_keys="ontology.ttl")
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert "No mapping" in result.stdout
        assert not d["ontop_record"].exists()

    def test_failed_mapping_check_degrades_and_never_starts_ontop(self, tmp_path: Path):
        # check-mapping rejects the file (e.g. an rr:sqlQuery view): exit criterion (b).
        script, env, d = _harness(tmp_path, present_keys="ontology.ttl mappings.r2rml schema.sql", check_exit=4)
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert "safety check" in result.stdout
        assert not d["ontop_record"].exists()

    def test_failed_h2_init_degrades(self, tmp_path: Path):
        script, env, d = _harness(tmp_path, present_keys="ontology.ttl mappings.r2rml schema.sql", loader_exit=1)
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert "degraded mode" in result.stdout
        assert not d["ontop_record"].exists()

    def test_transient_schema_fetch_failure_degrades_not_runs_without_schema(self, tmp_path: Path):
        # schema.sql is optional, but a TRANSIENT S3 fault (head-object returns a
        # 5xx, not a 404) must not be mistaken for "no schema": that would boot a
        # 'healthy' Ontop over an empty H2 whose mapped tables do not exist. The
        # object is absent from `cp` too, so the only correct outcome is degraded.
        script, env, d = _harness(tmp_path, present_keys="ontology.ttl mappings.r2rml", schema_head_error=True)
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert "degraded mode" in result.stdout
        assert "schema.sql" in result.stdout
        assert not d["ontop_record"].exists()


class TestObdaGating:
    def test_obda_is_ignored_by_default(self, tmp_path: Path):
        # mappings.obda present but r2rml absent and VKG_ALLOW_OBDA unset → degrade.
        script, env, d = _harness(tmp_path, present_keys="ontology.ttl mappings.obda schema.sql")
        result = _run(script, env)
        assert result.returncode == 0, result.stderr
        assert "No mapping" in result.stdout
        assert not d["ontop_record"].exists()

    def test_obda_is_used_when_opted_in_and_not_screened(self, tmp_path: Path):
        script, env, d = _harness(tmp_path, present_keys="ontology.ttl mappings.obda schema.sql")
        env["VKG_ALLOW_OBDA"] = "true"
        result = _run(script, env)
        assert result.returncode == 0, result.stderr + result.stdout
        # Loaded directly, NOT through the RDF check (which cannot parse .obda).
        assert not d["check_record"].exists()
        ontop_args = d["ontop_record"].read_text()
        assert f"--mapping={d['artifact_dir']}/mappings.obda" in ontop_args
        assert "NOT screened" in result.stdout

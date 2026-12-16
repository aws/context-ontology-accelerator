# coa-local-aws: integration tests without an AWS account

`coa-local-aws` (`coa_local_aws`) is a dev-only pytest plugin. It runs existing integration tests with no AWS
account, no credentials and no network: a moto server on `127.0.0.1` stands in for AWS, and botocore reaches it
through its own `AWS_ENDPOINT_URL` setting, so no product code is patched.

It is installed in dev and CI venvs only (`uv sync --all-packages`); Lambda bundles and images never include it.

## Run it

```bash
uv sync --all-packages        # once; the target runs `uv run --no-sync`
make test-local-integ
```

`make test-local-integ` runs the modules listed in `LOCAL_INTEG_TESTS` in the root `Makefile` with
`COA_AWS_TARGET=local`. Only those modules run; everything else under `tests/integ/` still needs a deployed stack
(`make test-integ`). The `local-integ-mr` CI job runs the same target in merge-request pipelines, with no AWS role.
The lane's own safety tests also run as the Nx `integ` target of `local-aws`.

A lane-ready test that cannot reach its emulator resources skips rather than fails, so the target sets
`COA_LANE_MAX_SKIPS` (`LOCAL_INTEG_MAX_SKIPS` in the `Makefile`): a run that skips more integ tests than that fails. A
module-level skip counts as one.

For a hard network boundary, run it in a network namespace with loopback up:

```bash
unshare -rn sh -c 'ip link set lo up && make test-local-integ'
```

## What `COA_AWS_TARGET=local` does

The plugin is always loaded but does nothing unless `COA_AWS_TARGET=local`. Then, before any conftest is imported:

- It makes the environment hermetic: fake credentials, a fixed region, `AWS_CONFIG_FILE` and
  `AWS_SHARED_CREDENTIALS_FILE` pointed at devnull, IMDS off, and the ambient profile, role, web-identity, container
  credential, proxy and per-service `AWS_ENDPOINT_URL_*` variables removed. They are restored when the session ends.
- It starts moto on an ephemeral loopback port and sets `AWS_ENDPOINT_URL` to it. Set `COA_AWS_ENDPOINT_URL` to a
  loopback URL to use another emulator (DynamoDB Local, MiniStack) instead.
- It refuses Python-level egress: non-loopback `connect`, `connect_ex`, `sendto`, `sendmsg` and `bind`, and non-local
  name lookups, raise `ExternalNetworkError` before a packet leaves the host.
- If the lane was requested but the plugin did not start (for example with `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`),
  `lane_active()` fails the run, so lane tests never run against the shell's credentials. Load it explicitly with
  `-p coa_local_aws`.

## Opt a package's integ tests in

1. Add `coa-local-aws` to the package's dev dependencies (`[dependency-groups] dev`, with
   `coa-local-aws = { workspace = true }` under `[tool.uv.sources]`).
2. In the package's integ `conftest.py`, branch on `coa_local_aws.pytest_entry.lane_active()`. In the lane, create
   what the tests need on the emulator instead of reading it from SSM:

   ```python
   from coa_local_aws.pytest_entry import lane_active
   from coa_local_aws.resources import ensure_dynamodb_table, ensure_s3_bucket, resource_name

   if lane_active():
       os.environ["DYNAMODB_TABLE"] = ensure_dynamodb_table(resource_name("my-pkg"), "PK", "SK")
       os.environ["MY_BUCKET"] = ensure_s3_bucket(resource_name("my-pkg-artifacts"))
   ```

   `resource_name` makes names unique to the run; the `ensure_*` helpers refuse any non-loopback endpoint and are
   idempotent. Leave the test files themselves unchanged where you can. A test that needs the emulator's base URL,
   for example to build a client with an explicit `endpoint_url`, can request the session fixture
   `local_aws_endpoint`.
3. Add the modules to `LOCAL_INTEG_TESTS` in the root `Makefile`, and raise `LOCAL_INTEG_MAX_SKIPS` only for skips
   that are expected in the lane. `ci/tests/test_local_integ_paths.py` checks that every listed path exists.
4. Add the package's path to the `changes:` list of `local-integ-mr` in `ci/merge-request.yml`.

## Limits

moto matches AWS on most DynamoDB, SSM and S3 semantics the tests use, but a green lane run is not evidence for:
presigned URLs and virtual-host addressing; eventual consistency; paging on large tables; throttling,
TransactionConflict, UnprocessedItems or partial DeleteObjects failures; IAM, Lake Formation, KMS or bucket-policy
enforcement; Athena SQL or Step Functions. Keep those in unit tests (botocore Stubber) or real-AWS tests.

The egress guard is Python-level only. Native extensions that open sockets in C (grpcio, aiodns) and child
processes bypass it; child processes do inherit the fake credentials. Use the network namespace above when that
matters. Do not mix in-process `mock_aws` unit suites into a lane run: `AWS_ENDPOINT_URL` redirects them to the server.

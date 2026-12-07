# Virtual Knowledge Graph (VKG)

Translation-only service wrapping Ontop 5.x. Translates SPARQL queries into SQL using ontology mappings, without connecting to a real database.

## Architecture

- **Ontop 5.x**: SPARQL-to-SQL translator (runs on port 8081 internally)
- **translate-server.py**: Python HTTP facade (port 8080) exposing `/sparql/translate` and `/health`
- **H2 in-memory**: schema-only database for Ontop's mapping parser (no real data)

At startup, the entrypoint downloads ontology + mappings from S3, loads the schema into H2, and starts both services.

### Schema loading and its privilege split

The entrypoint loads exactly one file: `<artifact dir>/schema.sql`. The name is
fixed, not a `*.sql` glob — globbing would also pick up any other `.sql` object
that can be landed in the namespace prefix, and pick it non-deterministically.
Any other filename is ignored.

The load goes through `load-schema.sh`, which splits the file in two:

- lines matching `CREATE SCHEMA IF NOT EXISTS <identifier>;` exactly run as the
  H2 admin (`sa`) — H2 does not delegate `CREATE SCHEMA`;
- **everything else** runs as `VKG_LOADER`, a per-task user created with a
  random password and granted only `ALTER ANY SCHEMA` — enough for
  `CREATE TABLE` in any schema, not enough for the admin-only surface.

So `CREATE ALIAS` (which compiles and runs Java, i.e. command execution in this
container), `FILE_READ` and `RUNSCRIPT` are **refused**, and anything unexpected
lands in the unprivileged half and fails closed rather than running as `sa`.
`schema.sql` is machine-generated from namespace-supplied metadata, so it is
treated as untrusted here; the first line of defence is in the ontology engine,
which refuses to emit an `rr:tableName` literal that is not a SQL identifier
path.

### Patched Ontop dependencies

Ontop 5.5.0 (`ARG ONTOP_VERSION` in the Dockerfile) bundles Tomcat, Spring Framework, Thymeleaf, Jackson, commons-beanutils and Guava releases with known CVEs. At build time `ontop-lib-overrides.sh` replaces them in `/opt/ontop/lib` with the versions pinned in `ontop-lib-overrides.txt`, and removes `thymeleaf-extras-java8time`, which Thymeleaf 3.1 absorbed. The pins follow the versions Ontop's own `version5` branch uses on the same Spring Boot 2.7 line.

- Every JAR is checked against its pinned sha256 before it replaces the bundled one. A mismatch or a missing download fails the build.
- The build also fails if a bundled JAR is newer than its pin, so a pin can never downgrade a library.
- When you change `ONTOP_VERSION`, go through the manifest and drop each entry the new release already bundles at that version or later. The no-downgrade check names the entries you have to drop.
- JARs come from Maven Central. Pass `--build-arg MAVEN_BASE=<repository URL>` to use a mirror.

Some CVEs remain on purpose. Spring Framework 5.3, Spring Boot 2.7, Micrometer 1.9 and Logback 1.2 are already at the last open-source release of each line, and their fixes ship only in the next major versions, which would break Ontop 5.5.0. Image scans therefore still report CVEs in those JARs, accepted as risk until Ontop moves off Spring Boot 2.7. Task definitions that `VkgStack` and the vkg-reload Lambda register bind Ontop's Spring endpoint to 127.0.0.1 (`-Dserver.address` in `infra/lib/stacks/services/vkg-stack.ts`), and port 8081 is in neither the port mappings nor the security group. Outside input reaches it only as the query parameters of `/ontop/reformulate`, relayed by `translate-server.py`. The header of `ontop-lib-overrides.txt` lists the CVEs and the exposure. Re-check the list with each Ontop upgrade.

## Production

The container is built from this Dockerfile and deployed to ECS. The entrypoint
fetches exactly three objects by **exact key** (it does not copy the whole prefix
and then pick a mapping by file extension):

```
s3://{ONTOLOGY_BUCKET}/ontologies/{NAMESPACE}/{VERSION}/
  ├── ontology.ttl      # OWL ontology (required)
  ├── mappings.r2rml    # R2RML mappings, Turtle (required)
  └── schema.sql        # H2 schema for Ontop's mapping validation (optional)
```

To upload artifacts for a namespace:

```bash
aws s3 cp ./ontology.ttl   s3://$ONTOLOGY_BUCKET/ontologies/insurance/latest/
aws s3 cp ./mappings.r2rml s3://$ONTOLOGY_BUCKET/ontologies/insurance/latest/
aws s3 cp ./schema.sql     s3://$ONTOLOGY_BUCKET/ontologies/insurance/latest/
```

### Mapping safety

Before Ontop starts, the entrypoint screens `mappings.r2rml` with
`check-mapping.py`: it refuses a mapping that declares a logical table as an
`rr:sqlQuery` view, that carries an `rr:tableName` literal which is not a SQL
identifier path, or that does not parse, and the container starts in degraded
mode (503 on `/sparql/translate`) instead. On success Ontop is started on the
re-serialised graph that was checked, not the original text.

Ontop connects to H2 as a **read-only, non-admin** user (`VKG_ONTOP`), never
`sa`. H2's file database is created and the schema loaded by an admin bootstrap
(`load-schema.sh`) that runs on every start, so the admin-only sinks
(`CREATE ALIAS`, `FILE_READ`, `FILE_WRITE`, `RUNSCRIPT`) are refused on Ontop's
connection. The generated `ontop.properties` also pins
`ontop.allowRetrievingBlackBoxViewMetadataFromDB=false`.

### OBDA mappings (opt-in)

An `.obda` mapping gives each map its own SQL `source` line, so it cannot go
through the RDF mapping check above. It is therefore **off by default**. An
operator who still needs one sets `VKG_ALLOW_OBDA=true`; the entrypoint then
loads `mappings.obda` (by exact key) only when `mappings.r2rml` is absent. In
that mode only the read-only H2 connection — not the mapping check — stands
between an `.obda` source line and H2, so use it only with a trusted mapping.

## Local Testing

Test fixtures are in `tests/fixtures/`. To run the VKG container locally with real S3 artifacts:

```bash
# Build the image
docker build -t coa-vkg:local packages/vkg/

# Run with real S3 artifacts (requires AWS credentials)
docker run -d --name coa-vkg -p 127.0.0.1:8090:8080 \
  -e ONTOLOGY_BUCKET=coa-dev-neptune-data-123456789012 \
  -e NAMESPACE=insurance \
  -e VERSION=latest \
  -e AWS_DEFAULT_REGION=us-east-1 \
  coa-vkg:local
```

### Test the translation endpoint

```bash
curl -s http://localhost:8090/sparql/translate \
  -H "Content-Type: application/json" \
  -d '{"sparql": "SELECT ?x WHERE { ?x a <http://example.org/insurance#Claim> }", "namespace": "insurance"}'
```

### H2 privilege check (real H2)

`tests/unit/test_load_schema_privileges.py` runs `load-schema.sh` with a **stub**
`java` and asserts which SQL reaches which H2 user — it proves the generated
grants, but not that H2 enforces them (no H2 jar is vendored in the repo).

`tests/container/check_h2_privileges.sh` is the real counterpart: it runs the
shipped `load-schema.sh` bootstrap against a **real** H2 jar, writes
`ontop.properties` exactly as the entrypoint does, connects as the user that file
names, and asserts H2 itself refuses the admin-only sinks (`CREATE ALIAS`,
`RUNSCRIPT`, `FILE_READ`, `FILE_WRITE`, `CREATE USER`) and a write to a loaded
table, while a `SELECT` works. Run it inside the image, where it auto-discovers
the bundled jar and `load-schema.sh`:

```bash
docker build -t coa-vkg:local packages/vkg/
docker run --rm --entrypoint bash \
  -v "$PWD/packages/vkg/tests/container/check_h2_privileges.sh":/tmp/check.sh:ro \
  coa-vkg:local /tmp/check.sh
```

Or locally against any H2 jar via `H2_JAR` (the `pytest` wrapper
`tests/unit/test_h2_privileges_real.py` skips when it is unset):

```bash
H2_JAR=/path/to/h2-2.2.224.jar bash packages/vkg/tests/container/check_h2_privileges.sh
```

CI runs this in the `vkg-h2-privileges` job (see `ci/mainline.yml`), downloading
the same SHA-pinned jar the Dockerfile bundles.

### Test fixtures

| File | Purpose |
|------|---------|
| `tests/fixtures/insurance.obda` | Sample OBDA mappings for the insurance namespace (Claim → claims table) |
| `tests/fixtures/schema.sql` | H2 schema mirroring Athena `insurance_lake.claims` for Ontop validation |

## Container Startup and Troubleshooting

### Per-object S3 fetch and retry

At startup the entrypoint fetches each artifact by **exact key** — `ontology.ttl`,
`mappings.r2rml`, then the optional `schema.sql` — with **3 attempts** per object
and exponential backoff (2s then 4s). It does **not** copy the whole prefix.
Expected log output while one object's fetch is retrying:

```
[VKG] Downloading ontology.ttl...
[VKG] WARN: fetch of ontology.ttl attempt 1/3 failed — retrying in 2s
[VKG] WARN: fetch of ontology.ttl attempt 2/3 failed — retrying in 4s
```

A missing or unfetchable required object (`ontology.ttl` or `mappings.r2rml`)
puts the container into **degraded mode** (503 on all `/sparql/translate`
requests):

```
[VKG] ERROR: fetch of ontology.ttl failed:
[VKG] Could not download ontology.ttl — starting in degraded mode
```

`schema.sql` is optional and handled separately (see **Schema load failure and
H2 initialisation** below): its presence is confirmed with `head-object`, so a
genuine 404 is not a failure, while a transient S3 error on it **does** go to
degraded mode.

**Common S3 issues:**
- Verify the S3 path exists: `aws s3 ls s3://$ONTOLOGY_BUCKET/ontologies/$NAMESPACE/$VERSION/`
- Check IAM permissions on the task's **per-namespace** role, `<prefix>-vkg-task-<namespace>` — one role per namespace, created by the reload Lambda. The shared task-definition role no longer reads the ontology bucket at all, so checking it points you at the wrong role. The role's `ontology-read` inline policy must allow `s3:GetObject` on `ontologies/<namespace>/latest/*` and `s3:ListBucket` on the bucket conditioned on an `s3:prefix` of `ontologies/<namespace>/latest/*` — scoped to this namespace only, not `ontologies/*`. The `<prefix>-vkg-task-boundary` permissions boundary caps that role to read-only ontology access, so a read also fails if the boundary is missing or wrong.
- Trace role creation in the reload Lambda's logs: `task_role_created` / `task_role_exists` when it (re)writes the role and its inline policy, and `task_role_migrated` when it moves a service off the old shared role.
- Confirm the bucket name matches the CDK-deployed bucket

**Recovery:** Fix the S3 artifacts, then restart the task. The health check will replace degraded containers automatically (see below).

### Schema load failure and H2 initialisation

H2 is initialised on **every** start, even with no `schema.sql`: an admin
bootstrap (`load-schema.sh`, run as `sa`) creates the database file and the
read-only `VKG_ONTOP` user Ontop connects as, then loads the schema with least
privilege. If that step fails, the container enters degraded mode:

```
[VKG] Schema/H2 init error details:
...
[VKG] Fix the files in s3://.../ontologies/<namespace>/<version>/ and restart the task
[VKG] H2 initialisation / schema load failed — starting in degraded mode
```

The usual causes, in order:

- **An admin-only statement.** `CREATE ALIAS`, `CALL FILE_READ(...)`,
  `RUNSCRIPT`, or a `CREATE SCHEMA` that is not the exact
  `CREATE SCHEMA IF NOT EXISTS <identifier>;` shape, all run as the
  unprivileged `VKG_LOADER` and fail with "Admin rights are required". This is
  intended — see the privilege split above — and the fix is to remove the
  statement, not to grant it.
- **Ordinary SQL errors** — a qualified `CREATE TABLE` whose schema is never
  declared, or a type H2 does not know.

`schema.sql` itself is optional and fetched by exact key after `head-object`
confirms its state:

- A **confirmed-absent** `schema.sql` (a real 404) is **not** a failure: the
  container starts normally and Ontop validates the mapping against the
  schema-less database. A file uploaded under a different name (say `tables.sql`)
  is never fetched, so it reads as absent.
- A **transient** S3 error on `schema.sql` (throttling, 5xx, an IAM or network
  blip) is **not** treated as "no schema" — it would otherwise boot a "healthy"
  Ontop over an empty database whose mapped tables do not exist. The container
  goes degraded instead, naming the check:

```
[VKG] Could not determine whether schema.sql exists:
...
[VKG] Could not check S3 for the optional schema.sql — starting in degraded mode
```

### Mapping check failure

Before Ontop starts, `check-mapping.py` screens `mappings.r2rml` (an `.obda`
mapping is not screened — see **OBDA mappings (opt-in)**). A rejection puts the
container into degraded mode:

```
[VKG] Mapping check rejected /app/ontology/mappings.r2rml:
check-mapping: <reason>
[VKG] Mapping failed its safety check — starting in degraded mode
```

The non-zero exit codes and their causes:

| Exit | Cause | Fix |
|------|-------|-----|
| 3 | `mappings.r2rml` does not parse as Turtle | Fix the Turtle; the stderr line names the parse error |
| 4 | a logical table is an `rr:sqlQuery` view (raw SQL Ontop would run against H2) | Replace the view with an `rr:tableName` mapping |
| 5 | an `rr:tableName` literal is not a SQL identifier path | Correct the table name to a valid (optionally quoted) identifier path |
| 6 | the checked graph could not be re-serialised to disk | Local/transient write error; restart the task |

The ontology engine refuses or drops the same things when it publishes a
version, and refuses to deploy a version whose mapping fails these checks, so a
mapping a deployment wrote to `latest/` passes; a rejection here usually means
`latest/` still holds a mapping written before those checks existed, and
deploying a version replaces it.

### Upgrade notes (artifact shapes no longer accepted)

The entrypoint now fetches by **exact key** and screens the mapping. A namespace
whose artifacts were shaped for the old recursive download goes degraded after
the deploy-time sweep until one of its versions is deployed:

- **`.obda` mappings** are not loaded unless `VKG_ALLOW_OBDA=true` is set on the
  task definition. Deploying a version with table mappings writes a checked
  `mappings.r2rml`, which is preferred.
- **An ontology file not named exactly `ontology.ttl`** is no longer found (the
  old extension-based `find … | head -1` fallback is gone). A deployment writes
  the ontology as `ontology.ttl`.
- **Artifacts that relied on the recursive prefix copy** (any object landing
  under the namespace prefix and being picked up by extension) are no longer
  discovered: only the three exact keys are fetched.

Recovery for all of the above: deploy a version of the namespace's ontology, for
example by redeploying the active one (a deployment refuses a version whose
mapping fails the check above, or whose `vkg/schema.sql` holds a line the schema
generator does not write; the next accept publishes one that passes). The
deployment copies the version's VKG files to `latest/` as `ontology.ttl`,
`mappings.r2rml` and `schema.sql`, the exact keys, and emits
`ontology.deployed`, on which the reload Lambda replaces the task. A namespace
that has no version yet gets one from its next accept, which by default deploys
the version it publishes.

## Task Sizing and Environment Variables

The VKG task's resource allocation and JVM heap are controlled by environment
variables set on the ECS task definition (and passed through by the reload
Lambda). An under-provisioned task cannot finish the OWL2QL translation pass for
larger ontologies, which leaves the container failing its health check and the
namespace reporting `DEGRADED` health indefinitely.

| Variable | Default | Purpose |
|----------|---------|---------|
| `VKG_TASK_CPU` | `1024` (1 vCPU) | Fargate task CPU units. Set on the reload Lambda; used when it registers a new task definition. |
| `VKG_TASK_MEMORY` | `2048` (2 GB) | Fargate task memory. |
| `ONTOP_JAVA_ARGS` | `-Xmx1536m -Xms512m -Dserver.address=127.0.0.1` | JVM args for the Ontop launcher (read directly by the container). The reload Lambda's `VKG_ONTOP_JAVA_ARGS` is written into the task def as this variable. `-Dserver.address=127.0.0.1` binds Ontop's endpoint to loopback, since only translate-server calls it. |
| `VKG_ALLOW_OBDA` | `false` | Load `mappings.obda` when `mappings.r2rml` is absent. An `.obda` mapping is **not** screened by `check-mapping.py` (see **OBDA mappings (opt-in)**), so only the read-only H2 connection stands between its `source` SQL and H2 — use it only with a trusted mapping. It is **not** exposed through CDK; set it directly on the ECS task definition. |

**`ONTOP_JAVA_ARGS`, not `JAVA_OPTS`.** The Ontop launcher reads its heap
settings from `ONTOP_JAVA_ARGS`. Setting `JAVA_OPTS` has **no effect**: the heap
is silently ignored and Ontop starts at its small built-in default regardless of
task memory. The entrypoint falls back to `JAVA_OPTS` when `ONTOP_JAVA_ARGS` is
unset, but new configuration should always set `ONTOP_JAVA_ARGS`.

**Heap vs. task memory.** Size the max heap (`-Xmx`) at roughly **60–75% of
`VKG_TASK_MEMORY`**, leaving room for JVM overhead and the OS. E.g. a 4 GB task
pairs with `-Xmx3072m -Xms1024m`.

**Verifying the applied sizing.** Check the task definition the service is
running. The family's latest revision can differ, for example after a deployment
rolled back:

```bash
TD=$(aws ecs describe-services --cluster <cluster> --services <prefix>-vkg-<namespace> \
  --query 'services[0].taskDefinition' --output text)
aws ecs describe-task-definition --task-definition "$TD" \
  --query 'taskDefinition.{cpu:cpu,memory:memory,env:containerDefinitions[0].environment}'
```

Confirm `cpu`/`memory` match your intended values and that the container
environment contains `ONTOP_JAVA_ARGS` (and **not** `JAVA_OPTS`).
`ONTOP_JAVA_ARGS` should end with `-Dserver.address=127.0.0.1`; if it doesn't, the
namespace is still running a task definition registered before the loopback change.
At startup the entrypoint also logs the resolved value: `[VKG] Ontop heap args
(ONTOP_JAVA_ARGS): '...'`.

For how to configure these from CDK (the `VkgStack` `cpu`, `memoryLimitMiB`, and
`ontopJavaArgs` props), see the **VKG Task Sizing** section of the deployment
guide.

## Health Check and Self-Healing

### /health endpoint

| Status | Meaning |
|--------|---------|
| `200` | Ontop loaded, ready to translate |
| `503` | Degraded mode (ontology not loaded) |

### Self-healing mechanism

The Docker/ECS health check calls `curl -sf http://localhost:8080/health`. Since `-f` fails on non-2xx responses, a container stuck in degraded mode (returning 503) will be marked **UNHEALTHY** by ECS after 5 consecutive failures (30s interval = ~2.5 min).

ECS then replaces the task automatically. The replacement container retries S3 download from scratch.

**Health check parameters:**
- Interval: 30s
- Timeout: 10s
- Start period: 180s (grace period for S3 download + Ontop initialization)
- Retries: 5

### Checking container health

```bash
# From inside the container
curl -sf http://localhost:8080/health

# From ECS (check task health status)
aws ecs describe-tasks --cluster $CLUSTER --tasks $TASK_ARN \
  --query 'tasks[0].containers[0].healthStatus'
```

### Expected lifecycle during reload failures

1. EventBridge triggers reload Lambda
2. Lambda force-deploys the ECS service (rolling update)
3. New task starts, fetches each artifact by exact key (3 attempts per object)
4. If a required object is missing or unfetchable, the mapping fails its check,
   or H2 init fails: container enters degraded mode → health check fails after
   ~2.5 min → ECS replaces
5. Cycle repeats until the artifacts are fixed

## Image Reloads and the Scheduled Sweep

VKG runs **one ECS service per namespace** (`<prefix>-vkg-<namespace>`). No static
"default" service exists: a namespace's service is created the first time one of
its ontology versions is deployed. The `<prefix>-vkg-reload` Lambda owns
provisioning, scale-to-zero and image refresh; the latest image URI is published
to SSM (`/<prefix>/vkg/container-image`) on every CDK deploy.

### Three ways the reload Lambda runs

| Trigger | Event | Scope |
|---------|-------|-------|
| `ontology.deployed` (EventBridge) | `{"detail": {"namespace": "...", "version": "v3"}}` (`version` is `null` after a delete) | The one namespace whose served ontology changed |
| Deploy-time rollout (CloudFormation custom resource, async) | `{"sweep": true, "trigger": "deploy", "image": "..."}` | **Every** `<prefix>-vkg-*` service in the cluster; runs on every deploy when the image comes from a CI tag, otherwise when the image URI changes |
| Scheduled sweep (EventBridge, weekly) | `{"sweep": true}` | **Every** `<prefix>-vkg-*` service in the cluster |

The ontology engine emits `ontology.deployed` once a deployment (or rollback) has
copied a version's VKG files to `ontologies/<namespace>/latest/`, and with
`version: null` once deleting the namespace's domain ontology has removed them.
For one release the rule also matches the pre-versioning `ontology.published`
event, so an older engine task still triggers a reload.

A sweep run only lists the services and invokes the Lambda once per namespace,
asynchronously, with `{"sweep_namespace": "<namespace>", "trigger": "..."}`, so
each namespace is reconciled (and retried) in its own invocation. The optional
`trigger` field (`deploy`, `schedule` by default, or any label such as `manual`)
is only logged.

### `latest/` decides what a run does

The event's `version` is only logged: events are asynchronous and retried, so a
delete's and a deploy's can arrive in either order. The Lambda reads `latest/`
instead and treats it as loadable when it holds the files `entrypoint.sh`
fetches by exact key, the names a deployment writes: `ontology.ttl` **and**
`mappings.r2rml`. It also counts `mappings.obda`, which the entrypoint loads
only with `VKG_ALLOW_OBDA=true`, a setting on the task definition that the
Lambda does not see. `schema.sql` is not part of the Lambda's test, but Ontop
still needs its DDL for every mapped table: one without it fails the whole
namespace's load. A publish therefore fails when a mapped table is missing from
the source catalog; its error lists the remedies.

- **Loadable files: reload.** Register a new task-definition revision, which runs
  as the namespace's own task role, when the SSM image differs or the service's
  revision runs as another role. When the image URI and the role already match,
  an `ontology.deployed` event forces a new deployment (so the task loads the
  deployed files) and a sweep first checks whether the service is already
  current (see below). Every deployment runs with the ECS circuit breaker +
  rollback. A service at zero is scaled back to one (autoscaling MinCapacity
  first); a missing service is provisioned.
- **No loadable files: scale to zero.** This happens when the domain ontology
  is deleted (`latest/` is cleared), and also when the deployed version has no
  mappings (deploying it removes `mappings.r2rml` from `latest/`). Lower the
  autoscaling MinCapacity to 0, then set the desired count to 0. A redeploy
  would start a degraded task (`/health` 503) that fails its health check and
  rolls back, leaving the old task serving what was there before. A missing,
  `INACTIVE` or `DRAINING` service is left alone and never created.

After each action the Lambda reads `latest/` again and acts again, up to 4 times,
until what it read matches what it did, so the invocation that writes last also
reads last. If `latest/` keeps changing it emits `ReloadFailed` and fails, and the
asynchronous retry reads it again later.

### When a sweep leaves a running service alone

A sweep compares image digests instead of URI text, because a tag such as
`{name}-latest` can be pushed again for a new build: it reads the digest of the
service's running tasks (`ecs:DescribeTasks`) and the digest the image URI
points at now (`ecr:DescribeImages`, or the `@sha256:` digest of a pinned URI).
The service is left alone and reported as `unchanged` only when both are known
and equal **and** every running task was created after the newest file VKG
loads from `latest/` was written. VKG reads `latest/` only when a task starts,
so an older task missed a reload: its `ontology.deployed` event was lost or
late. Otherwise, including when a digest or a time cannot be read, it forces a
new deployment, so ECS resolves the tag again and the new task loads `latest/`.
A service at zero is scaled back up whatever digest its stopping tasks still
report. A service whose revision runs as a role other than the namespace's own
task role, such as the shared role of an older release, gets a new revision on
its own role (`task_role_migrated`), whatever its digest.

### Deploy-time rollout

A CDK deploy updates the shared template task definition and the SSM image
parameter, then the `<prefix>-vkg-image-rollout` custom resource invokes the
reload Lambda asynchronously with `{"sweep": true, "trigger": "deploy", ...}`.
The image URI is part of that payload, so CloudFormation calls it whenever the
URI changes (and once when the stack is created). The payload also changes
when a release bumps its `reconcile` number, so that the sweep reaches existing
namespaces whose image is unchanged: 2 moves each service still on the shared
role onto its own task role. A locally built image is tagged with its content
hash, so its URI changes exactly when the image does.
An image passed in by CI (`vkg_image_uri`) uses a tag that may be reused, so
the payload also carries a per-deploy id and the rollout runs on every deploy.
Either way the sweep's check (above) means a service already running the image
the deploy points at, and the files now in its `latest/`, is not restarted,
unless its revision runs as a role other than the namespace's own task role.
The invoke is fire-and-forget: the deploy does not wait
for the ECS rollouts, and a namespace whose VKG cannot start (for example
because of bad ontology artifacts) does not fail or roll back the deploy. A
task that never becomes healthy is rolled back by the circuit breaker, and an
ECS API error during the sweep raises the `ReloadFailed` alarm.

### Why the scheduled sweep exists

`ontology.deployed` only refreshes a namespace **when one of its versions is
deployed** (or its domain ontology is deleted), and the deploy-time rollout only
runs as part of a deploy.
The weekly sweep (EventBridge `rate(7 days)` → reload Lambda with
`{"sweep": true}`) is the backstop for everything else: a namespace whose
deploy-time rollout failed or was rolled back is tried again, so stale,
Inspector-flagged VKG images do not linger, and a lost or late event is
corrected. Like the deploy-time rollout, it reconciles every VKG service against
both `latest/` and the SSM image: loadable files and running: redeployed (a new
task definition when the image changed) unless its tasks already run the digest
the SSM image points at and were created after the files in `latest/` were
written (`unchanged`); loadable files and at zero: scaled back up; no files and
running: scaled to zero; no files and at zero: skipped. A single namespace's
failure is isolated so the rest are still patched.

### Manual sweep (on demand)

```bash
aws lambda invoke --function-name <prefix>-vkg-reload \
  --payload "$(printf '{"sweep":true,"trigger":"manual"}' | base64)" /tmp/out.json
cat /tmp/out.json   # -> {"status":"sweep_dispatched","total":N,"dispatched":M,...}
```

Each namespace's outcome (`reload_triggered`, `unchanged`, `scaled_to_zero`, ...)
is logged by its own invocation of the reload Lambda.

### IAM

The reload Lambda role holds, in addition to the per-namespace deploy
permissions, **`ecs:ListServices` scoped to the VKG cluster**, because the sweep needs
it to enumerate `<prefix>-vkg-*` services. It is read-only and cluster-scoped
via the `ecs:cluster` condition key (`ecs:ListServices` has no IAM resource
type, so it is granted on `Resource: "*"` and constrained to this cluster by
condition).

For the digest comparison it also holds **`ecs:ListTasks`** (constrained to the
VKG cluster by the `ecs:cluster` condition, for the same reason as
`ecs:ListServices`), **`ecs:DescribeTasks` on this cluster's tasks**, and
**`ecr:DescribeImages` on the VKG image repository only**.

For per-namespace auto-scaling it also holds three statements:

- **`iam:CreateServiceLinkedRole`**, only for
  `AWSServiceRoleForApplicationAutoScaling_ECSService` and with the condition
  `iam:AWSServiceName = ecs.application-autoscaling.amazonaws.com`. Application
  Auto Scaling creates this role on the first `RegisterScalableTarget` in an
  account, and it uses the caller's permissions to do so. The stack does not
  declare an `AWS::IAM::ServiceLinkedRole`, because that resource fails to deploy
  where the role already exists.
- **`cloudwatch:PutMetricAlarm`, `DescribeAlarms` and `DeleteAlarms`** on this
  cluster's `TargetTracking-service/<cluster>/<prefix>-vkg-*` alarms. Target
  tracking creates its alarms with the caller's permissions first. Without this
  grant, it falls back to the service-linked role and logs an AccessDenied each time.
- **`application-autoscaling:DescribeScalableTargets` and
  `DescribeScalingPolicies`** on `Resource: "*"`, because these actions have no
  resource type. A reload uses them to check for existing scaling.

The deploy-time rollout runs as its own `<prefix>-vkg-image-rollout` function,
whose role holds only **`lambda:InvokeFunction` on the reload Lambda**.

### Observability

All three paths emit `ReloadTriggered` / `ReloadFailed` CloudWatch metrics under the
`COA/VKG` namespace (dimensioned by `Namespace` plus an undimensioned roll-up the
`ReloadFailed` alarm evaluates). Sweep-level failures (the SSM image can't be
resolved, or `ListServices` errors) emit `ReloadFailed` with namespace `sweep`
and end the run cleanly rather than raising uncaught.

A provision, reload or sweep item emits `AutoScalingFailed` (same dimensions and
roll-up) when it can't register the scalable target or put the CPU policy. The
reload itself still succeeds, and the namespace stays at one task. A scale-down
to zero emits it too when it can't lower the minimum, and still sets the count to
zero. The `<prefix>-<env>-vkg-autoscaling-failed` alarm evaluates the roll-up.

The cause is
in the reload Lambda's `autoscaling_failed` log line (`error_type`, `error_code`,
`error`). An
`autoscaling_retry` line means the call waited for a new service-linked role to
propagate.

#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

# VKG Translation Service Entrypoint
# Downloads ontology + mappings from S3 by EXACT KEY, screens the mapping,
# starts Ontop in endpoint mode over an H2 (schema only, no real DB) connected
# as a NON-ADMIN user, then starts the translation API facade.
#
# If ontology files are missing, or the mapping fails its check, the service
# starts in degraded mode (returns 503 on /sparql/translate, but the container
# stays alive for ECS health checks).

ONTOLOGY_BUCKET="${ONTOLOGY_BUCKET:?ONTOLOGY_BUCKET is required}"
ONTOLOGY_PREFIX="${ONTOLOGY_PREFIX:-ontologies/}"
ENDPOINT_PORT="${ENDPOINT_PORT:-8080}"
ONTOP_PORT="${ONTOP_PORT:-8081}"
NAMESPACE="${NAMESPACE:?NAMESPACE is required — each VKG instance serves exactly one namespace}"

VERSION="${VERSION:-latest}"

# .obda mappings carry a SQL `source` line per map, so they cannot go through the
# RDF mapping check below and defeat the "no mapping carries its own SQL"
# premise. They are OFF by default; an operator who still needs one sets
# VKG_ALLOW_OBDA=true and accepts that only the non-admin H2 connection, not the
# mapping check, stands between an .obda source line and H2. See README "OBDA
# mappings (opt-in)".
ALLOW_OBDA="${VKG_ALLOW_OBDA:-false}"

ARTIFACT_DIR="/app/ontology"
S3_PATH="s3://${ONTOLOGY_BUCKET}/${ONTOLOGY_PREFIX}${NAMESPACE}/${VERSION}"
# The same location expressed as an S3 key prefix (no bucket, no scheme) for
# head-object probes of optional objects.
S3_KEY_PREFIX="${ONTOLOGY_PREFIX}${NAMESPACE}/${VERSION}"

echo "[VKG] Bucket: ${ONTOLOGY_BUCKET}"
echo "[VKG] S3 path: ${S3_PATH}/"
echo "[VKG] API port: ${ENDPOINT_PORT}, Ontop port: ${ONTOP_PORT}"

mkdir -p "${ARTIFACT_DIR}"

# Start the degraded facade and replace this process. The container stays up for
# ECS health checks and returns 503 on translate until the artifacts are fixed.
start_degraded() {
  echo "[VKG] $1 — starting in degraded mode"
  exec python3 /app/translate-server.py --port "${ENDPOINT_PORT}" --ontop-port "${ONTOP_PORT}" --ontology-version "none"
}

# Fetch ONE object by exact key (no `aws s3 cp --recursive` of the whole prefix:
# that copied every object a bucket-prefix writer could land there, and the file
# Ontop loaded was then chosen by extension from the result). Retries transient
# S3 failures (REL11-BP03). Returns 0 on success, 1 on failure.
fetch_key() {
  local key="$1" dest="$2"
  local attempt=1 delay=2
  while [ "${attempt}" -le 3 ]; do
    if aws s3 cp "${S3_PATH}/${key}" "${dest}" 2>/tmp/s3_error.log; then
      return 0
    fi
    if [ "${attempt}" -lt 3 ]; then
      echo "[VKG] WARN: fetch of ${key} attempt ${attempt}/3 failed — retrying in ${delay}s"
      cat /tmp/s3_error.log 2>/dev/null || true
      sleep "${delay}"
      delay=$((delay * 2))
    else
      echo "[VKG] ERROR: fetch of ${key} failed:"
      cat /tmp/s3_error.log 2>/dev/null || true
    fi
    attempt=$((attempt + 1))
  done
  return 1
}

# Does an object exist in S3? Distinguishes a confirmed absence from a failure
# to tell, so an OPTIONAL object is only treated as "not published" when S3 says
# so, never because of a transient fault. Prints nothing; returns:
#   0 = the object exists,
#   1 = the object is confirmed absent (head-object reported 404 / NoSuchKey),
#   2 = could not tell (throttling, 5xx, an IAM/network blip, ...).
key_exists() {
  local key="$1"
  if aws s3api head-object --bucket "${ONTOLOGY_BUCKET}" --key "${S3_KEY_PREFIX}/${key}" \
    >/dev/null 2>/tmp/head_error.log; then
    return 0
  fi
  if grep -qiE '404|Not Found|NoSuchKey' /tmp/head_error.log; then
    return 1
  fi
  return 2
}

# --- Ontology (required) -----------------------------------------------------
# Fixed key: the ontology engine writes exactly ontologies/<ns>/<ver>/ontology.ttl.
echo "[VKG] Downloading ontology.ttl..."
if ! fetch_key "ontology.ttl" "${ARTIFACT_DIR}/ontology.ttl"; then
  start_degraded "Could not download ontology.ttl"
fi
ONTOLOGY_FILE="${ARTIFACT_DIR}/ontology.ttl"

# --- Mapping (required, by exact key) ----------------------------------------
# Prefer the published R2RML (mappings.r2rml). Only fall back to mappings.obda
# when explicitly allowed; never scan the prefix for *.obda / *.r2rml.
echo "[VKG] Downloading mappings.r2rml..."
MAPPINGS_FILE=""
MAPPINGS_IS_OBDA=false
if fetch_key "mappings.r2rml" "${ARTIFACT_DIR}/mappings.r2rml"; then
  MAPPINGS_FILE="${ARTIFACT_DIR}/mappings.r2rml"
elif [ "${ALLOW_OBDA}" = "true" ]; then
  echo "[VKG] mappings.r2rml not found; VKG_ALLOW_OBDA=true — trying mappings.obda"
  if fetch_key "mappings.obda" "${ARTIFACT_DIR}/mappings.obda"; then
    MAPPINGS_FILE="${ARTIFACT_DIR}/mappings.obda"
    MAPPINGS_IS_OBDA=true
    echo "[VKG] WARN: loading an .obda mapping — it is NOT screened for SQL; only the"
    echo "[VKG] WARN: non-admin H2 connection limits what its source SQL can do."
  fi
fi
if [ -z "${MAPPINGS_FILE}" ]; then
  start_degraded "No mapping found (mappings.r2rml by exact key)"
fi

# --- Schema (optional, by exact key) -----------------------------------------
# schema.sql is genuinely optional: a namespace whose maps are all table-backed
# with no extra DDL legitimately has none. But "absent" and "download failed"
# must NOT look the same. If a transient S3 fault (throttling, 5xx, an IAM or
# network blip) were taken for "no schema", the container would boot a 'healthy'
# Ontop over an empty H2 whose mapped tables do not exist and silently answer
# nothing — where the required-key path would have gone degraded. So confirm the
# object's state with head-object first: only a real 404 / NoSuchKey means "no
# schema" (no retries, no ERROR line for that normal case); a present object is
# fetched, and any other outcome goes to degraded mode like the required keys.
SCHEMA_FILE=""
echo "[VKG] Checking for schema.sql (optional)..."
SCHEMA_STATUS=0
key_exists "schema.sql" || SCHEMA_STATUS=$?
case "${SCHEMA_STATUS}" in
  0)
    echo "[VKG] Downloading schema.sql..."
    if fetch_key "schema.sql" "${ARTIFACT_DIR}/schema.sql"; then
      SCHEMA_FILE="${ARTIFACT_DIR}/schema.sql"
    else
      start_degraded "schema.sql exists in S3 but could not be downloaded"
    fi
    ;;
  1)
    echo "[VKG] No schema.sql published (optional) — continuing without it"
    ;;
  *)
    echo "[VKG] Could not determine whether schema.sql exists:"
    cat /tmp/head_error.log 2>/dev/null || true
    start_degraded "Could not check S3 for the optional schema.sql"
    ;;
esac

echo "[VKG] Ontology: ${ONTOLOGY_FILE}"
echo "[VKG] Mappings: ${MAPPINGS_FILE}"

# --- Initialise H2 and the non-admin Ontop user ------------------------------
# H2 makes the user that CREATES a database its administrator, and FILE_READ /
# FILE_WRITE / CREATE ALIAS / RUNSCRIPT are admin-only. So the admin step below
# runs on EVERY start — even with no schema.sql — to create the file DB as `sa`,
# create a read-only user for Ontop, and load the schema with least privilege.
# Ontop then connects as that read-only user (see ontop.properties), so the
# database it talks to was created by someone else and it is not an admin.
H2_DB_PATH="/app/ontology/vkgdb"
# No DB_CLOSE_DELAY: it is admin-only, and the DB is a file, so each step opens
# the same file and the state persists between them without it.
H2_URL="jdbc:h2:${H2_DB_PATH}"
H2_CLASSPATH="/opt/ontop/lib/*:/opt/ontop/jdbc/*"
ONTOP_DB_USER="VKG_ONTOP"
# Fresh random password per task; nothing outside this container needs it.
# Alphanumerics only so it cannot terminate the SQL string literal it lands in.
ONTOP_DB_PASSWORD="$(head -c 32 /dev/urandom | base64 | tr -cd 'A-Za-z0-9')"

echo "[VKG] Initialising H2 (admin bootstrap + read-only user)..."
# load-schema.sh runs the admin bootstrap as `sa` and the schema DDL as a
# non-admin loader; see the header there for why that split is a security
# boundary. It always runs so the DB and the read-only user exist even when no
# schema.sql was published.
if ! /app/load-schema.sh "${SCHEMA_FILE}" "${H2_DB_PATH}" "${H2_CLASSPATH}" "${ONTOP_DB_USER}" "${ONTOP_DB_PASSWORD}" \
  2>/tmp/schema_error.log; then
  echo "[VKG] Schema/H2 init error details:"
  cat /tmp/schema_error.log 2>/dev/null || true
  echo "[VKG] Fix the files in ${S3_PATH}/ and restart the task"
  start_degraded "H2 initialisation / schema load failed"
fi

# --- Screen the mapping before Ontop loads it (container's own check) ---------
# Ontop reads an rr:sqlQuery view's SQL and runs part of it against H2, and an
# rr:tableName literal is spliced verbatim into the schema.sql the ontology
# engine generates for H2 (load-schema.sh then feeds that schema.sql to H2), so
# a mapping is untrusted input to those H2 sinks. The ontology engine refuses a
# view or a non-identifier tableName on edit and on accept, refuses or drops one
# when it publishes a version, and refuses to deploy a version that holds one (a
# rollback included), but this container is handed a file, not a promise. So
# parse the mapping here too, refuse a view, a non-identifier tableName or an
# unparseable file, and hand Ontop the re-serialised graph that was checked,
# not the original text. .obda cannot be parsed as RDF, so it is loaded as-is
# (gated by VKG_ALLOW_OBDA above).
if [ "${MAPPINGS_IS_OBDA}" != "true" ]; then
  CHECKED_MAPPINGS="${ARTIFACT_DIR}/mappings.checked.ttl"
  if ! python3 /app/check-mapping.py "${MAPPINGS_FILE}" "${CHECKED_MAPPINGS}" 2>/tmp/mapping_error.log; then
    echo "[VKG] Mapping check rejected ${MAPPINGS_FILE}:"
    cat /tmp/mapping_error.log 2>/dev/null || true
    start_degraded "Mapping failed its safety check"
  fi
  MAPPINGS_FILE="${CHECKED_MAPPINGS}"
  echo "[VKG] Mapping checked; Ontop will load ${MAPPINGS_FILE}"
fi

# --- Ontop properties --------------------------------------------------------
# Ontop connects as the NON-ADMIN read-only user, never `sa`: FILE_READ /
# FILE_WRITE / CREATE ALIAS / RUNSCRIPT are then refused on this connection even
# if some mapping text reaches H2. allowRetrievingBlackBoxViewMetadataFromDB is
# pinned false so Ontop never queries the DB for a view's columns (defaults to
# false in ontop-5.5.0, the Dockerfile pin; pinned here so the path stays closed
# if the upstream default changes).
cat > "${ARTIFACT_DIR}/ontop.properties" <<EOF
jdbc.url=${H2_URL}
jdbc.driver=org.h2.Driver
jdbc.user=${ONTOP_DB_USER}
jdbc.password=${ONTOP_DB_PASSWORD}
ontop.allowRetrievingBlackBoxViewMetadataFromDB=false
EOF

# Extract ontology version
# Snapshots are canonical N-Triples (full IRIs); hand-written Turtle uses the owl: prefix.
# `|| true`: under pipefail, sed dying on SIGPIPE (head -n1 closed early) or an unreadable
# file must fall back to ${VERSION}, not abort the entrypoint.
ONTOLOGY_VERSION=$(sed -nE 's/.*(owl:versionInfo|<http:\/\/www\.w3\.org\/2002\/07\/owl#versionInfo>)[[:space:]]+"?([^";[:space:]]+).*/\2/p' "${ONTOLOGY_FILE}" 2>/dev/null | head -n1 || true)
ONTOLOGY_VERSION=${ONTOLOGY_VERSION:-${VERSION}}
export ONTOLOGY_VERSION ONTOP_PORT
echo "[VKG] Ontology version: ${ONTOLOGY_VERSION}"

# Start Ontop endpoint (background, port 8081)
# The Ontop launcher reads ONTOP_JAVA_ARGS, not JAVA_OPTS; fall back to JAVA_OPTS
# so the configured heap is not silently ignored (Ontop defaults to ~512m).
export ONTOP_JAVA_ARGS="${ONTOP_JAVA_ARGS:-${JAVA_OPTS:-}}"
echo "[VKG] Ontop heap args (ONTOP_JAVA_ARGS): '${ONTOP_JAVA_ARGS}'"
echo "[VKG] Starting Ontop on port ${ONTOP_PORT}..."
/opt/ontop/ontop endpoint \
  --ontology="${ONTOLOGY_FILE}" \
  --mapping="${MAPPINGS_FILE}" \
  --properties="${ARTIFACT_DIR}/ontop.properties" \
  --port="${ONTOP_PORT}" \
  --lazy \
  --dev &
ONTOP_PID=$!

# Wait for Ontop readiness
ONTOP_READY=false
for _ in $(seq 1 90); do
  if ! kill -0 $ONTOP_PID 2>/dev/null; then
    wait $ONTOP_PID
    EXIT_CODE=$?
    echo "[VKG] ERROR: Ontop died with exit code ${EXIT_CODE}"
    exit 1
  fi
  if curl -sf "http://localhost:${ONTOP_PORT}/actuator/health" >/dev/null 2>&1; then
    ONTOP_READY=true
    break
  fi
  sleep 2
done
[ "${ONTOP_READY}" = true ] || { echo "[VKG] ERROR: Ontop failed to start within 180s"; exit 1; }
echo "[VKG] Ontop ready"

# Start translation API facade (foreground, port 8080)
echo "[VKG] Starting translation API on port ${ENDPOINT_PORT}..."
exec python3 /app/translate-server.py \
  --port "${ENDPOINT_PORT}" \
  --ontop-port "${ONTOP_PORT}" \
  --ontology-version "${ONTOLOGY_VERSION}" \
  --mappings-file "${MAPPINGS_FILE}"

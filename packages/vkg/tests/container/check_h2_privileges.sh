#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

# Real-H2 privilege check for Ontop's connection.
#
# test_load_schema_privileges.py runs load-schema.sh with a STUB `java` and
# asserts which SQL is handed to which H2 user. That proves the generated grants
# but not that H2 ENFORCES them. This script runs the SHIPPED load-schema.sh
# bootstrap against a REAL H2 jar, writes ontop.properties exactly as
# entrypoint.sh does, then connects as the user that file names and checks that
# H2 itself refuses the admin-only sinks on Ontop's connection:
#
#   * ontop.properties names the non-admin user, never `sa`;
#   * SELECT on a loaded table works;
#   * CREATE ALIAS, RUNSCRIPT, CALL FILE_READ, CALL FILE_WRITE and CREATE USER
#     are refused ("Admin rights are required", H2 90040);
#   * a write (INSERT) to a loaded table is refused ("Not enough rights", 90096).
#
# It uses only `java`, the H2 jar and load-schema.sh, so it runs INSIDE the VKG
# image (java + /opt/ontop/jdbc/h2-*.jar + /app/load-schema.sh are all present),
# and equally in the image's Corretto base with the identically SHA-pinned H2
# jar, which is what CI does: this CI builds images with Kaniko and has no Docker
# daemon to `docker run` the built image.
#
# Verified against h2-2.2.224 (the Dockerfile pin).
#
# Inputs (env):
#   H2_JAR       path to the H2 jar. Default: the image's /opt/ontop/jdbc/h2-*.jar.
#   LOAD_SCHEMA  path to load-schema.sh. Default: the image's /app/load-schema.sh,
#                else the copy beside this script's package.
#   ENTRYPOINT   path to entrypoint.sh, read to learn the user it configures Ontop
#                to connect as (the jdbc.user source check below). Default:
#                /app/entrypoint.sh, else the package copy; the source check is
#                skipped when the file is absent.
#
# TEST-ONLY override, used to prove this check catches the pre-fix admin config:
#   VKG_H2_TEST_FORCE_USER / VKG_H2_TEST_FORCE_PASSWORD
#     connect as this user instead of the one ontop.properties names. Point it at
#     `sa` (empty password) and the admin-only checks stop holding, so the script
#     fails — which is the point.

# --- Resolve the H2 jar ------------------------------------------------------
if [ -z "${H2_JAR:-}" ]; then
  for candidate in /opt/ontop/jdbc/h2-*.jar; do
    [ -f "${candidate}" ] && H2_JAR="${candidate}" && break
  done
fi
if [ -z "${H2_JAR:-}" ] || [ ! -f "${H2_JAR}" ]; then
  echo "check-h2-privileges: no H2 jar found (set H2_JAR, or run inside the VKG image)" >&2
  exit 3
fi

# --- Resolve load-schema.sh --------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -z "${LOAD_SCHEMA:-}" ]; then
  if [ -f /app/load-schema.sh ]; then
    LOAD_SCHEMA=/app/load-schema.sh
  else
    LOAD_SCHEMA="${SCRIPT_DIR}/../../load-schema.sh"
  fi
fi
if [ ! -f "${LOAD_SCHEMA}" ]; then
  echo "check-h2-privileges: load-schema.sh not found at ${LOAD_SCHEMA}" >&2
  exit 3
fi

# --- Resolve entrypoint.sh (the script that generates ontop.properties) ------
if [ -z "${ENTRYPOINT:-}" ]; then
  if [ -f /app/entrypoint.sh ]; then
    ENTRYPOINT=/app/entrypoint.sh
  else
    ENTRYPOINT="${SCRIPT_DIR}/../../entrypoint.sh"
  fi
fi

echo "[check-h2] H2 jar: ${H2_JAR}"
echo "[check-h2] load-schema.sh: ${LOAD_SCHEMA}"

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "${WORK_DIR}"' EXIT

# --- A loaded-schema fixture -------------------------------------------------
# CREATE SCHEMA lines run as `sa` (load-schema.sh does not delegate them); the
# table and its row run as the unprivileged loader, which owns what it creates
# and can seed the row. The read-only Ontop user may then SELECT it but not
# write it.
SCHEMA_SQL="${WORK_DIR}/schema.sql"
cat > "${SCHEMA_SQL}" <<'SQL'
CREATE SCHEMA IF NOT EXISTS "appdata";
CREATE TABLE IF NOT EXISTS "appdata"."widgets" ("id" INTEGER, "name" VARCHAR);
INSERT INTO "appdata"."widgets" VALUES (1, 'alpha');
SQL

# --- Run the shipped bootstrap against the real H2 jar -----------------------
H2_DB_PATH="${WORK_DIR}/vkgdb"
FAILURES=0

# --- The user Ontop connects as comes from entrypoint.sh, not this script ----
# This check must gate the user ENTRYPOINT configures Ontop to use. If the script
# picked the user itself, the properties and refusal checks below would be
# tautological — always run as this script's own user — so reverting entrypoint
# to connect as the H2 admin `sa` (by `ONTOP_DB_USER="sa"`, or by pointing
# jdbc.user at any variable that holds sa) would still PASS. So read the effective
# jdbc.user out of entrypoint.sh, follow one ${VAR} level back to its assignment,
# fail if it resolves to `sa`, and run the bootstrap and the connection as it.
ONTOP_DB_USER="VKG_ONTOP"  # fallback for a standalone run with no entrypoint.sh
if [ -f "${ENTRYPOINT}" ]; then
  SRC_USER="$(sed -n 's/^[[:space:]]*jdbc\.user=//p' "${ENTRYPOINT}" | head -1)"
  case "${SRC_USER}" in
    '$'*)  # ${VAR} or $VAR — resolve one level back to the VAR=... assignment
      VAR="${SRC_USER#\$}"; VAR="${VAR#\{}"; VAR="${VAR%\}}"
      SRC_USER="$(sed -n "s/^[[:space:]]*${VAR}=\"\{0,1\}\([^\"]*\)\"\{0,1\}.*/\1/p" "${ENTRYPOINT}" | head -1)"
      ;;
  esac
  if [ -z "${SRC_USER}" ]; then
    echo "[check-h2] FAIL source: could not read Ontop's jdbc.user from entrypoint.sh"
    FAILURES=$((FAILURES + 1))
  elif printf '%s' "${SRC_USER}" | grep -qiE '^sa$'; then
    echo "[check-h2] FAIL source: entrypoint.sh configures Ontop to connect as the admin user 'sa'"
    FAILURES=$((FAILURES + 1))
  else
    echo "[check-h2] PASS source: entrypoint.sh does not name sa as Ontop's jdbc.user"
    ONTOP_DB_USER="${SRC_USER}"
  fi
else
  echo "[check-h2] note: entrypoint.sh not found at ${ENTRYPOINT}; skipping the source check"
fi

# Same shape as entrypoint.sh / load-schema.sh: a fresh alphanumeric password so
# it cannot terminate the SQL string literal it lands in.
ONTOP_DB_PASSWORD="$(head -c 32 /dev/urandom | base64 | tr -cd 'A-Za-z0-9')"

echo "[check-h2] running load-schema.sh bootstrap as '${ONTOP_DB_USER}'..."
"${LOAD_SCHEMA}" "${SCHEMA_SQL}" "${H2_DB_PATH}" "${H2_JAR}" "${ONTOP_DB_USER}" "${ONTOP_DB_PASSWORD}"

# --- ontop.properties, written exactly as entrypoint.sh does -----------------
H2_URL="jdbc:h2:${H2_DB_PATH}"
PROPS="${WORK_DIR}/ontop.properties"
cat > "${PROPS}" <<EOF
jdbc.url=${H2_URL}
jdbc.driver=org.h2.Driver
jdbc.user=${ONTOP_DB_USER}
jdbc.password=${ONTOP_DB_PASSWORD}
ontop.allowRetrievingBlackBoxViewMetadataFromDB=false
EOF

# The properties file this check connects with must name the non-admin user
# resolved from entrypoint.sh above, never the H2 admin `sa`.
if grep -Eq '^jdbc\.user=sa$' "${PROPS}"; then
  echo "[check-h2] FAIL: ontop.properties names the admin user 'sa'"
  FAILURES=$((FAILURES + 1))
elif ! grep -Eq "^jdbc\.user=${ONTOP_DB_USER}\$" "${PROPS}"; then
  echo "[check-h2] FAIL: ontop.properties does not name the non-admin ${ONTOP_DB_USER} user"
  FAILURES=$((FAILURES + 1))
else
  echo "[check-h2] PASS properties: ontop.properties names ${ONTOP_DB_USER}, not sa"
fi

# --- Connect as the user ontop.properties names ------------------------------
prop() { grep "^$1=" "${PROPS}" | head -1 | cut -d= -f2-; }
CONN_URL="$(prop 'jdbc.url')"
CONN_USER="$(prop 'jdbc.user')"
CONN_PASS="$(prop 'jdbc.password')"

if [ -n "${VKG_H2_TEST_FORCE_USER:-}" ]; then
  echo "[check-h2] WARNING VKG_H2_TEST_FORCE_USER is set: connecting as"
  echo "[check-h2] WARNING '${VKG_H2_TEST_FORCE_USER}' instead of the ontop.properties user. This path"
  echo "[check-h2] WARNING exists only to prove the check catches the pre-fix admin config."
  CONN_USER="${VKG_H2_TEST_FORCE_USER}"
  CONN_PASS="${VKG_H2_TEST_FORCE_PASSWORD:-}"
fi

echo "[check-h2] connecting as '${CONN_USER}'"

# Run one SQL statement as CONN_USER. Sets OUT (combined output) and RC.
# RunScript exits non-zero and prints the H2 exception on the first failing
# statement, so per-statement exit code plus message is a reliable refusal test.
run_stmt() {
  printf '%s\n' "$1" > "${WORK_DIR}/stmt.sql"
  OUT="$(java -cp "${H2_JAR}" org.h2.tools.RunScript \
    -url "${CONN_URL}" -user "${CONN_USER}" -password "${CONN_PASS}" \
    -script "${WORK_DIR}/stmt.sql" 2>&1)" && RC=0 || RC=$?
}

assert_refused() {
  local label="$1" sql="$2" needle="$3"
  run_stmt "${sql}"
  if [ "${RC}" -ne 0 ] && printf '%s' "${OUT}" | grep -qiF "${needle}"; then
    echo "[check-h2] PASS refused: ${label}"
  else
    echo "[check-h2] FAIL not refused (rc=${RC}): ${label}"
    printf '%s\n' "${OUT}" | head -2
    FAILURES=$((FAILURES + 1))
  fi
}

assert_ok() {
  local label="$1" sql="$2"
  run_stmt "${sql}"
  if [ "${RC}" -eq 0 ]; then
    echo "[check-h2] PASS allowed: ${label}"
  else
    echo "[check-h2] FAIL expected success (rc=${RC}): ${label}"
    printf '%s\n' "${OUT}" | head -2
    FAILURES=$((FAILURES + 1))
  fi
}

assert_ok      "SELECT on a loaded table" "SELECT \"id\", \"name\" FROM \"appdata\".\"widgets\";"
assert_refused "CREATE ALIAS" "CREATE ALIAS EXEC_CMD AS \$\$ String c() { return \"x\"; } \$\$;" "Admin rights are required"
assert_refused "RUNSCRIPT" "RUNSCRIPT FROM '${SCHEMA_SQL}';" "Admin rights are required"
assert_refused "CALL FILE_READ" "CALL FILE_READ('${SCHEMA_SQL}', NULL);" "Admin rights are required"
assert_refused "CALL FILE_WRITE" "CALL FILE_WRITE(X'00', '${WORK_DIR}/pwn');" "Admin rights are required"
assert_refused "CREATE USER" "CREATE USER EVIL PASSWORD 'x';" "Admin rights are required"
assert_refused "write to a loaded table" "INSERT INTO \"appdata\".\"widgets\" VALUES (2, 'beta');" "Not enough rights for object"

if [ "${FAILURES}" -eq 0 ]; then
  echo "[check-h2] OK: ontop.properties names a non-admin user and every admin-only statement was refused"
  exit 0
fi
echo "[check-h2] FAILED: ${FAILURES} check(s) did not hold"
exit 1

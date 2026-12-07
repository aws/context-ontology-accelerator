#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

# Bootstrap the Ontop H2 database with the least privilege H2 allows, and create
# the read-only user Ontop itself connects as.
#
# usage: load-schema.sh SCHEMA_FILE H2_DB_PATH H2_CLASSPATH ONTOP_USER ONTOP_PASSWORD
#   SCHEMA_FILE may be empty or absent — the admin bootstrap still runs so the
#   database file and the read-only user exist on every start.
#
# Why this runs as three privilege levels, none of them Ontop's:
#
#   * `sa` (admin) runs the bootstrap: it CREATES the database file (H2 makes the
#     creator the admin, so this must be `sa` and must happen every start, before
#     Ontop can connect and become admin itself), creates the users, and runs the
#     CREATE SCHEMA statements H2 does not delegate.
#   * VKG_LOADER (ALTER ANY SCHEMA, nothing more) runs the generated table DDL.
#     That is enough for CREATE TABLE in any schema, not for CREATE ALIAS (which
#     compiles Java), FILE_READ, FILE_WRITE or RUNSCRIPT — all admin-only. So an
#     unexpected statement in schema.sql fails closed here (the caller falls back
#     to degraded mode) instead of running as `sa`.
#   * ONTOP_USER is read-only: SELECT on PUBLIC and on each declared schema, and
#     nothing else. Ontop connects as this user (see ontop.properties), so even
#     if some mapping text reaches H2 at load time, the admin-only sinks above
#     are refused on Ontop's connection.
#
# schema.sql is machine-generated from namespace-supplied metadata and treated as
# untrusted: the first line of defence is coa_ontology.proposals / check-mapping
# refusing an rr:tableName literal that is not a SQL identifier path; this
# privilege split is the second.
#
# Verified against h2-2.2.224 (the Dockerfile pin): CREATE SCHEMA, CREATE ALIAS,
# FILE_READ and RUNSCRIPT all require admin rights, and a schema-level
# `GRANT SELECT ON SCHEMA` covers the tables the loader creates in that schema.

SCHEMA_FILE="${1-}"
H2_DB_PATH="${2:?H2_DB_PATH is required}"
H2_CLASSPATH="${3:?H2_CLASSPATH is required}"
ONTOP_USER="${4:?ONTOP_USER is required}"
ONTOP_PASSWORD="${5:?ONTOP_PASSWORD is required}"

# ONTOP_USER is a fixed internal constant; refuse anything that is not a bare SQL
# identifier so it cannot carry SQL of its own into the statements below.
if ! printf '%s' "${ONTOP_USER}" | grep -Eq '^[A-Za-z_][A-Za-z0-9_]*$'; then
  echo "load-schema: refusing ONTOP_USER that is not a bare identifier: ${ONTOP_USER}" >&2
  exit 2
fi
# The password is interpolated into a SQL string literal; alphanumerics only so
# it cannot terminate that literal.
if ! printf '%s' "${ONTOP_PASSWORD}" | grep -Eq '^[A-Za-z0-9]+$'; then
  echo "load-schema: refusing ONTOP_PASSWORD that is not alphanumeric" >&2
  exit 2
fi

# No DB_CLOSE_DELAY: setting it is admin-only, so neither non-admin connection
# can reuse the URL Ontop is given, and a file DB keeps its state between the
# separate RunScript invocations without it.
H2_URL="jdbc:h2:${H2_DB_PATH}"

# One complete H2 identifier: a bare name, or a delimited name in which every
# interior quote is doubled. This is deliberately the same grammar as
# coa_common.constants.normalize_sql_ident_path, so a literal the generator
# accepted is a literal this matches.
H2_IDENT='("([^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'
SCHEMA_DECL_RE="^CREATE SCHEMA IF NOT EXISTS ${H2_IDENT};\$"

WORK_DIR=$(mktemp -d)
trap 'rm -rf "${WORK_DIR}"' EXIT
ADMIN_SQL="${WORK_DIR}/admin.sql"
LOADER_SQL="${WORK_DIR}/loader.sql"

# Fresh random password per task; nothing outside this script ever needs it.
# Restricted to alphanumerics so it cannot terminate the SQL string literal.
LOADER_PASSWORD=$(head -c 32 /dev/urandom | base64 | tr -cd 'A-Za-z0-9')

# Split the schema file once (when present) into its CREATE SCHEMA declarations
# and the loader half (everything else). Both greps only make sense when the
# file exists, so the presence test is evaluated a single time.
#   grep exits 1 when nothing matches, which `set -e` would treat as fatal; an
#   empty result is normal. Exit 1 ONLY: exit 2 means grep itself failed.
SCHEMA_DECLS=""
: > "${LOADER_SQL}"
if [ -n "${SCHEMA_FILE}" ] && [ -f "${SCHEMA_FILE}" ]; then
  SCHEMA_DECLS=$(grep -E "${SCHEMA_DECL_RE}" "${SCHEMA_FILE}" || [ $? -eq 1 ])
  grep -vE "${SCHEMA_DECL_RE}" "${SCHEMA_FILE}" > "${LOADER_SQL}" || [ $? -eq 1 ]
fi

{
  echo "CREATE USER IF NOT EXISTS VKG_LOADER PASSWORD '${LOADER_PASSWORD}';"
  echo "ALTER USER VKG_LOADER SET PASSWORD '${LOADER_PASSWORD}';"
  echo "GRANT ALTER ANY SCHEMA TO VKG_LOADER;"
  # Ontop's own read-only user. No admin, no ALTER ANY SCHEMA — only SELECT.
  echo "CREATE USER IF NOT EXISTS ${ONTOP_USER} PASSWORD '${ONTOP_PASSWORD}';"
  echo "ALTER USER ${ONTOP_USER} SET PASSWORD '${ONTOP_PASSWORD}';"
  # Unqualified tables land in PUBLIC; grant SELECT there and on every declared
  # schema. Schema-level SELECT covers the tables the loader creates afterwards.
  echo "GRANT SELECT ON SCHEMA PUBLIC TO ${ONTOP_USER};"
  if [ -n "${SCHEMA_DECLS}" ]; then
    printf '%s\n' "${SCHEMA_DECLS}"
    printf '%s\n' "${SCHEMA_DECLS}" \
      | sed -E "s/^CREATE SCHEMA IF NOT EXISTS (.*);\$/GRANT SELECT ON SCHEMA \1 TO ${ONTOP_USER};/"
  fi
} > "${ADMIN_SQL}"

# Admin bootstrap always runs: it creates the DB file (as sa, the admin), the
# users and the grants.
java -cp "${H2_CLASSPATH}" org.h2.tools.RunScript \
  -url "${H2_URL}" -user sa -password "" -script "${ADMIN_SQL}"

# Table DDL runs as the unprivileged loader, and only when there is any.
if [ -s "${LOADER_SQL}" ]; then
  java -cp "${H2_CLASSPATH}" org.h2.tools.RunScript \
    -url "${H2_URL}" -user VKG_LOADER -password "${LOADER_PASSWORD}" -script "${LOADER_SQL}"
fi

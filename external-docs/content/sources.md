# Structured Data Source Guide

This guide covers how to register, scan, review, and manage structured (database) data sources in Context Ontology Accelerator.

!!! tip "Full request/response schemas"
    This guide shows the workflow, field reference, and key behaviors for
    sources. For the complete request/response schema, every field, and status
    codes for each endpoint, see the **[API Reference](#/api-reference)**
    (Control Plane API → Unified sources) — it's generated directly from the
    API contract and always current.

## Overview

Structured data sources connect your relational databases to Context Ontology Accelerator. Once connected, the platform:

1. **Discovers** tables, columns, and constraints from your database catalog
2. **Provisions** an Athena federated catalog so your data is queryable (JDBC sources)
3. **Enriches** metadata with AI-generated descriptions, synonyms, and key inference
4. **Presents** the enriched metadata for human review before it enters the knowledge graph

```mermaid
flowchart LR
    A[Register Source] --> B[Scan Pipeline]
    B --> C{Discovery}
    C --> D[Federation<br/>JDBC only]
    D --> E[AI Enrichment]
    E --> F[Human Review]
    F --> G[Approved Source]

    style A fill:#1f77b4,color:#fff
    style G fill:#2ca02c,color:#fff
```

## Supported Source Types

| Type | Sub-type | Engine | How it's queried |
|------|----------|--------|-----------------|
| Glue Data Catalog | `GLUE_DATABASE` | Any Glue-registered database | *Athena (native)* - must be already queryable in athena at onboard time |
| JDBC | `JDBC_DATABASE` | PostgreSQL | Direct SQL or Athena federated |
| JDBC | `JDBC_DATABASE` | Redshift | Direct SQL or Athena federated |
| JDBC | `JDBC_DATABASE` | MySQL | Direct SQL or Athena federated |
| JDBC | `JDBC_DATABASE` | SQL Server | Direct SQL or Athena federated |
| JDBC | `JDBC_DATABASE` | Oracle | Athena federated only |
| JDBC | `JDBC_DATABASE` | Snowflake | Athena federated only |
| Databricks | `DATABRICKS_SQL_WAREHOUSE` | Databricks SQL Warehouse — nothing to deploy, the connector is operated for you | Athena only (Lambda-backed catalog) |
| Custom connector | `CUSTOM_CONNECTOR` | Databricks SQL Warehouse, deployed and operated by you from `connectors/databricks/` | Athena only (Lambda-backed catalog) |
| Custom connector | `CUSTOM_CONNECTOR` | Any other source you can wrap in an Athena Query Federation SDK connector Lambda | Athena only (Lambda-backed catalog) |
| Graph (SPARQL) | `RDF_SPARQL` | Amazon Neptune | Direct SPARQL against the source's endpoint — see [Registering an RDF/SPARQL Graph Source](#registering-an-rdfsparql-graph-source) |

!!! tip "Sources with no native support"
    For a source none of the rows above covers — SAP, a mainframe, an internal
    REST API, a proprietary SaaS product — you can author an Athena Query
    Federation SDK connector Lambda in your own account and onboard it as an
    `CUSTOM_CONNECTOR` source. See
    [Custom Connector Sources](custom-connector-sources.md) for what the
    connector must return, the resource policies you must grant, and the
    governance disclosure that Lake Formation does not apply to that source type.

### Custom data source connectors

A source with no native support above — SAP, a mainframe, an internal REST API, a
proprietary SaaS — reaches COA through an **Athena Query Federation connector**: a Lambda
you deploy in your own account and register as an Athena data catalog. COA then queries it
through Athena, the same federated path a JDBC source uses.

Because a connector supplies its own metadata, you declare what COA would otherwise read
from a database's information schema:

- **Column descriptions** are the Arrow schema's per-column comments.
- **Primary and foreign keys** travel inside those same comments, as `@pk` and
  `@fk(parent_table.parent_column)` tags that COA parses out and strips.

Two COA roles **invoke** a connector and both must be granted: the **serve** role runs queries,
and the **discovery** role runs `DESCRIBE` — which is the only way the key tags are read.
Grant serve alone and the connector answers queries correctly while no declared key is
ever found.

A connector is also **bound to the namespace that uses it** by a `{prefix}:namespace` tag on its
Lambda — the same tag that binds a credential secret or a Glue database. That tag is read with
`lambda:ListTags` by three roles: the **sources-API** role at create, and the **discovery** and
**federation-provisioner** roles on every scan (not serve, which gates on the stored `queryable`
flag). A same-account connector needs no resource policy for this; a cross-account one must grant
`lambda:ListTags` to those three roles. See
[Bind the connector to your namespace](custom-connector-sources.md#bind-the-connector-to-your-namespace).

**If you are writing one, start from `connectors/README.md` in your COA checkout** — that guide is
not published on this site. It holds a reference connector to copy, a Java toolkit that handles the
comment placement and tag encoding for you, and a CDK construct that emits the `coa:connector` tag,
spill prefix and invoke/spill resource policies. The construct does **not** emit the per-namespace
`{prefix}:namespace` binding tag or its `lambda:ListTags` grant — those are per source and added at
onboarding, not at deploy — so follow the binding section above for them.
[Custom Connector Sources](custom-connector-sources.md) is the contract that guide builds against.

### Databricks SQL Warehouse

Databricks has a source sub-type of its own, `DATABRICKS_SQL_WAREHOUSE`, and **nothing to
deploy**: COA operates the connector, and onboarding is a form plus one IAM role. One source
exposes one Unity Catalog schema. See
[Databricks SQL Warehouse Sources](databricks-sources.md) for the Unity Catalog grants, both
IAM policies, the authentication modes, and the cost and governance disclosures this route
requires. That is the route to use.

The same connector can also be **deployed and operated by you** and registered as a
`CUSTOM_CONNECTOR` source — the shape earlier releases shipped. It remains supported and is not
being withdrawn, but a self-operated connector is now bound to the namespace that uses it, like any
other custom connector: tag its Lambda `{prefix}:namespace=<namespace id>`, and for a cross-account
connector also grant `lambda:ListTags` to the sources-API, discovery and federation roles. An
untagged connector is refused at source create and set non-queryable at its next scan, so if you
already run one, tag it before upgrading and run the one-off migration
(`scripts/bind_custom_connectors.py`) for any existing sources — see
[Bind the connector to your namespace](custom-connector-sources.md#bind-the-connector-to-your-namespace).
Its runbook is `connectors/databricks/README.md` in your COA checkout, not a page on this site: it
covers deployment, creating the credential secret, the Unity Catalog grants, registering the source,
and the alarms the stack creates. Four things to know before you plan around that route:

- **One deployment serves one warehouse**, exposing one Unity Catalog catalog and either one
  pinned schema or every schema in that catalog. A second warehouse needs a second deployment.
- **Declared primary and foreign keys come across automatically**, read from Unity Catalog's
  `information_schema`, so relationships in the ontology come from what your data engineers
  declared rather than from inference. Two limits: a table that declares no constraints
  contributes no keys, and a foreign key whose parent table lies outside the exposed schema is
  dropped. You encode nothing yourself — the connector handles the
  [key-passing format](custom-connector-sources.md#declaring-keys-and-nullability-in-column-comments)
  custom connectors use, and removes any such tag already present in a Unity Catalog column
  comment so it cannot assert a key the warehouse never declared.
- **Aggregations are computed in Athena, not in the warehouse.** Athena federation pushes
  predicates and `LIMIT` down into the warehouse, but never aggregation, so `COUNT`, `SUM` and
  `GROUP BY` read every row matching the predicate. To keep that from becoming an unexplained
  timeout, the connector **fails** any query whose table exceeds a row ceiling — two million
  rows by default, set with `DATABRICKS_MAX_ROWS_PER_TABLE` — with an error naming the table
  and the ceiling. It does not silently return partial results. Narrow the predicate, or raise
  the ceiling together with the connector's memory and timeout.
- **Authentication is a personal access token or OAuth machine-to-machine**, chosen by the
  shape of the Secrets Manager secret you point it at: `{"token": …}` for a token,
  `{"client_id": …, "client_secret": …}` for OAuth. A secret carrying both is rejected.

The last three of those are properties of reaching a warehouse through Athena federation at all,
so they hold for the `DATABRICKS_SQL_WAREHOUSE` sub-type too — including the cost consequence,
which [Databricks SQL Warehouse Sources](databricks-sources.md#cost-you-should-know-before-the-bill)
states in full. What differs between the two routes is who deploys and pays for the connector,
and how the credential is reached: the managed sub-type reads it through a role you own rather
than granting the connector a direct read.

### Direct SQL vs Athena federated

For JDBC sources, the serve layer picks the query path automatically — you don't
configure it:

- **Direct SQL** — a **single-source** query runs straight against the database over
  its native driver (PostgreSQL/Redshift via asyncpg, MySQL via aiomysql, SQL Server
  via python-tds). This is the low-latency path (roughly 20–50 ms vs ~500–800 ms for
  federation) and is used whenever every table in the query belongs to one direct-SQL
  capable source. The source's `queryEngine` is set to `JDBC` at onboarding for these
  engines.
- **Athena federated** — **cross-source** queries (joining tables from more than one
  source) run through the Athena federated catalog provisioned at onboarding. This is
  always the fallback, so a query that can't take the direct path still resolves.

On the federated path each table is rewritten to its full `catalog.schema.table` name,
since Athena's query context can name only one source at a time. The one case this
can't cover is two sources in the same namespace exposing a table with the **same
name**: a bare reference to it is genuinely ambiguous, so the query fails with an
explicit error instead of guessing. Re-induce the namespace to resolve it — the
regenerated mappings schema-qualify any name two sources share. Namespaces without
such a collision need no re-induction.

On the **direct-SQL** path a bare (schema-less) table name is scoped before the
query runs. It is qualified to the source's onboarded schema when the source has
exactly one, so a query that names a table without a schema still resolves. When
the source has **several** onboarded schemas (for example `schemaFilter:
"public|analytics"`), a bare name is **refused** rather than resolved through the
database's `search_path` or default schema, so those queries must be
schema-qualified (`analytics.orders`); a source with **no** onboarded schema
refuses bare names too. This keeps a bare name from resolving to a schema the
source never onboarded, or to the engine's system catalog. MySQL sources are
exempt — their connection pins the active database, which already scopes the name.

Both paths are read-only and go through the same SQL firewall. `queryEngine` is a
system-set, read-only field — there is no API or configuration knob for it.

!!! note "Oracle and Snowflake are federation-only"
    Oracle and Snowflake have no direct-SQL driver on the serve path, so every
    query against them — single-source or cross-source — runs through the Athena
    federated catalog. Their `queryEngine` is always `ATHENA` (never `JDBC`), which
    means they always require the federated catalog provisioned at onboarding and
    do not benefit from the low-latency direct-SQL path.

!!! warning "Federated tables need plain ASCII identifiers to be queryable"
    Athena federation can only address a table or column whose name is a run of
    ASCII letters, digits, and underscores (`A-Z`, `a-z`, `0-9`, `_`). A name
    carrying anything else (a non-ASCII identifier such as a Japanese table
    name, punctuation such as `#`, `-`, or `$`, or a space) is still discovered,
    catalogued, and reviewable, but every federated query that references it
    fails, even when the name is double-quoted. This affects federated sources:
    Oracle, Snowflake, and any other JDBC engine whose `queryEngine` is
    `ATHENA`. A direct-SQL engine (PostgreSQL, Redshift, MySQL, SQL Server) is
    unaffected on its direct single-source path, where its own driver quotes
    identifiers. A cross-source or ambiguous query still routes through Athena
    federation, so the same limitation applies there.

    The console flags such tables: the source's table list shows a **Not
    queryable** badge, and the table-detail page explains which name or columns
    are the problem. To make the data queryable, expose it to the federated
    connector under an ASCII-only alias (for example a database view) and
    re-scan.

## Registering a JDBC Data Source

### Prerequisites

1. **Credentials in Secrets Manager** — Create a secret with `username` and `password` keys, **tagged with the namespace(s) allowed to use it**:

```bash
aws secretsmanager create-secret \
  --name "coa/jdbc/my-postgres" \
  --secret-string '{"username":"readonly_user","password":"s3cur3!"}' \
  --tags Key=coa:namespace,Value=<namespaceId>
```

!!! warning "The `<prefix>:namespace` tag is required for in-account secrets"
    A credential secret **in the deployment account** must carry a
    `<prefix>:namespace` tag listing the namespace you register the source under.
    Registration reads the tag (via `DescribeSecret`) and rejects a secret that is
    untagged, malformed, or does not list that namespace with a `400`; the
    platform's discovery/serve roles are IAM-restricted to secrets carrying the
    tag.

    **Tag key** — `<prefix>` is the deployment's `resource_prefix` (default
    `coa`), so a deployment named `scl` looks for `scl:namespace`. Two deployments
    sharing one AWS account therefore bind independently: tagging a secret for
    `coa` does not expose it to the `scl` deployment. Check your deployment's
    prefix if you are unsure which key to use.

    **Tag value — one or more namespaces** — the value is a list of namespace
    UUIDs **separated by a single space**, so one credential can serve several
    namespaces (a shared read-only reporting login, say) without duplicating the
    secret:

    ```bash
    aws secretsmanager tag-resource --secret-id <arn> \
      --tags Key=coa:namespace,Value="<namespaceId-1> <namespaceId-2>"
    ```

    One credential shared this way reads for every namespace it is tagged for.
    The SQL firewall's per-request table and column checks are then what keep
    each namespace to its own schemas, since the database sees one login for all
    of them.

    The format is validated strictly — every entry must be a namespace UUID, in
    exactly that spacing (no leading/trailing whitespace, no tabs, no doubled
    spaces). A value the API cannot parse is rejected at registration rather than
    accepted and then silently failing every read, since the IAM conditions that
    enforce the same binding match entries on those space boundaries. Secrets
    Manager caps a tag value at 256 characters, so one secret binds at most 6
    namespaces.

    To add or remove a namespace, re-tag the secret with the new list and rescan
    the affected sources (the serve-side grant is refreshed on rescan).

    **What removing a namespace from the tag does — and does not — stop.**
    Removing a namespace from the tag does **not**, on its own, immediately stop
    every query that namespace can run through a source using the secret; a
    shared or re-bound secret can keep an existing IAM grant alive. What happens:

    - **Direct-JDBC queries** are refused as soon as the removal takes effect: the
      serve runtime re-checks the `<prefix>:namespace` binding (via
      `DescribeSecret`) before reading the secret, on every new runtime session at
      once and, in a session that had already connected, within the connection
      cache lifetime (`SERVE_JDBC_CONN_CACHE_TTL_S`, default 300s).
      `SERVE_JDBC_CONN_CACHE_TTL_S` is an environment variable read by the serve
      runtime that neither the CDK nor the Terraform stack sets (the serve
      AgentCore runtime is at its environment-variable limit), so the 300s default
      applies unless it is added by hand.
    - **The Athena federation route** to that source stops once the source is
      **rescanned**: a scan refused by the binding check marks the source
      `queryable=false`, which both serve routes consult. Until that rescan, the
      removed namespace can still reach the source on the Athena route.
    - **To stop all of a namespace's queries at once, delete its sources that use
      the secret.** A delete takes effect immediately — the SQL routes refuse a
      source whose row is `DELETING` or `DELETE_FAILED`, so it stops answering
      before the row is finally removed. If the namespace's ontology maps tables
      of such a source, every accept in the namespace then fails until the
      classes mapped from them are deleted in the Ontology designer or the
      induced ontology is deleted (see "The ontology keeps the source's
      mappings" under [What Gets Removed](#what-gets-removed)).

    The tag is checked again on **every scan**, against the secret ARN stored on
    the source. Re-tagging a secret therefore does not silently take effect on
    sources already registered against it: a namespace removed from the list has
    its sources fail their next scan with a message naming the tag. That is what
    makes the binding hold for sources registered before this requirement existed.

    **Existing sources:** credential secrets created before this requirement are
    untagged and will fail discovery/query until they list their namespace. Use the
    migration script rather than tagging by hand — it resolves each secret's
    namespaces from the sources table, **appends** to any existing list rather than
    replacing it, and refuses the two cases it cannot safely write:

    ```bash
    # Report only (read-only). Exits non-zero if anything needs a human.
    scripts/tag_credential_secrets.py --table <prefix>-<env>-sources --region <region>

    # Apply. Add --tag-prefix <prefix> when the deployment is not the default.
    scripts/tag_credential_secrets.py --table <prefix>-<env>-sources --region <region> --apply
    ```

    Run it **before** deploying, so no source scans in the window between the
    deploy and the tagging. It is single-writer: appending is a read-modify-write
    on one tag value, so run it once, from one place. A secret whose existing tag
    does not parse is never overwritten (replacing it could revoke a namespace that
    works today), and a union that would exceed the 6-namespace cap is reported
    rather than truncated.

    This applies only to secrets in the deployment account. A **cross-account**
    credential secret lives in the customer's account (which the deployment does
    not tag); it is authorized by the secret's own resource policy instead — see
    [Cross-Account Data Sources](cross-account-sources.md).

!!! warning "One secret per database server"
    Within a namespace, a credential secret is bound to the first database server
    a source uses it for: that source's `host`, `port` and `engine`.

    - **Same server, any number of sources.** Further sources on the same host,
      port and engine can use the secret, for example with another
      `databaseName` or schema filter.
    - **Another server is refused.** Creating a source that uses the secret with
      a different host, port or engine returns `400`. So does adding the secret to
      an existing source that has none. The error names the source the secret is
      bound to.
    - **The binding outlives the source.** Deleting that source does not free
      the secret for another server. To register a primary and a read replica, or
      several servers, store each server's credentials in their own secret.
      Deleting the namespace removes its bindings.
    - **Spellings of one secret count as one.** The full ARN, the ARN without its
      six-character suffix, and a replica of the secret in another Region are
      treated as the same secret.

    Sources registered before this rule keep working and stay editable. Each one
    binds its secret to its own server when it is deleted, or when an update
    clears its secret. A source that stores a secret but no host binds it when an
    update first gives it a host.

    If the service cannot read or record the namespace's bindings, the create,
    update or delete returns `503` and the source is not created, changed or
    deleted. Retry the request. A namespace with too many sources for the check
    to read in full returns `500` instead, and the same request is refused again.

2. **Network access** — The source database must be reachable from the COA VPC. The connector security group needs inbound access on your database port:

| Engine | Default Port |
|--------|-------------|
| PostgreSQL | 5432 |
| Redshift | 5439 |
| MySQL | 3306 |
| SQL Server | 1433 |
| Oracle | 1521 |
| Snowflake | 443 (HTTPS) |

!!! note "Snowflake is a SaaS endpoint, not a private database"
    Snowflake is reached over the public internet on **port 443**, not on a
    private VPC/RDS endpoint like the other engines. The connector security group
    therefore allows egress on 443 (Snowflake wire protocol) **and port 80**, which
    `snowflake-connector-python` uses for OCSP certificate-revocation checks — OCSP
    is an HTTP-only protocol with no HTTPS variant, and the responses are
    cryptographically signed. Both rules are egress-only. Deployments that onboard
    no Snowflake source can drop the port-80 rule with the
    `connector_ocsp_egress=false` CDK context key, and all connector egress can be
    narrowed from `0.0.0.0/0` to fixed CIDRs with `connector_egress_cidrs`. See the
    internal egress-controls reference for details.

3. **Database user permissions** — The credential user needs `SELECT` on `information_schema` (or equivalent catalog views) for schema discovery.

    Register a dedicated read-only role, limited to the schemas you register the
    source under. Every caller of the namespace shares this one credential, so
    the database grants it the union of what they may read. Per-caller
    `tableAllowlist` and `columnDenylist` restrictions are enforced only by the
    SQL firewall, not by the database. Granting the role no more than the
    registered schemas keeps a firewall gap from reaching anything else.

!!! warning "System catalogs stay readable — the serve path refuses them"
    On **PostgreSQL and Redshift** the system catalog (`pg_catalog`,
    `information_schema`, and Redshift's `svv_`/`stl_`/`stv_`/`svl_` system views)
    stays readable by any login **whatever schema grants it holds** — revoking
    `SELECT` on a catalog relation does not hide object names there, so a login
    scoped to its onboarded schemas can still enumerate every table and column name
    through the catalog. Grant the read-only login **only the schemas you register**
    (the primary control), and treat the catalog as readable regardless.

    As a backstop for the catalog the database keeps readable, the serve path
    refuses — for a direct-JDBC source — these references to the source engine's
    system catalog:

    - a **schema-qualified** reference whose qualifier is a system schema
      (`pg_catalog.pg_tables`, `sys.objects`, `information_schema.tables`) on
      PostgreSQL, Redshift, MySQL or SQL Server;
    - a **bare** system relation that PostgreSQL/Redshift resolve through the
      default `search_path` (`pg_class`, `svv_tables`, `stl_query`,
      `sys_query_history`);
    - a **catalog-introspection function** that reads the catalog by name rather
      than as a table reference — PostgreSQL/Redshift `pg_get_viewdef`,
      `to_regclass`, `has_table_privilege`; SQL Server `OBJECT_DEFINITION`,
      `OBJECT_ID`.

    The database grants remain the primary control. On SQL Server the catalog
    already hides rows for objects the login has no permission on, and any other
    catalog-access form a query might construct is bounded by the read-only
    login's privileges, not by this backstop. The onboarded schemas themselves are
    unaffected, **except** that on PostgreSQL/Redshift a bare reference to an
    onboarded table whose name starts with `pg_` (or, on Redshift,
    `svv_`/`stl_`/`stv_`/`svl_`/`sys_`) is refused as well — qualify it with its
    schema (`<schema>.pg_orders`).

!!! tip "Cross-account databases"
    If the database, its credential secret, or its VPC live in a different
    account, see [Cross-Account Data Sources](cross-account-sources.md) for
    secret sharing, cross-account roles, and network setup.

### Register via API

Create via `POST /namespaces/{namespaceId}/sources` with `sourceType: "DATABASE"`
and a `databaseSource.jdbcConfiguration` body — see **CreateSource** in the
[API Reference](#/api-reference) for the full request schema and response.
Create calls are retry-safe with an optional `clientToken` — see [Retrying Creates Safely](namespaces.md#retrying-creates-safely).

### Register via Web UI

1. Navigate to **Sources** within your namespace
2. Click **Connect source**
3. Select **JDBC Database**
4. Fill in connection details (host, port, database, engine)
5. Provide the Secrets Manager ARN for credentials
6. Optionally configure schema/table filters
7. Click **Connect**

### JDBC Configuration Fields

| Field | Required | Description |
|-------|----------|-------------|
| `engine` | Yes | `POSTGRESQL`, `REDSHIFT`, `MYSQL`, `SQLSERVER`, `ORACLE`, `SNOWFLAKE`. **Set at creation only** |
| `host` | Yes | Database hostname (RFC 1123, max 253 chars). For Snowflake, the account host `<account>.snowflakecomputing.com`. **Set at creation only** |
| `port` | Yes | Port number (1–65535). Snowflake uses `443`. **Set at creation only** |
| `databaseName` | Yes | Target database (alphanumeric + `_` `-`, max 128 chars) |
| `credentialSecretArn` | Yes | Secrets Manager secret ARN with `username`/`password`. In-account secrets must carry a `<prefix>:namespace` tag listing this namespace — space-separate the UUIDs to share one secret across namespaces (see the credentials prerequisite above). Within a namespace, a secret can be used only for the server it was first registered for (see [One secret per database server](#prerequisites)) **Set at creation only** |
| `crossAccountRoleArn` | No | IAM role to assume for cross-account secret access. The web app's **Connect Source** form requires the role name to contain `{prefix}-datasource-access-` as a convention. The role's trust policy **must** condition on the namespace's `sts:ExternalId` — see [Cross-Account Data Sources](cross-account-sources.md) |
| `schemaFilter` | No | Glob filter — only schemas matching it are discovered; see [Filter syntax](#filter-syntax) |
| `schemaExcludeFilter` | No | Glob filter — schemas matching it are excluded, in addition to the engine's system schemas (always excluded) |
| `tableFilter` | No | Glob filter — only tables matching it are discovered |
| `tableExcludeFilter` | No | Glob filter — tables matching it are excluded (after the include filter) |
| `warehouse` | Snowflake only | Virtual warehouse used to run `INFORMATION_SCHEMA` discovery queries and required by federation. **Required for Snowflake** — omitting it fails the scan (`SCAN_FAILED`) at federation time |
| `role` | No (Snowflake only) | Optional Snowflake RBAC role name for the discovery session — a Snowflake construct, **not** an AWS IAM role. Honored during discovery only; federation runs as the secret user's `DEFAULT_ROLE`, so grant that role least-privilege read access |
| `metadataEnrichmentEnabled` | No | `true` (default) or `false` — skip AI enrichment |

#### Filter syntax

Schema and table filters are **shell globs, not regular expressions**. Each
filter is one or more globs separated by `|` or `,`, and each glob must match
the **whole** name:

| Glob | Matches |
|------|---------|
| `*` | any characters |
| `?` | exactly one character |
| `[abc]` | one of `a`, `b`, `c` |

For example `public|analytics` keeps those two schemas, `sales_*` every schema
starting with `sales_`, and `constructor*,results` two families of tables. A
regex such as `^target_schema$` or `target_.*` matches nothing — write
`target_schema` or `target_*`. When a filter looks like a regex and matches
nothing, the scan error (for an include filter) or a warning on the scan (for an
exclude filter) says so and suggests the glob. The warning is the
`filterWarnings` list on the scan job (`GET
/namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}`), also shown on the
source page; it is absent when there is nothing to report, and a filter written
as a glob that simply matches nothing never produces one.

The engine's system schemas (`pg_catalog`, `information_schema`, `mysql`,
`sys`, … depending on the engine) are always excluded; `schemaExcludeFilter`
adds to them. The one filter that is not a glob is a Glue Data Catalog source's
`tableFilter`, which is passed to Glue as its native expression syntax.

!!! warning "`engine`, `host`, `port` and `credentialSecretArn` cannot be changed after creation"
    Updating a source's `jdbcConfiguration` (`PUT .../sources/{sourceId}/metadata`)
    rejects a change to any of these four with a `400`. Together they decide which
    server the platform hands this source's database credentials to, and the
    credential secret is bound to the **namespace**, not to whoever edits the
    source — so anyone with `manageSource` could otherwise redirect a source a
    colleague registered at a host of their own and receive that namespace's
    database credentials. The namespace binding does not catch this on its own: the
    secret is unchanged, only the destination moved.

    They are rejected rather than re-provisioned because the discovered tables,
    their approved metadata and the induced ontology all describe the database at
    the current host, and the update re-discovers none of them. To point at a
    different server, delete the source and create it again **with a different
    secret**: the old secret stays bound to the old server after the delete (see
    "One secret per database server" above). To use a different secret on the
    same server, delete and re-create with the new secret.

    Resending an unchanged value is fine, so you can `PUT` the whole configuration
    back to edit a filter. Everything else in the blob — the four `*Filter` fields,
    `warehouse`, `role`, `databaseName` — stays editable.

!!! warning "Snowflake requires a warehouse and relies on the user's DEFAULT_ROLE"
    Snowflake cannot execute queries without an active warehouse, and the managed
    Glue federated connector enforces this at connection-creation time — so
    `warehouse` is mandatory for Snowflake sources. The Glue connector also rejects
    a per-connection `role`, so federation always runs as the credential user's
    Snowflake `DEFAULT_ROLE`. Create that user with
    `DEFAULT_ROLE = <least-privilege read-only role>` so both discovery and
    federated queries stay scoped.

### Input Validation

Host, port, and database name are validated to prevent JDBC parameter injection:

- **host** — conventional DNS hostname (alphanumeric + `.` `-`) or IPv4
  address, max 253 chars. For Snowflake only, the account identifier in the
  first hostname label may also contain internal `_` characters (for example,
  `my_account.snowflakecomputing.com`); suffix labels keep the conventional DNS
  rules
- **port** — integer 1–65535
- **database** — alphanumeric + `_` `-`, max 128 chars

## Registering a Glue Data Catalog Source

### Prerequisites

- The Glue database must exist in the same or a cross-account Data Catalog
- The COA deployment role needs `glue:GetDatabase`, `glue:GetTables`, `glue:GetTable` permissions
- **The database must be registered to your namespace with the `{prefix}:namespace` tag** (same-account catalogs only — see below)
- **To evaluate its metrics, a database outside this environment's `{prefix}_{env}_*` must be listed in `metric_api_glue_databases`** (`SCL_METRIC_API_GLUE_DATABASES`, passed on every deploy; see [Deployment shapes](deploying.md#deployment-shapes)). The metric API may read only this environment's own databases and the ones that setting lists; EvaluateMetrics over any other database is refused with `source_access_denied`.
- **To evaluate metrics over a table Lake Formation governs, the metric API's role needs a Lake Formation `SELECT` and `DESCRIBE` grant on it.** Without one, EvaluateMetrics is refused with `source_access_denied`, and the metric API logs `metric_evaluate_source_access_denied` with the object Lake Formation named (or `unknown`) and the grant it needs. When it is the role's IAM that refuses `lakeformation:GetDataAccess`, the log says so instead: the metric stack allows that action on every resource, so a policy or permissions boundary is denying it. `metric_api_glue_databases` fixes none of these refusals.
- **To evaluate metrics over a table Lake Formation doesn't govern, its S3 bucket must be this environment's (`{prefix}-{env}-*`) or be listed in `metric_api_data_buckets`** (`SCL_METRIC_API_DATA_BUCKETS`, passed on every deploy; see [Deployment shapes](deploying.md#deployment-shapes)). The metric API reads such a table's data from S3 directly, and a read of any other bucket is denied; EvaluateMetrics then answers `engine_error`.

#### Registering a database to a namespace

A namespace may only catalog a Glue database whose owner has opted in. Ownership
cannot be inferred — every namespace's discovery connector shares one deployment
role, so any database in the deployment account is technically readable by it.
The tag is what says which namespace is allowed to.

The tag key follows the resource prefix you set at deploy time, so it is
`<your-prefix>:namespace` — `coa:namespace` on a default deployment. The examples
below use the default; substitute your own prefix. The same key and value format
bind a JDBC source's credential secret and a document source bucket, so a namespace
is declared the same way on all three.

```bash
aws glue tag-resource \
  --resource-arn arn:aws:glue:us-east-1:111122223333:database/sales \
  --tags-to-add '{"coa:namespace":"<namespaceId>"}'
```

| Tag value | Effect |
|-----------|--------|
| `<namespaceId>` | Only that namespace may catalog the database |
| `<nsA> <nsB>` | **Space**-separated list; each listed namespace may catalog it |
| `ALL` | Every namespace in the deployment may catalog it (case-insensitive) |

!!! note "Why a space, and why `ALL` rather than `*`"
    Glue validates tag values against `[\p{L}\p{Z}\p{N}_.:/=+\-@]*`, which excludes
    both `,` and `*` — `aws glue tag-resource` rejects them with
    `InvalidInputException`. A single space is the canonical separator, and it is also
    what the IAM entry-boundary conditions that enforce this binding match on, so a
    comma form is rejected rather than tolerated. `ALL` is the share-with-everyone
    sentinel; namespace ids are UUIDs, so it can never collide with one.

    The same `{prefix}:namespace` key and space-separated value bind a JDBC source's
    **credential secret** to its namespaces.

Creating a source against an untagged or differently-tagged database returns
**403** naming the tag to add. The tag is also re-checked at every scan, so
removing it stops future scans (already-discovered metadata is unaffected).

Two cases need no tag:

- **Cross-account databases** reached via `crossAccountRoleArn` — the role's trust
  policy is already the authorization, and the tags are the other account's to set.
- **Managed federated catalogs** that COA provisioned for a JDBC source
  (`{prefix}ds_*`). These are owned by the namespace whose source created them and
  cannot be named as another namespace's Glue source at all; a tag does not
  override that.

!!! tip "Cross-account catalogs"
    For a Glue catalog in a different account — or a Lake Formation–governed
    catalog — see [Cross-Account Data Sources](cross-account-sources.md) for the
    required resource policies and Lake Formation grants.

### Register via API

Create via `POST /namespaces/{namespaceId}/sources` with `sourceType: "DATABASE"`
and a `databaseSource.glueConfiguration` body — see **CreateSource** in the
[API Reference](#/api-reference) for the full request schema and response.
Create calls are retry-safe with an optional `clientToken` — see [Retrying Creates Safely](namespaces.md#retrying-creates-safely).

### Glue Configuration Fields

| Field | Required | Description |
|-------|----------|-------------|
| `catalogId` | **Yes** | Glue Data Catalog ID: a 12-digit AWS account ID (root catalog), or `account:catalogName` for nested/federated/cross-account catalogs. Pattern-validated (`^\d{12}(:[a-zA-Z0-9_/-]+)?$`), 12–256 chars |
| `region` | **Yes** | AWS region the catalog/database lives in |
| `databaseName` | Yes | Glue database name |
| `tableFilter` | No | Glue expression (a regular expression, e.g. `orders.*`) passed to Glue `GetTables` — only tables matching it are discovered |
| `tableExcludeFilter` | No | Glob filter — tables matching it are excluded; see [Filter syntax](#filter-syntax) |
| `crossAccountRoleArn` | No | IAM role ARN the discovery connector assumes to read catalog metadata in a different account. The web app's **Connect Source** form requires the role name to contain `{prefix}-datasource-access-` as a convention. The role's trust policy **must** condition on the namespace's `sts:ExternalId` — see [Cross-Account Data Sources](cross-account-sources.md) |
| `externalId` | No | **Deprecated — ignored.** The ExternalId is derived server-side from the namespace and cannot be set through the API; a value supplied here is discarded. Read the value to pin in your trust policy from `datasourceExternalId` on `GET /namespaces/{namespaceId}`. See [Cross-Account Data Sources](cross-account-sources.md) |
| `athenaDataCatalogName` | No | Explicit Athena catalog name (overrides auto-resolution) |

!!! warning "`catalogId` and `databaseName` are fixed at creation"
    An update that changes either returns **400**. They are what the namespace was
    authorized against, and the discovered tables, their approved metadata and the
    induced ontology all describe them — so a repoint would leave every one of
    those describing something the source no longer points at. Delete the source
    and create it again against the new target. Echoing the stored values back is
    allowed, so other fields in the blob stay editable.

## Registering an RDF/SPARQL Graph Source

A graph source (`RDF_SPARQL`) connects an RDF store whose instance data already
lives as triples. Questions about it are answered by NL→SPARQL run directly
against the store's endpoint — no Athena catalog, no VKG, no SQL.

For what a deployment provisions for graph sources, see [Graph sources](deploying.md#graph-sources).

A graph source is **bring your own ontology**. There is nothing to discover,
enrich or review: registration only verifies that the endpoint is reachable, and
the classes come from an ontology you upload separately that names this source.

```mermaid
flowchart LR
    A[Register Source] --> B[Reachability Verify]
    B --> C[Approved Source]
    D[Upload Ontology<br/>naming the source] --> E[Graph-bound Classes]
    C --> F[NL→SPARQL]
    E --> F

    style A fill:#1f77b4,color:#fff
    style F fill:#2ca02c,color:#fff
```

### Prerequisites

- **An Amazon Neptune cluster in the deployment's AWS account and region.** A cluster
  in another region or account is refused when the source is verified, before any request is sent
  to it. Neptune is the only engine today.
- **IAM database authentication enabled on the cluster.** Verify refuses a cluster
  without it.
- **A grant that reaches the source.** A caller whose grant declares a
  `tableAllowlist` reads the graph source only if the list names the source's id
  (`sourceId`); an empty list reads no graph source. A grant without a
  `tableAllowlist` is not restricted. A grant's `columnDenylist` can also deny
  predicates of a graph source; see [Denying predicates of a graph source](#denying-predicates-of-a-graph-source).
  See [Role & Permission Management](role-permission-management.md).
- **A network path from the COA VPC to the cluster on port 8182** — the same VPC,
  peering, or a transit gateway, with the cluster's security group allowing ingress
  on 8182. Only port 8182 is accepted. See [Cross-Network Connectivity](cross-network-connectivity.md).
- **One namespace per cluster.** Verify claims the cluster for the namespace that
  registers it; another namespace's source on the same cluster (by any of its
  writer, reader or custom endpoints) is refused.
- **Not the platform's own Neptune cluster.** It holds every namespace's ontology,
  and its default graph is their union, so a source pointing at it is refused at
  verify time.

There are no IAM roles or policies to create on your side. Requests are SigV4-signed
with COA's own roles, which are granted `neptune-db:GetEngineStatus` (verify) and
`neptune-db:ReadDataViaQuery` (serve) on this deployment's own clusters and on the
clusters listed by cluster resource id (`cluster-...`) in the
`graph_source_neptune_clusters` deploy context (`SCL_GRAPH_SOURCE_NEPTUNE_CLUSTERS`).
A cluster this deployment did not create must be listed there, then redeployed.
The first namespace whose source on a cluster passes verify claims that cluster.
Every generated query passes the read-only SPARQL firewall before it runs.

### Denying predicates of a graph source

A grant's `columnDenylist` stops a caller from reading some predicates of a graph
source, the way it stops a SQL caller from reading some columns:

```json
"columnDenylist": {
  "src-1a2b3c": ["https://example.com/ontology#ssn", "https://example.com/ontology#salary"]
}
```

- **Key the entry by the source's id** (`sourceId`), not its name. An entry for a
  graph source keyed by its name, or by `*`, is refused rather than ignored: the
  source answers nothing for that caller until the entry is keyed by its id.
- **List full predicate IRIs** (`http://`, `https://` or `urn:`), exactly as the
  ontology spells them. A prefixed name such as `ex:ssn`, or any other value, can't
  be matched to a predicate, so the source answers nothing for that caller.
- **The schema the model sees leaves the denied predicates out**, and a generated
  query that names one is refused, wherever it names it.
- **A query that could read a predicate it doesn't name is refused too** while any
  predicate is denied: a variable in the predicate position (`?s ?p ?o`) or a
  negated property set (`!ex:name`).

A grant without a `columnDenylist` entry for the source is not restricted by it.

### Register via API

Create via `POST /namespaces/{namespaceId}/sources` with `sourceType: "DATABASE"`
and a `databaseSource.sparqlConfiguration` body — providing `sparqlConfiguration`
selects the `RDF_SPARQL` sub-type. See **CreateSource** in the
[API Reference](#/api-reference) for the full request schema and response.

```json
{
  "sourceType": "DATABASE",
  "databaseSource": {
    "name": "orders-knowledge-graph",
    "sparqlConfiguration": {
      "dataEndpoint": "orders-kg.cluster-abc123.us-east-1.neptune.amazonaws.com",
      "dataNamedGraph": "https://example.com/graphs/orders-kg"
    }
  }
}
```

### Register via Web UI

1. Navigate to **Sources** within your namespace
2. Click **Connect source**
3. Select **Graph database (SPARQL)**
4. Enter a name, the SPARQL endpoint, and optionally the region and port. Enter the
   named graph too if graph metrics should be answered from this source: they are
   evaluated only on a source that names one
5. If splits, filters or measures need property constraints, enter **Predicate
   policy** as a JSON object keyed by a predicate IRI. For example,
   `{"https://example.com/schema/dma":{"functional":true}}` declares that a
   housemate has at most one DMA value. Enter only constraints the source
   actually guarantees; COA does not infer them. Members and counts do not need
   these declarations
6. Click **Connect source** — the source is verified in the background

### SPARQL Configuration Fields

| Field | Required | Description |
|-------|----------|-------------|
| `dataEndpoint` | **Yes** | SPARQL endpoint for the instance data: a Neptune cluster, reader or custom endpoint (`db.cluster-x.us-east-1.neptune.amazonaws.com`, `db.cluster-ro-x…`, `db.cluster-custom-x…`) of a cluster in this account and region, as a bare host or an `https://` URL with an optional path. Instance endpoints and IP addresses are refused. 1–512 chars |
| `store` | No | SPARQL engine. Only `neptune`, the default |
| `region` | No | AWS region used for SigV4 signing. Defaults to the deployment region |
| `port` | No | Endpoint port. Must be `8182`, the default |
| `dataNamedGraph` | No (graph metrics need it) | Absolute `http(s)` IRI of the named graph holding the data. When set, every generated query is confined to that graph. Graph metrics are answered only from a source that names one, outside COA's own catalog graphs; without one, Tier-2 NL→SPARQL queries the store's default graph and graph metrics are refused |
| `authMode` | No | Authentication mode. Only `sigv4`, the default |
| `credentialSecretArn` | No | Reserved for future non-SigV4 modes. **Rejected** for `neptune` |
| `predicatePolicy` | No | Trusted declarations keyed by predicate IRI. Each declaration may contain boolean `functional`, `inverseFunctional` or `iriValued`, and a `datatypes` list of absolute datatype IRIs. A date field's `datatypes` names `xsd:date` or `xsd:dateTime`, not both: a stored dateTime never equals a date, so graph metrics refuse such a policy with `bad_definition`, naming the field, predicate and source (use `xsd:dateTime` if values carry a time). Enter this JSON object in the Web UI's **Predicate policy** field |
| `allowedPredicates` | No (removed) | No longer used: graph sources have no predicate allowlist, and a graph metric may read any predicate of the source's named graph (each a fixed absolute IRI). A configuration that sends the field, or a source stored with it, is accepted; the list is ignored and never written back. **Breaking change:** a source owner who relied on the list to keep graph metrics off some predicates must restrict callers through their grants instead (see [Denying predicates of a graph source](#denying-predicates-of-a-graph-source): any denied predicate keeps that caller from graph metrics on the source) |

### Update predicate policy after connecting

Use `PUT /namespaces/{namespaceId}/sources/{sourceId}/metadata` with the
`manageSource` grant. The generated `UpdateSourceMetadata` clients accept
`sparqlConfiguration` in the same shape as registration. Supply the current full
configuration with the desired `predicatePolicy`:

```json
{
  "sparqlConfiguration": {
    "store": "neptune",
    "dataEndpoint": "db.cluster-x.us-east-1.neptune.amazonaws.com",
    "region": "us-east-1",
    "authMode": "sigv4",
    "dataNamedGraph": "https://example.com/data",
    "predicatePolicy": {
      "https://example.com/schema/dma": {"functional": true}
    }
  }
}
```

The endpoint, region, port, authentication and named graph must remain unchanged.
Changing those connection facts requires a new source. Policy updates use the
registration validation: policy keys must be absolute predicate IRIs,
declaration flags must be booleans, and datatype IRIs must be absolute.

A changed policy returns `200` with status `REGISTERED`, pauses queries and
enqueues reachability re-verification. Queries resume after the source becomes
`APPROVED` and queryable. An unchanged policy does not enqueue another verify.
Edits during a verify return `409`. If enqueueing fails, the previous policy and availability are restored.

### Verification

A graph source has no scan. Creating it writes the record as `REGISTERED` and
not queryable, then a verify calls Neptune's `GetEngineStatus` on the endpoint:

| Result | Status | `queryable` |
|--------|--------|-------------|
| Reachable and authorized | `APPROVED` | `true` |
| Unreachable, access denied, invalid configuration, or the platform cluster | `SCAN_FAILED` (`errorMessage` says why) | `false` |

`POST .../sources/{sourceId}/rescan` re-runs the verify — use it after fixing a
network or permission problem. A scheduled re-scan re-verifies the same way. A
source that is already serving stays queryable during these unchanged-configuration
checks. A predicate-policy edit pauses queries until its verification succeeds.

| Current status | Re-verify |
|----------------|-----------|
| `APPROVED` or `SCAN_FAILED` | Runs the verify again (`202`). |
| `REGISTERED`, unchanged for more than 15 minutes | Runs the verify again (`202`). Its first verify was lost. |
| `REGISTERED`, more recently | `409 Conflict`: its verify is still on the way. |

A verify proves the endpoint answers; it does not prove
the namespace can answer graph questions, which also needs the ontology below.

### Binding an ontology to the source

The source answers questions only for classes that name it. In the ontology you
upload (see [Ontologies](ontologies.md)), give each graph-backed class a
`coa_import:dataSourceName` with the source's `name`:

```turtle
@prefix coa_import: <http://coa.amazon.com/vocab/coa_import#> .

graph:Housemate a owl:Class ;
    rdfs:label "Housemate" ;
    coa_import:dataSourceName "orders-knowledge-graph" .
```

On upload the name is resolved to the source and the class is marked as answered
by it; the directive itself is not stored. The upload is rejected with **422**,
listing every problem, when a name does not match exactly one `RDF_SPARQL` source
in the namespace, when a class names more than one source, or when the directive
is on something that is not a named `owl:Class`.

!!! tip "Keep each graph class in one module"
    Declare a graph-backed class, its labels and the properties whose domain it is
    in a single uploaded ontology. The query context is assembled per ontology, so
    a property declared in a different module from its class is not offered to the
    query writer.

## Monitoring Scans

After registering a source, a scan pipeline runs automatically. Monitor its progress:

### Source Status Lifecycle

```mermaid
stateDiagram-v2
    [*] --> REGISTERED: Create source
    REGISTERED --> SCANNING: Pipeline starts
    SCANNING --> ENRICHING: Discovery complete
    ENRICHING --> PENDING_REVIEW: Enrichment complete (first scan)
    PENDING_REVIEW --> APPROVED: All tables approved
    SCANNING --> SCAN_FAILED: Error
    SCAN_FAILED --> SCANNING: Re-scan (retry the failed scan)
    APPROVED --> SCANNING: Re-scan (pick up schema drift)
    ENRICHING --> RESCAN_REVIEW: Enrichment complete (re-scan)
    RESCAN_REVIEW --> APPROVED: Approve the changes
    RESCAN_REVIEW --> APPROVED: Reject (restore previous state)
    RESCAN_REVIEW --> SCANNING: Re-scan again
```

A first scan ends in `PENDING_REVIEW`. A re-scan of an already-approved source
ends in `RESCAN_REVIEW` instead, so the two are easy to tell apart: the first
means "nothing here has been reviewed yet", the second means "this was approved
before, and something has changed since".

A graph source (`RDF_SPARQL`) has no scan: it goes from `REGISTERED` straight to
`APPROVED` or `SCAN_FAILED` when its verify finishes (see
[Verification](#verification)).

### Poll Source Status

Poll `GET /namespaces/{namespaceId}/sources/{sourceId}` and check the `status`
field. Scan job detail (including the `errorMessage` field on failure) is
available via `GET .../sources/{sourceId}/scan/{jobId}` — see
**GetSource** / **GetSourceScanJob** in the [API Reference](#/api-reference).

While a source is `ENRICHING`, the web UI shows a progress bar of tables
processed out of the total. A table counts once enrichment has finished with it,
even if it failed, and tables a re-scan found unchanged count immediately.

### Interpreting Errors

| Status | Meaning | Action |
|--------|---------|--------|
| `SCAN_FAILED` | Discovery or federation failed | Check source credentials and network connectivity; re-scan |
| `ENRICHING` stuck | Bedrock throttling or timeout | Wait and retry; check CloudWatch for `BedrockThrottleCount` metric |
| Federation error with "Insufficient Lake Formation permission" | Provisioner role is not an LF data-lake admin | See [Lake Formation bootstrap](getting-started.md) |

When a scan fails, the scan history in the web UI now surfaces the **actual
error message** captured from the failed scan job (the `errorMessage` field
returned by the scan-job endpoint above). This makes it easier to diagnose connection failures,
permission issues, and other scan problems directly from the UI. The same `errorMessage` is available programmatically on
the `GET .../scan/{jobId}` response.

### Skipping AI Enrichment

If you don't need AI-generated metadata and want faster scans, disable enrichment at creation:

```json
{ "metadataEnrichmentEnabled": false }
```

The source transitions `SCANNING → PENDING_REVIEW` directly, skipping the `ENRICHING` phase. You can toggle `metadataEnrichmentEnabled` later (see "Updating Source-Level Metadata" below), then re-scan the source to run enrichment over it (see "Triggering Re-scans" below). A re-scan generates metadata for items still pending review and for approved tables that have no metadata at all (see "What Happens on Re-scan"). Anything else you have already approved keeps the metadata you approved.

### Language of Generated Metadata

Enrichment writes descriptions, synonyms, glossary terms and tags in the
language of the source's namespace (see
[Namespace Language](namespaces.md#namespace-language)). Every scan of the
source uses that language, including scheduled and event-driven re-scans,
because a namespace's language cannot change. An English namespace produces
the same metadata as before the setting existed.

Values that come from the catalog, such as table and column comments, and
values a steward wrote are kept unchanged, in whatever language they are in.

For each table and column, COA records which of these four fields it generated
itself, and stores that record with the catalog metadata. A field loses
that mark when a steward edits it, or when a re-scan replaces it with source
text, removes it, or merges it with source text. A later enrichment run marks
the field again only if it regenerates the whole field. Ontology induction
treats only marked fields as COA-generated text: in a non-English namespace it
tags those fields with the namespace language and leaves catalog and steward
text untagged.

## Reviewing Enriched Metadata

After a scan completes, the source enters `PENDING_REVIEW`. Review the discovered tables and columns before they become queryable.

### Filtering Tables by Review Status

The source detail page in the web UI includes a status dropdown above the
tables list that filters by review status: **All statuses**, **Pending
review**, **Approved**, and **Rejected**. On large sources this lets you focus
on the tables that still need attention (`Pending review`) without scrolling
past already-reviewed tables. The filter maps to the `reviewStatus` query
parameter on **ListSourceTables** in the [API Reference](#/api-reference).

### Partial enrichment (wide tables)

Tables wider than 80 columns are enriched in parallel 50-column batches. If some
batches succeed and at least one fails (e.g. a guardrail blocks one column's
content, or a batch times out / fails to parse), the table is **still written
back with the metadata that did succeed** — its description and the columns from
the batches that completed — rather than being discarded. Only the failed
batch's columns are left un-enriched. Such a table is a **partially enriched**
table.

How to tell a partial table apart from a fully-enriched or fully-failed one:

- **Operational metric:** the enrichment job emits the CloudWatch metric
  `TablesPartiallyEnriched` (count, per `Engine`/`NamespaceId` dimensions), and
  the handler emits `TablesPartial`. A non-zero value means one or more wide
  tables completed with some columns missing enrichment — expected occasionally
  under guardrails, worth investigating if it spikes.
- **Which tables:** the scan-job record carries an `enrichmentPartialTables`
  field listing the affected `db.table` ids. The enrichment result also returns
  `tables_partial` (count) and `partial_table_ids` (list) — see the
  `table_enricher.run()` return contract.
- **Steward action:** open each listed table in review; the columns from failed
  batches will have no AI description and can be edited by hand or left for a
  re-scan. A partial table is counted under **enriched** (not **failed**), so it
  still enters review normally — the metric/field is the signal that its
  metadata is incomplete.

Fully-failed tables (no batch succeeded) are counted under **failed** and listed
in `failed_table_ids` instead.

### List and Get Table Detail

List all tables via `GET .../sources/{sourceId}/tables`, or get a single
table's full detail (technical + AI-enriched metadata, `reviewStatus`,
`enrichmentSource`) via `GET .../tables/{tableId}` — see **ListSourceTables**
/ **GetSourceTable** in the [API Reference](#/api-reference).

The table list returns at most 50 tables per page (the default). For
compatibility with older clients, a `maxResults` from 51 to 1000 is reduced to
50 rather than rejected; page with `nextToken` for the rest. Values below 1,
above 1000, or not an integer return `400`.

### Approve or Reject a Single Table

`PUT .../tables/{tableId}/review` with `{ "decision": "APPROVED" }` or
`{ "decision": "REJECTED" }` — see **ReviewSourceTable** in the
[API Reference](#/api-reference) for the full request/response shape.

**Cascade behavior** (columns and inferred relationships alike — an
AI-inferred cross-source foreign key carries its own `reviewStatus`, and
`PENDING_REVIEW` relationships are withheld from the ontology until approved):

- **Approving** a table approves its columns **and** its inferred
  relationships — including any that were previously `REJECTED`. Approving
  the table means "approve this table and everything under it." If you want
  a specific column or relationship left out, reject it AFTER the table
  approve (per-column: `PUT .../columns/{columnName}/review`; per-relationship:
  `PATCH .../tables/{tableId}/keys` with `reviewStatus: REJECTED` on that FK).
- **Rejecting** a table rejects ALL of its columns and inferred relationships,
  including previously approved ones.

!!! note "Per-table approve vs. bulk source approve"
    **Per-table approve** re-approves EVERY child of the table (columns and
    inferred relationships), REJECTED or not. Use it when you want the whole
    table live; if you later want a specific column or relationship out,
    reject it afterwards.

    **Bulk source approve** is the safer default: it only touches
    `PENDING_REVIEW` children and preserves any explicit approvals or
    rejections you already made. Use it when the source has many tables and
    you have already made per-column / per-relationship decisions on the ones
    that matter.

### Approve/Reject a Column

The same `{ "decision": ... }` body applies at the column level via
`PUT .../tables/{tableId}/columns/{columnName}/review` — see
**ReviewSourceColumn** in the [API Reference](#/api-reference).

### Bulk Approve/Reject All (Async)

For sources with many tables, `POST .../sources/{sourceId}/approve` or
`.../reject` bulk-processes all tables. Both return `202 Accepted` (see
**ApproveSource** / **RejectSource** in the [API Reference](#/api-reference)):

- **Approve:** the source enters `APPROVING` status while a background worker processes all tables. Poll the source status until it reaches `APPROVED`. Only `PENDING_REVIEW` tables, columns **and inferred relationships** (cross-source foreign keys) are touched — anything already explicitly approved or rejected is preserved. Approved relationships materialise as ontology edges on the next induction. To keep a specific relationship out of the ontology, reject it per-relationship via `PATCH .../tables/{tableId}/keys` (with `reviewStatus: REJECTED` on that FK) — bulk source approve leaves per-relationship rejects alone. If a cross-source pass on a newly-onboarded source proposes new relationships on a table whose parent source is already `APPROVED`, the tables list badges the count so a steward can drill in and review them per-table or per-relationship.
- **Reject:** after completion, the source returns to `PENDING_REVIEW` (not `APPROVED`), allowing further review.

## Editing Metadata as a Steward

Stewards can edit AI-generated metadata to correct descriptions, add context, or fix key relationships.

### Edit Table or Column Metadata

`PATCH .../tables/{tableId}/metadata` with an `{ "overrides": {...} }` body
(`description`, `synonyms`, `glossaryTerms`, `tags`) edits table-level
metadata. The same shape applies at the column level via
`PATCH .../tables/{tableId}/columns/{columnName}/metadata` (typically just
`description`). See **UpdateSourceTableMetadata** / **UpdateSourceColumnMetadata**
in the [API Reference](#/api-reference) for all overridable fields.

### Edit Primary & Foreign Keys

`PATCH .../tables/{tableId}/keys` with `primaryKey`/`foreignKeys` fields — see
**UpdateSourceTableKeys** in the [API Reference](#/api-reference) for the
full request schema.

- Omitting a field leaves it unchanged; an empty list clears it
- Column names are validated against the table's actual columns
- Steward-specified keys are tagged `STEWARD_SPECIFIED` and override AI-inferred keys
- A foreign key's `targetTable` is a table name, or `schema.table` when the name repeats in the
  source. Induction joins a `schema.table` target to that table only. If that table is not part
  of the induction, the column stays a plain value: a same-named table in another schema or
  another source is never used in its place

### Metadata Priority Hierarchy

Edits follow a priority system. Higher-priority sources are never overwritten by lower-priority ones:

| Priority | Source | Survives re-scan? |
|----------|--------|-------------------|
| 1 (highest) | `STEWARD_EDITED` / `STEWARD_SPECIFIED` | ✅ Always preserved |
| 2 | `DETERMINISTIC` (from DB constraints) | ✅ Re-discovered |
| 3 (lowest) | `AI_GENERATED` | Re-generated (may change) |

!!! note
    Editing metadata does NOT change the review status. To approve after editing, make a separate `PUT /review` call. This is intentional — the "edit + approve" UX is two distinct actions.

Edits reach the ontology on the next induction; accepting that proposal into
an existing ontology **replaces** the previous description, synonyms, glossary
terms and tags rather than adding to them — see
[Curating an ontology: re-induce and re-accept](ontologies.md#curating-an-ontology-re-induce-and-re-accept).

### Where Each Reviewed Field Is Used

Every field you approve on a table or column is carried into the induced
ontology, and both ways Tier 2 answers a structured question — **NL→SQL** (the
model writes SQL) and **Ontop** (the model writes SPARQL that Ontop turns into
SQL) — receive the same approved metadata:

| Field | In the ontology | Used to answer questions |
|-------|-----------------|--------------------------|
| Description | `rdfs:comment` on the class (table) or property (column) | Both paths, as context for the model. A data range or snapshot date stated in a table description decides which periods Tier 2 answers ([details](serve.md#periods-outside-the-data-range-a-table-states)) |
| Synonyms | `skos:altLabel` | Both paths, as context for the model. A table's synonyms are also matched when finding the tables a question is about: they are part of the text semantic search compares with the question. In a namespace too large to send every table to the model, when semantic search finds no table, Ontop falls back to keyword matching, which checks table synonyms as well as table labels (one-character synonyms are not matched) |
| Glossary terms | `coa:glossaryTerm` | Both paths; a table's glossary terms are also matched when finding the tables a question is about |
| Tags | `coa:tag` | Both paths, as context for the model. Not used to find tables: broad tags such as "financial" would make unrelated tables look alike |
| Primary key | `owl:hasKey` on the class | Both paths: Ontop's mapping keys rows on it, and NL→SQL is told which column identifies a row |
| Relationships (foreign keys) | Object properties between classes | Both paths, as the join paths between tables |
| Class hierarchy (from the proposal) | `rdfs:subClassOf` | Both paths, when the parent class is also a mapped table. A parent from a reference ontology (FIBO, Schema.org) is not shown to the SQL model, because it has no table behind it |

A foreign-key column's description is kept on its relationship, ahead of the
generated "Foreign key: …" note, so it is not lost when the column becomes a
join.

The Ontop prompt has a fixed size. In a namespace large enough to fill it, part
of that size is kept for this metadata, spent on tables first, then columns, then
join paths; anything that no longer fits is sent without its description,
synonyms, glossary terms and tags, and is still queryable.

## Triggering Re-scans

Re-scan a database source via `POST .../sources/{sourceId}/rescan` — see
**RescanSource** in the [API Reference](#/api-reference). It does one of two
jobs, depending on the status the source is in when you call it:

| Current status | What a re-scan does |
|----------------|---------------------|
| `SCAN_FAILED` | **Recovery.** Retries the scan that failed. Treated as a first scan, so it ends in `PENDING_REVIEW`. |
| `APPROVED` | **Schema drift.** Picks up changes made to the source since you approved it, and generates metadata for approved tables that have none. Ends in `RESCAN_REVIEW` for you to review the changes, or straight back in `APPROVED` when there is nothing to review. |
| `RESCAN_REVIEW` | **Redo the drift check.** Re-runs discovery and rebuilds the diff, for when the source changed again mid-review. |

Calling re-scan on a database source in any other status returns a
`409 Conflict` naming the statuses that are allowed. For a graph source
(`RDF_SPARQL`), re-scan re-runs its reachability verify instead and never ends in a
review; see [Verification](#verification) for the statuses it is allowed from.

!!! tip "Automatic re-scans"
    Instead of calling re-scan by hand, a database source can re-scan itself:

    - **On a schedule** — `PUT .../sources/{sourceId}/rescan-schedule` with an
      EventBridge `rate()` or `cron()` expression (see **PutSourceRescanSchedule**
      in the [API Reference](#/api-reference)). Sub-hourly cadences are rejected.
    - **On Glue catalog changes** — `PUT .../sources/{sourceId}/event-rescan`
      (Glue sources only; see **PutSourceEventRescan**). Table and database
      create, update, and delete trigger a re-scan. Partition changes do not, and
      bursts of changes are coalesced into one re-scan.

    Automatic re-scans end in `RESCAN_REVIEW` like a manual one, so nothing
    changes until a steward approves it, and they never discard an open review.

    Both calls return `409 Conflict` while the source is `DELETING` or
    `DELETE_FAILED`. Deleting a source removes its schedule and Glue rule.

### When to Re-scan

- **After a scan fails** (`SCAN_FAILED`) and you have corrected the cause — bad
  credentials, an unreachable host, or missing Lake Formation permissions.
- **After the source schema changes** — someone added a table, dropped a column,
  changed a column type, or altered a primary key. Re-scanning an `APPROVED`
  source brings your catalog back in line with the database.

### What Happens on Re-scan

1. The source moves to `SCANNING` and the pipeline restarts.
2. Discovery, federation (JDBC only), and AI enrichment run again.
3. Your edits are preserved (see the metadata priority hierarchy above), and
   enrichment only regenerates items still pending review, with one exception
   described below.
4. A recovery re-scan ends in `PENDING_REVIEW`. A drift re-scan of an approved
   source ends in `RESCAN_REVIEW` instead.

**Approved tables with no metadata.** When enrichment is on, a re-scan of an
approved source also sends back through enrichment every approved table that
has no description, synonyms, glossary terms or tags at table level, no
steward edit, and no primary key other than one discovered from the database
itself. (Enrichment would replace any other key, such as one from a
third-party catalog, so a table with such a key is left as it is.) This covers
tables approved while enrichment was off and tables an earlier enrichment run
failed on. The table and its columns that have no metadata go back to *Pending
review* with the new AI metadata, and the source ends in `RESCAN_REVIEW`, so you
review them as after a first scan. Columns of such a table that already have
metadata keep it. A table that has any table-level metadata is left exactly as
it is, even if some of its columns are empty; fill those columns by hand.
Rejecting the re-scan restores these tables to their approved, empty state.
A source in `PENDING_REVIEW` cannot be re-scanned; approve it first, then
re-scan.

Re-scanning while a re-scan review is **already open** is the other exception to
step 3. That path compares against the last state you *approved*, so any review
decisions or edits you made inside the open review are discarded. Tables and
columns you approved earlier are unaffected. Because this loses work, the API
rejects the call unless it carries an explicit acknowledgement, and the console
asks you to confirm before it starts.

Nothing is deleted or overwritten while the source sits in `RESCAN_REVIEW`. The
fresh scan is merged onto your live catalog, and every difference waits for your
decision.

## Reviewing a Re-scan (`RESCAN_REVIEW`)

A source in `RESCAN_REVIEW` was approved before and has changed since. Your job
is to confirm what changed before it is applied.

Importantly, the diff is against the **last state you approved**, not against the
previous scan. So if you re-scan twice before reviewing, you still see the whole
change since your last approval rather than just the most recent delta.

### What you see

Each table page shows a **Changes since last approved scan** panel, collapsible,
with the change counts in its header. It groups the differences into:

- **Table-level changes** — for example a changed primary key.
- **Column changes** — added, removed, or modified columns, each shown as
  old → new. Modified columns carry an info icon that opens the field-level
  detail.

Special cases get called out rather than shown as an empty diff:

- A table the re-scan found for the first time shows a **New table** note.
- An approved table that had no metadata and was enriched again shows no
  changes panel, because its structure did not change. Its new metadata is
  *Pending review*.
- A table that has disappeared from the source shows a **Dropped table** panel,
  warning that it will be deleted when you approve unless you keep it.

Anything the re-scan wants to delete carries a **Pending deletion** badge and
reads as *Pending review* rather than *Approved*, so it also shows up under the
**Pending review** filter and count. Nothing awaiting a deletion decision looks
settled.

### Approving or rejecting

- **Approve** applies the changes and deletes the items marked for removal.
- **Reject** restores the state from before the re-scan and refreshes the
  source's summary counts.

Either way the source returns to `APPROVED`.

### Keeping something the re-scan wants to delete

"Missing from the source" is not always "should be deleted". A partial scan, a
permission change, or a narrowed include/exclude filter can all make an object
look gone when you still want it. Use the **Keep** action to veto a removal:

`PUT .../sources/{sourceId}/tables/{tableId}/keep` — see **KeepRescanRemoval**
in the [API Reference](#/api-reference).

- Send an empty body to keep the **whole table**.
- Send `{ "columnName": "..." }` to keep a **single column** of that table.

Approving the re-scan then leaves that item alone, and its **Pending deletion**
badge clears. The call is only valid while the source is in `RESCAN_REVIEW`, and
it is idempotent — keeping something that was not marked for removal succeeds and
changes nothing.

## Scan and Review History

`GET .../sources/{sourceId}/scan` returns the source's history newest first, as
a single audit trail — see **ListSourceScanJobs** in the
[API Reference](#/api-reference). It combines two kinds of event:

- **Scans** — each discovery and enrichment run, including failures. Each row
  shows its trigger: `INITIAL`, `MANUAL`, `SCHEDULED`, or `EVENT`.
- **Review decisions** — approvals, rejections, and re-scan decisions.

The web UI renders this on the source's **Scan history** tab. Use it to answer
questions like "when did this source last change?" and "who approved the last
re-scan, and when?".

## Updating Source-Level Metadata

Update the source's name, description, or toggle enrichment via
`PUT .../sources/{sourceId}/metadata` — see **UpdateSourceMetadata** in the
[API Reference](#/api-reference).

A `jdbcConfiguration` update that adds a credential secret is checked against the
namespace's secret bindings (see "One secret per database server"). It returns
`400` if the secret is bound to another server. An update that clears a secret
records the source's binding first, so the secret stays tied to this server. Either
update returns a retryable `503`, with the source unchanged, if the bindings cannot
be read or recorded, and `500` if the namespace is too large to check.

## Deleting a Data Source

`DELETE /namespaces/{namespaceId}/sources/{sourceId}` — see **DeleteSource**
in the [API Reference](#/api-reference).

### What Gets Removed

| Resource | Cleanup |
|----------|---------|
| DynamoDB source record | Deleted |
| DynamoDB scan job records | Deleted |
| DataZone assets (tables) | Deleted |
| Glue Connection (JDBC) | Deleted |
| Glue Federated Catalog (JDBC) | Deleted |
| Lake Formation registration (JDBC) | Deregistered |
| Lake Formation `SELECT`/`DESCRIBE` for the serve runtime role (Glue) | Revoked when no other source references the database |
| Namespace source counter | Decremented |
| JDBC credential-secret binding | **Kept** until the namespace is deleted: the secret stays bound to this source's server (see "One secret per database server") |

A delete can return `503` if the source's credential-secret binding cannot be
recorded first. Nothing is removed in that case; retry the delete.

!!! warning
    JDBC source deletion requires the federation provisioner role to have Lake Formation data-lake admin privileges. If teardown fails, the delete returns `500` and the source remains — retry once the prerequisite is met.

!!! note "Lake Formation revoke on Glue source deletion"
    Deleting a `GLUE_DATABASE` source revokes the Lake Formation permissions the
    serve runtime role holds on that database — `SELECT`/`DESCRIBE` on its
    tables, and `DESCRIBE` on the database itself. Three things to know:

    - **It is skipped while the database is still in use.** If any other source,
      in any namespace, references the same database — or if that check cannot
      be completed — the permissions are left in place.
    - **It never blocks the delete.** The revoke is best-effort; a failure is
      logged and the source is deleted regardless.
    - **It does not distinguish how the permissions were granted.** If you
      granted the serve runtime role permissions on that database by hand, they
      are removed too. Use a separate principal for grants that must outlive
      the source.

!!! warning "The ontology keeps the source's mappings"
    Deleting a database source does not remove the mappings of its tables from
    the namespace's induced ontology, and while the ontology maps them, every
    accept in the namespace fails with an error that names the source, from the
    moment the source reads `DELETING` (or `DELETE_FAILED`, when its delete
    failed). Delete the classes mapped from its tables in the
    [Ontology designer](ontologies.md#editing-a-proposal-in-the-ontology-designer)
    and accept the draft, before or after you delete the source, or delete the
    induced ontology to drop all its mappings. Deleting a class drops all its
    mappings, so a class that also maps a table of another source loses that
    mapping too; induce that source again and accept to map it back.

## Querying via Athena

Once a source is scanned and approved, it's queryable via Amazon Athena using the namespace's dedicated workgroup.

### JDBC Sources (4-part naming)

```sql
SELECT *
FROM "AwsDataCatalog"."coa-dev-ds_a1b2c3d4"."public"."orders"
LIMIT 100;
```

The catalog and connection names are available on the source detail
(`GET /namespaces/{namespaceId}/sources/{sourceId}` →
`databaseDetails.athenaDataCatalogName`) — see **GetSource** in the
[API Reference](#/api-reference).

### Glue Sources (3-part naming)

```sql
SELECT *
FROM "my_data_lake"."orders"
LIMIT 100;
```

## Authorization

| Action | Required Role |
|--------|--------------|
| List sources | `namespace-owner`, `namespace-maintainer`, `data-steward`, `platform-viewer`, or `platform-admin` (`viewSource`); not `data-analyst` |
| Create source | `namespace-owner`, `data-steward`, or `platform-admin` |
| View source/tables | `namespace-owner`, `namespace-maintainer`, `data-steward`, `platform-viewer`, or `platform-admin` (`viewSource`); not `data-analyst` |
| Review/edit metadata | `namespace-owner`, `data-steward`, or `platform-admin` |
| Delete source | `namespace-owner`, `data-steward`, or `platform-admin` |
| Re-scan | `namespace-owner`, `data-steward`, or `platform-admin` |

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| `SCAN_FAILED` immediately | Bad credentials or host unreachable | Verify secret has `username`/`password`; check SG allows inbound from connector SG |
| Discovery succeeds, enrichment fails | Bedrock access not granted or throttled | Verify Bedrock model access; check `BedrockThrottleCount` metric |
| Document source `SCAN_FAILED` with `Document ingestion was not admitted after queue retries and one automatic redrive` | The ingestion trigger never started the run, even after the queue's retries and one automatic redrive, typically because ingestion capacity stayed full or the trigger Lambda kept failing | Re-scan the source. If it recurs, check the `sources-doc-ingestion-trigger` logs and its error alarm |
| Athena query: "Catalog not found" | Source hasn't been scanned, or federation step failed | Re-scan; check pipeline logs |
| Query fails with `SQL reference is not available in the requested namespace: "<table>" (unqualified)` | A direct-SQL source with zero or several onboarded schemas received a bare (schema-less) table name, which can't be placed in a single onboarded schema | Schema-qualify every table in the query (`analytics.orders`). A single-schema source qualifies bare names automatically; MySQL is exempt (its connection database scopes the name) |
| Athena query: connection timeout | Source DB security group blocks connector SG | Add inbound rule from connector SG on the DB port |
| `409` on review/edit | Source is in a transient state (`SCANNING`, `APPROVING`) | Wait for pipeline to complete |
| Bulk approve stuck in `APPROVING` | Worker Lambda timed out | Check worker CloudWatch logs; retry the POST |
| Delete returns 500 | Federation teardown failed (LF admin missing) | Register the provisioner role as LF admin; retry |
| `403 ... is not registered to namespace` on Glue source create | The target database carries no `coa:namespace` tag for this namespace | Have the database owner apply the tag — the error message contains the exact `aws glue tag-resource` command |
| `403 ... managed federated catalog that namespace ... does not own` | `catalogId` names a `{prefix}ds_*` catalog COA provisioned for another namespace's JDBC source | Register the upstream database as your own source with `jdbcConfiguration` instead of pointing a Glue source at someone else's catalog |
| Glue source `SCAN_FAILED` with `not registered to namespace` after previously scanning fine | The `coa:namespace` tag was removed or changed after onboarding; the ownership check re-runs on every scan | Re-apply the tag and re-scan, or delete the source if the opt-in was withdrawn deliberately |
| Direct-JDBC query fails with `Credential secret is not bound to namespace ... [tag-absent\|malformed-tag\|not-listed\|malformed-arn]` | The credential secret's `<prefix>:namespace` tag is missing, malformed, or does not list this namespace's UUID (or the stored ARN is malformed). The serve runtime re-checks the binding with `DescribeSecret` before reading the secret, so this is a definite refusal, not a transient error | Re-tag the secret in the Prerequisites format — a space-separated list of namespace **UUIDs** that includes this namespace — and re-scan the affected sources. The `source_db_secret_binding_refused` log event records the `reason` and `namespace` |
| Direct-JDBC query fails with `Could not verify credential secret binding ... (temporary AWS error, retry) ... [unverifiable\|account-unresolved]` | The serve runtime role could not call `secretsmanager:DescribeSecret` (or resolve the deployment account): most often the runtime was **not redeployed** with the new `DescribeSecretForNamespaceBinding` grant, otherwise a throttle/timeout. This fails closed but is retryable — the tag itself may be fine | Deploy the current serve stack (`infra/lib/stacks/services/serve-stack.ts`) or `terraform/serve`, so the runtime role carries `secretsmanager:DescribeSecret`; then retry. Check the `source_db_secret_binding_refused` log event (it records `retryable` and `reason`). A transient throttle/timeout clears on retry with no change |
| Every Glue source create returns 403 in a fresh deployment | The API role is missing `glue:GetTags` **or** `glue:GetDatabase`, so the check cannot read the tag and fails closed. Glue authorizes `GetTags` on a database against `glue:GetDatabase` on the catalog, so both are required | Confirm the `GlueOwnershipTagRead` statement on the `sources-api` role grants both actions (deploy the current infra); the Lambda logs a `glue_get_tags_failed` warning naming the missing action |
| `InvalidInputException: Invalid Tag Parameters` when tagging | The tag value contains `,` or `*`, which Glue rejects | Use a space-separated list, or `ALL` to share with every namespace |
| `Unsupported database engine: <ENGINE>` on connect | The `engine` value is not one of the supported engines listed above | Use a supported engine, or register the database through the Glue Data Catalog instead |
| Snowflake `SCAN_FAILED` right after discovery succeeds | No `warehouse` set — federation is rejected at connection creation (`WAREHOUSE are missing in the request object`) | Set `jdbcConfiguration.warehouse` to an active Snowflake virtual warehouse and re-scan |
| Snowflake/Oracle scan succeeds but Athena queries return `TABLE_NOT_FOUND` on an empty catalog | Historical casing-filter bug (fixed) — the federated catalog resolved but exposed zero objects because Snowflake/Oracle fold unquoted identifiers to UPPERCASE | Fixed in current releases (the lowercase casing filter is no longer sent for Oracle/Snowflake). Delete and re-create the source if it was onboarded before the fix — the property is non-updatable |
| `SCAN_FAILED` with `... exceeding the limit of N` | Source has more tables than `MAX_TABLES_PER_SOURCE` (default `10000`); discovery fails fast rather than hitting the Lambda timeout | Narrow the scan scope with `schemaFilter` / `schemaExcludeFilter` / `tableFilter` (e.g. `schemaFilter: "sales_*"` or `tableExcludeFilter: "tmp_*,staging_*"`; system schemas are already excluded). If a larger source genuinely needs to be scanned in one pass, raise (or set `0` to disable) the `MAX_TABLES_PER_SOURCE` env var on the `sources-db-connector` Lambda. |
| Scan times out on a very large Glue/Athena catalog | Enum sampling issues one Athena query per candidate column; the fan-out has to fit inside the scan Lambda timeout | Sampling queries run in parallel, capped by the `ATHENA_SAMPLING_CONCURRENCY` env var on the `sources-db-connector` Lambda (default `16`). Raise it if the account's Athena concurrent-DML quota allows more in-flight queries — that quota, not this setting, is the real ceiling. A non-numeric value falls back to `16`, and the effective concurrency is floored at `1`. |

### Custom connector issues

Symptoms specific to a source reached through an Athena federation connector. The connector's own
guide (`connectors/README.md`) covers each in more depth.

| Symptom | Cause | Fix |
|---------|-------|-----|
| Tables are discovered but no primary or foreign keys arrive | The discovery role has no `lambda:InvokeFunction` on the connector, so `DESCRIBE` — the only thing that reads the key tags — never ran | Grant the role named by `/{prefix}/{envName}/sources/db-connector-role-arn`. Queries work without it, which is why this looks like a metadata problem rather than a permissions one |
| `DESCRIBE` returns names and types with no comment column | The connector put comments on the Arrow *field* rather than in the schema's metadata, where Athena reads them | Build the schema with the toolkit's `TableSchema`, which makes the working placement the only one expressible |
| A large result returns **zero rows** with status `SUCCEEDED` | The connector could not write its spill: no `spill_bucket`, the wrong prefix, or no `s3:PutObject` under it | Check the Lambda's `spill_bucket` and that `spill_prefix` is `connectors/<id>/spills`; confirm objects appear there during a query |
| `AccessDenied`, but only on large results | Spill is read with the *querying* role's credentials, not the connector's | Grant the serve and discovery roles `s3:GetObject` under the spill prefix and `kms:Decrypt` on the spill key |
| A `@fk(...)` tag appears verbatim in a stored description | The tag was malformed, and the parser's warning goes to COA's logs rather than the connector's | Build tags with the toolkit's `ColumnComment` rather than by hand |
| Every read fails while metadata calls succeed | The connector's Lambda is missing `JAVA_TOOL_OPTIONS=--add-opens=java.base/java.nio=ALL-UNNAMED`, which Arrow needs on Java 17 | Set it; the CDK construct does this for you |

## Document Sources

### Local Upload

Upload files directly through the web app:

1. Navigate to your namespace → **Sources** → **Connect source**
2. Select the **Documents** source type
3. On the **Upload files** tab, choose up to 100 files in `.pdf`, `.docx`, `.txt` or `.md` format. The
   console rejects a file whose type it does not recognise. Use `.md` for Markdown: a `.markdown` file is
   accepted by the console but skipped during preprocessing
4. Click **Connect source**. The console requests pre-signed upload URLs, uploads the files and
   creates the source; the files are then preprocessed and ingested into the knowledge graph

Files are limited to 200 MB each by default. The console does not check the size: a larger file
uploads, then is skipped during preprocessing. There is no deploy-time setting for the limit. To
change it, edit `DEFAULT_MAX_FILE_SIZE_MB` in `infra/lib/constants.ts` and the copy in
`libs/common/src/coa_common/constants.py`, then redeploy the `<prefix>-<env>-sources` stack.

Content screening drops a file whose text the retrieval guardrail blocks (a prompt attack, for example). The
source completes with its other files and lists the dropped file under **File Issues**
(`documentDetails.preprocessingIssues`, reason `Blocked by content screening (<policy>)`), counted under
**Skipped**. At most 20 blocked files are listed; **Skipped** counts all of them. If every file is blocked, the
source ends `SCAN_FAILED` with "All documents quarantined" and lists the files the same way.

### Via the API

Creating a document source from local files is a three-call sequence — see
**GetSourceUploadUrls** and **CreateSource** in the
[API Reference](#/api-reference) for the full request/response schemas
(CreateSource is retry-safe with an optional `clientToken` — see
[Retrying Creates Safely](namespaces.md#retrying-creates-safely)):

1. `POST /namespaces/{namespaceId}/sources/upload-urls` with the list of
   files (`filename`, `contentType`) to get back a pre-signed S3 URL per file,
   plus a server-issued `uploadId` for the session. A `contentType` other than
   `application/pdf`, the `.docx` type, `text/plain` or `text/markdown` returns
   `400`, as does a request for more than 100 files. The filename must end in `.pdf`, `.docx`, `.txt`
   or `.md`: other extensions are accepted here but skipped during preprocessing.
2. `PUT` each file's bytes directly to its pre-signed URL.
3. `POST /namespaces/{namespaceId}/sources` with `sourceType: "DOCUMENTS"` and
   the `uploadId` returned in step 1, to create the source and kick off
   ingestion. The ingest prefix is derived server-side as
   `{namespaceId}/raw/{uploadId}/`; any `s3Prefixes` sent on an upload source is
   ignored (it cannot be used to read another namespace's objects).

### S3 Bucket Source (Same Account)

Create directly via `POST /namespaces/{namespaceId}/sources` with
`sourceType: "DOCUMENTS"` and a `documentSource.sourceBucketArn` +
`s3Prefixes` pointing at an existing bucket — no upload step needed. See
**CreateSource** in the [API Reference](#/api-reference).

!!! important "Tag the bucket to authorize the namespace"
    Before registering, tag the bucket so it names the namespaces allowed to read
    it. `CreateSource` verifies the tag and returns `400` without it. The key is
    `{prefix}:namespace`, where `{prefix}` is your deployment's resource prefix
    (e.g. `coa`):

    ```
    {prefix}:namespace = <namespaceId>
    ```

    Separate several namespace ids with spaces to let one bucket serve more than
    one namespace:

    ```
    coa:namespace = aaaaaaaa-1111-4aaa-8aaa-aaaaaaaaaaaa bbbbbbbb-2222-4bbb-8bbb-bbbbbbbbbbbb
    ```

    A tag value caps at 256 characters, so a bucket can list at most six namespaces.

    Only a principal with `s3:TagResource` on the bucket can set this, which is what
    makes the tag proof that the bucket's owner authorized the read — naming a
    bucket in the request does not.

    ```bash
    aws s3api put-bucket-tagging --bucket <bucket> \
      --tagging 'TagSet=[{Key=coa:namespace,Value=<namespaceId>}]'
    ```

    (substituting your prefix for `coa` in the key)

    Note `put-bucket-tagging` **replaces** the whole tag set, so include any tags
    the bucket already carries.

    **Existing sources:** buckets registered before this requirement are untagged
    and their next scan will fail until you add the tag. Tag the bucket and re-scan
    the source — nothing needs recreating and no documents are re-ingested. Do it
    before upgrading if you want no failed scans in between; afterwards is equally
    safe, since a source that fails this check has read nothing.

    **Upload sources are unaffected** — they read the platform's own bucket, which
    no customer tags.

### S3 Bucket Source (Cross-Account)

For documents in a different AWS account, add a `roleArn` that Ontology
Accelerator can assume, alongside `sourceBucketArn` and `s3Prefixes` (same
**CreateSource** request, [API Reference](#/api-reference)):

The role must:
- Trust the Context Ontology Accelerator document-preprocessing task role,
  published at `/{prefix}/sources/doc-preprocessing-role-arn`, to assume it
- Follow the naming convention: role name must start with `{prefix}-` (e.g. `coa-`)
- Have `s3:GetObject`, `s3:GetObjectTagging`, and `s3:ListBucket` on the source bucket

!!! warning "Upgrading: cross-account roles must trust the new preprocessing task role"
    Earlier releases preprocessed documents in a Lambda function, so existing
    cross-account roles trust that function's role. Preprocessing now runs as an
    ECS Fargate task with its own role. After the upgrade deploys, add the role
    ARN published at `/{prefix}/sources/doc-preprocessing-role-arn` to each
    cross-account role's trust policy. Until you do, the source's next ingestion
    or rescan fails on `sts:AssumeRole`.

The bucket must **also** carry the `{prefix}:namespace` tag described above — the role
grants the platform the ability to read, the tag records which namespaces are
authorized to. Both are required; the role alone is not sufficient. The platform's
own role needs `s3:GetBucketTagging` on the bucket to read that tag, so include it
alongside `s3:GetObject` and `s3:ListBucket`.

### Document Processing Pipeline

After creation, documents go through:

1. **Preprocessing** — extracts text, splits into chunks, validates file size
2. **Entity extraction** — identifies concepts and relationships from text
3. **Knowledge graph build** — creates nodes/edges in Neptune
4. **Embedding** — vectorizes chunks for semantic search in OpenSearch

Entity extraction runs via **Amazon Bedrock batch inference by default** (it
falls back to real-time inference only when no batch-inference role is
configured). Compared with real-time calls, batch jobs are queued
asynchronously, so expect ingestion of small corpora to take longer while
costing less per token. Intermediate batch input/output files are written to
the sources bucket under `<namespace>/batch-inference/<docSourceId>/` during the
run.

Once processing finishes, you can turn the extracted knowledge graph into a
formal ontology with
[unstructured induction](ontologies.md#unstructured-induction-documents).

### Language of Extracted Content

In a namespace whose language is not English (see
[Namespace Language](namespaces.md#namespace-language)), the extractor is told
to write propositions, topics, entity classes, entities and relationship names
in that language, using the words the documents use. Identifiers such as model
and part numbers, standard designations, product names, units and codes are
copied as printed. An English namespace uses the extraction prompts unchanged.

The same instruction applies to `preferredEntityClassifications` and
`preferredTopics` (see below): COA tells the extractor to treat each English
entry as a concept and name it in the namespace language, so the recorded name
can differ from what you supplied. To get your exact names, write the lists in
the namespace language.

### Ingestion Runs

Each create or re-scan of a document source is one ingestion run. The source
records the run it currently belongs to in two fields. `currentRunId` is the
run's ID, a lower-case UUID that create and each re-scan assign afresh.
`ingestionGeneration` is a per-source counter: `1` on create and one higher on
each re-scan.

Both fields appear in `documentDetails` on the `GetSource` response. To see the
run that a create or re-scan started, call `GetSource` after the call returns.
`StopSourceIngestion` takes both, so that a stop names the run it means
([Stopping an Ingestion](#stopping-an-ingestion)). A source last ingested before
runs existed has neither field until its next re-scan, which starts at
generation `1`.

The ingestion workflow and its tasks write to the source (status, file counts,
error messages) only while their run is still the source's current run. A write
from a run that a re-scan or a delete has replaced is rejected, so an older run
cannot overwrite a newer run's status. If two re-scans start from the same
generation, one starts a run and the other returns `409 Conflict`.

Each run stages its extracted text and metadata in the platform's own bucket
under `{namespaceId}/staging/{sourceId}/{runId}/`, and the knowledge graph build
reads only its own run's prefix. Staging written before runs existed, directly
under `{namespaceId}/staging/{sourceId}/`, is left as it is. Deleting the source
removes both.

A run ends `COMPLETED` only when the knowledge graph build has built at least
one of its documents. The same update records the run as the source's committed
run, and it is made only while the run is still the source's current run. The
committed run is kept internally and is not part of the `GetSource` response. A
run that stages no documents, for example because the source's prefixes hold no
files, ends `SCAN_FAILED` instead of `COMPLETED`.

A run that never starts also ends `SCAN_FAILED` rather than staying
`REGISTERED`. If the ingestion trigger does not start a run within the queue's
retries, the run is queued once more after 60 seconds. If that attempt also
fails, the source moves to `SCAN_FAILED` with an `errorMessage` that asks you to
retry the scan, and a re-scan starts a new run.

Queries and searches read only the committed run of each source. While a re-scan
runs, they keep answering from the last committed run, and a run that is stopped
or fails is never used. When a re-scan completes, answers switch to it at once:
previous versions of the files are no longer returned, and a file removed from
the source is no longer returned after the next run completes. A completed run
is used as a whole, so a file that failed in it (listed in
`documentDetails.preprocessingIssues` when preprocessing failed it) is not
returned either, even if an earlier run built it. Re-scan the source to build
it again. A source last
ingested before runs existed answers from what it was built from until its next
completed re-scan. One exception remains: entity names and relationships are
shared between runs, so a Tier 3 answer (through its graph context) and the Deep
Reasoning graph tool can still name an entity or a relationship that only a
stopped, failed or replaced run extracted.

### Stopping an Ingestion

Stop a document ingestion that is still running with
`POST .../sources/{sourceId}/stop` (**StopSourceIngestion**,
[API Reference](#/api-reference)). The console's **Stop** button on the source
page sends the request for you. The body names the run you mean to stop:

| Field | Value |
|-------|-------|
| `expectedRunId` | `documentDetails.currentRunId` from `GetSource` |
| `expectedGeneration` | `documentDetails.ingestionGeneration` from `GetSource` |
| `clientRequestToken` | A new UUID for each stop. Reuse it only to retry the same request. |

A stop is accepted while the source is `REGISTERED`, `SCANNING`,
`SCANNING_ENTITY_EXTRACTION` or `SCANNING_KG_BUILD`, and returns
`202 Accepted` with `status: STOPPING`. The platform then removes what the
stopped run wrote to the knowledge graph and its staging prefix. It first waits
for the stopped build task to exit, so the removal takes at least 5 minutes.
Data from earlier completed runs of the source is kept, and answers keep coming
from the committed run: they do not use the stopped run's passages, during the
removal or after it (see [Ingestion Runs](#ingestion-runs) for the one exception).

!!! warning "Sources with previous-version deletion on"
    With `enableVersioning` and `deletePrevVersions` both on, the knowledge graph
    build deletes the source's previous versions after it builds the new ones and
    before it completes. A stop that lands during that delete keeps the source on
    its last completed run, but some of that run's documents may already be gone.
    Re-scan the source to rebuild them.

| Status | Meaning | What you can do |
|--------|---------|-----------------|
| `STOPPING` | The stop was accepted and the stopped run's data is being removed. | Wait. Re-scan and delete return `409 Conflict` until the stop ends. |
| `SCAN_STOPPED` | The stopped run's data was removed and checked to be gone. | Re-scan, which starts a new run from the beginning, or delete the source. |
| `STOP_FAILED` | The stopped run's data could not be removed. `errorMessage` says so and names the error. | Stop again, which retries the removal, or delete the source. Re-scan returns `409 Conflict`. |

A stop that names a run other than the current one returns `409` with
`code: RUN_CHANGED` and stops nothing, so a stop sent late cannot stop a newer
run. Read the source again and stop the current run if it is still running.
The other `409` codes are:

| `code` | Meaning |
|--------|---------|
| `IDEMPOTENCY_TOKEN_REUSED` | The token was already used for a stop of a different run. Use a new token. |
| `EXECUTION_NOT_READY` | The ingestion has not started its workflow yet. Retry in a few seconds. |

A `409` without a `code` means the source has nothing to stop, is not a document
source, or is being deleted. A `500` is safe to retry. Once a stop of a run is
accepted, any stop that names the same run continues it, whatever the token. It
completes a stop whose earlier request failed part-way, restarts the removal of a
`STOPPING` or `STOP_FAILED` source, and returns `202` for a run that is already
`SCAN_STOPPED`. If a source stays `STOPPING` much longer than usual, stopping
again is therefore safe: a removal that is still running is not started twice.

### Configuring Document Extraction

Document sources accept an optional `extractionConfig` object that tunes how the
knowledge graph is built from your documents. All fields are optional; the
defaults are tuned for general prose corpora.

`extractionConfig` is supplied on **`CreateSource`**, nested under
`documentSource`, and **cannot be changed afterwards** — `RescanSource` does not
accept it. Changing an entity class also changes the identity of every entity
derived from it, so re-ingesting with a different vocabulary creates new nodes
rather than updating existing ones; use a new source (and preferably a new
namespace) when the vocabulary changes.

| Field | Type | Default | Purpose |
|-------|------|---------|---------|
| `preferredEntityClassifications` | `string[]` | `[]` (unset) | Explicit entity-class vocabulary handed to the extraction LLM. |
| `inferEntityClassifications` | `boolean` | `true` | Derive the entity-class vocabulary from your corpus at ingest start. |
| `preferredTopics` | `string[]` | `[]` (unset) | Preferred topic names the extractor should reuse when they fit the content. |
| `pdfTextExtraction` | `embedded_text \| vision_llm` | `embedded_text` | Read each PDF's text layer, or render and bill every page through the deployment's Vision model. |
| `enableTableExtraction` | `boolean` | `false` | Route PDFs through Amazon Textract to preserve table structure. |
| `chunkSize` | `integer` | `0` (toolkit default 256) | Token size of each extraction/embedding chunk. |
| `chunkOverlap` | `integer` | `0` (toolkit default 25) | Token overlap between adjacent chunks. |
| `ontologyGuide` | `{ ontologyS3Uri, authority }` | unset | Optional ontology that steers (`align`) or constrains (`strict`) extraction; see below. |

#### Drawing-heavy PDFs: `pdfTextExtraction`

Set `pdfTextExtraction: "vision_llm"` when meaning is carried by layout,
dimension callouts, diagrams, or scanned languages that Textract does not
support. The default, `"embedded_text"`, preserves the existing no-model-cost
path. Vision mode is billed per rendered page and is bounded to 5,000 paid page
reads per source ingestion; files beyond that run-level ceiling are reported as
preprocessing errors rather than invoked.

#### Entity vocabulary: `preferredEntityClassifications` and `inferEntityClassifications`

By default the extractor derives the entity-class vocabulary from **your own
documents** (`inferEntityClassifications: true`). This avoids typing your graph
against a generic news/finance vocabulary that would not match domains such as
insurance, healthcare, or manufacturing.

To pin an explicit vocabulary instead, set `preferredEntityClassifications` to
the exact class labels you want (case-sensitive, spaces allowed):

```json
{
  "extractionConfig": {
    "preferredEntityClassifications": ["Policy", "Claim", "Loss Ratio", "Policyholder"]
  }
}
```

When `preferredEntityClassifications` is non-empty it **overrides** inference —
the extractor uses exactly those labels. Leave it empty (the default) to fall
back to corpus inference. If both are effectively off (empty list and
`inferEntityClassifications: false`), extraction runs unguided.

**Labels are used exactly as you write them.** The extractor imposes no format on
the vocabulary you supply — it goes into the prompt verbatim.

One downstream behaviour is worth knowing about: the class name *recorded on each
entity* is title-cased, so what you configure and what appears in the graph can
differ:

| You supply | Recorded as |
|---|---|
| `"Dress"` | `Dress` |
| `"DRESS"`, `"dress"` | `Dress` |
| `"loss ratio"` | `Loss Ratio` |
| `"Style_Archetype"` | `Style Archetype` |
| `"t-shirt"` | `T-Shirt` |
| `"StyleArchetype"` | `Stylearchetype` — the word boundary is lost |

None of these are errors and none are rewritten for you. If you want the configured
vocabulary to read the same as the graph, supply labels in Title Case With Spaces.
The last row is the one to avoid: run-together words cannot be recovered, so write
`"Style Archetype"` rather than `"StyleArchetype"`. The console shows a notice
listing any labels whose recorded name will differ.

Topics are **not** title-cased, so your capitalisation survives: `"QuietLuxury"` is
recorded as written. Two smaller transforms still apply, though — an underscore
becomes a space (`"Quiet_Luxury"` is recorded as `Quiet Luxury`), and a trailing
full stop is dropped. As with classes, the console names any topic whose recorded
form will differ.

#### Topic vocabulary: `preferredTopics`

Topics are the *thematic groupings* the extractor assigns each chunk to, as
distinct from `preferredEntityClassifications`, which types the things it finds:

| | Controls | Example |
|---|---|---|
| `preferredEntityClassifications` | what a thing **is** | `Dress`, `Brand`, `Colour` |
| `preferredTopics` | what a passage is **about** | `Black Tie Gala`, `Everyday Elegance` |

```json
{
  "extractionConfig": {
    "preferredTopics": ["Black Tie Gala", "Everyday Elegance", "Quiet Luxury"]
  }
}
```

This is a **steer, not a closed set**: the extractor reuses a listed topic when one
matches the content in meaning and specificity, and names a new one otherwise.
Leave it empty (the default) to let it name every topic from the content — that is
the behaviour of every ingest before this field existed.

There is no `inferTopics` flag. Unlike entity classes, there is no corpus-inference
pass for topics, so an empty list already means "let the model decide".

#### Validation applied to both lists

Both `preferredEntityClassifications` and `preferredTopics` are validated on
`CreateSource`; a violation returns **400** with a message naming the offending
entry:

| Rule | Applies to | Notes |
|---|---|---|
| Must be a list of strings | both | A bare string is rejected, not split |
| Entries are trimmed; empty entries dropped | both | `"  Policy  "` becomes `"Policy"` |
| No duplicates, compared case-insensitively | both | `"Policy"` and `"policy"` collide |
| At most 100 entries | both | Long lists crowd the extraction prompt and reduce adherence; 15&ndash;25 is the practical sweet spot. The console shows a running count and stops you at the cap. |
| Per-entry length | both | 128 characters for classes, 256 for topics |
| Spelling is **not** validated or rewritten | both | Labels go to the extractor verbatim; see the note above on title-casing of recorded class names. |

The web console applies the same rules as you type, so a source created through the
UI cannot hit them — the API validation exists for direct callers.

#### Table-heavy PDFs: `enableTableExtraction`

For PDFs whose meaning lives in tables (premium schedules, rate cards, spec
sheets), set `enableTableExtraction: true`. Every PDF is then routed through
Amazon Textract's `AnalyzeDocument` with the `TABLES` feature, which preserves
row/column structure as Markdown tables instead of flattening them into prose.

```json
{
  "extractionConfig": {
    "enableTableExtraction": true
  }
}
```

This costs materially more per page than the default text extraction, so leave
it off for prose-dominant corpora.

#### Chunking: `chunkSize` and `chunkOverlap`

`chunkSize` and `chunkOverlap` (in tokens) control how documents are split for
extraction and embedding. `0` (the default for both) means "use the toolkit
default" — `chunkSize` 256, `chunkOverlap` 25. Set a positive `chunkSize`
(e.g. 1024) to keep more context per chunk for dense or tabular corpora:

```json
{
  "extractionConfig": {
    "chunkSize": 1024,
    "chunkOverlap": 100
  }
}
```

`chunkOverlap` must be smaller than `chunkSize`; if it is set greater than or
equal to `chunkSize` it is clamped down (with a logged warning) so chunking
still produces valid chunks.

In the web console, set these under **Connect source → Documents → Advanced
options → Chunk size**:

- **Default (256 tokens)** sends neither field, so the toolkit defaults (256 / 25) apply.
- **Large, for tabular or CJK text (1024 tokens)** sends `chunkSize: 1024` and
  leaves the overlap at its default. Use it for Japanese and other CJK text, and
  for table-heavy documents. A token holds fewer CJK characters than English
  ones, so at 256 tokens a table row, or a number such as `18.0`, can be split
  across chunks and extracted wrongly.
- **Custom** takes a size from 1 to 4096 and an optional overlap from 1 to 512
  (empty means 25).

The console requires the size to be larger than the overlap before it lets you
continue, so the clamp above only applies to API callers.

The source's detail page shows the stored values under **Advanced options**, as
**Chunk size (tokens)** and **Chunk overlap (tokens)**. A field the source did
not set, or set to 0, shows as the toolkit default. The overlap only takes effect
when a chunk size is set, so an overlap stored without a chunk size also shows
as the default (25 tokens).

#### Ontology-guided extraction: `ontologyGuide`

An ontology already registered in the namespace can steer or constrain entity
and relationship extraction, as an addition to the entity/topic vocabulary
above (not a replacement for it). Set `extractionConfig.ontologyGuide`:

```json
{
  "extractionConfig": {
    "ontologyGuide": {
      "ontologyS3Uri": "<namespace>/raw/<uploadId>/<ontologyId>.ttl",
      "authority": "align"
    }
  }
}
```

| Field | Type | Required | Purpose |
|---|---|---|---|
| `ontologyGuide.ontologyS3Uri` | `string` | yes, within the object | A `.ttl` location — a bare key or full `s3://bucket/key` the sources bucket task can read. |
| `ontologyGuide.authority` | `"align"` \| `"strict"` | no (default `"align"`) | How strictly the ontology constrains what's extracted (below). |

Omit `ontologyGuide` entirely for no ontology guidance — the default, and the
behaviour of every source created before this field existed.

**In the web console:** under **Connect source → Documents → Advanced options
→ Entity classes and topics**, choose **Select a namespace ontology** (instead
of **None**) and pick one from the dropdown. The console resolves the picked
ontology's Turtle and builds `ontologyGuide.ontologyS3Uri` for you; a direct
`CreateSource` caller supplies the `.ttl` location itself and is not limited
to an ontology already in the namespace registry.

##### What can be picked (console)

The dropdown lists every ontology already registered to the namespace —
induced, loaded from the foundational catalog, or previously uploaded via the
**Ontology** page — regardless of type. A row is **selectable only once its
ingest has finished** (status `ready`); a row still embedding or that failed
to parse is shown and labelled (`⏳ Embedding…` / `⚠️ Ingest failed`) but
disabled. There is no additional type or acceptance-status restriction —
unlike grounding an induction run, an *accepted* proposal status is **not**
required here.

Picking an ontology downloads its Turtle and re-uploads it as part of this
source's own data, through the same path a direct `.ttl` upload uses. The
ontology is **copied, not referenced live** — a later edit to the namespace
ontology does not retroactively change a source that already selected it.
For the namespace's induced ontology, the copy is the version the namespace
serves (**Active**), not a newer one that is published but not deployed yet,
and a newly induced ontology is listed only once a version of it has been
deployed (see [Ontology versions](ontologies.md#ontology-versions)).

##### Align vs. strict: `ontologyGuide.authority`

| Authority | Effect |
|---|---|
| `align` (default) | Adopts the ontology's names for the entity classes and relationships it declares, seeding them into the extraction prompt. Facts the ontology does not cover are still extracted as before — nothing is dropped. |
| `strict` | Everything `align` does, **plus** drops any extracted fact that does not conform to the ontology's declared classes and properties. Produces a smaller, more tightly-typed graph, and can discard a large share of a corpus broader than the ontology. |

Choose `strict` when the ontology **is** the intended scope of the graph (a
regulatory or product taxonomy you want enforced). Choose `align` (the
default) when the ontology should steer naming without silently losing
content that falls outside it. The console surfaces only these two choices —
graphrag's `'off'` authority and its per-dimension `enforce_*` overrides are
not exposed.

##### Interaction with entity classes and topics

The ontology is **orthogonal** to `preferredEntityClassifications` /
`inferEntityClassifications` / `preferredTopics` above — none of those
controls are disabled, hidden, or silently overridden when an ontology is set:

- An explicit `preferredEntityClassifications` list still wins exactly as it
  does without an ontology; the ontology's classes are applied in addition,
  not instead.
- With `inferEntityClassifications: true` (the default) and an ontology set,
  corpus inference switches from **replace** to **extend** mode: the ontology
  seeds the vocabulary and inference adds domain terms the ontology does not
  declare, rather than discarding the ontology's classes the way plain
  corpus-inference replacement would (graphrag forbids that combination
  outright).
- `preferredTopics` is unaffected — the ontology guides both the entity-
  extraction and topic-assignment prompts on top of whatever topic steering
  you configure.

In the console this shows as a single note under the authority control ("The
ontology guides both the entity classes and the topics below.") — the Entity
classes / Topics fields stay fully editable alongside the ontology picker.

##### Effect on the extracted graph

With an ontology set, extracted entities and relationships that match a class
or property the ontology declares are tagged with that class's/property's IRI
from the ontology, linking the knowledge graph back to a shared vocabulary
rather than only a free-text label. In practice:

- **`align`** — the graph looks like an unguided (or vocabulary-guided)
  extraction, except that entities and relationships overlapping the
  ontology's vocabulary use its exact names and carry its class/property
  IRIs. Useful downstream for grounding, induction, and cross-source
  consistency. Content outside the ontology's scope is still extracted and
  typed as it would be without one — nothing is lost.
- **`strict`** — the graph is smaller and more uniform: only facts that fit
  the ontology's declared shape survive. A corpus substantially broader than
  the ontology can lose a large share of its content; use this when a
  narrower, strictly-typed graph is the actual goal rather than a superset of
  the source material.
- Either way, the resulting classes/relationships interoperate with
  [ontology induction](ontologies.md#unstructured-induction-documents) run on
  this source afterwards — induction sees the same typed vocabulary the
  extractor used, rather than having to re-derive it from scratch.

## Cross-Account Sources

For the full step-by-step on cross-account JDBC (network, credentials, secret policies) and cross-account Glue (IAM mode, Lake Formation, RAM sharing, VPC peering), see [Cross-Account Data Sources](cross-account-sources.md).

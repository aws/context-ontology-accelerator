# Role & Permission Management Guide

The Context Ontology Accelerator uses a two-layer authorization model: **Cedar policies** control which API actions a user can perform, and optional **data-level restrictions** on grants control which tables, columns and metrics they can access.

!!! tip "Full request/response schemas"
    For the complete request/response schema for every grants/roles
    endpoint below, see the **[API Reference](#/api-reference)** (Control
    Plane API → Grant management, Role management) — it's generated
    directly from the API contract and always current.

!!! important "Grants do not create or validate identities in your IdP"
    Granting a role in Context Ontology Accelerator **does not touch your identity
    provider (IdP)**. A grant records an authorization *intent* for a principal
    (a user email or a group name) — it does not create the user, verify that
    the user or group exists, or modify anything in Cognito or your external
    IdP.

>   A grant is only *evaluated* when a request arrives carrying a token. It
    takes effect when a user authenticates with a matching email (for `User`
    grants) or presents a matching `groups` claim in their JWT (for `Group`
    grants). Until then the grant simply lies dormant.

>   **This means you can grant a role to a principal who does not yet exist in
    the IdP, and the system will accept it.** This is expected behavior:

>   - (1) The principal must already exist in your IdP (or the group must already
      be present in the relevant users' token claims) for the grant to have any
      effect. Create the user/group in your IdP first.

>   - (2) Context Ontology Accelerator does **not** validate principal existence at
    grant time. For third-party/external IdPs it has no read access to the
    IdP's directory, so existence checks would require custom, per-deployment
    integration. Richer grant-time validation is tracked as a potential
    future enhancement.

>   - (3) Treat granting `platform-admin` with the same care as any privileged
    access: because there is no existence gate, double-check the email or
    group name before granting.

## Role Hierarchy

### Platform Roles (Global)

Platform roles apply across **all** namespaces without any namespace-specific grant.

| Role | Description |
|------|-------------|
| `platform-admin` | Full access to all actions on all resources in all namespaces |
| `platform-viewer` | Read-only access across all namespaces (view, query, search) |

### Namespace Roles (Scoped)

Namespace roles are granted per-namespace and only apply within that namespace.

| Role | Permissions |
|------|------------|
| `namespace-owner` | Full access within the namespace (manage, delete, grant permissions) |
| `namespace-maintainer` | Same as owner (functionally identical) |
| `data-steward` | Manage data sources, ontologies, metrics + read/query access |
| `data-analyst` | Read-only and schema-blind: query data, view metrics, search documents; no source or ontology schema |

### Permission Matrix

| Action | platform-admin | platform-viewer | namespace-owner | data-steward | data-analyst |
|--------|:-:|:-:|:-:|:-:|:-:|
| List namespaces | ✅ | ✅ | ✅ | ✅ | ✅ |
| View namespace | ✅ | ✅ | ✅ | ✅ | ✅ |
| Create namespace | ✅ | ❌ | ❌ | ❌ | ❌ |
| Update namespace | ✅ | ❌ | ✅ | ❌ | ❌ |
| Delete namespace | ✅ | ❌ | ✅ | ❌ | ❌ |
| Manage data sources | ✅ | ❌ | ✅ | ✅ | ❌ |
| Manage ontologies | ✅ | ❌ | ✅ | ✅ | ❌ |
| Manage metrics | ✅ | ❌ | ✅ | ✅ | ❌ |
| View source schema (sources, tables, SQL, metric SQL) | ✅ | ✅ | ✅ | ✅ | ❌ |
| View ontology schema (ontologies, graph, SPARQL) | ✅ | ✅ | ✅ | ✅ | ❌ |
| Query data | ✅ | ✅ | ✅ | ✅ | ✅ |
| Grant permissions | ✅ | ❌ | ✅ | ❌ | ❌ |

`data-analyst` is schema-blind: it can query and read metrics, but receives results only — no source or ontology schema (see [Cedar Policy Authoring](cedar-policy-authoring.md)).

## Managing Platform Grants

Platform grants are managed from the **Identity** page in the web app, or via
`POST /grants` (**CreatePlatformGrant**), `GET /grants` (**ListPlatformGrants**),
and `DELETE /grants/{grantId}` (**DeletePlatformGrant**) — see the
[API Reference](#/api-reference) for the full request/response schemas.
Grants accept either `principalType: "User"` (an email) or `"Group"`
(matching an IdP group name). Create calls are retry-safe with an optional `clientToken` — see [Retrying Creates Safely](namespaces.md#retrying-creates-safely).

!!! note
    The **Grant access** dialog on the Identity page validates only the
    *format* of the email or group name — it does not check whether that
    principal exists in your IdP (see "Grants do not create or validate
    identities in your IdP" above).
    A grant to a not-yet-provisioned user or group is accepted and becomes
    active once a matching identity authenticates.

## Managing Namespace Grants

Namespace grants are managed from the **Permissions** tab within a namespace,
or via `POST /namespaces/{namespaceId}/grants` (**CreateGrant**) — see the
[API Reference](#/api-reference) for the full request/response schema.
Create calls are retry-safe with an optional `clientToken` — see [Retrying Creates Safely](namespaces.md#retrying-creates-safely).

### Grant with Data-Level Restrictions

You can restrict **what data** a user can query by adding optional override
fields (`tableAllowlist`, `columnDenylist`, `allowedMetrics`) to the same
**CreateGrant** request. These restrictions are enforced independently of
Cedar: the SQL Firewall checks table and column access during query execution;
metric API, MCP and Serve boundaries check metric access before revealing or
changing metrics. See the [API Reference](#/api-reference) for the exact field
types.

| Field | Type | Effect |
|-------|------|--------|
| `tableAllowlist` | `list[string]` | Only these tables can be queried. Any other table reference is denied, and other tables' names are left out of the query trace and response metadata. |
| `columnDenylist` | `map[string, list[string]]` | These columns cannot be projected. `SELECT *` on a restricted table is denied, and so is a whole-row reference such as `SELECT to_json(c) FROM customers c`, a column alias list such as `FROM customers AS c(id, s)`, or a qualified name that is not a real column of the table (e.g. `c.row_to_json`), which PostgreSQL/Redshift would run as a function call on the row. A `JOIN … USING (col)` on a denied column is denied, and so is any `NATURAL JOIN` in a query over a restricted table, because it compares columns the query never names; write the join with an explicit `ON` condition instead. To decide this, the firewall reads the restricted table's columns from the source scan, so a table named in a `columnDenylist` must have been scanned; a column added since the last scan is queryable after a rescan plus the cache TTL (`SCL_TABLE_COLUMNS_TTL_S`, default 120 s). For a graph (`RDF_SPARQL`) source, key the entry by the source id and list full predicate IRIs; see [Denying predicates of a graph source](sources.md#denying-predicates-of-a-graph-source). |
| `allowedMetrics` | `list[string]` | Only these metrics (by name or existing metric id; a governed segment also by id) may be read, evaluated or written through the metric API, console and MCP. Other metrics read as absent; create, update, validate and import of an ungranted target return generic 403 before checking existence. `[]` denies all metrics. See [Deploying → Metric grants](deploying.md#metric-grants-allowedmetrics). |

Add a new metric name to the grant before creating or importing it. An existing
ID authorizes its current name, and does not authorize renaming it to an
ungranted name. An import that supplies an explicit ID and name must be
authorized for both. Metric ID aliases do not grant same-named segments.
A permitted existing ID can be an imported non-ULID key. Because names and IDs
share one string list, key-shaped entries (including apparent names) are
resolved in one bounded lookup of the current namespace's objects.
A missing list contributes no restriction; a declared empty
list contributes deny-all. If the grant cannot be read, requests fail closed
with 503. Local MCP requires authenticated caller context and otherwise
receives 403.

A restricted caller can poll an async import it queued under a strictly
enforced metric grant while that entire admission grant remains permitted.
The API returns its status and progress, with free-text errors and warnings
withheld because they lack per-metric provenance. Revoking any part of the
admission grant hides the job, even if that permission was unused by the
import. Legacy jobs, jobs owned by another user, and jobs queued without a
strict restricted admission grant read as absent.

Integrity checks on segment, dataset, entity and relationship mutations remain
in force. Their `in_use` refusal uses one fixed generic message, with no
dependent names, IDs or counts. The difference between success and refusal
(409 on delete) is authorized one-bit feedback that something depends on the
object, even when the dependent is outside the caller's metric grant.

A table entry can be a bare name or `database.table`:

- A **bare name** (`customers`) covers every table of that name the namespace can
  reach, in any database. If two Glue databases of one namespace each hold a
  `customers` table, one `customers` entry grants both.
- A **database-qualified name** (`crm_db.customers`, or
  `AwsDataCatalog.crm_db.customers`) covers only the table in that database, and
  only when the query names that database. A query that names the table bare, or
  through another database or catalog, does not match it. Use this form to grant
  one of two same-named tables. The SQL writer is told to name the database for
  such a table, so its queries match.

The same rules apply to the table keys of `columnDenylist`. A bare key denies the
columns in every table of that name; a `database.table` key denies them only where
the query names that database.

!!! note
    Data restrictions are **optional**. When omitted, the user has full query access to all data within their namespace (subject to Cedar action-level permissions).

### How Two-Layer Authorization Works

```
Request arrives
    │
    ▼
Layer 1: Cedar (API Gateway Authorizer)
    "Can this user call this API on this namespace?"
    │
    ├─ Deny → 403 Forbidden
    └─ Allow ▼
    │
Layer 2: SQL Firewall (at query execution)
    "Can this user access these specific tables/columns?"
    │
    ├─ Deny → Query denied with reason
    └─ Allow → Query executes
```

Both layers must allow for a query to succeed.

#### How restrictions combine

Two rules, one per layer:

- **Layer 1 (Cedar) is action-level and most-permissive.** Roles union: if any role
  the principal holds permits the action, it is allowed. Platform roles grant
  actions broadly — `platform-viewer` permits `query`, `translateQuery`,
  `searchDocuments`, `traverseGraph` and the read actions across *all* namespaces,
  and `platform-admin` permits every action on every resource.
- **Layer 2 (data restrictions) is most-restrictive.** Restrictions
  **accumulate and never dissolve**:
  - `columnDenylist` — a column is denied if **any** grant on that namespace denies
    it.
  - `tableAllowlist` / `allowedMetrics` — the union of the lists that grants
    actually **declare**. A grant that declares none contributes no constraint; it
    does *not* remove the constraints other grants declared. Access is unrestricted
    only when **no** grant declares a list.

Restrictions are also **namespace-scoped**: they come only from grants on the
namespace being queried, and a `GLOBAL`-scoped platform grant never participates.

**No role bypasses layer 2 — including `platform-admin`.** This mirrors how the
rest of the system already works: an explicit `Deny` beats any `Allow` in IAM,
`forbid` beats `permit` in Cedar, and this project's own `default.cedar` states
that its "no mutations unless ACTIVE" invariant is *not* a role-overridable default
even for `platform-admin`.

##### What this means in practice

| Grants held on `ns-Z` | Effective data restrictions |
|---|---|
| `data-analyst` with `columnDenylist: {customers: [ssn]}` | `ssn` denied |
| the same, **plus** `platform-admin` (GLOBAL) | `ssn` still denied |
| the same, **plus** `namespace-owner` on `ns-Z` (no restrictions) | `ssn` still denied |
| `data-analyst` allowing `[customers]` + `reviewer` allowing `[orders]` | both tables allowed |
| `platform-admin` only, no grant on `ns-Z` | none — no grant declares any |

The third row is the one worth internalising: **adding a broader role does not
widen data access.** To lift a restriction, revoke or amend the grant that carries
it. That is deliberate — the alternative silently disabled PII denylists whenever a
principal also held an unrestricted role on the same namespace.

Note the last row: restrictions are *sparse opt-in*. A principal with no grant on a
namespace has nothing to derive restrictions from, so `platform-admin` alone reads
without data-level limits. Restrict by attaching a restricted grant, not by
expecting platform roles to be limited by default.

**Break-glass.** If an operator genuinely needs to read past a restriction, amend
or issue the grant explicitly. That is recorded in the grants table — durable,
attributable, and revocable — rather than waived by configuration. There is no
configuration switch that relaxes the merge: the restrictive semantics are not
operator-overridable.

**Declared-empty restrictions.** An explicitly empty `tableAllowlist` (or
`allowedMetrics`) on a grant means "nothing permitted" — a deny-all restriction —
and is distinct from omitting the field, which means "no constraint from this
grant." Deny-all grants are created via the API by passing `[]` explicitly; the
web console's blank field intentionally omits the field (unrestricted). Listings
return the declared-empty value so a deny-all grant is never mistaken for an
unrestricted one.

### List Namespace Grants

`GET /namespaces/{namespaceId}/grants` — see **ListNamespaceGrants** in the
[API Reference](#/api-reference).

#### Data-Level Restrictions in the Grants Table (Web UI)

The **Permissions** tab renders each grant in a table that includes three
columns surfacing the data-level restrictions described above:

| Column | Source field | When unrestricted shows | Otherwise shows |
|--------|--------------|-------------------------|-----------------|
| **Allowed tables** | `tableAllowlist` | a muted **All** label (no table restriction) | one blue badge per allowed table |
| **Allowed metrics** | `allowedMetrics` | a muted **All** label (no metric restriction) | one blue badge per allowed metric |
| **Denied columns** | `columnDenylist` | a muted **None** label (no column denied) | each table followed by its denied columns as red badges |

The muted **All** / **None** labels mean **full access** for that dimension —
they are not "no access". A populated cell lists the specific tables/metrics
that are allowed, or the columns that are denied, so reviewers can audit
least-privilege at a glance without opening each grant.

### Revoke a Namespace Grant

`DELETE /namespaces/{namespaceId}/grants/{grantId}` — see **DeleteGrant** in
the [API Reference](#/api-reference).

## Group-Based Grants

Instead of granting roles to individual users, you can grant to **IdP groups** using the same **CreateGrant** request with `principalType: "Group"`. Any user whose token contains that group (via the `groups` claim) inherits the role.

This is the recommended approach for teams — it keeps access in sync with your identity provider without manual per-user grants.

## Viewing Your Own Grants

Any user can view their own grants via `GET /principals/{principalId}/grants`
— see **ListPrincipalGrants** in the [API Reference](#/api-reference).

## Listing Available Roles

`GET /roles` lists platform roles (**ListPlatformRoles**);
`GET /namespaces/{namespaceId}/roles` lists namespace roles
(**ListNamespaceRoles**) — see the [API Reference](#/api-reference) for both.

## Common Patterns

### Onboarding a new team

1. Create a namespace for the team
2. Grant `data-steward` to the team lead (User grant)
3. Grant `data-analyst` to the team's IdP group (Group grant)
4. Optionally add data restrictions for sensitive tables

### Restricting access to PII

Grant `data-analyst` to the group (e.g. `junior-analysts`) with a
`columnDenylist` covering the sensitive columns (e.g. `customers.ssn`,
`customers.date_of_birth`, `employees.salary`) — the same **CreateGrant**
request shown under "Grant with Data-Level Restrictions" above, targeted at
a `Group` principal.

### Platform-wide read-only access for auditors

Grant `platform-viewer` to an auditors group via `POST /grants` with
`principalType: "Group"` — see **CreatePlatformGrant** in the
[API Reference](#/api-reference).

`platform-viewer` does **not** relax namespace-scoped data restrictions, so it
composes with the PII pattern above: an auditor who also holds `data-analyst` with
a `columnDenylist` can reach every namespace but still cannot read the denied
columns. See "How restrictions combine" above.

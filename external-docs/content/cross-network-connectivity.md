# Cross-Network Connectivity

How to make an existing relational database reachable from your Context Ontology
Accelerator (COA) deployment when the database lives in a **different VPC** than
COA — whether that VPC is in the same account or another account, the same
Region or another Region.

This is the network half of onboarding a JDBC source. It is engine-agnostic:
the same peering / Transit Gateway / PrivateLink setup applies to
**PostgreSQL, Aurora (PostgreSQL and MySQL), MySQL, MariaDB, and SQL Server**.
Only the database port differs between engines.

For account-boundary concerns beyond the network path (sharing the credential
secret, cross-account catalog authorization), see
[Cross-Account Data Sources](cross-account-sources.md). This page is referenced
from there as the authoritative network walkthrough.

!!! note "When you do NOT need this page"
    If your database is already in the **same VPC** as COA, there is no routing
    to set up. Skip to [Open the database security group](#3-open-the-database-security-group)
    and add the inbound rules — one per COA security group, including the serve
    runtime group that metric queries use.

---

## Scenarios

| Situation | Connectivity | Notes |
|---|---|---|
| DB in COA's VPC | None needed | Deploy with the DB in COA's VPC; its SG allows the VPC CIDR |
| DB in a separate VPC, same account | VPC peering or Transit Gateway | Add routes both ways and open the DB SG (this page) |
| DB in a separate account | Peering / TGW + cross-account role & secret share | This page for the network path; [Cross-Account Data Sources](cross-account-sources.md) for credentials and catalog authorization |
| Overlapping CIDRs, or expose one endpoint only | PrivateLink | No cross-VPC routes needed |

---

## Why connectivity fails by default

COA runs its database work inside its **own VPC**:

- **Discovery / connection test** — the `{prefix}-sources-db-connector` Lambda,
  attached to COA's private subnets and the `{prefix}-lambda-sg` security group.
- **Federated query** — the Glue managed connector, using the
  `{prefix}-connector-sg` security group.
- **Metric and direct-JDBC table queries** — the serve runtime (Context
  Manager) on AgentCore, using the **serve runtime security group**. This group
  has no `{prefix}` name; find it by description (see
  [Find the serve runtime security group](#find-the-serve-runtime-security-group)).

!!! warning "The three groups do not have the same reach"
    `{prefix}-lambda-sg` allows egress on the database ports to **any**
    address, and `{prefix}-connector-sg` does too by default (narrowed to a
    list if you deploy with `-c connector_egress_cidrs=...`), so a connection
    test and a scan succeed as soon as there is a route and the database
    security group admits them.
    The serve runtime security group allows those ports **only to COA's own VPC
    CIDR** unless you deploy with the remote network's CIDRs
    ([context keys](#let-coa-manage-the-connectivity-cdk)). For a database
    outside COA's VPC this is the usual cause of a source that tests and scans
    green but whose metric and table questions time out — see
    [Symptom: scan works, queries time out](#symptom-scan-works-queries-time-out).

When you create a datasource, the connector first does a raw TCP connect to
`host:port` with a **10-second timeout**. If COA's VPC has no route to the
database's VPC, that connect never completes and you see:

```json
{"check": "network", "status": "failed",
 "message": "Network: cannot reach <host>:<port> — timed out"}
```

A timeout here is almost always one of:

1. **No route** between COA's subnets and the database's subnets (different VPCs).
2. **The database security group** does not allow inbound from COA's security group.
3. The database is in a **subnet/AZ** the chosen path does not reach.

A database wizard (for example, the RDS "create database" console flow) places
the instance in the account's **default VPC** unless you choose otherwise. COA
deploys into a **separate VPC** it creates. Those two VPCs have no connectivity
until you add it — which is what this page covers.

---

## Engine ports

The network path is identical for every engine; only the destination port
changes. Use the port your instance actually listens on (a custom port
overrides the default).

| Engine | `engine` value | Default port |
|---|---|---|
| PostgreSQL | `POSTGRESQL` | 5432 |
| Aurora PostgreSQL | `POSTGRESQL` | 5432 |
| MySQL | `MYSQL` | 3306 |
| MariaDB | `MYSQL` | 3306 |
| Aurora MySQL | `MYSQL` | 3306 |
| SQL Server | `SQLSERVER` | 1433 |
| Redshift | `REDSHIFT` | 5439 |
| Oracle | `ORACLE` | 1521 |
| Snowflake | `SNOWFLAKE` | 443 |
| Neptune | none: an `RDF_SPARQL` graph source, not a database engine (see [Sources](sources.md#registering-an-rdfsparql-graph-source)) | 8182 |

Which security groups you open depends on the engine, because Oracle and
Snowflake are queried only through Athena federation — see
[step 3](#3-open-the-database-security-group).

!!! note "MariaDB and Aurora use an existing engine value"
    COA has no separate `MARIADB` or `AURORA` engine. MariaDB speaks the MySQL
    wire protocol, so set `engine=MYSQL` and port `3306`. Aurora is
    wire-compatible with its underlying engine, so an Aurora PostgreSQL cluster
    is `engine=POSTGRESQL` (5432) and an Aurora MySQL cluster is `engine=MYSQL`
    (3306). Point `host` at the **cluster endpoint** (writer) for Aurora.

---

## Choose a connectivity path

| Path | Use when | Cost / effort |
|---|---|---|
| **VPC peering** | Both VPCs in the same Region; a handful of VPCs; CIDRs do not overlap | Lowest. No hourly charge; pay only for cross-AZ data |
| **Transit Gateway (TGW)** | Many VPCs, a hub-and-spoke network, or cross-Region | Hourly attachment + data processing charges |
| **PrivateLink** | You want to expose only the one database endpoint, not the whole VPC; overlapping CIDRs are acceptable | NLB + endpoint hourly + data charges |

!!! warning "Overlapping CIDRs block peering and TGW"
    VPC peering and Transit Gateway both require **non-overlapping** CIDR
    ranges between COA's VPC and the database VPC. If they overlap (two default
    VPCs are both `172.31.0.0/16`, for example), you must use **PrivateLink**,
    recreate one VPC with a different CIDR, or place the database behind an NLB.

The rest of this page walks through **VPC peering** end to end (the common
case), then summarizes TGW and PrivateLink. COA can also manage any of these
for you declaratively — see
[Let COA manage connectivity](#let-coa-manage-the-connectivity-cdk).

---

## Manual setup: VPC peering

You need four things in place. Gather these identifiers first:

| Value | How to find it |
|---|---|
| COA VPC id + CIDR | `aws ec2 describe-vpcs` filtered to COA's VPC, or the `{prefix}` stack outputs |
| COA connector subnets + route tables | the subnets the `{prefix}-sources-db-connector` Lambda and the Glue connector use |
| COA security groups | `{prefix}-lambda-sg` (discovery), `{prefix}-connector-sg` (federated query), and the serve runtime group (metric / direct-JDBC queries — [find it by description](#find-the-serve-runtime-security-group)) |
| Database VPC id + CIDR, subnets, route table(s), security group | from the RDS/Aurora instance's networking details |

!!! tip "Resolve COA's VPC and subnets from SSM"
    COA publishes them under `/{prefix}/{envName}/network/…` (for example
    `.../network/vpc-id`, `.../network/private-subnet-ids`). Note the prefix is
    spelled as two path parts: a deployment prefixed `accelerator-dev` publishes
    `/accelerator/dev/network/vpc-id`.

### Find the serve runtime security group

`{prefix}-lambda-sg` and `{prefix}-connector-sg` carry their prefix in the name.
The serve runtime group does not — the serve stack creates it with a
CloudFormation-generated name, so you look it up by its **description**, which
is always the fixed string `AgentCore Runtime - Context Manager`.

That description carries no prefix, so it matches **every** COA deployment in
the Region. Filter on COA's VPC as well, or a second deployment silently adds
its own group id to the result.

Run these in the account and Region COA is deployed in, replacing the two
values on the first line with your own:

```bash
# Deployment prefix and environment, as two separate SSM path parts:
# a deployment prefixed `accelerator-dev` is PREFIX=accelerator, ENV=dev.
PREFIX=accelerator; ENV=dev

COA_VPC=$(aws ssm get-parameter --name "/$PREFIX/$ENV/network/vpc-id" \
  --query Parameter.Value --output text)

SERVE_SG=$(aws ec2 describe-security-groups \
  --filters Name=description,Values="AgentCore Runtime - Context Manager" \
            Name=vpc-id,Values="$COA_VPC" \
  --query "SecurityGroups[].GroupId" --output text)

echo "COA VPC: $COA_VPC"
echo "serve runtime SG: $SERVE_SG"
```

Expect **exactly one** id in `$SERVE_SG`. If it is empty, either the serve stack
has not finished deploying or `PREFIX`/`ENV` do not match this deployment. If it
contains two space-separated ids, the VPC filter did not apply — check
`$COA_VPC` resolved to a VPC id (`vpc-…`) rather than an empty string.

### 1. Create and accept the peering connection

```bash
PCX=$(aws ec2 create-vpc-peering-connection \
  --vpc-id <coa-vpc-id> \
  --peer-vpc-id <db-vpc-id> \
  --peer-region <db-region> \
  --tag-specifications 'ResourceType=vpc-peering-connection,Tags=[{Key=Name,Value=coa-to-db}]' \
  --query 'VpcPeeringConnection.VpcPeeringConnectionId' --output text)

# Accept (run in the DB's account/Region if cross-account or cross-Region)
aws ec2 accept-vpc-peering-connection --vpc-peering-connection-id "$PCX"
```

Omit `--peer-region` when both VPCs are in the same Region. For a
**cross-account** peering, add `--peer-owner-id <db-account>`; the owner then
accepts it. Wait until the connection reports `Status.Code = active`.

### 2. Add routes on both sides

Peering carries traffic only where a route sends it. Add a route **in both
directions**, on every route table that serves the relevant subnets.

```bash
# COA side: for each route table serving COA's connector subnets,
# send the DB CIDR to the peering connection.
aws ec2 create-route --route-table-id <coa-connector-rtb> \
  --destination-cidr-block <db-vpc-cidr> \
  --vpc-peering-connection-id "$PCX"

# DB side: for each route table serving the DB subnets,
# send COA's CIDR back to the peering connection.
aws ec2 create-route --route-table-id <db-rtb> \
  --destination-cidr-block <coa-vpc-cidr> \
  --vpc-peering-connection-id "$PCX"
```

!!! warning "Cover every connector subnet"
    COA's connector subnets usually span two AZs, often with **different route
    tables**. Add the COA-side route to each. A missing route on one AZ's table
    produces an intermittent timeout that depends on which AZ the connector ENI
    landed in.

### 3. Open the database security group

Three different COA components connect to the database, each with its own
security group. Add **one inbound rule per group** on the **database's**
security group, allowing the engine port from that group (security-group
references work across a peering connection in the same Region):

| # | COA component | Security group | Needed for |
|---|---|---|---|
| 1 | Discovery / connection test / scan | `{prefix}-lambda-sg` | Registering the source and listing its tables |
| 2 | Federated (Athena) queries | `{prefix}-connector-sg` | Questions answered through the federated catalog |
| 3 | Metric and direct-JDBC table queries | serve runtime group ([find it](#find-the-serve-runtime-security-group)) | Metrics and table questions on a **PostgreSQL, MySQL, SQL Server or Redshift** source |

Use the port your instance listens on, from the
[engine table](#engine-ports) — `5432`, `3306`, `1433` or `5439`:

```bash
DB_SG=<db-security-group>
PORT=5432

# 1. discovery  2. federated queries  3. metric / direct-JDBC queries
# $SERVE_SG comes from "Find the serve runtime security group" above.
for SG in "<prefix>-lambda-sg-id" "<prefix>-connector-sg-id" "$SERVE_SG"; do
  aws ec2 authorize-security-group-ingress \
    --group-id "$DB_SG" --protocol tcp --port "$PORT" --source-group "$SG"
done
```

Pass security-group **ids** (`sg-…`), not names — `--source-group` takes a name
only for EC2-Classic. Resolve the two prefixed groups with:

```bash
aws ec2 describe-security-groups --output text \
  --filters Name=group-name,Values="<prefix>-lambda-sg","<prefix>-connector-sg" \
  --query "SecurityGroups[].[GroupName,GroupId]"
```

!!! note "Which engines use the serve runtime group"
    Only engines COA can execute directly take this path: PostgreSQL, MySQL,
    SQL Server and Redshift. **Snowflake and Oracle have no direct adapter**, so
    their metrics and table questions are routed through Athena federation and
    use `{prefix}-connector-sg` instead — the third rule changes nothing for
    them. This is also why the serve runtime group's egress covers only
    `5432, 3306, 1433, 5439`.

!!! warning "Omitting the serve runtime group is the common mistake"
    With only the first two rules in place, the source registers, the connection
    test passes and discovery lists tables — so the setup looks complete — while
    every metric question and every direct-JDBC table question times out. Add
    all three rules.

!!! note "SG references do not cross Regions"
    A security-group reference only works when both SGs are in the **same
    Region** (same-account or cross-account). For a **cross-Region** path,
    allow COA's VPC **CIDR** on the DB SG instead of referencing the SG.

`{prefix}-lambda-sg` and `{prefix}-connector-sg` already permit **egress** on
the standard database ports (`5432, 3306, 1433, 5439, 1521`), so you do not
normally touch their egress rules. `{prefix}-lambda-sg` allows them to any
address; `{prefix}-connector-sg` does too unless you deployed with
`-c connector_egress_cidrs=<cidr>[,...]`, which narrows its DB-port, OCSP and
HTTPS egress alike — a remote database's CIDR must then be in that list or
federated queries time out the same way.

!!! danger "The serve runtime group also needs egress to the remote network"
    The serve runtime group is the exception. It permits `5432, 3306, 1433,
    5439` **only to COA's own VPC CIDR** — it has no rule for a database outside
    that VPC. (There is deliberately no Oracle `1521` rule: Oracle has no direct
    adapter, so its queries go through Athena federation and
    `{prefix}-connector-sg`.) A database reached over
    **peering or Transit Gateway** therefore needs the remote CIDRs added to
    this group, which is what `jdbc_peer_cidrs` / `jdbc_tgw_cidrs` do
    ([context keys](#let-coa-manage-the-connectivity-cdk)). Without them the
    connection is dropped outbound: metric queries hang until they time out at
    60s, with no connection refused and nothing in the database's logs.

#### PrivateLink: admit the serve runtime group on the endpoint

PrivateLink needs no remote CIDR — the interface endpoint's ENIs sit in COA's
own private subnets, which the serve runtime group's VPC-CIDR egress already
covers. The **endpoint's** security group blocks it instead. With
`jdbc_privatelink_*`, COA creates `{prefix}-jdbc-privatelink-sg` and admits only
`{prefix}-lambda-sg` and `{prefix}-connector-sg` on the endpoint port. The serve
runtime group is never admitted, so discovery and federated queries work while
every metric and direct-JDBC table question times out.

Until COA admits the group itself, add the rule by hand:

```bash
PL_SG=$(aws ec2 describe-security-groups --output text \
  --filters Name=group-name,Values="<prefix>-jdbc-privatelink-sg" \
  --query "SecurityGroups[].GroupId")

# $SERVE_SG from "Find the serve runtime security group";
# the port is the jdbc_privatelink_port you deployed with.
aws ec2 authorize-security-group-ingress \
  --group-id "$PL_SG" --protocol tcp --port <jdbc_privatelink_port> \
  --source-group "$SERVE_SG"
```

That group is CDK-managed, so re-check the rule after a deployment that changes
the endpoint. A non-standard `jdbc_privatelink_port` additionally has no egress
rule on the serve runtime group (it covers only `5432, 3306, 1433, 5439`), and
no context key adds one.

### 4. Verify

Enable **DNS resolution** on the peering connection so the database's endpoint
hostname resolves from COA's VPC (otherwise the host resolves to nothing and
the connect fails even with routes in place):

```bash
aws ec2 modify-vpc-peering-connection-options \
  --vpc-peering-connection-id "$PCX" \
  --requester-peering-connection-options AllowDnsResolutionFromRemoteVpc=true \
  --accepter-peering-connection-options AllowDnsResolutionFromRemoteVpc=true
```

Recreate the datasource (or re-run its connection test). The `network` check
should now pass and move on to credentials and the database handshake. From a
host inside the database VPC you can also confirm the listener directly:

```bash
nc -vz <db-host> <port>      # expect "succeeded"
```

If the `network` check still times out, work through
[Troubleshooting](#troubleshooting).

---

## Transit Gateway (summary)

Use TGW for many VPCs or a cross-Region path. The security-group rule in
[step 3](#3-open-the-database-security-group) still applies (use a CIDR, not an
SG reference, across Regions).

1. Attach both COA's VPC and the database's VPC to the Transit Gateway
   (`aws ec2 create-transit-gateway-vpc-attachment` for each).
2. In the TGW route table, ensure each attachment can reach the other's CIDR
   (propagation or static routes).
3. In each VPC's **subnet** route tables, send the remote CIDR to the TGW
   (`--transit-gateway-id tgw-...` instead of `--vpc-peering-connection-id`).
4. Open the database security group on the engine port (step 3).

## PrivateLink (summary)

Use PrivateLink when CIDRs overlap or you want to expose only the one database
endpoint rather than route between whole VPCs.

1. In the **database** VPC, put a Network Load Balancer in front of the database
   (target the instance IP on the engine port) and create a **VPC endpoint
   service** pointing at that NLB.
2. In **COA's** VPC, create an **interface VPC endpoint** to that service in
   COA's connector subnets, with a security group that allows the engine port.
3. Point the datasource `host` at the **endpoint's DNS name** (enable private
   DNS, or use the generated `vpce-*.amazonaws.com` name).
4. The NLB security group / target health, not a peering route, governs
   reachability — no cross-VPC route table changes are needed.
5. Allow the **serve runtime group** inbound on the endpoint's security group,
   or metric and direct-JDBC table queries time out while discovery works. COA
   does not do this for you — see
   [PrivateLink: admit the serve runtime group on the endpoint](#privatelink-admit-the-serve-runtime-group-on-the-endpoint).

---

## Let COA manage the connectivity (CDK)

If COA **creates** its own VPC (the default — you did not pass a `vpc_id`
context key), it can provision the peering / TGW / PrivateLink **and the
routes** for you from CDK context. This keeps the network path in
infrastructure-as-code so a redeploy does not lose it.

Pass the context keys at deploy time (`-c key=value`) or in `cdk.json`:

=== "VPC peering"

    ```bash
    cdk deploy -c jdbc_peer_vpc_id=<db-vpc-id> \
               -c jdbc_peer_cidrs=<db-vpc-cidr>[,<cidr2>] \
               [-c jdbc_peer_owner_id=<db-account>] \
               [-c jdbc_peer_region=<db-region>]
    ```
    `jdbc_peer_vpc_id` and `jdbc_peer_cidrs` are **required together**;
    `jdbc_peer_cidrs` is comma-separated. Add `jdbc_peer_owner_id` for
    cross-account and `jdbc_peer_region` for cross-Region.

=== "Transit Gateway"

    ```bash
    cdk deploy -c jdbc_tgw_id=<tgw-id> \
               -c jdbc_tgw_cidrs=<remote-cidr>[,<cidr2>]
    ```

=== "PrivateLink"

    ```bash
    cdk deploy -c jdbc_privatelink_service=com.amazonaws.vpce.<region>.vpce-svc-xxxx \
               -c jdbc_privatelink_port=<port> \
               [-c jdbc_privatelink_private_dns=<name>]
    ```

COA wires the resulting routes and SG rules to the connector security groups
(`{prefix}-lambda-sg` and `{prefix}-connector-sg`) **and** adds egress on
`5432, 3306, 1433, 5439` to each CIDR in `jdbc_peer_cidrs` / `jdbc_tgw_cidrs`
on the serve runtime group. You still add the inbound rules on the **database**
security group (step 3) — that lives in the database's account/VPC, which COA
does not manage.

!!! tip "These keys are the supported way to give serve runtime its egress"
    The serve runtime group is created by the serve stack, so a rule you add to
    it by hand is outside the deployment and can be dropped when the stack
    updates or the runtime is replaced. Pass the CIDRs as context keys and
    redeploy instead.

!!! warning "Imported VPCs manage their own connectivity"
    If you deploy COA into an **existing** VPC (`-c vpc_id=<id>`), COA does
    **not** provision any peering/TGW/PrivateLink or routes — it assumes the
    imported VPC already brings its own. Set up the network path manually as in
    the sections above.

!!! danger "Manual routes are lost on VPC replacement"
    Routes and peering you add by hand (the manual sections above) are **not**
    tracked by COA's CDK. If a later `cdk deploy` replaces COA's VPC or subnets,
    those routes are gone and the datasource times out again. Prefer the context
    keys above for a COA-created VPC so the path is part of the stack.

!!! note "Integration-test automation"
    The maintainers' CI wires a cross-network path to companion test databases
    automatically as part of their internal pipeline. That test fixture is not
    part of the public mirror; the manual steps above are the supported path
    for your own databases.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `network ... cannot reach <host>:<port> — timed out` | No route, or DB SG does not allow COA's SG | Verify both-direction routes ([step 2](#2-add-routes-on-both-sides)) and the DB SG inbound rule ([step 3](#3-open-the-database-security-group)) |
| Network check passes intermittently | A route is missing on one of COA's AZ route tables | Add the DB-CIDR route to **every** connector-subnet route table |
| Peering stuck `pending-acceptance` | Not accepted (cross-account/Region) | Accept in the DB's account/Region |
| `create-route` fails `RouteAlreadyExists` | A route for that CIDR already exists | Confirm it targets the right peering/TGW; replace with `replace-route` if wrong |
| Timeout only cross-Region, SG reference rejected | SG references do not cross Regions | Allow COA's VPC **CIDR** on the DB SG instead of the SG id |
| Network passes, DB handshake fails | Credentials or TLS, not network | See [Sources](sources.md) and [Cross-Account](cross-account-sources.md) credential setup |
| Still timing out after routes + SG | Overlapping CIDRs silently misroute | Confirm COA and DB CIDRs do not overlap; if they do, use PrivateLink |
| Scan and connection test pass, metric / table questions time out | DB SG does not admit the serve runtime group, or that group has no egress to the database's network | [Symptom: scan works, queries time out](#symptom-scan-works-queries-time-out) |

### Symptom: scan works, queries time out

The source is `active`, its connection test passes and discovery lists its
tables, but metric questions and direct-JDBC table questions time out. The
discovery Lambda and the serve runtime use **different security groups**, so the
database path can be open for one and closed for the other.

!!! note "Check the engine first"
    This applies to **PostgreSQL, MySQL, SQL Server and Redshift** sources. An
    Oracle or Snowflake source is queried only through Athena federation, so its
    timeout is a `{prefix}-connector-sg` problem, not a serve runtime one — work
    through [step 3](#3-open-the-database-security-group) for that group
    instead.

Check both directions of the serve runtime path:

```bash
# Set PREFIX, ENV, COA_VPC and SERVE_SG as in
# "Find the serve runtime security group" above, then:
DB_SG=<db-security-group>
PORT=5432   # the engine port this source listens on

# Inbound: does the database admit the serve runtime group?
aws ec2 describe-security-group-rules \
  --filters Name=group-id,Values="$DB_SG" \
  --query "SecurityGroupRules[?!IsEgress].[FromPort,ToPort,ReferencedGroupInfo.GroupId,CidrIpv4]" \
  --output text

# Outbound: can the serve runtime group reach the database's network?
aws ec2 describe-security-group-rules \
  --filters Name=group-id,Values="$SERVE_SG" \
  --query "SecurityGroupRules[?IsEgress && FromPort==\`$PORT\`].CidrIpv4" \
  --output text
```

Expect the database's rules to reference `$SERVE_SG` (or a CIDR covering COA's
VPC) on the engine port, and the serve runtime's egress to list a CIDR that
contains the database's address. Fix whichever is missing: inbound with
[step 3](#3-open-the-database-security-group), outbound with the
[context keys](#let-coa-manage-the-connectivity-cdk) and a redeploy.

**On a PrivateLink path, check the endpoint's security group instead.** Both
commands above can look correct — the endpoint is inside COA's VPC, so the
egress rule is already there — while `{prefix}-jdbc-privatelink-sg` admits only
the discovery and connector groups:

```bash
PL_SG=$(aws ec2 describe-security-groups --output text \
  --filters Name=group-name,Values="<prefix>-jdbc-privatelink-sg" \
  --query "SecurityGroups[].GroupId")

aws ec2 describe-security-group-rules \
  --filters Name=group-id,Values="$PL_SG" \
  --query "SecurityGroupRules[?!IsEgress].[FromPort,ReferencedGroupInfo.GroupId]" \
  --output text
```

If `$SERVE_SG` is not among the referenced groups, that is the cause; see
[PrivateLink: admit the serve runtime group on the endpoint](#privatelink-admit-the-serve-runtime-group-on-the-endpoint).

!!! note "Cross-Region paths need CIDRs on both sides"
    A security-group reference does not cross Regions. For a database in
    another Region, allow COA's VPC CIDR on the database group rather than
    `$SERVE_SG`.

### Quick checklist

- [ ] COA VPC CIDR and database VPC CIDR **do not overlap**
- [ ] Peering/TGW/endpoint is **active**
- [ ] Route from COA connector subnets → DB CIDR, on **every** such route table
- [ ] Route from DB subnets → COA CIDR, on **every** such route table
- [ ] DB security group allows the engine port from `{prefix}-lambda-sg` (discovery), `{prefix}-connector-sg` (federated queries) **and the serve runtime group** (metric / direct-JDBC queries)
- [ ] **Peering / TGW:** serve runtime group has egress to the database's CIDR — deployed with `jdbc_peer_cidrs` / `jdbc_tgw_cidrs`, not just COA's own VPC CIDR
- [ ] **PrivateLink:** `{prefix}-jdbc-privatelink-sg` admits the serve runtime group on the endpoint port (COA admits only the discovery and connector groups)
- [ ] Datasource `host`/`port`/`engine` match the table in [Engine ports](#engine-ports) (Aurora → cluster endpoint; MariaDB → `MYSQL`; Neptune is registered as an `RDF_SPARQL` graph source, with no `engine`)

---

## Related

- [Sources](sources.md) — creating a JDBC datasource, credentials, discovery
- [Cross-Account Data Sources](cross-account-sources.md) — secret sharing and catalog authorization across accounts

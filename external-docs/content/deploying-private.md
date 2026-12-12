# Private Deployment Mode

Private mode deploys Context Ontology Accelerator (COA) with **no public entry
point**. People and agents reach COA only from your private network: a VPC, a
corporate network over AWS Direct Connect or VPN, or a peered or Transit
Gateway-attached VPC.

For a step-by-step walkthrough, see the
[Private Mode Setup Guide](private-mode-setup-guide.md). This page is the
reference: what changes, every setting, and troubleshooting.

## What changes

| Part | Public mode (default) | Private mode |
|---|---|---|
| Web app | CloudFront + S3 | Internal Application Load Balancer (ALB) + private S3 bucket, read through an S3 interface endpoint |
| REST API | API Gateway, public endpoint | API Gateway **PRIVATE** endpoint, invocable only through COA's `execute-api` interface endpoint |
| Query streaming and MCP (AgentCore) | Public AgentCore endpoint | Same AgentCore runtimes, reachable only through COA's (in option A, your VPC's) `bedrock-agentcore` interface endpoint |
| Entry point | `https://<cloudfront or custom domain>` | `https://<ui_domain>`, one origin for the app, `/api/*` and `/agentcore/*` |
| TLS certificate | us-east-1 (CloudFront) | Deploy region (the ALB) |
| WAF | CLOUDFRONT WebACL (edge-waf stack) | REGIONAL WebACL on the ALB (`private_waf`) |
| Outbound internet | NAT gateway | NAT gateway (unchanged) |
| Sign-in | Any supported IdP | Any supported IdP. The browser and the API authorizer still reach the IdP |

The internal ALB routes by path:

| Path | Goes to | Rewrite |
|---|---|---|
| `/agentcore/*` | `bedrock-agentcore` interface endpoint | `/agentcore` prefix dropped |
| `/api/*` | `execute-api` interface endpoint, then the private API | `/api/x` becomes `/<stage>/x` |
| `/*` | S3 interface endpoint, then the private web bucket | A path with no dot (an app route) becomes `/index.html` |

```mermaid
flowchart LR
  U[Browser or MCP client<br/>on your network] -->|HTTPS 443<br/>ingress_cidrs only| ALB[Internal ALB<br/>ui_domain]
  ALB -->|/agentcore/*| VA[bedrock-agentcore<br/>endpoint]
  ALB -->|/api/*| VE[execute-api<br/>endpoint]
  ALB -->|/*| VS[S3 interface<br/>endpoint]
  VA --> CM[AgentCore runtimes<br/>Context Manager, MCP]
  VE --> API[Private REST API]
  VS --> B[Private web bucket]
```

### Locks

Each backend refuses callers that do not come through COA's own endpoint:

- **API Gateway**: the resource policy allows `execute-api:Invoke` only when
  `aws:SourceVpce` is COA's `execute-api` endpoint, and denies every other source.
- **AgentCore**: each runtime and its `DEFAULT` endpoint has a resource policy
  that allows the invoke actions (`InvokeAgentRuntime*`) only through COA's (in option A, your VPC's) `bedrock-agentcore`
  endpoint and denies every other source. A valid token on the public AgentCore
  URL is refused with 403.
- **Web bucket**: Block Public Access is on, and the bucket policy allows
  `s3:GetObject` only through COA's S3 interface endpoint.

COA's own callers (the Data Layer API, the MCP runtime calling the Context
Manager) run in the VPC and use the same endpoints, so they pass the locks.

### Fail-closed synth checks

In private mode, `cdk synth` fails if any stack would add a public entry point
or drop a lock: a CloudFront distribution, an internet-facing load balancer, a
security group open to `0.0.0.0/0` or `::/0`, a REST API that is not PRIVATE, a
Lambda function URL, an AgentCore runtime without both resource policies, a JWT
authorizer or VPC network mode, or a front door without its probes and
target-health alarms.

## Settings

Set these as environment variables for `make deploy-dev` (or the CDK context
keys in brackets).

| Variable (context key) | Required | Value |
|---|---|---|
| `SCL_DEPLOYMENT_MODE` (`deployment_mode`) | Yes | `private` (default `public`) |
| `SCL_UI_DOMAIN` (`ui_domain`) | Yes | The name people type, for example `coa.corp.example.com` |
| `SCL_UI_CERT_ARN` (`ui_cert_arn`) | Yes | ACM certificate for `ui_domain`, **in the deploy region**. A certificate imported from your private CA works |
| `SCL_INGRESS_CIDRS` (`ingress_cidrs`) | Yes | Comma-separated CIDRs allowed to reach the ALB on 443. `0.0.0.0/0` and `::/0` are refused |
| `SCL_PRIVATE_ZONE_ID` (`private_zone_id`) | No | Route 53 private hosted zone for `ui_domain`. COA adds an alias record. Without it, point `ui_domain` at the `AlbDnsName` output yourself |
| `SCL_PRIVATE_WAF` (`private_waf`) | No | `on` (default) or `off`: a REGIONAL WAF on the ALB. It also holds the per-user rate limit (2,000 requests per 5 minutes per source IP): behind the ALB the API's own WAF sees only the ALB's addresses, so it has no per-IP rule in private mode. With `off` there is no per-user rate limit |
| `SCL_AGENTCORE_VPC_ENDPOINT_ID` (`agentcore_vpc_endpoint_id`) | With `SCL_VPC_ID` | The imported VPC's `com.amazonaws.<region>.bedrock-agentcore` interface endpoint (private DNS on). See [Option A](#option-a-coa-in-your-vpc) |

In private mode the public custom-domain settings (`SCL_API_DOMAIN`,
`SCL_API_CERT_ARN`, `SCL_HOSTED_ZONE_ID`) are not used, and a REST API custom
domain is refused: the ALB is the only front door.

## Network options

### Option A: COA in your VPC

Set `SCL_VPC_ID` (see [Deploying into an existing VPC](deploying.md#deploying-into-an-existing-vpc))
plus the settings above. COA adds the `execute-api` and S3 interface endpoints
(private DNS off) and the ALB. Your VPC provides:

- the `aoss-data` endpoint (`SCL_AOSS_VPC_ENDPOINT_ID`), as for any imported VPC;
- a `bedrock-agentcore` interface endpoint with private DNS on
  (`SCL_AGENTCORE_VPC_ENDPOINT_ID`), in the same Availability Zones as COA's
  private subnets, one subnet per zone. Its security group must allow HTTPS
  from the VPC CIDR (the ALB and COA's runtimes call it). The deploy stops
  with a message naming any of COA's private subnets the endpoint is not in;
  AgentCore is not in every Availability Zone, so pin COA to supported subnets
  with `vpc_subnet_ids` if needed;
- a route from your users' network to the VPC.

### Option B: COA's own VPC, connected to yours

Leave `SCL_VPC_ID` unset. COA creates the VPC and every endpoint. Connect your
network with a Transit Gateway attachment, a Site-to-Site VPN, or VPC peering,
and set `SCL_INGRESS_CIDRS` to your users' ranges. Pick a `SCL_VPC_CIDR` that
does not overlap your network.

## Sign-in (IdP) notes

The browser signs in at your IdP as in public mode. Register
`https://<ui_domain>` as the app's origin:

- **Cognito** (COA default): COA sets the callback URLs to
  `https://<ui_domain>/authenticate/` itself.
- **Okta**: add `https://<ui_domain>/authenticate/` as a sign-in redirect URI,
  `https://<ui_domain>/` as a sign-out redirect URI, and `https://<ui_domain>`
  as a **Trusted Origin** with CORS on. Check that the authorization server's
  access policy includes the COA app, and that the token audience matches the
  COA client.
- **Microsoft Entra ID**: add `https://<ui_domain>/authenticate/` as a
  single-page application redirect URI.

The API authorizer (in the VPC) fetches the IdP's signing keys (JWKS) over the
NAT gateway. Allow that outbound route.

## Monitoring

Private mode adds a `<prefix>-<env>-private-front-door` CloudWatch dashboard and
these alarms:

| Alarm | Meaning |
|---|---|
| `private-alb-<web\|api\|agentcore>-no-healthy-targets` | A target group has no healthy endpoint IP. Users see 502/503 |
| `private-alb-5xx-rate` | More than 5% of requests answered 5XX |
| `private-alb-waf-blocked-spike` | The ALB WAF blocked an unusual number of requests |
| `private-inside-probe-failing` | The in-VPC probe could not load `/`, a deep link or `/api/health` through the ALB |
| `private-entry-point-reachable` | **Security.** The public API URL, the public AgentCore URL or the ALB answered from outside the VPC |
| `private-api-403` | The private API answered 403 (an empty `vpceId` in `ApiAccessLogs` means a caller outside COA's endpoint) |
| `private-authorizer-jwks-fetch-failed` | The API authorizer could not fetch the IdP's JWKS |

The probe alarms also fire when a probe stops reporting. ALB access logs go to
the `alb-logs` bucket, and WAF logs to `aws-waf-logs-<prefix>-<env>-alb` (the
`Authorization` header is redacted).

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Browser cannot reach `https://<ui_domain>` | DNS not pointing at the ALB, or your network has no route | Check the `AlbDnsName` output and your DNS record. On a corporate VPN, check that the VPN routes the VPC CIDR and resolves the private zone |
| Connection to `ui_domain` times out | Client IP not in `SCL_INGRESS_CIDRS` | Add the range and deploy again |
| 403 from the ALB | The WAF blocked the request | Check the WAF logs (`aws-waf-logs-<prefix>-<env>-alb`) |
| 502/503 on `/`, `/api` or `/agentcore` | Unhealthy targets: endpoint ENI IPs changed or the endpoint is down | Check `HealthyHostCount` per target group. Deploy again: the IP lookup re-runs when the endpoint's ENIs change |
| Playground or MCP fails with 403 `explicit deny` | A caller reached AgentCore outside COA's endpoint, for example an MCP client using the public AgentCore URL | Use `https://<ui_domain>/agentcore`: in `mcp-proxy`, set `SCL_AGENTCORE_BASE_URL` |
| Every API call answers 401 | The authorizer cannot fetch the IdP's JWKS | Check the `private-authorizer-jwks-fetch-failed` alarm and the NAT route |
| Okta returns `access_denied` | The authorization server's access policy excludes the COA app | Add the app to the policy rules |
| Sign-in loops back to the IdP | Redirect URI or trusted origin not registered for `ui_domain` | See [Sign-in (IdP) notes](#sign-in-idp-notes) |

## Switching modes

Switching an existing deployment between modes in place is not tested yet.
Destroy the deployment (`make destroy-dev` with the same settings), then deploy
in the other mode. API Gateway cannot change a PRIVATE API straight to the
default EDGE type; if you try an in-place switch, also set
`SCL_API_ENDPOINT_TYPE=REGIONAL`. A public custom-domain certificate for the UI
must be in us-east-1.

# Private Mode Setup Guide

This guide takes an administrator from nothing to a working private deployment
of Context Ontology Accelerator (COA): no public entry point, reachable only
from your network. For what private mode changes and every setting, see
[Private Deployment Mode](deploying-private.md).

Plan about two hours, most of it the first deploy.

## 1. Prerequisites

| # | You need | Check |
|---|---|---|
| 1 | Everything in [Deploying](deploying.md#prerequisites): AWS account, tools, CDK bootstrap | `make deploy-dev` works in public mode, or you have followed that page up to "Deploy" |
| 2 | A private DNS name for COA, for example `coa.corp.example.com` | You can create a record for it |
| 3 | A TLS certificate for that name in ACM, **in the deploy region** | `aws acm describe-certificate --certificate-arn <arn>` shows `ISSUED` |
| 4 | The CIDR ranges your users (and MCP clients) connect from | For example `10.0.0.0/8` |
| 5 | A route from those ranges to COA's VPC | See step 2 |
| 6 | An admin on your IdP (Okta, Microsoft Entra ID), unless you use COA's Cognito | You can add redirect URIs |

A certificate from your private CA works: import it with
`aws acm import-certificate`. Browsers must trust that CA.

## 2. Pick a network option

| | Option A: COA in your VPC | Option B: COA's own VPC |
|---|---|---|
| Who creates the VPC | You | COA |
| You also provide | `aoss-data` and `bedrock-agentcore` interface endpoints | A Transit Gateway attachment, Site-to-Site VPN, or peering to your network |
| Pick it when | Your network team owns VPCs and endpoints | You want COA to own its network |

### Option A: endpoints to create first

COA needs two interface endpoints in your VPC, both with private DNS on, in the
same private subnets COA will use (one per Availability Zone):

```bash
REGION=us-west-2
VPC_ID=vpc-0abc123
SUBNETS="subnet-0aaa subnet-0bbb"           # COA's private subnets, one per AZ
SG_ID=sg-0123                               # allows TCP 443 from the VPC CIDR

for SVC in aoss-data bedrock-agentcore; do
  aws ec2 create-vpc-endpoint --region "$REGION" \
    --vpc-id "$VPC_ID" --vpc-endpoint-type Interface \
    --service-name "com.amazonaws.$REGION.$SVC" \
    --subnet-ids $SUBNETS --security-group-ids "$SG_ID" \
    --private-dns-enabled \
    --query VpcEndpoint.VpcEndpointId --output text
done
```

Note the two endpoint IDs for step 4.

### Option B: connect your network

Deploy first (step 5), then attach COA's VPC to your network. For a Transit
Gateway:

```bash
COA_VPC=$(aws ssm get-parameter --name /coa/dev/network/vpc-id --query Parameter.Value --output text)
COA_SUBNETS=$(aws ssm get-parameter --name /coa/dev/network/private-subnet-ids --query Parameter.Value --output text | tr , ' ')

aws ec2 create-transit-gateway-vpc-attachment \
  --transit-gateway-id tgw-0123 --vpc-id "$COA_VPC" --subnet-ids $COA_SUBNETS

# For each private route table of COA's VPC: send your users' range to the TGW.
aws ec2 create-route --route-table-id rtb-0123 \
  --destination-cidr-block 10.0.0.0/8 --transit-gateway-id tgw-0123
```

Your network team adds the return route (COA's VPC CIDR, default `10.0.0.0/16`)
on their side. Pick `SCL_VPC_CIDR` so it does not overlap your network.

## 3. Create the certificate

Request one from ACM (needs DNS validation), or import one from your CA:

```bash
aws acm import-certificate --region us-west-2 \
  --certificate fileb://coa.crt --private-key fileb://coa.key \
  --certificate-chain fileb://ca-chain.crt \
  --query CertificateArn --output text
```

## 4. Set the private-mode values

Option A:

```bash
export AWS_REGION=us-west-2
export SCL_DEPLOYMENT_MODE=private
export SCL_UI_DOMAIN=coa.corp.example.com
export SCL_UI_CERT_ARN=arn:aws:acm:us-west-2:111122223333:certificate/abcd-...
export SCL_INGRESS_CIDRS=10.0.0.0/8
export SCL_VPC_ID=vpc-0abc123
export SCL_AOSS_VPC_ENDPOINT_ID=vpce-0aoss...
export SCL_AGENTCORE_VPC_ENDPOINT_ID=vpce-0agentcore...
# Optional: a Route 53 private hosted zone for coa.corp.example.com
# export SCL_PRIVATE_ZONE_ID=Z0123456789ABCDEFGHIJ
```

Option B:

```bash
export AWS_REGION=us-west-2
export SCL_DEPLOYMENT_MODE=private
export SCL_UI_DOMAIN=coa.corp.example.com
export SCL_UI_CERT_ARN=arn:aws:acm:us-west-2:111122223333:certificate/abcd-...
export SCL_INGRESS_CIDRS=10.0.0.0/8
export SCL_VPC_CIDR=10.42.0.0/16
```

## 5. Deploy

```bash
make deploy-dev
```

Synth stops with a clear message if a value is missing or unsafe (for example
`SCL_INGRESS_CIDRS=0.0.0.0/0`, or a certificate in another region). When the
deploy ends, note the `AlbDnsName` output of the `<prefix>-dev-web` stack.

## 6. Point DNS at the ALB

With `SCL_PRIVATE_ZONE_ID`, COA created the record: skip this step.

Otherwise create a CNAME in your private DNS:

```text
coa.corp.example.com.  CNAME  internal-coa-dev-....us-west-2.elb.amazonaws.com.
```

On a corporate VPN, check that VPN clients resolve this name and route to
COA's VPC.

## 7. Register COA with your IdP

| IdP | Do this |
|---|---|
| Cognito (COA default) | Nothing: COA sets the callback URLs to `https://<ui_domain>/authenticate/` |
| Okta | In the app: sign-in redirect URI `https://<ui_domain>/authenticate/`, sign-out redirect URI `https://<ui_domain>/`. In **Security > API > Trusted Origins**: add `https://<ui_domain>` with CORS on. In the authorization server's **Access Policies**: make sure a rule covers the COA app |
| Microsoft Entra ID | In the app registration, **Authentication**: add `https://<ui_domain>/authenticate/` as a single-page application redirect URI |

## 8. First sign-in

From a machine inside `SCL_INGRESS_CIDRS`, open `https://<ui_domain>` and sign in.

## 9. Verify

From inside your network:

```bash
D=coa.corp.example.com
curl -sS -o /dev/null -w '%{http_code}\n' "https://$D/"                      # 200
curl -sS -o /dev/null -w '%{http_code}\n' "https://$D/namespaces/anything"   # 200 (app route)
curl -sS "https://$D/api/health"                                             # {"status":"ok"}
```

From outside your network (for example a laptop off VPN):

```bash
API_ID=$(aws apigateway get-rest-apis --query "items[?name=='coa-dev-api'].id | [0]" --output text)
curl -sS -o /dev/null -w '%{http_code}\n' \
  "https://$API_ID.execute-api.$AWS_REGION.amazonaws.com/prod/health"       # no connection, or 403 ForbiddenException
curl -sS -m 5 "https://$D/" || echo "not reachable (expected)"
```

Then check in the app:

| Check | Expected |
|---|---|
| The console loads and lists namespaces | Yes |
| A Playground question streams an answer | Yes |
| CloudWatch dashboard `<prefix>-dev-private-front-door` | Healthy targets for web, api and agentcore |
| Alarm `private-entry-point-reachable` | OK |

## 10. MCP clients

MCP clients use the same front door. In `mcp-proxy`, set:

```bash
export SCL_AGENTCORE_BASE_URL=https://coa.corp.example.com/agentcore
```

The MCP page of the console shows the private endpoint URL to copy.

## 11. Switching back to public mode

See [Switching modes](deploying-private.md#switching-modes).

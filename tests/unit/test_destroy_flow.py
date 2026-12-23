# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Flow tests for scripts/destroy.sh against fake `aws` and `pnpm`, one scenario per
teardown seen on COA dev deployments."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "destroy.sh"


def _failed(logical: str, physical: str, rtype: str, reason: str) -> str:
    return (
        f'{{"LogicalResourceId":"{logical}","PhysicalResourceId":"{physical}",'
        f'"ResourceType":"{rtype}","ResourceStatus":"DELETE_FAILED","ResourceStatusReason":"{reason}"}}'
    )


_SG = _failed("McpSGB45EC69C", "sg-mcp", "AWS::EC2::SecurityGroup", "resource sg-mcp has a dependent object")
_RUNTIME = _failed("McpRuntimeC9F015E5", "coa_dev_mcp_server-BBB", "AWS::BedrockAgentCore::Runtime", "Access denied")
_ACCOUNT = "123456789012"
_STORAGE_LOGS = f"coa-dev-storage-logs-{_ACCOUNT}"
_BUCKET = _failed("AccessLogsBucketCD784A59", _STORAGE_LOGS, "AWS::S3::Bucket", "The bucket is not empty")
_MCP_FAILURES = {
    "pinned": _SG,
    "wait": _SG,
    "runtime": _RUNTIME,
    "rerun": _RUNTIME,
    "rerundeleting": _RUNTIME,
    "unknown": _failed("SomeRole", "role", "AWS::IAM::Role", "Internal failure"),
    "rtfailed": _RUNTIME,
}
# A bucket of the stack that is not failing, and a failing Custom::S3AutoDeleteObjects whose physical id
# is the request id of its Create (the CDK handler returns none), not its bucket.
_STORAGE_LOGS_LIVE = _failed("AccessLogsBucketCD784A59", _STORAGE_LOGS, "AWS::S3::Bucket", "").replace(
    '"DELETE_FAILED"', '"CREATE_COMPLETE"'
)
_TAG_RACE_REQUEST_ID = "5f0b1c2d-3e4f-4a5b-8c6d-7e8f9a0b1c2d"
# Two of the stack's buckets whose logical ids both match the custom resource's.
_TWO_LOGS_LIVE = (
    _STORAGE_LOGS_LIVE,
    _STORAGE_LOGS_LIVE.replace("AccessLogsBucketCD784A59", "AccessLogsBucket0F0F0F0F"),
)
_NO_TAG_SET = "Message returned: NoSuchTagSet: The TagSet does not exist"


def _tag_race(reason: str, *stack_buckets: str) -> str:
    custom = _failed(
        "AccessLogsBucketAutoDeleteObjectsCustomResource1A2B3C4D",
        _TAG_RACE_REQUEST_ID,
        "Custom::S3AutoDeleteObjects",
        reason,
    )
    return ",".join([custom, *stack_buckets])


# The storage stack's refilled access-log bucket (bucket* scenarios).
_STORAGE_FAILURES = {
    "bucket": _BUCKET,
    "bucketdeny": _BUCKET,
    "bucketflaky": _BUCKET,
    "bucketstack": _BUCKET,  # the stack is in another account
    "bucketlookup": _BUCKET,  # the stack's account cannot be read
    "bucketwarn": _BUCKET,  # the account lookup succeeds with a warning on stderr
    # the sources stack's bucket name, failing in the storage stack
    "bucketname": _failed(
        "AccessLogsBucketCD784A59", f"coa-dev-sources-logs-{_ACCOUNT}", "AWS::S3::Bucket", "The bucket is not empty"
    ),
    # the log bucket failed on an earlier run (an old event); something else fails now
    "bucketpast": _failed("SomeRole", "role", "AWS::IAM::Role", "Internal failure"),
    # buckettag*: the CDK auto-delete custom resource could not read its bucket's tags (denied, or
    # none), with the bucket found among the stack's resources, missing, or ambiguous.
    "buckettag": _tag_race("Failed to empty the bucket: GetBucketTagging AccessDenied", _STORAGE_LOGS_LIVE),
    "buckettagset": _tag_race(_NO_TAG_SET, _STORAGE_LOGS_LIVE),
    "buckettagnone": _tag_race("Failed to empty the bucket: GetBucketTagging AccessDenied"),
    "buckettagtwo": _tag_race("Failed to empty the bucket: GetBucketTagging AccessDenied", *_TWO_LOGS_LIVE),
    "buckettagsetnone": _tag_race(_NO_TAG_SET),
    "buckettagsettwo": _tag_race(_NO_TAG_SET, *_TWO_LOGS_LIVE),
    # a confirmed bucket S3 will not empty, and the closing report's own lookup warns or fails
    "bucketreportwarn": _BUCKET,
    "bucketreportfail": _BUCKET,
}
# The web stack's two refilled access-log buckets (web* scenarios); webname's second is not the stack's.
_UI_LOGS_FAILURE = _failed("UiAccessLogsBucket1A2B3C4D", f"coa-dev-ui-logs-{_ACCOUNT}", "AWS::S3::Bucket", "not empty")
_WEB_FAILURES = {
    "webflaky": _UI_LOGS_FAILURE
    + ","
    + _failed("CfAccessLogsBucket5E6F7A8B", f"coa-dev-cf-logs-{_ACCOUNT}", "AWS::S3::Bucket", "not empty"),
    "webname": _UI_LOGS_FAILURE
    + ","
    + _failed("CfAccessLogsBucket5E6F7A8B", _STORAGE_LOGS, "AWS::S3::Bucket", "not empty"),
}
_WEB_FAILURES["webdeny"] = _WEB_FAILURES["webflaky"]  # both confirmed; S3 refuses to empty the first
_SUBNET = _failed("Subnet1", "subnet-1", "AWS::EC2::Subnet", "The subnet has dependencies and cannot be deleted.")
_NAMESPACE = _failed("Ns", "ns-1", "AWS::ServiceDiscovery::PrivateDnsNamespace", "Namespace has services")
_NETWORK_SG = _failed(
    "LambdaSG9DBFCFB7", "sg-lambda", "AWS::EC2::SecurityGroup", "resource sg-lambda has a dependent object"
)
_CONNECTOR_SG = _failed(
    "ConnectorSG4C9B3C14", "sg-connector", "AWS::EC2::SecurityGroup", "resource sg-connector has a dependent object"
)
_NETWORK_FAILURES = {
    "netfail": _NAMESPACE,
    "heldnetfail": _NAMESPACE,
    "netsgpinned": _NETWORK_SG,
    "glue_held": _CONNECTOR_SG,
    "glue_rolealias_sg": _CONNECTOR_SG,
}

# Fake AWS CLI. State lives in files under $FAKE_STATE so a scenario can move
# through "failed once, then fixed" the way the real stacks do.
_FAKE_AWS = textwrap.dedent(
    r"""
    #!/usr/bin/env bash
    S=$FAKE_SCENARIO; ST=$FAKE_STATE
    echo "aws $*" >> "$ST/calls.log"
    a="$*"
    gone() { echo "An error occurred (ValidationError): Stack with id $1 does not exist" >&2; exit 254; }
    # AgentCore still holds the runtime security groups' ENIs.
    billable="contains(['AWS::EC2::NatGateway','AWS::EC2::EIP','AWS::EC2::VPCEndpoint'], ResourceType)"
    held() {
      case "$S" in
        pinned|wait|runtime|retry|imported|natleft|heldnetfail|netsgpinned|listfail|throttle) return 0 ;;
        lambdapinned|foreigneni|glue_agentcore) return 0 ;;
        gd_held|gd_heldnoflag|gd_sgonly|gd_recreated|gd_vpclookupfail|gd_epdeny) return 0 ;;
        released)  # AWS lets go during the ENI wait
          [ -f "$ST/network-deleting" ] || return 0
          n=$(cat "$ST/eni-lookups" 2>/dev/null || echo 0); echo $((n + 1)) > "$ST/eni-lookups"
          [ "$n" -lt 4 ]; return ;;
      esac
      return 1
    }
    # Federated Glue connections, "<name>:<status>:<prefix-env of its role>:<security group>".
    GLUE_OURS=coadevds_0123456789abcdef
    denied() { echo "An error occurred (AccessDeniedException) when calling the $1 operation" >&2; exit 254; }
    glue_connections() {
      ours=$GLUE_OURS
      case "$S" in
        glue_inprogress) echo "$ours:IN_PROGRESS:coa-dev:sg-connector" ;;
        glue_several)  # three of ours; aliases (same name shape, other role), a sibling, another group
          echo "$ours:READY:coa-dev:sg-connector coadevds_fedcba9876543210:FAILED:coa-dev:sg-connector
            coadevds_00112233445566aa:READY:coa-dev:sg-connector coadevds_aaaaaaaaaaaaaaaa:READY:COA-dev:sg-alias
            coadevds_bbbbbbbbbbbbbbbb:READY:coa-d-ev:sg-alias2 coadev1ds_cccccccccccccccc:READY:coa-dev-1:sg-sibling
            coadevds_dddddddddddddddd:READY:coa-dev:sg-other demo-pg:READY:demo:sg-connector" ;;
        glue_rolealias_sg) echo "coadevds_aaaaaaaaaaaaaaaa:READY:COA-dev:sg-connector" ;;  # an alias's, on our group
        glue_foreign_available_eni) echo "demo-pg:READY:demo:sg-connector" ;;
        glue_dangling|glue_orphancatalog|glue_nosg) ;;  # deleted by an earlier run, which left the rest
        glue_*) echo "$ours:READY:coa-dev:sg-connector" ;;
      esac
    }
    rt=coa_dev; [ "$S" = otherenv ] && rt=coa_dev_b  # otherenv: a sibling env took over the pointers
    # GuardDuty Runtime Monitoring's endpoint and security group (gd_* scenarios), as
    # describe-vpc-endpoints / describe-security-groups rows: id, service or name, VPC, owner, tag.
    gds=com.amazonaws.us-east-1.guardduty-data
    gd_endpoints() {
      case "$S" in
        gd_othervpc) printf 'vpce-gd\t%s\tvpc-other\t123456789012\ttrue\n' "$gds"; return ;;
        gd_forged) printf 'vpce-s3\tcom.amazonaws.us-east-1.s3\tvpc-123\t123456789012\ttrue\n'; return ;;
        gd_untagged) printf 'vpce-gd\t%s\tvpc-123\t123456789012\tNone\n' "$gds"; return ;;
        gd_otherowner) printf 'vpce-gd\t%s\tvpc-123\t999999999999\ttrue\n' "$gds"; return ;;
        gd_sgonly|gd_sgname|gd_step7|gd_imported|gd_vpclookupfail|gd_epdeny) return ;;
        gd_*) ;;
        *) return ;;
      esac
      if [ ! -f "$ST/gd-ep-deleted" ] || [ "$S" = gd_slow ]; then  # gd_slow: still deleting
        printf 'vpce-gd\t%s\tvpc-123\t123456789012\ttrue\n' "$gds"
      elif [ "$S" = gd_recreated ] && [ -f "$ST/network-deleting" ] && [ ! -f "$ST/gd-ep2-deleted" ]; then
        printf 'vpce-gd2\t%s\tvpc-123\t123456789012\ttrue\n' "$gds"  # put back while the network stack deletes
      fi
    }
    gd_sgs() {
      case "$S" in
        gd_sgname) printf 'sg-gdx\tGuardDutyManagedSecurityGroup-vpc-other\tvpc-123\t123456789012\ttrue\n'
          printf 'sg-gdy\tlaunch-wizard-1\tvpc-123\t123456789012\ttrue\n'; return ;;
        gd_othervpc|gd_forged|gd_step7|gd_imported) return ;;
        gd_*) [ -f "$ST/gd-sg-deleted" ] \
          || printf 'sg-gd\tGuardDutyManagedSecurityGroup-vpc-123\tvpc-123\t123456789012\ttrue\n' ;;
      esac
    }
    gd_blocks() {
      gd_endpoints | grep -q "$gds"$'\t'vpc-123 || gd_sgs | grep -q 'GuardDutyManagedSecurityGroup-vpc-123'
    }
    case "$a" in
      *"describe-vpc-endpoints"*"--vpc-endpoint-ids"*)  # the wait for a deleted one
        [ "$S" = gd_slow ] && echo vpce-gd ;;
      *"describe-vpc-endpoints"*)
        case "$S" in
          gd_epdeny) echo "An error occurred (UnauthorizedOperation) when calling the DescribeVpcEndpoints" \
            "operation: User: arn:aws:sts::123456789012:assumed-role/dev/x is not authorized to perform:" \
            "ec2:DescribeVpcEndpoints" >&2; exit 254 ;;
          gd_lookupfail) echo "An error occurred (RequestLimitExceeded) when calling the DescribeVpcEndpoints" \
            "operation" >&2; exit 254 ;;
        esac
        gd_endpoints ;;
      *"delete-vpc-endpoints"*)
        if [ "$S" = gd_denied ]; then
          echo "An error occurred (UnauthorizedOperation): explicit deny in a service control policy" >&2; exit 254
        fi
        if [ "$S" = gd_unsuccessful ]; then  # refused, with exit status 0
          printf 'vpce-gd\tOperationNotPermitted\tThe endpoint cannot be deleted now\n'; exit 0
        fi
        if [[ "$a" == *vpce-gd2* ]]; then touch "$ST/gd-ep2-deleted"; else touch "$ST/gd-ep-deleted"; fi ;;
      *"describe-security-groups"*"GuardDutyManagedSecurityGroup-"*) gd_sgs ;;
      *"delete-security-group"*"sg-gd"*)
        if [ "$S" = gd_sgretry ] && [ ! -f "$ST/gd-sg-tried" ]; then
          touch "$ST/gd-sg-tried"; echo "An error occurred (DependencyViolation)" >&2; exit 254
        fi
        touch "$ST/gd-sg-deleted" ;;
      *"describe-vpcs"*)
        [ "$S" = gd_vpcgone ] && { echo "An error occurred (InvalidVpcID.NotFound)" >&2; exit 254; }
        [ "$S" = gd_vpcowner ] && echo 999999999999 || echo 123456789012 ;;
      *"describe-subnets"*)
        [ "$S" = gd_subnetfail ] && { echo "An error occurred (RequestLimitExceeded)" >&2; exit 254; }
        printf 'subnet-1\tsubnet-2\n' ;;
      *"ram list-resources"*)
        sn=arn:aws:ec2:us-east-1:123456789012:subnet
        case "$S" in
          gd_shared) echo "$sn/subnet-2" ;;
          gd_rampaged) printf '%s\t%s\n%s\n' "$sn/subnet-8" "$sn/subnet-2" "$sn/subnet-9" ;;  # a line per page
          gd_ramfail) echo "An error occurred (ThrottlingException)" >&2; exit 254 ;;
          gd_ramdeny) echo "An error occurred (AccessDeniedException) when calling the ListResources operation:" \
            "User: arn:aws:sts::123456789012:assumed-role/dev/x is not authorized to perform: ram:ListResources" >&2
            exit 254 ;;
        esac ;;
      *"list-stack-resources"*"coa-dev-network"*"StackResourceSummaries[].PhysicalResourceId"*)
        case "$S" in
          gd_stackfail) echo "An error occurred (Throttling): Rate exceeded" >&2; exit 254 ;;
          gd_stackpaged) printf 'vpc-123\tsubnet-1\tvpce-ours\nnat-1\n' ;;  # a line per page
          *) printf 'vpc-123\tsubnet-1\tnat-1\tvpce-ours\n' ;;
        esac ;;
      *"configure get region"*) echo us-east-1 ;;
      *"sts get-caller-identity"*"--query Arn"*) echo arn:aws:sts::123456789012:assumed-role/Admin/me ;;
      *"sts get-caller-identity"*) if [ "$S" = stsgarbage ]; then echo None; else echo 123456789012; fi ;;
      *"iam get-role --role-name Admin"*) echo arn:aws:iam::123456789012:role/Admin ;;
      *"ssm get-parameter"*"/serve/runtime-arn"*)
        [[ "$S" == rerun* ]] && exit 255
        echo "arn:aws:bedrock-agentcore:us-east-1:1:runtime/${rt}_context_manager-AAA" ;;
      *"ssm get-parameter"*"/mcp/runtime-arn"*)
        [[ "$S" == rerun* ]] && exit 255
        echo "arn:aws:bedrock-agentcore:us-east-1:1:runtime/${rt}_mcp_server-BBB" ;;
      *"ssm get-parameter"*"/smus/domain-id"*)
        case "$S" in otherenv) echo dzd-other ;; ourdomain|domain*) echo dzd-ours ;; *) exit 255 ;; esac ;;
      *"ssm get-parameter"*) exit 255 ;;
      *"datazone get-domain"*"--query name"*)
        case "$S" in
          domainerror) echo "An error occurred (ThrottlingException)" >&2; exit 254 ;;
          domaingone) echo "An error occurred (AccessDeniedException)" >&2; exit 254 ;;
          domainmismatch) echo coa-dev-catalog ;;  # renamed, or a CLI warning in the output
          *) echo "${rt//_/-}-smus-catalog" ;;
        esac ;;
      *"datazone delete-domain"*) echo '{}' ;;
      *"datazone get-domain"*) echo "An error occurred (ResourceNotFoundException)" >&2; exit 254 ;;
      *"get-agent-runtime"*"--query status"*)
        case "$S" in
          runtime) echo "An error occurred (ThrottlingException)" >&2; exit 254 ;;  # unreadable
          rerundeleting) echo DELETING ;;
          rtfailed) echo DELETE_FAILED ;;
          onefail) [[ "$a" == *context_manager-AAA* ]] && { echo READY; exit 0; }
            echo "An error occurred (ResourceNotFoundException)" >&2; exit 254 ;;
          *) echo "An error occurred (ResourceNotFoundException)" >&2; exit 254 ;;
        esac ;;
      *"get-agent-runtime"*"context_manager-AAA"*) echo sg-serve ;;
      *"get-agent-runtime"*"mcp_server-BBB"*) echo sg-mcp ;;
      *"delete-agent-runtime"*)
        if [ "$S" = onefail ] && [[ "$a" == *context_manager-AAA* ]]; then
          echo "An error occurred (Conflict)" >&2; exit 254
        fi
        echo '{}' ;;
      *"describe-security-groups"*"group-name"*)
        [ "$S" = rerunsgfail ] && { echo "An error occurred (RequestLimitExceeded)" >&2; exit 254; }
        if [ "$S" = sgfailonce ] && [ ! -f "$ST/sg-lookup-failed" ]; then
          touch "$ST/sg-lookup-failed"; echo "An error occurred (RequestLimitExceeded)" >&2; exit 254
        fi
        [ -f "$ST/sgs-deleted" ] || printf 'sg-serve\tsg-mcp\n' ;;
      *"describe-security-groups"*"--group-ids sg-"*"stack-name"*)  # the group's owner stack
        if [ "$S" = sgnotfound ] && [[ "$a" == *sg-mcp* ]]; then
          echo "An error occurred (InvalidGroup.NotFound)" >&2; exit 254
        fi
        if [[ "$a" == *sg-mcp* ]]; then echo coa-dev-mcp; else echo coa-dev-serve; fi ;;
      *"describe-security-groups"*) echo None ;;
      *"create-tags"*) : ;;
      *"delete-security-group"*"sg-mcp"*)
        if [ "$S" = sgnotfound ]; then echo "An error occurred (InvalidGroup.NotFound)" >&2; exit 254; fi
        if [ "$S" = sgretry ] && [ ! -f "$ST/sg-tried" ]; then
          touch "$ST/sg-tried"; echo "An error occurred (DependencyViolation)" >&2; exit 254
        fi
        touch "$ST/sgs-deleted" ;;
      *"delete-security-group"*) touch "$ST/sgs-deleted" ;;
      *"describe-network-interfaces"*"Values=sg-connector"*)  # ENIs of federated Glue connections
        case "$S" in
          glue_held|glue_rolealias_sg) printf 'eni-glue1\tin-use\tvpc-123\t5baf48d80110-POSTGRESQL\n' ;;
          glue_foreign_available_eni) printf 'eni-glue-foreign\tavailable\tvpc-123\t5baf48d80110-POSTGRESQL\n' ;;
          glue_enilookupfail) echo "An error occurred (UnauthorizedOperation)" >&2; exit 254 ;;
          glue_orphan)  # one Glue detached but left; one it releases after a few lookups; not Glue's
            [ -f "$ST/glue-orphan-deleted" ] || printf 'eni-glue-orphan\tavailable\tvpc-123\t5baf48d80110-POSTGRESQL\n'
            n=$(cat "$ST/glue-eni-lookups" 2>/dev/null || echo 0); echo $((n + 1)) > "$ST/glue-eni-lookups"
            [ "$n" -lt 3 ] && printf 'eni-glue-attached\tin-use\tvpc-123\t0123456789ab-MYSQL\n'
            printf 'eni-lambda2\tavailable\tvpc-123\tAWS Lambda VPC ENI-coa-dev-x\n' ;;
        esac ;;
      *"delete-network-interface"*"eni-glue-orphan"*) touch "$ST/glue-orphan-deleted" ;;
      *"delete-network-interface"*"eni-glue-foreign"*) : ;;
      *"glue get-connections"*)
        [ "$S" = glue_listdeny ] && denied GetConnections
        if [ "$S" = glue_listonce ] && [ ! -f "$ST/glue-listed" ]; then  # throttled in step 6 only
          touch "$ST/glue-listed"
          echo "An error occurred (ThrottlingException) when calling the GetConnections operation" >&2; exit 254
        fi
        for c in $(glue_connections); do
          IFS=: read -r name status owner sg <<< "$c"
          [ -f "$ST/glue-deleted-$name" ] && continue
          role="arn:aws:iam::123456789012:role/$owner-federated-catalog-role"
          printf '%s\t%s\t%s\t%s\n' "$name" "$status" "$role" "$sg"
        done ;;
      *"glue get-connection "*"Connection.Status"*)  # glue_inprogress: READY on the third look
        n=$(cat "$ST/glue-polls" 2>/dev/null || echo 0); echo $((n + 1)) > "$ST/glue-polls"
        if [ "$n" -lt 2 ]; then echo IN_PROGRESS; else echo READY; fi ;;
      *"glue get-connection "*) echo "An error occurred (EntityNotFoundException)" >&2; exit 254 ;;
      *"glue delete-catalog"*)  # glue_lfadmin: a data lake administrator, once it granted itself DROP
        if [ -f "$ST/glue-catalog-dropped" ]; then  # an administrator ran the printed commands
          echo "An error occurred (EntityNotFoundException) when calling the DeleteCatalog operation" >&2; exit 254
        fi
        if [ "$S" = glue_catalogdeny ] || { [[ "$S" == glue_lfadmin* ]] && [ ! -f "$ST/glue-drop-granted" ]; }; then
          echo "An error occurred (AccessDeniedException) when calling the DeleteCatalog operation:" \
            "Insufficient Lake Formation permission(s): Required Drop on Catalog" >&2; exit 254
        fi
        case "$S" in
          glue_lfadmin_dropfails|glue_lfadmin_revokefail)  # granted, but the delete itself fails
            echo "An error occurred (InternalServiceException) when calling the DeleteCatalog operation" >&2
            exit 254 ;;
          glue_lfadmin_retrynotfound)  # someone else dropped it in between
            echo "An error occurred (EntityNotFoundException) when calling the DeleteCatalog operation" >&2
            exit 254 ;;
        esac ;;
      *"lakeformation grant-permissions"*)
        [[ "$S" == glue_lfadmin* ]] || denied GrantPermissions
        touch "$ST/glue-drop-granted" ;;
      *"lakeformation revoke-permissions"*)
        [ "$S" = glue_lfadmin_revokefail ] && denied RevokePermissions
        rm -f "$ST/glue-drop-granted" ;;
      *"lakeformation deregister-resource"*)
        [ "$S" = glue_deregdeny ] && denied DeregisterResource
        touch "$ST/glue-deregistered" ;;
      *"glue delete-connection"*)
        [ "$S" = glue_deletedeny ] && denied DeleteConnection
        name=${a##*--connection-name }; touch "$ST/glue-deleted-${name%% *}" ;;
      *"lakeformation list-resources"*)  # a registration whose connection an earlier run deleted
        case "$S" in glue_dangling|glue_deregdeny)
          [ -f "$ST/glue-deregistered" ] || echo "arn:aws:glue:us-east-1:123456789012:connection/$GLUE_OURS" ;;
        esac ;;
      *"glue get-catalogs"*)
        case "$S" in
          glue_catalogdeny|glue_orphancatalog) echo "$GLUE_OURS" ;;
          glue_several) printf 'coadevds_aaaaaaaaaaaaaaaa\tcoadev1ds_cccccccccccccccc\n' ;;  # theirs
        esac ;;
      *"describe-network-interfaces"*"group-id"*)
        case "$S" in
          enideny) echo "An error occurred (UnauthorizedOperation)" >&2; exit 254 ;;
          foreign) echo interface ;;
          *) if held; then printf 'agentic_ai\tagentic_ai\n'; fi ;;
        esac ;;
      *"describe-network-interfaces"*"InterfaceType=='agentic_ai'"*)  # AgentCore's, with their groups
        held && printf 'eni-ac\tsg-serve sg-mcp\n'
        [ "$S" = gd_otherac ] && printf 'eni-ac-other\tsg-other\n' ;;
      *"describe-network-interfaces"*"vpc-id"*"agentic_ai"*)  # ENIs that are not AgentCore's
        [ "$S" = foreigneni ] && printf 'eni-foreign\tinterface\tRDSNetworkInterface\n'
        if [[ "$S" == gd_* ]]; then  # the network stack's own until its delete, then GuardDuty's
          [ -f "$ST/network-deleting" ] || printf '%s\n' $'eni-nat\tnat_gateway\tInterface for NAT Gateway nat-1' \
            $'eni-ep\tvpc_endpoint\tVPC Endpoint Interface vpce-ours'
          gd_endpoints | while IFS=$'\t' read -r id svc vpc _; do
            [ "$svc" = "$gds" ] && [ "$vpc" = vpc-123 ] \
              && printf 'eni-%s\tvpc_endpoint\tVPC Endpoint Interface %s\n' "$id" "$id"
          done
          [ "$S" = gd_foreign ] && printf 'eni-foreign\tinterface\tRDSNetworkInterface\n'
          [ "$S" = gd_transient ] && [ ! -f "$ST/network-deleting" ] \
            && printf 'eni-detaching\tinterface\tRDSNetworkInterface\n'  # gone once the stack's delete fails
        fi ;;
      *"describe-network-interfaces"*"available"*)
        case "$S" in
          lambda) [ -f "$ST/lambda-eni-deleted" ] || printf 'eni-lambda1\tAWS Lambda VPC ENI-coa-dev-old-fn\n' ;;
          lambdapinned)  # detached while CloudFormation deleted the network stack
            [ -f "$ST/network-deleting" ] && [ ! -f "$ST/lambda-eni-deleted" ] \
              && printf 'eni-lambda1\tAWS Lambda VPC ENI-coa-dev-old-fn\n' ;;
        esac ;;
      *"lambda get-function"*) echo "An error occurred (ResourceNotFoundException)" >&2; exit 254 ;;
      *"delete-network-interface"*"eni-lambda1"*) touch "$ST/lambda-eni-deleted" ;;
      *"ecs list-services"*)  # vkg_many: more VKG services than DescribeServices takes at once
        case "$S" in
          vkg_many|vkg_batchfail|vkg_batchnone) n=11 ;;
          vkg_drain) n=23 ;;
          vkg_warning|vkg_throttled|vkg_none|vkg_clustergone|vkg_alwaysthrottled|vkg_clustermention) n=3 ;;
          *) n=0 ;;
        esac
        for (( i = 1; i <= n; i++ )); do
          printf 'arn:aws:ecs:us-east-1:123456789012:service/coa-dev-vkg-cluster/coa-dev-vkg-ns%s\t' "$i"
        done ;;
      *"ecs update-service"*|*"ecs delete-service"*|*"ecs deregister-task-definition"*) echo '{}' ;;
      *"ecs list-task-definitions"*)  # the template family is CloudFormation's
        [ "$S" = vkg_taskdefsdenied ] && { echo "An error occurred (AccessDeniedException)" >&2; exit 254; }
        td=arn:aws:ecs:us-east-1:123456789012:task-definition
        [ "$S" = vkg_taskdefs ] && printf '%s\t' "$td/coa-dev-vkg-service:7" "$td/coa-dev-vkg-ns1:1" \
          "$td/coa-dev-vkg-ns1:2" "$td/coa-dev-vkg-ns10:1" ;;
      *"ecs describe-services"*)
        if [ "$(grep -o 'service/coa-dev-vkg-cluster/' <<< "$a" | wc -l)" -gt 10 ]; then
          echo "An error occurred (InvalidParameterException) when calling the DescribeServices operation:" \
            "service names can have at most 10 items." >&2; exit 254
        fi
        n=$(cat "$ST/describes" 2>/dev/null || echo 0); echo $((n + 1)) > "$ST/describes"
        case "$S" in
          vkg_warning) echo "PythonDeprecationWarning: Boto3 will no longer support Python 3.8" >&2 ;;
          vkg_throttled)  # the CLI's error text starts with a newline
            msg="An error occurred (ThrottlingException) when calling the DescribeServices operation"
            [ "$n" -eq 0 ] && { printf '\n%s: Rate exceeded\n' "$msg" >&2; exit 254; } ;;
          vkg_none) [ "$n" -eq 0 ] && { echo None; exit 0; } ;;
          vkg_clustergone)  # deleted between list-services and the wait
            echo "An error occurred (ClusterNotFoundException) when calling the DescribeServices operation" >&2
            exit 254 ;;
          vkg_clustermention)  # names the exception in its message, but is another error
            [ "$n" -eq 0 ] && { echo "An error occurred (AccessDeniedException) when calling the" \
              "DescribeServices operation: not authorized to map ClusterNotFoundException" >&2; exit 254; } ;;
          vkg_alwaysthrottled)
            echo "An error occurred (ThrottlingException) when calling the DescribeServices operation" >&2
            exit 254 ;;
          vkg_batchfail|vkg_batchnone)  # batch 1 (ns1-10) is drained; batch 2 (ns11) fails once, then drains
            [[ "$a" == *"/coa-dev-vkg-ns1 "* ]] && { echo 0; exit 0; }
            b=$(cat "$ST/batch2" 2>/dev/null || echo 0); echo $((b + 1)) > "$ST/batch2"
            if [ "$b" -eq 0 ]; then
              [ "$S" = vkg_batchnone ] && { echo None; exit 0; }
              echo "An error occurred (ThrottlingException) when calling the DescribeServices operation" >&2
              exit 254
            fi
            [ "$b" -eq 1 ] && { echo 1; exit 0; } ;;
          vkg_drain)  # a poll starts with ns1's batch; nsK is active while poll <= its drain poll
            p=$(cat "$ST/polls" 2>/dev/null || echo 0)
            [[ "$a" == *"/coa-dev-vkg-ns1 "* ]] && { p=$((p + 1)); echo "$p" > "$ST/polls"; }
            left=0
            for k in $(grep -o 'coa-dev-vkg-ns[0-9]*' <<< "$a" | sed 's/.*ns//'); do
              if [ "$k" -le 10 ]; then d=$((k % 3)); elif [ "$k" -le 20 ]; then d=3; else d=1; fi
              [ "$p" -le "$d" ] && left=$((left + 1))
            done
            echo "$left"; exit 0 ;;
        esac
        echo 0 ;;
      *"servicediscovery list-namespaces"*) echo None ;;
      *"cloudformation list-stacks"*)
        case "$S" in
          listfail) echo "An error occurred (Throttling): Rate exceeded" >&2; exit 254 ;;
          sibling) stacks="coa-dev-network:CREATE_COMPLETE coa-dev-b-network:$FAKE_SIBLING_STATUS
            coa-dev-b-x-coa-connector:UPDATE_COMPLETE coa-dev-x-coa-connector:CREATE_COMPLETE" ;;
          connretry) stacks=coa-dev-example-coa-connector:CREATE_COMPLETE ;;
          orphan) stacks="coa-dev-network:CREATE_COMPLETE coa-dev-old-structured:CREATE_COMPLETE" ;;
          conninprogress) stacks=coa-dev-example-coa-connector:DELETE_IN_PROGRESS ;;
          connbusy) stacks=coa-dev-example-coa-connector:CREATE_IN_PROGRESS ;;  # created by the verification
        esac
        for s in ${stacks:-}; do  # only the states --stack-status-filter asks for
          [[ "$a" == *" ${s#*:} "* ]] && printf '%s\t%s\n' "${s%%:*}" "${s#*:}"
        done ;;
      # Its DELETE_FAILED events, an earlier run's too. destroy.sh must not read them (the tests check
      # it makes no such call); they are here for a report that went back to reading events.
      *"describe-stack-events"*"coa-dev-storage"*)
        if [ "$S" = bucketpast ]; then echo "[$FAKE_STORAGE_FAILURE,$FAKE_BUCKET_EVENT]"
        else echo "[$FAKE_STORAGE_FAILURE]"; fi ;;
      *"describe-stack-events"*) echo "[]" ;;
      *"describe-stacks"*"-coa-connector"*)
        if [ "$S" = connretry ] && [ ! -f "$ST/conn-redeleted" ]; then echo DELETE_FAILED
        elif [ "$S" = connbusy ]; then echo CREATE_COMPLETE; else gone connector; fi ;;
      *"describe-stacks"*"coa-dev-mcp"*)
        if [ "$S" = ownerlive ]; then echo CREATE_COMPLETE
        elif [ -f "$ST/mcp-failed" ] && [ ! -f "$ST/mcp-fixed" ]; then echo DELETE_FAILED; else gone coa-dev-mcp; fi ;;
      *"describe-stacks"*"coa-dev-network"*)
        if [ "$S" = refused ]; then echo DELETE_FAILED  # left so by an earlier run
        elif [ "$S" = rerunfail ] || [ -f "$ST/network-gone" ]; then gone coa-dev-network
        elif [ -f "$ST/network-deleting" ]; then echo DELETE_FAILED
        elif [ -f "$ST/network-slow" ]; then echo DELETE_IN_PROGRESS
        else echo CREATE_COMPLETE; fi ;;
      *"describe-stacks"*"coa-dev-old-structured"*) echo CREATE_COMPLETE ;;
      *"describe-stacks"*"coa-integ-aoss-inspect"*)  # tests/cdk's inspect stack, in the VPC
        case "$S" in
          inspect) [ -f "$ST/inspect-deleted" ] && gone inspect; echo CREATE_COMPLETE ;;
          inspectfail) echo DELETE_FAILED ;;
          inspectunknown) echo "An error occurred (Throttling) when calling DescribeStacks" >&2; exit 254 ;;
          inspectflaky)  # throttled once at step 6, then seen: it exists and was never deleted
            if [ -f "$ST/inspect-looked" ]; then echo CREATE_COMPLETE
            else touch "$ST/inspect-looked"; echo "An error occurred (Throttling)" >&2; exit 254; fi ;;
          *) gone inspect ;;
        esac ;;
      *"describe-stacks"*"coa-dev-namespace"*)
        case "$S" in domainerror|domainmismatch) echo CREATE_COMPLETE ;; *) gone coa-dev-namespace ;; esac ;;
      *"describe-stacks"*"coa-dev-storage"*"StackId"*)  # the account the stack is in
        [ "$S" = bucketlookup ] && { echo "An error occurred (Throttling): Rate exceeded" >&2; exit 254; }
        [ "$S" = bucketwarn ] && echo "Note: AWS CLI version 2.30.0 is available: see https://example.invalid/x" >&2
        acct=123456789012; [ "$S" = bucketstack ] && acct=999999999999
        echo "arn:aws:cloudformation:us-east-1:$acct:stack/coa-dev-storage/00000000-0000-0000-0000-000000000001" ;;
      *"describe-stacks"*"coa-dev-storage"*)
        [ "$S" = throttle ] && { echo "An error occurred (Throttling): Rate exceeded" >&2; exit 254; }
        [ "$S" = review ] && { echo REVIEW_IN_PROGRESS; exit 0; }
        if [ -f "$ST/storage-failed" ] && [ ! -f "$ST/storage-fixed" ]; then echo DELETE_FAILED; exit 0; fi
        gone coa-dev-storage ;;
      *"list-stack-resources"*"coa-dev-storage"*)  # bucketreport*: the closing report's lookup is the second
        n=$(cat "$ST/storage-lists" 2>/dev/null || echo 0); echo $((n + 1)) > "$ST/storage-lists"
        if [ "$S" = bucketreportfail ] && [ "$n" -ge 1 ]; then
          echo "An error occurred (Throttling) when calling the ListStackResources operation: Rate exceeded" >&2
          exit 254
        fi
        [ "$S" = bucketreportwarn ] && echo "Note: AWS CLI version 2.30.0 is available" >&2
        echo "{\"StackResourceSummaries\":[$FAKE_STORAGE_FAILURE]}" ;;
      *"describe-stacks"*"coa-dev-web"*"StackId"*)  # webflaky: the lookup for the second bucket is throttled
        n=$(cat "$ST/web-lookups" 2>/dev/null || echo 0); echo $((n + 1)) > "$ST/web-lookups"
        [ "$S" = webflaky ] && [ "$n" -ge 1 ] && { echo "An error occurred (Throttling): Rate exceeded" >&2; exit 254; }
        echo "arn:aws:cloudformation:us-east-1:123456789012:stack/coa-dev-web/00000000-0000-0000-0000-000000000002" ;;
      *"describe-stacks"*"coa-dev-web"*) [ -f "$ST/web-failed" ] && { echo DELETE_FAILED; exit 0; }; gone coa-dev-web ;;
      *"list-stack-resources"*"coa-dev-web"*) echo "{\"StackResourceSummaries\":[$FAKE_WEB_FAILURES]}" ;;
      *"describe-stacks"*) gone other ;;
      *"list-stack-resources"*"coa-dev-mcp"*)
        if [ "$S" = retry ]; then
          if [ -f "$ST/retain1" ]; then echo "{\"StackResourceSummaries\":[$FAKE_SG_FAILURE]}"
          else echo "{\"StackResourceSummaries\":[$FAKE_RUNTIME_FAILURE]}"; fi
        else echo "{\"StackResourceSummaries\":[$FAKE_MCP_FAILURE]}"; fi ;;
      *"list-stack-resources"*"coa-dev-network"*"AWS::EC2::VPC'"*)
        [ "$S" = gd_vpclookupfail ] && { echo "An error occurred (Throttling): Rate exceeded" >&2; exit 254; }
        case "$S" in imported|gd_imported) echo None ;; lambda) echo vpc-from-stack ;; *) echo vpc-123 ;; esac ;;
      *"list-stack-resources"*"coa-dev-network"*"$billable"*)
        if [ "$S" = natleft ]; then echo NatGateway1
        elif [ ! -f "$ST/network-deleting" ] && [ ! -f "$ST/network-gone" ]; then
          printf 'NatGateway1\tVpcEndpoint1\n'
        fi ;;
      *"list-stack-resources"*"coa-dev-network"*"--output json"*)
        f=$FAKE_NETWORK_FAILURE  # lambdapinned: the Lambda ENI holds a network stack group until swept
        [ "$S" = lambdapinned ] && [ ! -f "$ST/lambda-eni-deleted" ] && f="$f,$FAKE_NETWORK_SG_FAILURE"
        echo "{\"StackResourceSummaries\":[$f]}" ;;
      *"list-stack-resources"*"coa-dev-network"*"ConnectorSG"*) [ "$S" = glue_nosg ] || echo sg-connector ;;
      *"list-stack-resources"*"coa-dev-network"*) printf 'AWS::EC2::VPC\tvpc-123\n' ;;
      *"list-stack-resources"*) echo '{"StackResourceSummaries":[]}' ;;  # any other stack left
      *"delete-stack"*"coa-integ-aoss-inspect"*) touch "$ST/inspect-deleted" ;;
      *"delete-stack"*"-coa-connector"*)
        if [ -f "$ST/conn-deleted" ]; then touch "$ST/conn-redeleted"; else touch "$ST/conn-deleted"; fi ;;
      *"delete-stack"*"coa-dev-mcp"*"--retain-resources"*)
        if [ "$S" = retry ] && [ ! -f "$ST/retain1" ]; then touch "$ST/retain1"; else touch "$ST/mcp-fixed"; fi ;;
      *"delete-stack"*"coa-dev-network"*)
        case "$S" in
          clean|bucket|bucketflaky|bucketwarn|rerun|rerundeleting|onefail|sgnotfound|imported|sibling|connretry|conninprogress|listfail|enideny|foreign)
            touch "$ST/network-gone" ;;
          ownerlive|throttle|orphan|rerunsgfail|review|sgretry|otherenv|ourdomain|sgfailonce|connbusy)
            touch "$ST/network-gone" ;;
          released) if [ -f "$ST/sgs-deleted" ]; then touch "$ST/network-gone"; else touch "$ST/network-deleting"; fi ;;
          domaingone|inspect|inspectfail|inspectunknown|inspectflaky|vkg_*) touch "$ST/network-gone" ;;
          glue_held|glue_agentcore|glue_rolealias_sg) touch "$ST/network-deleting" ;;
          glue_*) touch "$ST/network-gone" ;;
          netslow) touch "$ST/network-slow" ;;
          refused) echo "An error occurred (ValidationError): Role is invalid or cannot be assumed" >&2; exit 254 ;;
          lambda)
            if [ -f "$ST/lambda-eni-deleted" ]; then touch "$ST/network-gone"; else touch "$ST/network-deleting"; fi ;;
          gd_imported) touch "$ST/network-gone" ;;  # GuardDuty's endpoint is in a VPC the stack does not own
          gd_vpcgone) touch "$ST/network-gone" ;;
          gd_*) if held || gd_blocks || [ "$S" = gd_foreign ]; then touch "$ST/network-deleting"
            else touch "$ST/network-gone"; fi ;;
          *) touch "$ST/network-deleting" ;;
        esac ;;
      *"s3api list-object-versions"*)  # the refilled log bucket: a version and a delete marker, then none
        if [ -f "$ST/versions-deleted" ]; then
          echo '{"IsTruncated":false,"KeyMarker":"","VersionIdMarker":"",
            "Name":"coa-dev-storage-logs-123456789012","Prefix":"","MaxKeys":1000}'
        else
          echo '{"IsTruncated":false,"KeyMarker":"","VersionIdMarker":"",
            "Name":"coa-dev-storage-logs-123456789012","Prefix":"","MaxKeys":1000,
            "Versions":[{"Key":"a.log","VersionId":"v1","IsLatest":false}],
            "DeleteMarkers":[{"Key":"a.log","VersionId":"m1","IsLatest":true}]}'
        fi ;;
      *"s3api delete-objects"*)  # the batch comes in on stdin; a quiet delete with no errors prints nothing
        cat >> "$ST/deleted.log"
        n=$(cat "$ST/deletes" 2>/dev/null || echo 0); echo $((n + 1)) > "$ST/deletes"
        if [[ "$S" == bucketdeny || "$S" == bucketreport* || "$S" == webdeny ]]; then
          echo '{"Errors":[{"Key":"a.log","VersionId":"v1","Code":"AccessDenied"}]}'
        elif [ "$S" = bucketflaky ] && [ "$n" -eq 0 ]; then
          echo '{"Errors":[{"Key":"a.log","VersionId":"v1","Code":"InternalError"}]}'
        else touch "$ST/versions-deleted" "$ST/storage-fixed"; fi ;;
      *) echo "UNHANDLED aws $a" >> "$ST/unhandled.log" ;;
    esac
    exit 0
    """
).lstrip()

# Fake pnpm: `pnpm --filter coa-infra exec cdk ls|destroy ...`.
_FAKE_PNPM = textwrap.dedent(
    r"""
    #!/usr/bin/env bash
    ST=$FAKE_STATE; echo "pnpm $* AWS_REGION=$AWS_REGION" >> "$ST/calls.log"; a="$*"
    # The region the CDK CLI acts in: --region, then CDK_REGION (it reads CDK_<OPTION> as --<option>),
    # then (not modelled) a "region" in cdk.json or ~/.cdk.json, then AWS_REGION.
    if [[ "$a" == *"cdk ls"* || "$a" == *"cdk destroy"* ]]; then
      if [[ "$a" == *"--region "* ]]; then r=$(echo "$a" | sed -E 's/.*--region ([^ ]+).*/\1/')
      else r=${CDK_REGION:-$AWS_REGION}; fi
      echo "$(echo "$a" | grep -oE 'cdk (ls|destroy)') $r" >> "$ST/cdk-regions.log"
    fi
    if [[ "$a" == *"cdk ls"* ]]; then
      [ "$FAKE_SCENARIO" = synthfail ] && exit 1
      # The CDK CLI's own account (a "profile" in ~/.cdk.json wins), checked as bin/app.ts checks it.
      # "none": the CLI cannot read its credentials and passes on an exported CDK_DEFAULT_ACCOUNT.
      if [ "${FAKE_CDK_ACCOUNT:-}" = none ]; then cdk_account=${CDK_DEFAULT_ACCOUNT:-}
      else cdk_account=${FAKE_CDK_ACCOUNT:-123456789012}; fi
      if [[ "$a" == *"--context destroy_expected_account="* ]]; then
        expected=$(echo "$a" | sed -E 's/.*--context destroy_expected_account=([^ ]+).*/\1/')
        if [ "$expected" != "$cdk_account" ]; then
          echo "Error: destroy_expected_account is $expected, but the CDK CLI is on $cdk_account" >&2
          exit 1
        fi
      fi
      out=$(echo "$a" | sed -E 's/.*--output ([^ ]+).*/\1/'); mkdir -p "$out"
      # The prefix the app names its stacks with. The CDK CLI gives it the command line's resource_prefix,
      # else the first one of the context of cdk.json, cdk.context.json and ~/.cdk.json (pnpm runs cdk in
      # infra/); the app takes a null there, or none at all, as its default, coa.
      if [[ "$a" == *"--context resource_prefix="* ]]; then
        p=$(echo "$a" | sed -E 's/.*--context resource_prefix=([^ ]+).*/\1/')
      else
        p=$(python3 -I -c 'import json, os
    def context(path, whole):
        data = json.load(open(path, encoding="utf-8-sig")) if os.path.isfile(path) else {}
        return data if whole else data.get("context", {})
    home = os.path.expanduser("~/.cdk.json")
    bags = [context("infra/cdk.json", False), context("infra/cdk.context.json", True), context(home, False)]
    value = next((bag["resource_prefix"] for bag in bags if "resource_prefix" in bag), None)
    print("coa" if value is None else value)')
      fi
      env_agnostic='"environment":"aws://unknown-account/unknown-region"'
      stack() {
        printf '"%s":{"type":"aws:cloudformation:stack",%s,"properties":{"stackName":"%s"}}' "$1" "$env_agnostic" "$2"
      }
      body=""
      [ "${FAKE_NO_NETWORK:-}" = 1 ] || body="$(stack "$p-dev-network" "$p-dev-network")"
      # FAKE_NETWORK_ONLY: an app that synthesizes nothing but the network stack
      if [ "${FAKE_NETWORK_ONLY:-}" != 1 ]; then
        body="$body${body:+,}$(stack "$p-dev-mcp" "$p-dev-mcp"),$(stack "$p-dev-storage" "$p-dev-storage")"
      fi
      # web* scenarios: the web stack, with its two access-log buckets
      [[ "$FAKE_SCENARIO" == web* ]] && body="$body,$(stack "$p-dev-web" "$p-dev-web")"
      # FAKE_EXTRA_STACKS: "<artifact id>=<stack name> ..." the app synthesizes too
      for extra in ${FAKE_EXTRA_STACKS:-}; do body="$body,$(stack "${extra%%=*}" "${extra#*=}")"; done
      printf '{"artifacts":{%s}}' "$body" > "$out/manifest.json"
      exit 0
    fi
    if [[ "$a" == *"cdk destroy"* ]]; then
      for w in $a; do [[ "$w" == *-network ]] && { echo "network must wait for step 8" >&2; exit 9; }; done
      case "$FAKE_SCENARIO" in
        bucket*) [ -f "$ST/storage-fixed" ] && exit 0; touch "$ST/storage-failed"; exit 1 ;;
        web*) touch "$ST/web-failed"; exit 1 ;;
        clean|lambda|imported|netfail|netpinned|heldnetfail|sgnotfound|natleft|refused|enideny|foreign) exit 0 ;;
        listfail|sibling|connretry|conninprogress|onefail|ownerlive|throttle) exit 0 ;;
        orphan|rerunsgfail|review|sgretry|netsgpinned|lambdapinned|released|otherenv|ourdomain) exit 0 ;;
        sgfailonce|connbusy|foreigneni|domaingone|netslow|inspect|inspectfail|inspectunknown|inspectflaky) exit 0 ;;
        glue_*|vkg_*) exit 0 ;;
        gd_step7) ;;  # the mcp stack fails with nothing to fix
        gd_*) exit 0 ;;
        rerunfail) exit 1 ;;
      esac
      if [ ! -f "$ST/mcp-fixed" ]; then touch "$ST/mcp-failed"; exit 1; fi
      exit 0
    fi
    """
).lstrip()


# Every `date +%s` moves the clock 30 seconds on, so a wait that never succeeds ends at once.
_FAKE_DATE = textwrap.dedent(
    r"""
    #!/usr/bin/env bash
    [ "${1:-}" = "+%s" ] || exec /bin/date "$@"
    step=30; [ "$FAKE_SCENARIO" = netslow ] && step=600  # its one wait runs to the end
    n=$(cat "$FAKE_STATE/clock" 2>/dev/null || echo 0); echo $((n + step)) > "$FAKE_STATE/clock"
    echo $(( $(/bin/date +%s) + n ))
    """
).lstrip()


def _bashes() -> list:
    """One bash on this host per version, macOS's 3.2 and a bash 5 among them where both are installed."""
    found: dict[str, str] = {}
    for candidate in (
        "/bin/bash",
        "/usr/bin/bash",
        "/opt/homebrew/bin/bash",
        "/usr/local/bin/bash",
        shutil.which("bash"),
    ):
        if not candidate or not os.access(candidate, os.X_OK):
            continue
        try:  # one that does not run here (another CPU's binary) is skipped
            probe = subprocess.run(
                [candidate, "-c", 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]}"'],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0 and probe.stdout.strip():
            found.setdefault(probe.stdout.strip(), candidate)
    return [pytest.param(path, id=f"bash {version}") for version, path in sorted(found.items())]


# bash 4.1 and later pass on to children a name that is not an identifier (CDK-BUILD) without listing it in
# compgen -e, while 3.2 lists it: the checks of the CDK names must hold on both.
_BASHES = _bashes()


def _run(
    tmp_path: Path, scenario: str, repo: Path | None = None, bash: str = "bash", **extra_env: str
) -> tuple[int, str, str]:
    # A copy of the repo's scripts and infra/cdk.json: the script reads infra/cdk.context.json too, which git
    # ignores, and a developer's own must not decide the result.
    repo = repo or _repo_with(tmp_path)
    bin_dir = tmp_path / "bin"
    state = tmp_path / "state"  # kept between runs on one tmp_path: the second is a re-run
    home = tmp_path / "home"
    bin_dir.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    (state / "calls.log").unlink(missing_ok=True)
    (state / "cdk-regions.log").unlink(missing_ok=True)
    fakes = (
        ("aws", _FAKE_AWS),
        ("pnpm", _FAKE_PNPM),
        ("sleep", "#!/usr/bin/env bash\n/bin/sleep 0.01\n"),
        ("date", _FAKE_DATE),
    )
    for name, body in fakes:
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)
    # With the empty home below, a python3 shim (asdf, mise) on PATH may find no install: use this one.
    if not (bin_dir / "python3").exists():
        (bin_dir / "python3").symlink_to(sys.executable)
    # The caller's own deployment settings must not leak into the scenario.
    # The script refuses every exported name that starts with CDK, as CDKTF_HOME or CDK8S_* do.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            # An empty home: the script reads ~/.cdk.json, and the developer's own must not decide the result.
            "HOME": str(home),
            "FAKE_SCENARIO": scenario,
            "FAKE_STATE": str(state),
            "FAKE_MCP_FAILURE": _MCP_FAILURES.get(scenario, ""),
            "FAKE_STORAGE_FAILURE": _STORAGE_FAILURES.get(scenario, ""),
            "FAKE_BUCKET_EVENT": _BUCKET,
            "FAKE_WEB_FAILURES": _WEB_FAILURES.get(scenario, ""),
            "FAKE_NETWORK_FAILURE": _NETWORK_FAILURES.get(scenario, _SUBNET),
            "FAKE_SG_FAILURE": _SG,
            "FAKE_NETWORK_SG_FAILURE": _NETWORK_SG,
            "FAKE_SIBLING_STATUS": "UPDATE_COMPLETE",
            "FAKE_RUNTIME_FAILURE": _RUNTIME,
            # Knobs a scenario sets itself: one left exported in the shell must not change every run.
            "FAKE_CDK_ACCOUNT": "",
            "FAKE_EXTRA_STACKS": "",
            "FAKE_NETWORK_ONLY": "",
            "FAKE_NO_NETWORK": "",
            "SCL_DESTROY_YES": "1",
            "SCL_DESTROY_ACCOUNT": _ACCOUNT,
            # Set, as most shells have it: with no region variable at all, destroy.sh reads the AWS CLI's
            # config (aws configure get region, no API call) before its other checks.
            "AWS_REGION": "us-east-1",
            **extra_env,
        }
    )
    proc = subprocess.run(
        [bash, str(repo / "scripts" / "destroy.sh"), "dev"],
        cwd=repo,
        env=env,
        stdin=subprocess.DEVNULL,  # no terminal: the run must not stop at the prompt
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    calls = (state / "calls.log").read_text() if (state / "calls.log").exists() else ""
    unhandled = state / "unhandled.log"
    assert not unhandled.exists(), unhandled.read_text()
    return proc.returncode, proc.stdout + proc.stderr, calls


def test_clean_teardown_deletes_network_last_and_exits_zero(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean")
    assert code == 0, output
    assert "--exclusively" in calls
    assert calls.index("cdk destroy") < calls.index("delete-stack --stack-name coa-dev-network")
    assert "AWS_REGION=us-east-1" in calls
    assert "delete-security-group --group-id sg-serve" in calls
    assert "delete-security-group --group-id sg-mcp" in calls


def _repo_with(tmp_path: Path, cdk_json: object = ..., cdk_context_json: object = ..., home: object = ...) -> Path:
    """A copy of the scripts destroy.sh runs and of infra/cdk.json, with resource_prefix set to these values
    (None for a null) in the files the CDK CLI reads it from, ~/.cdk.json the one of _run's home. A file left
    out does not have it, and cdk.context.json is then not there, as in a fresh checkout. Made again for a
    second run on the same tmp_path."""
    repo = tmp_path / "repo"
    lib = _REPO / "scripts" / "lib"
    shutil.copytree(lib, repo / "scripts" / "lib", ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)
    shutil.copy2(_SCRIPT, repo / "scripts" / "destroy.sh")
    config = json.loads((_REPO / "infra" / "cdk.json").read_text(encoding="utf-8"))
    config["context"].pop("resource_prefix", None)
    if cdk_json is not ...:
        config["context"]["resource_prefix"] = cdk_json
    (repo / "infra").mkdir(exist_ok=True)
    (repo / "infra" / "cdk.json").write_text(json.dumps(config), encoding="utf-8")
    if cdk_context_json is not ...:
        (repo / "infra" / "cdk.context.json").write_text(
            json.dumps({"resource_prefix": cdk_context_json}), encoding="utf-8"
        )
    if home is not ...:
        _home_with_cdk_json(tmp_path, json.dumps({"context": {"resource_prefix": home}}))
    return repo


def _cdk_ls(calls: str) -> str:
    """The run's one cdk ls call, with the arguments it passed."""
    synths = [line for line in calls.splitlines() if " cdk ls " in line]
    assert len(synths) == 1, calls
    return synths[0]


# The fake cdk ls on its own, run as destroy.sh runs it, in a repo copy. It names the stacks as the app
# would, so a run that passed no resource_prefix would synthesize, and give cdk destroy, those of the
# prefix these files hold, and the tests below would see it.
@pytest.mark.parametrize(
    ("config", "context", "prefix"),
    [
        pytest.param({}, [], "coa", id="the app's default"),
        pytest.param({"home": "u"}, [], "u", id="~/.cdk.json"),
        pytest.param({"cdk_context_json": "x", "home": "u"}, [], "x", id="cdk.context.json before ~/.cdk.json"),
        pytest.param({"cdk_json": "j", "cdk_context_json": "x", "home": "u"}, [], "j", id="cdk.json before both"),
        pytest.param({"cdk_json": None, "home": "u"}, [], "coa", id="a null in cdk.json, the app's default"),
        pytest.param(
            {"cdk_json": "j", "cdk_context_json": "x", "home": "u"},
            ["--context", "resource_prefix=c"],
            "c",
            id="the command line before every file",
        ),
    ],
)
def test_the_fake_cdk_takes_the_prefix_as_the_cdk_cli_and_the_app_do(
    tmp_path: Path, config: dict, context: list, prefix: str
) -> None:
    repo = _repo_with(tmp_path, **config)
    fake, bin_dir, state = tmp_path / "pnpm", tmp_path / "bin", tmp_path / "state"
    fake.write_text(_FAKE_PNPM)
    bin_dir.mkdir()
    state.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK", "FAKE_"))}
    env.update(PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", HOME=str(tmp_path / "home"))
    env.update(FAKE_STATE=str(state), FAKE_SCENARIO="clean", AWS_REGION="us-east-1")
    # A relative --output, in the repo copy: the fake reads it up to a space, as tmp_path may hold one.
    args = ["--filter", "coa-infra", "exec", "cdk", "ls", "--context", "env=dev", *context, "--output", "out"]
    subprocess.run(["bash", str(fake), *args], cwd=repo, env=env, check=True, timeout=60)
    artifacts = json.loads((repo / "out" / "manifest.json").read_text())["artifacts"].values()
    names = {a["properties"]["stackName"] for a in artifacts}
    assert names == {f"{prefix}-dev-network", f"{prefix}-dev-mcp", f"{prefix}-dev-storage"}


@pytest.mark.parametrize(
    "scl_prefix", [pytest.param({}, id="without SCL_PREFIX"), pytest.param({"SCL_PREFIX": "coa"}, id="SCL_PREFIX=coa")]
)
def test_cdk_destroys_the_app_synthesized_for_this_deployment(tmp_path: Path, scl_prefix: dict) -> None:
    code, output, calls = _run(tmp_path, "clean", **scl_prefix)
    assert code == 0, output
    synth = re.search(
        r"cdk ls --context env=dev --context resource_prefix=coa "
        r"--context destroy_expected_account=123456789012 --output (\S+)",
        _cdk_ls(calls),
    )
    assert synth, calls
    assert f"--app {synth.group(1)} --force" in calls


# The files the CDK CLI reads a resource_prefix from, by _repo_with's names.
_CONFIG_FILES = ["home", "cdk_json", "cdk_context_json"]


# Why each verdict stops the run, as the message gives it.
_STOP_REASONS = {
    "differs": "which a make deploy-dev without SCL_PREFIX gives the app as its prefix.",
    "not_a_string": "which is not a string.",
    "control_character": "which holds a tab, line break or other control character.",
}


@pytest.mark.parametrize(
    ("config", "shown", "path", "reason"),
    [
        pytest.param({"home": "foo"}, '"foo"', "/.cdk.json", "differs", id="~/.cdk.json"),
        pytest.param({"cdk_json": "foo"}, '"foo"', "/infra/cdk.json", "differs", id="infra/cdk.json"),
        pytest.param(
            {"cdk_context_json": "foo"}, '"foo"', "/infra/cdk.context.json", "differs", id="infra/cdk.context.json"
        ),
        # The value that wins, which the CDK CLI gave the app.
        pytest.param(
            {"cdk_json": "foo", "home": "coa"},
            '"foo"',
            "/infra/cdk.json",
            "differs",
            id="cdk.json's foo over ~/.cdk.json's coa",
        ),
        pytest.param(
            {"cdk_context_json": "foo", "home": "coa"},
            '"foo"',
            "/infra/cdk.context.json",
            "differs",
            id="cdk.context.json's foo over ~/.cdk.json's coa",
        ),
        pytest.param(
            {"cdk_json": "foo", "cdk_context_json": "coa"},
            '"foo"',
            "/infra/cdk.json",
            "differs",
            id="cdk.json's foo over cdk.context.json's coa",
        ),
        pytest.param({"home": ""}, '""', "/.cdk.json", "differs", id="an empty value, not coa"),
        # The whole value counts, not its first line: coa there is not this deployment's prefix.
        pytest.param(
            {"home": "coa\nfoo"}, '"coa\\nfoo"', "/.cdk.json", "control_character", id="coa, then a line break"
        ),
        pytest.param({"cdk_json": "coa\tfoo"}, '"coa\\tfoo"', "/infra/cdk.json", "control_character", id="a tab"),
        # Not the default whatever it prints as, as the app would not name a stack with it as coa.
        pytest.param({"home": True}, "true", "/.cdk.json", "not_a_string", id="a boolean"),
        pytest.param({"cdk_json": ["coa"]}, '["coa"]', "/infra/cdk.json", "not_a_string", id="a list"),
    ],
)
@pytest.mark.parametrize("scl_prefix", [pytest.param({}, id="unset"), pytest.param({"SCL_PREFIX": ""}, id="empty")])
def test_without_scl_prefix_another_resource_prefix_in_the_cdk_config_stops_the_run(
    tmp_path: Path, config: dict, shown: str, path: str, reason: str, scl_prefix: dict
) -> None:
    # make deploy-dev without SCL_PREFIX, or with an empty one, named its stacks with the resource_prefix the
    # CDK CLI read from these files: coa-dev may not be the deployment meant. The run stops before it asks STS
    # for the account, the value shown as its JSON.
    code, output, calls = _run(tmp_path, "clean", repo=_repo_with(tmp_path, **config), **scl_prefix)
    assert code == 1, output
    said = re.escape(f"the CDK config sets resource_prefix {shown} (") + ".+?" + re.escape(f"{path}), ")
    assert re.search(said + re.escape(_STOP_REASONS[reason]), _flat(output)), output
    # Not a prefix to run with: which deployment was meant is for the operator to check.
    assert "Check which prefix the deployment you mean to tear down was made with" in _flat(output), output
    assert "SCL_PREFIX=" not in output
    assert calls == "", calls


def test_the_value_stays_one_line_where_echo_reads_backslashes(tmp_path: Path) -> None:
    # bash in POSIX mode (macOS's /bin/bash 3.2) or with xpg_echo (bash 4.1 on) turns \n in echo's argument
    # into a line break: the JSON of the value must reach the terminal as it is.
    repo = _repo_with(tmp_path, home="coa\nfoo")
    code, output, calls = _run(tmp_path, "clean", repo=repo, POSIXLY_CORRECT="1", BASHOPTS="xpg_echo")
    assert code == 1, output
    assert '  "coa\\nfoo" (' in output, output
    assert calls == "", calls


def test_a_verdict_the_script_does_not_know_stops_the_run(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path)
    (repo / "scripts" / "lib" / "teardown_failures.py").write_text('import sys\nsys.stdout.write("bogus\\t\\t\\n")\n')
    code, output, calls = _run(tmp_path, "clean", repo=repo)
    assert code == 1, output
    assert "gave no known verdict ('bogus')" in _flat(output), output
    assert calls == "", calls


def test_a_cdk_config_file_that_cannot_be_read_is_named(tmp_path: Path) -> None:
    # The region check reads infra/cdk.json and ~/.cdk.json first, so this check is the first to read
    # infra/cdk.context.json.
    repo = _repo_with(tmp_path)
    (repo / "infra" / "cdk.context.json").write_text("{", encoding="utf-8")
    code, output, calls = _run(tmp_path, "clean", repo=repo)
    assert code == 1, output
    assert f"{repo}/infra/cdk.context.json: Expecting property name" in output, output
    assert calls == "", calls


@pytest.mark.parametrize(
    "config",
    [
        pytest.param({"cdk_json": "coa", "home": "foo"}, id="cdk.json's coa over ~/.cdk.json's foo"),
        pytest.param({"cdk_context_json": "coa", "home": "foo"}, id="cdk.context.json's coa over ~/.cdk.json's foo"),
        pytest.param({"cdk_json": "coa", "cdk_context_json": "foo"}, id="cdk.json's coa over cdk.context.json's foo"),
        pytest.param({"cdk_json": None, "home": "foo"}, id="a null in cdk.json, which the app takes as coa"),
    ],
)
def test_without_scl_prefix_a_resource_prefix_the_cdk_cli_does_not_take_stops_nothing(
    tmp_path: Path, config: dict
) -> None:
    # The deploy got the one value the CDK CLI gives the app, coa here: the foo of a file after it named nothing.
    code, output, calls = _run(tmp_path, "clean", repo=_repo_with(tmp_path, **config))
    assert code == 0, output
    assert " --context resource_prefix=coa " in _cdk_ls(calls), calls
    assert "cdk destroy coa-dev-mcp coa-dev-storage --exclusively" in calls, calls


@pytest.mark.parametrize("config", _CONFIG_FILES)
@pytest.mark.parametrize(("scl_prefix", "in_file"), [("foo", "bar"), ("bar", "foo")])
def test_an_scl_prefix_wins_over_the_cdk_config_as_for_the_deploy(
    tmp_path: Path, scl_prefix: str, in_file: str, config: str
) -> None:
    # make deploy-dev passes SCL_PREFIX on the command line, which wins over any file's resource_prefix.
    code, output, calls = _run(tmp_path, "clean", repo=_repo_with(tmp_path, **{config: in_file}), SCL_PREFIX=scl_prefix)
    assert code == 0, output
    assert f" --context resource_prefix={scl_prefix} " in _cdk_ls(calls), calls
    assert f"cdk destroy {scl_prefix}-dev-mcp {scl_prefix}-dev-storage --exclusively" in calls, calls
    assert f"{in_file}-dev" not in calls, calls


def test_scl_prefix_goes_to_cdk_as_resource_prefix(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", SCL_PREFIX="foo")
    assert code == 0, output
    assert " --context resource_prefix=foo " in _cdk_ls(calls), calls
    assert "cdk destroy foo-dev-mcp foo-dev-storage --exclusively" in calls, calls


@pytest.mark.parametrize("config", _CONFIG_FILES)
def test_the_same_resource_prefix_in_the_cdk_config_runs_as_usual(tmp_path: Path, config: str) -> None:
    code, output, calls = _run(tmp_path, "clean", repo=_repo_with(tmp_path, **{config: "coa"}))
    assert code == 0, output
    assert " --context resource_prefix=coa " in _cdk_ls(calls), calls
    assert "cdk destroy coa-dev-mcp coa-dev-storage --exclusively" in calls, calls


def _changes_nothing(calls: str) -> bool:
    """Only the credentials' account and the synth: no call that changes anything."""
    return all(line.startswith("aws sts get-caller-identity") or " cdk ls " in line for line in calls.splitlines())


@pytest.mark.parametrize(
    "stacks",
    [
        pytest.param({"FAKE_EXTRA_STACKS": "foo-dev-storage=foo-dev-storage"}, id="another prefix"),
        pytest.param({"FAKE_EXTRA_STACKS": "coa-dev2-storage=coa-dev2-storage"}, id="a similar prefix"),
        pytest.param({"FAKE_EXTRA_STACKS": "coa-devnetwork=coa-devnetwork"}, id="the prefix without its hyphen"),
        pytest.param({"FAKE_EXTRA_STACKS": "coa-dev-cache=foo-dev-cache"}, id="an artifact id not its stack's name"),
        pytest.param({"FAKE_EXTRA_STACKS": "coa-dev-cache=coa-dev-cache2"}, id="an artifact id other than its name"),
        pytest.param(
            {"FAKE_EXTRA_STACKS": "coa-dev-network2=coa-dev-network"}, id="a network stack under another artifact id"
        ),
        pytest.param({"FAKE_NETWORK_ONLY": "1"}, id="nothing but the network stack"),
        pytest.param({"FAKE_NO_NETWORK": "1"}, id="no network stack"),
    ],
)
def test_a_synth_that_is_not_exactly_this_deployment_changes_nothing(tmp_path: Path, stacks: dict) -> None:
    code, output, calls = _run(tmp_path, "clean", **stacks)
    assert code == 1, output
    assert "is not exactly this deployment's" in _flat(output), output
    assert _changes_nothing(calls), calls


def test_cdk_runs_in_the_region_the_script_resolved(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", AWS_REGION="", CDK_DEFAULT_REGION="eu-west-1")
    assert code == 0, output
    cdk_calls = [line for line in calls.splitlines() if line.startswith("pnpm ")]
    assert cdk_calls, calls
    assert all(line.endswith("AWS_REGION=eu-west-1") for line in cdk_calls), cdk_calls


def _home_with_cdk_json(tmp_path: Path, text: str) -> str:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / ".cdk.json").write_text(text, encoding="utf-8")
    return str(home)


@pytest.mark.parametrize(
    ("region", "code", "said"),
    [
        pytest.param("us-east-1", 0, "", id="the resolved region"),
        pytest.param("eu-west-1", 1, "sets region eu-west-1 but the region resolves to", id="another region"),
    ],
)
def test_a_cdk_json_with_a_byte_order_mark_is_read_as_the_cdk_cli_reads_it(
    tmp_path: Path, region: str, code: int, said: str
) -> None:
    home = _home_with_cdk_json(tmp_path, "\ufeff" + json.dumps({"region": region}))
    got, output, _ = _run(tmp_path, "clean", HOME=home)
    assert got == code and said in output, output


def test_a_cdk_json_in_the_same_region_runs_both_cdk_commands_there(tmp_path: Path) -> None:
    # A stack without an env goes to the CDK CLI's region: both commands get the resolved one.
    code, output, _ = _run(tmp_path, "clean", HOME=_home_with_cdk_json(tmp_path, '{"region": "us-east-1"}'))
    assert code == 0, output
    regions = (tmp_path / "state" / "cdk-regions.log").read_text().splitlines()
    assert regions == ["cdk ls us-east-1", "cdk destroy us-east-1"], regions


@pytest.mark.parametrize(
    ("text", "error"),
    [
        pytest.param('{"region": "eu-west-1"}', "sets region eu-west-1 but the region resolves to", id="another"),
        pytest.param('{"region": 7}', "sets region 7 but the region resolves to us-east-1", id="not a string"),
        pytest.param("{", "could not read", id="not JSON"),
    ],
)
def test_a_cdk_json_region_the_run_did_not_resolve_stops_it(tmp_path: Path, text: str, error: str) -> None:
    # The CDK CLI takes it before AWS_REGION: the deployment it made may be in that region, not this one.
    code, output, calls = _run(tmp_path, "clean", HOME=_home_with_cdk_json(tmp_path, text))
    assert code == 1, output
    assert error in output
    assert calls == "", calls


# yargs .env("CDK") reads every exported name that starts with CDK as an option, camelCased.
@pytest.mark.parametrize(
    "variable",
    # CDK_HOME too: the CDK CLI takes the account from the cache under it without asking STS.
    [
        "CDK_APP",
        "CDKAPP",
        "CDK_A",
        "CDK_PROFILE",
        "CDK_PLUGIN",
        "CDK_ALL",
        "CDK_All",
        "CDK_REGION",
        "CDK_ROLE_ARN",
        "CDK_HOME",
    ],
)
@pytest.mark.parametrize("value", ["x", ""])
@pytest.mark.parametrize("bash", _BASHES)
def test_a_cdk_variable_stops_the_run(tmp_path: Path, variable: str, value: str, bash: str) -> None:
    # Another app, region or credentials, or every stack: none of these is the run the operator approved.
    code, output, calls = _run(tmp_path, "clean", bash=bash, **{variable: value})
    assert code == 1, output
    assert f"ERROR: {variable} is set" in output
    assert calls == "", calls


@pytest.mark.parametrize("bash", _BASHES)
@pytest.mark.parametrize(
    ("name", "shown"),
    [
        pytest.param("CDK-BUILD", "CDK-BUILD", id="CDK-BUILD"),
        pytest.param("CDK.ROLE.ARN", "CDK.ROLE.ARN", id="CDK.ROLE.ARN"),
        # One line of the message still, and what the name is: the name as its JSON.
        pytest.param("CDK\nX", '"CDK\\nX"', id="a line break in the name"),
        pytest.param("CDK_DOCKER ", '"CDK_DOCKER "', id="an allowed name and a space"),
    ],
)
def test_a_cdk_name_that_is_not_an_identifier_stops_the_run(tmp_path: Path, bash: str, name: str, shown: str) -> None:
    # The CDK CLI reads it as one of its options (CDK-BUILD as --build), and bash 4.1 and later pass it on to
    # the CDK CLI without listing it in compgen -e: stopped before any AWS API call or CDK run, on every bash.
    code, output, calls = _run(tmp_path, "clean", bash=bash, **{name: "x"})
    assert code == 1, output
    assert f"ERROR: {shown} is set" in output
    assert calls == "", calls


@pytest.mark.parametrize("bash", _BASHES)
def test_cdk_home_is_refused_for_what_the_cdk_cli_does_with_it(tmp_path: Path, bash: str) -> None:
    # Not an option: the CDK CLI keeps its account cache under it.
    code, output, calls = _run(tmp_path, "clean", bash=bash, CDK_HOME=str(tmp_path / "cdk-home"))
    assert code == 1 and calls == "", output
    assert "the CDK CLI takes the account from the cache under it without asking STS" in _flat(output), output


@pytest.mark.parametrize("bash", _BASHES)
@pytest.mark.parametrize(
    "body",
    [
        # A shim, as pyenv's and asdf's are: it runs the interpreter with all it got.
        pytest.param(f'exec "{sys.executable}" "$@"', id="a shim"),
        # A wrapper that hands the interpreter less than the CDK CLI gets: harmless here.
        pytest.param(f'exec env -u CDK-X "{sys.executable}" "$@"', id="a wrapper that drops a name"),
    ],
)
def test_a_script_in_front_of_python3_hides_no_name_from_the_check(tmp_path: Path, bash: str, body: str) -> None:
    # The check asks the python3 on PATH which interpreter it runs, and runs that one directly: what stands in
    # front of it cannot hand the check another environment than bash hands the CDK CLI.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").write_text(f"#!/bin/sh\n{body}\n")
    (bin_dir / "python3").chmod(0o755)
    code, output, calls = _run(tmp_path, "clean", bash=bash, **{"CDK-X": "x"})
    assert code == 1, output
    assert "ERROR: CDK-X is set" in output
    assert calls == "", calls


@pytest.mark.parametrize("bash", _BASHES)
def test_a_python3_shim_in_front_of_the_interpreter_runs_as_usual(tmp_path: Path, bash: str) -> None:
    # pyenv's and asdf's shims, the workshop image's python3 among them, are scripts that run the interpreter.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (bin_dir / "python3").chmod(0o755)
    code, output, _ = _run(tmp_path, "clean", bash=bash)
    assert code == 0, output


@pytest.mark.parametrize("bash", _BASHES)
def test_a_python3_shell_function_does_not_stand_for_the_python3_on_path(tmp_path: Path, bash: str) -> None:
    # export -f python3, or a BASH_ENV, defines a function bash would run for the name: the check takes the
    # python3 file on PATH, as the CDK CLI's own shell does not see the function. This one runs the interpreter
    # for the script's own python3 calls, but names one that is not there when asked which it runs: had the
    # check asked the function, the run would stop there.
    function = (
        '() { case "$*" in *sys.executable*) echo /nonexistent/python3-of-a-function; return 0 ;; esac\n'
        f'"{sys.executable}" "$@"\n'
        "}"
    )
    code, output, _ = _run(tmp_path, "clean", bash=bash, **{"BASH_FUNC_python3%%": function})
    assert code == 0, output
    assert "is not an executable file" not in _flat(output), output


def test_an_interpreter_python3_names_that_is_not_an_executable_stops_the_run(tmp_path: Path) -> None:
    # A python3 that names itself, a script, as its interpreter: there is nothing to run directly.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").write_text('#!/bin/sh\necho "$0"\n')
    (bin_dir / "python3").chmod(0o755)
    code, output, calls = _run(tmp_path, "clean")
    assert code == 1, output
    assert "is not an executable file" in _flat(output), output
    assert calls == "", calls


def test_a_check_of_the_cdk_names_that_cannot_run_stops_the_run(tmp_path: Path) -> None:
    # An executable python3 that fails: nothing tells which names the CDK CLI would get, so nothing is called.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    false = shutil.which("false")
    assert false, "precondition: false on PATH"
    (bin_dir / "python3").symlink_to(false)
    code, output, calls = _run(tmp_path, "clean")
    assert code == 1, output
    assert "did not say which interpreter it runs" in _flat(output), output
    assert "could not check the names in the environment that start with CDK" in _flat(output), output
    assert "is not an executable file" not in _flat(output), output
    assert calls == "", calls


# A native program that runs no check: it prints what FAKE_CHECK_OUTPUT holds and exits 0. Built with the
# host's C compiler, once per worker: required under CI, else a skip.
_STAND_IN_C = """\
#include <stdio.h>
#include <stdlib.h>

int main(void) {
  const char *text = getenv("FAKE_CHECK_OUTPUT");
  if (text != NULL) fputs(text, stdout);
  return 0;
}
"""


@pytest.fixture(scope="session")
def stand_in(tmp_path_factory: pytest.TempPathFactory) -> Path:
    compiler = next((c for c in ("cc", "gcc", "clang") if shutil.which(c)), None)
    # macOS's /usr/bin/cc without the Command Line Tools only asks to install them.
    if sys.platform == "darwin" and subprocess.run(["xcode-select", "-p"], capture_output=True, check=False).returncode:
        compiler = None
    built = None
    if compiler is not None:
        work = tmp_path_factory.mktemp("stand-in")
        (work / "stand-in.c").write_text(_STAND_IN_C)
        built = subprocess.run(
            [compiler, "-o", str(work / "stand-in"), str(work / "stand-in.c")],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if built.returncode == 0:
            return work / "stand-in"
    reason = (
        f"the C compiler could not build the stand-in: {built.stderr.strip()[:200]}"
        if built is not None
        else "no C compiler on this host to build a native stand-in for the interpreter"
    )
    if os.environ.get("CI"):
        pytest.fail(f"{reason}; the CI test images have gcc")
    pytest.skip(reason)


@pytest.mark.parametrize("bash", _BASHES)
@pytest.mark.parametrize(
    ("interpreter", "printed", "said"),
    [
        pytest.param("true", "", "did not report that it finished", id="no output and status 0 (true)"),
        pytest.param("echo", "", "did not report that it finished", id="several lines (echo)"),
        pytest.param(
            "stand-in", "pass " + "0" * 32, "did not report that it finished", id="the pass line of another run"
        ),
        pytest.param("stand-in", "pass", "did not report that it finished", id="a line of another shape"),
        pytest.param(
            "stand-in",
            "CDK_SAMPLE\nCDK_OTHER",
            "did not report that it finished",
            id="several lines that start with CDK",
        ),
        pytest.param("false", "", "ended with status 1", id="status 1 (false)"),
    ],
)
def test_an_interpreter_that_reports_no_finished_check_stops_the_run(
    tmp_path: Path, bash: str, interpreter: str, printed: str, said: str, request: pytest.FixtureRequest
) -> None:
    # python3 names an executable file, so the check runs it, but what it prints is not the line the check
    # prints once it has gone through every name, or it fails: nothing counts as checked, and nothing is called.
    if interpreter == "stand-in":
        path = str(request.getfixturevalue("stand_in"))
    else:
        found = shutil.which(interpreter)
        if found is None:
            pytest.skip(f"no {interpreter} on PATH")
        path = found
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").write_text(
        f'#!/bin/sh\ncase "$*" in *sys.executable*) echo "{path}"; exit 0 ;; esac\nexec "{sys.executable}" "$@"\n'
    )
    (bin_dir / "python3").chmod(0o755)
    code, output, calls = _run(tmp_path, "clean", bash=bash, FAKE_CHECK_OUTPUT=printed)
    assert code == 1, output
    assert said in _flat(output), output
    assert "could not check the names in the environment that start with CDK" in _flat(output), output
    assert calls == "", calls


def test_the_cdk_name_check_without_python3_on_path_says_so(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    lib = _REPO / "scripts" / "lib" / "cdk-env-names.sh"
    proc = subprocess.run(
        ["/bin/bash", "-c", f'source "{lib}"; coa_cdk_env_refused'],
        env={"PATH": str(empty)},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 1, proc.stderr
    assert "python3 is not on PATH" in proc.stderr


@pytest.mark.parametrize("bash", _BASHES)
@pytest.mark.parametrize("variable", ["CDK_DOCKER", "CDK_DISABLE_VERSION_CHECK", "CDK_DISABLE_CLI_TELEMETRY"])
def test_a_cdk_variable_that_changes_no_target_passes(tmp_path: Path, variable: str, bash: str) -> None:
    code, output, _ = _run(tmp_path, "clean", bash=bash, **{variable: "1"})
    assert code == 0, output


def test_pointers_to_another_envs_runtimes_and_domain_are_left_alone(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "otherenv")
    assert code == 0, output
    assert "delete-agent-runtime" not in calls
    assert "delete-domain" not in calls
    assert "coa_dev_b_context_manager-AAA, not a Runtime of this deployment" in output


def test_this_deployments_domain_is_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "ourdomain")
    assert code == 0, output
    assert "datazone delete-domain --identifier dzd-ours" in calls


@pytest.mark.parametrize("scenario", ["domainerror", "domainmismatch"])
def test_an_unconfirmed_domain_stops_the_run_before_its_pointer_is_deleted(tmp_path: Path, scenario: str) -> None:
    code, output, calls = _run(tmp_path, scenario)
    assert code == 1, output
    assert "Could not confirm DataZone domain dzd-ours" in output
    assert "cdk destroy" not in calls


def test_a_domain_already_deleted_is_not_deleted_again(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "domaingone")
    assert code == 0, output
    assert "delete-domain" not in calls


def test_a_failing_synth_stops_the_run_before_anything_is_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "synthfail")
    assert code == 1, output
    assert "cdk synth failed" in output
    assert "delete-agent-runtime" not in calls


def test_a_cdk_cli_on_another_account_stops_the_run_before_anything_is_deleted(tmp_path: Path) -> None:
    # The operator approved 123456789012 (what the AWS CLI sees); a CDK profile points cdk at another account.
    code, output, calls = _run(tmp_path, "clean", FAKE_CDK_ACCOUNT="999999999999")
    assert code == 1, output
    assert "cdk synth failed" in output
    lines = calls.splitlines()
    assert lines[0].startswith("aws sts get-caller-identity"), calls
    assert len(lines) == 2 and "cdk ls --context env=dev" in lines[1], calls
    assert "--context destroy_expected_account=123456789012" in lines[1]


def test_an_exported_cdk_account_does_not_stand_in_for_the_cdk_clis_own(tmp_path: Path) -> None:
    # The shell exports the approved account; the CDK CLI cannot read its own credentials.
    code, output, calls = _run(tmp_path, "clean", FAKE_CDK_ACCOUNT="none", CDK_DEFAULT_ACCOUNT=_ACCOUNT)
    assert code == 1, output
    assert "cdk synth failed" in output
    lines = calls.splitlines()
    assert len(lines) == 2 and "cdk ls" in lines[1], calls


def test_a_failed_runtime_group_lookup_in_step_1_is_looked_up_again(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "sgfailonce")
    assert code == 0, output
    assert "delete-security-group --group-id sg-mcp" in calls


def test_pinned_security_group_is_retained_and_teardown_deferred(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "pinned")
    assert code == 3, output
    assert "--retain-resources McpSGB45EC69C" in calls
    assert "delete-stack --stack-name coa-dev-network" in calls  # NAT gateway and endpoints go now
    assert "Teardown deferred" in output
    assert "aws ec2 delete-security-group --region us-east-1 --group-id sg-mcp" in output


def test_eni_wait_starts_only_after_the_nat_gateway_and_endpoints_are_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "wait", SCL_ENI_WAIT_MAX_SECONDS="1")
    assert code == 3, output
    assert "Waiting up to 1s" in output
    eni_lookup = "describe-network-interfaces --region us-east-1 --filters Name=group-id"
    assert calls.index("delete-stack --stack-name coa-dev-network") < calls.rindex(eni_lookup)


def test_one_run_wait_finishes_once_aws_releases_the_enis(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "released", SCL_ENI_WAIT_MAX_SECONDS="32400")
    assert code == 0, output
    assert "delete-security-group --group-id sg-mcp" in calls
    assert calls.count("delete-stack --stack-name coa-dev-network") == 2


def test_runtime_still_deleting_is_retained(tmp_path: Path) -> None:
    # Its status cannot be read either: only step 1's record says it is going.
    code, output, calls = _run(tmp_path, "runtime")
    assert code == 3, output
    assert "--retain-resources McpRuntimeC9F015E5" in calls


def test_retained_runtime_then_pinned_group_is_retained_too(tmp_path: Path) -> None:
    # With the Runtime out of the way, CloudFormation reaches the security group
    # AgentCore still holds: the stack must be deleted again, not given up on.
    code, output, calls = _run(tmp_path, "retry")
    assert code == 3, output
    assert "--retain-resources McpRuntimeC9F015E5 McpSGB45EC69C" in calls


def test_runtime_deleted_by_an_earlier_run_is_retained(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "rerun")
    assert code == 0, output
    assert "--retain-resources McpRuntimeC9F015E5" in calls


def test_runtime_an_earlier_run_left_deleting_is_retained(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "rerundeleting")
    assert code == 0, output
    assert "--retain-resources McpRuntimeC9F015E5" in calls


def test_only_the_groups_of_deleted_runtimes_get_the_deletion_time(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "onefail")
    assert code == 0, output
    assert "create-tags --region us-east-1 --resources sg-mcp" in calls
    assert "create-tags --region us-east-1 --resources sg-serve" not in calls


def test_a_failed_stack_with_nothing_to_fix_stops_after_one_pass(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "nofailed")
    assert code == 1, output
    assert calls.count("cdk destroy") == 1


def test_refilled_access_log_bucket_is_emptied_and_retried(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "bucket")
    assert code == 0, output
    # The bucket is versioned: every version and delete marker goes, until a page lists none. Both
    # calls name the approved account as the bucket's owner, so a same-named bucket elsewhere fails.
    owner = f"--bucket {_STORAGE_LOGS} --region us-east-1 --expected-bucket-owner {_ACCOUNT}"
    assert calls.count(f"s3api list-object-versions {owner}") == 2
    assert calls.count(f"s3api delete-objects {owner}") == 1
    deleted = (tmp_path / "state" / "deleted.log").read_text()
    assert '{"Key": "a.log", "VersionId": "v1"}, {"Key": "a.log", "VersionId": "m1"}' in deleted
    assert "s3 rm" not in calls
    assert "--retain-resources" not in calls


def test_a_delete_error_that_clears_is_tried_again(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "bucketflaky")
    assert code == 0, output
    assert calls.count("s3api delete-objects") == 2


def test_a_version_the_log_bucket_keeps_stops_the_teardown(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "bucketdeny")
    assert code == 1, output
    assert f"Could not delete every version in {_STORAGE_LOGS}" in output
    assert "AccessDenied" in output
    # Tried three times, then given up rather than looping on the key S3 keeps refusing.
    assert calls.count("s3api delete-objects") == 3
    assert "delete-stack --stack-name coa-dev-network" not in calls


def test_unknown_failure_stops_without_retaining(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "unknown")
    assert code == 1, output
    assert "does not handle" in output
    assert "--retain-resources" not in calls
    assert "delete-stack --stack-name coa-dev-network" not in calls


_NOT_AGENTCORE = "not only because of AgentCore's ENIs"


# Exit 3 only while AgentCore's own ENIs hold what is left: anything else is a failure,
# reported as itself.
@pytest.mark.parametrize(
    ("scenario", "marker"),
    [
        ("netfail", _NOT_AGENTCORE),  # the network stack failed on something no ENI holds
        ("netpinned", _NOT_AGENTCORE),  # dependencies with no AgentCore ENI left to explain them
        ("netsgpinned", _NOT_AGENTCORE),  # one of the network stack's own groups is held
        ("heldnetfail", _NOT_AGENTCORE),  # AgentCore holds the subnets, but the namespace failed too
        ("natleft", _NOT_AGENTCORE),  # the NAT gateway is still there
        ("refused", "delete-stack failed for coa-dev-network"),
        ("enideny", "Could not look up the ENIs of"),
        ("foreign", "ENIs other than AgentCore's hold"),
        ("rerunfail", "The teardown did not finish"),  # cdk destroy failed with the network stack gone
        ("listfail", "Could not list the connector stacks"),  # while AgentCore holds the groups
        ("throttle", "Could not look up everything"),  # likewise, at verification
        ("rerunsgfail", "Could not look up the runtime security groups"),
        ("orphan", "coa-dev-old-structured"),  # a stack the app no longer synthesizes
        ("rtfailed", "does not handle"),  # a Runtime whose delete failed is not left out
        ("foreigneni", "eni-foreign"),  # an ENI in the VPC that is not AgentCore's
        ("netslow", "is still DELETE_IN_PROGRESS"),  # the network stack outlasts the wait
    ],
)
def test_anything_else_holding_the_rest_is_a_failure_not_deferred(tmp_path: Path, scenario: str, marker: str) -> None:
    code, output, _ = _run(tmp_path, scenario)
    assert code == 1, output
    assert marker in output
    assert "Teardown deferred" not in output
    assert "unbound variable" not in output


def test_a_change_set_only_stack_is_not_a_leftover(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "review")
    assert code == 0, output


def test_a_runtime_group_that_is_still_settling_is_deleted_on_a_retry(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "sgretry")
    assert code == 0, output
    assert calls.count("delete-security-group --group-id sg-mcp") == 2


def test_a_malformed_wait_stops_the_run_before_anything_is_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", SCL_CONNECTOR_DELETE_WAIT_MAX_SECONDS="30m")
    assert code == 1, output
    assert "must be a whole number" in output
    assert "delete-agent-runtime" not in calls


def test_detached_lambda_enis_are_swept_before_the_network_stack(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "lambda")
    assert code == 0, output
    assert "Name=vpc-id,Values=vpc-from-stack" in calls
    assert "lambda get-function --function-name coa-dev-old-fn" in calls
    assert calls.index("delete-network-interface") < calls.index("delete-stack --stack-name coa-dev-network")


_GD_FLAG = {"SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT": "1"}
_GD_DELETE_ENDPOINT = "delete-vpc-endpoints --region us-east-1 --vpc-endpoint-ids vpce-gd"
_GD_DELETE_SG = "delete-security-group --region us-east-1 --group-id sg-gd"


def test_guardduty_endpoint_in_our_vpc_is_deleted_when_asked(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_flag", **_GD_FLAG)
    assert code == 0, output
    assert "Name=vpc-id,Values=vpc-123 Name=service-name,Values=com.amazonaws.us-east-1.guardduty-data" in calls
    # Endpoint, then its group, then the stack.
    assert calls.index(_GD_DELETE_ENDPOINT) < calls.index(_GD_DELETE_SG)
    assert calls.index(_GD_DELETE_SG) < calls.index("delete-stack --stack-name coa-dev-network")
    assert "Deleted GuardDuty's endpoint vpce-gd" in output


def test_guardduty_endpoint_without_the_flag_fails_with_the_ids_and_the_flag(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_noflag")
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls
    assert _GD_DELETE_SG not in calls
    assert "delete-stack --stack-name coa-dev-network" in calls  # the NAT gateway and endpoints still go
    assert (
        "GuardDuty Runtime Monitoring left endpoint vpce-gd and security group sg-gd in vpc-123, outside CloudFormation"
        in output
    )
    assert "SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1 SCL_PREFIX=coa" in output
    assert "aws ec2 delete-vpc-endpoints --region us-east-1 --vpc-endpoint-ids vpce-gd" in output
    assert "aws ec2 delete-security-group --region us-east-1 --group-id sg-gd" in output
    assert "disable GuardDuty Runtime Monitoring" in output
    assert "Teardown deferred" not in output
    assert output.count("GuardDuty Runtime Monitoring left endpoint") == 1  # reported once, at the end


@pytest.mark.parametrize(("scenario", "rerun_code"), [("gd_noflag", 0), ("gd_heldnoflag", 3)])
def test_guardduty_printed_commands_then_a_rerun_finish_the_teardown(
    tmp_path: Path, scenario: str, rerun_code: int
) -> None:
    code, output, _ = _run(tmp_path, scenario)
    assert code == 1, output
    printed = [line.removeprefix("ERROR:   ") for line in output.splitlines() if line.startswith("ERROR:   ")]
    manual = [cmd for cmd in printed if cmd.startswith(("aws ", "while aws "))]
    assert manual == [
        "aws ec2 delete-vpc-endpoints --region us-east-1 --vpc-endpoint-ids vpce-gd",
        "while aws ec2 describe-vpc-endpoints --region us-east-1 --vpc-endpoint-ids vpce-gd"
        " --query 'VpcEndpoints[].State' --output text 2>/dev/null | grep -qv deleted; do sleep 15; done",
        "aws ec2 delete-security-group --region us-east-1 --group-id sg-gd",
    ]
    assert "SCL_PREFIX=coa AWS_REGION=us-east-1 ./scripts/destroy.sh dev" in printed
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}"}
    env.update(FAKE_SCENARIO=scenario, FAKE_STATE=str(tmp_path / "state"))
    for cmd in manual:  # as an operator would paste them
        subprocess.run(["bash", "-c", cmd], env=env, check=True, timeout=30)
    code, output, calls = _run(tmp_path, scenario)  # still without the flag
    assert code == rerun_code, output
    assert "GuardDuty Runtime Monitoring left" not in output


def test_guardduty_endpoint_deleted_while_agentcore_still_holds_the_vpc_defers(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_held", **_GD_FLAG)
    assert code == 3, output
    assert _GD_DELETE_ENDPOINT in calls
    assert "Teardown deferred" in output


@pytest.mark.parametrize("scenario", ["gd_heldnoflag", "gd_sgonly"])
def test_guardduty_leftovers_are_never_deferred(tmp_path: Path, scenario: str) -> None:
    # gd_sgonly: the group holds the VPC without an ENI, which reads like AgentCore's hold.
    code, output, _ = _run(tmp_path, scenario)
    assert code == 1, output
    assert "Teardown deferred" not in output
    assert "SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1" in output


def test_guardduty_endpoint_put_back_on_a_retry_is_deleted_again(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_recreated", SCL_ENI_WAIT_MAX_SECONDS="1", **_GD_FLAG)
    assert code == 3, output
    assert f"{_GD_DELETE_ENDPOINT} --query" in calls
    assert "delete-vpc-endpoints --region us-east-1 --vpc-endpoint-ids vpce-gd2" in calls


def test_guardduty_is_left_alone_in_an_imported_vpc(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_imported", **_IMPORTED_VPC, **_GD_FLAG)
    assert code == 0, output
    assert "describe-vpc-endpoints" not in calls
    assert "sg-gd" not in calls


@pytest.mark.parametrize("scenario", ["gd_othervpc", "gd_forged", "gd_sgname"])
def test_only_guardduty_resources_of_our_vpc_are_deleted(tmp_path: Path, scenario: str) -> None:
    # Another VPC's endpoint, a GuardDutyManaged tag on another service, a group of another name.
    code, output, calls = _run(tmp_path, scenario, **_GD_FLAG)
    assert code == 0, output
    assert "delete-vpc-endpoints" not in calls
    assert "delete-security-group --region us-east-1 --group-id sg-gd" not in calls


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("gd_foreign", "other ENIs are still in the VPC: eni-foreign"),
        ("gd_shared", "subnet subnet-2 is shared through AWS RAM"),
        ("gd_vpcowner", "vpc-123 belongs to account 999999999999"),
        ("gd_untagged", "vpce-gd look like GuardDuty's but are not tagged GuardDutyManaged=true"),
        ("gd_otherowner", "vpce-gd look like GuardDuty's but are not tagged GuardDutyManaged=true in this account"),
        ("gd_otherac", "other ENIs are still in the VPC: eni-ac-other"),  # another deployment's AgentCore ENI
    ],
)
def test_guardduty_endpoint_others_may_use_is_not_deleted(tmp_path: Path, scenario: str, reason: str) -> None:
    code, output, calls = _run(tmp_path, scenario, **_GD_FLAG)
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls
    assert _GD_DELETE_SG not in calls
    assert reason in output


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("gd_subnetfail", "could not list its subnets"),
        ("gd_ramfail", "could not check for RAM-shared subnets"),
        ("gd_stackfail", "could not list coa-dev-network"),
    ],
)
def test_guardduty_check_that_fails_refuses_the_delete(tmp_path: Path, scenario: str, reason: str) -> None:
    code, output, calls = _run(tmp_path, scenario, **_GD_FLAG)
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls
    assert reason in output


def test_guardduty_ram_shared_subnet_at_a_page_boundary_is_found(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_rampaged", **_GD_FLAG)
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls
    assert "subnet subnet-2 is shared through AWS RAM" in output


def test_guardduty_network_stack_endpoint_at_a_page_boundary_is_not_foreign(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_stackpaged", **_GD_FLAG)
    assert code == 0, output
    # Before the first delete-stack: the network stack's ENIs are still there, unlike on the retry.
    assert calls.index(_GD_DELETE_ENDPOINT) < calls.index("delete-stack --stack-name coa-dev-network")


def test_guardduty_refusal_that_clears_is_deleted_on_the_retry(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_transient", **_GD_FLAG)
    assert code == 0, output
    first, second = (m.start() for m in re.finditer("delete-stack --stack-name coa-dev-network", calls))
    assert first < calls.index(_GD_DELETE_ENDPOINT) < second


def test_guardduty_lookup_denied_names_the_api_not_the_delete_permissions(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_ramdeny", **_GD_FLAG)
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls
    assert "An IAM policy or SCP denies ram:ListResources" in output
    assert "ec2:DeleteVpcEndpoints" not in output


def test_guardduty_lookup_failure_with_nothing_found_fails_without_the_disable_advice(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "gd_lookupfail", **_GD_FLAG)
    assert code == 1, output
    assert "Could not look up GuardDuty's endpoint in vpc-123" in output
    assert "disable GuardDuty Runtime Monitoring" not in output


def test_guardduty_endpoint_lookup_denied_fails_without_deferring(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "gd_epdeny", **_GD_FLAG)
    assert code == 1, output
    assert "Could not look up GuardDuty's endpoint in vpc-123" in output
    assert "An IAM policy or SCP denies ec2:DescribeVpcEndpoints" in output
    assert "Teardown deferred" not in output


def test_network_vpc_lookup_failure_fails_instead_of_deferring(tmp_path: Path) -> None:
    # Without its VPC, the sweep cannot see GuardDuty's group, which holds the VPC like AgentCore's ENIs.
    code, output, _ = _run(tmp_path, "gd_vpclookupfail", **_GD_FLAG)
    assert code == 1, output
    assert "Could not look up the network stack's VPC" in output
    assert "Teardown deferred" not in output


def test_guardduty_vpc_already_gone_is_not_an_error(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_vpcgone", **_GD_FLAG)
    assert code == 0, output
    assert "delete-vpc-endpoints" not in calls
    assert "GuardDuty Runtime Monitoring left" not in output
    assert "Could not look up" not in output


def test_guardduty_endpoint_delete_refused_in_unsuccessful_fails(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_unsuccessful", **_GD_FLAG)
    assert code == 1, output
    assert "Could not delete GuardDuty's endpoint vpce-gd: vpce-gd\tOperationNotPermitted" in output
    assert _GD_DELETE_SG not in calls
    assert "An IAM policy or SCP denies" not in output


def test_guardduty_delete_denied_fails_at_once_with_a_hint(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_denied", **_GD_FLAG)
    assert code == 1, output
    assert calls.count("delete-vpc-endpoints") == 1  # once per sweep, no retry loop
    assert "An IAM policy or SCP denies it" in output
    assert "Teardown deferred" not in output


def test_guardduty_endpoint_slower_than_the_wait_fails(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_slow", **_GD_FLAG)
    assert code == 1, output
    assert "vpce-gd was still being deleted after 600s" in output
    assert _GD_DELETE_SG not in calls


def test_guardduty_group_still_settling_is_deleted_on_a_retry(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_sgretry", **_GD_FLAG)
    assert code == 0, output
    assert calls.count(_GD_DELETE_SG) == 2


def test_guardduty_sweep_waits_for_step_7(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_step7", **_GD_FLAG)
    assert code == 1, output
    assert "describe-vpc-endpoints" not in calls


@pytest.mark.parametrize("sibling_network", ["UPDATE_COMPLETE", "UPDATE_IN_PROGRESS"])
def test_connectors_of_a_sibling_deployment_are_left_alone(tmp_path: Path, sibling_network: str) -> None:
    code, output, calls = _run(tmp_path, "sibling", FAKE_SIBLING_STATUS=sibling_network)
    assert code == 0, output
    assert "delete-stack --stack-name coa-dev-x-coa-connector" in calls
    assert "delete-stack --stack-name coa-dev-b-x-coa-connector" not in calls


def test_a_connector_an_earlier_run_started_deleting_is_awaited(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "conninprogress")
    assert code == 0, output
    assert "describe-stacks --stack-name coa-dev-example-coa-connector" in calls


def test_a_connector_still_being_created_is_reported_not_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "connbusy")
    assert code == 1, output
    assert "coa-dev-example-coa-connector\tCREATE_COMPLETE" in output
    assert "delete-stack --stack-name coa-dev-example-coa-connector" not in calls


def test_a_failed_connector_is_deleted_again_after_the_lambda_eni_sweep(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "connretry")
    assert code == 0, output
    deletes = "delete-stack --stack-name coa-dev-example-coa-connector"
    assert calls.count(deletes) == 2
    assert calls.index("Name=vpc-id,Values=") < calls.rindex(deletes)


_GLUE_OURS = "coadevds_0123456789abcdef"
_GLUE_ARN = f"arn:aws:glue:us-east-1:123456789012:connection/{_GLUE_OURS}"
_GLUE_CATALOG = f'{{"Catalog":{{"Id":"123456789012:{_GLUE_OURS}"}}}}'


def test_no_federated_glue_connection_leaves_glue_alone(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean")
    assert code == 0, output
    assert "No federated Glue connections of this deployment (coadevds_*)" in output
    assert "glue delete-" not in calls
    assert "deregister-resource" not in calls


def test_a_leftover_federated_connection_is_deleted_before_cdk_destroy(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_one")
    assert code == 0, output
    assert f"Deleted federated Glue connection {_GLUE_OURS}" in output
    # The order of the API's own source delete (cleanup_federated_resources).
    steps = [
        f"glue delete-catalog --catalog-id {_GLUE_OURS}",
        f"lakeformation deregister-resource --resource-arn {_GLUE_ARN}",
        f"glue delete-connection --connection-name {_GLUE_OURS}",
        "cdk destroy",
    ]
    positions = [calls.index(step) for step in steps]
    assert positions == sorted(positions), calls


def test_a_rerun_after_the_glue_sweep_deletes_nothing_more(tmp_path: Path) -> None:
    _run(tmp_path, "glue_one")
    code, output, calls = _run(tmp_path, "glue_one")
    assert code == 0, output
    assert "glue delete-" not in calls
    assert "No federated Glue connections of this deployment" in output


def test_only_this_deployments_federated_connections_are_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_several")
    assert code == 0, output
    deleted = re.findall(r"glue delete-connection --connection-name (\S+)", calls)
    assert sorted(deleted) == sorted([_GLUE_OURS, "coadevds_fedcba9876543210", "coadevds_00112233445566aa"])
    # Same name shape, another deployment's role: "COA"/"dev" and "coa"/"d-ev" alias "coa"/"dev".
    assert "its role is arn:aws:iam::123456789012:role/COA-dev-federated-catalog-role" in output
    assert "its role is arn:aws:iam::123456789012:role/coa-d-ev-federated-catalog-role" in output
    assert "Leaving Glue connection coadevds_dddddddddddddddd: it does not use" in output
    assert "coadev1ds_" not in output  # a sibling env's ("dev-1") is not even named like ours
    assert "Glue connection demo-pg is not this deployment's but uses its connector security group" in output
    assert "Federated catalogs left" not in output  # the aliases' catalogs are theirs


def test_a_catalog_the_operator_cannot_drop_keeps_its_connection_and_fails_the_run(tmp_path: Path) -> None:
    # Glue refuses DeleteConnection while the catalog exists: nothing else is tried, nor waited for.
    code, output, calls = _run(tmp_path, "glue_catalogdeny")
    assert code == 1, output
    assert "lakeformation grant-permissions" in calls  # tried, as an administrator could
    assert output.count(f"aws glue delete-catalog --region us-east-1 --catalog-id {_GLUE_OURS}") == 1
    assert (
        "aws lakeformation grant-permissions --region us-east-1 --permissions DROP --principal"
        f" DataLakePrincipalIdentifier=<your-principal-arn> --resource '{_GLUE_CATALOG}'"
    ) in output
    assert "only a data lake administrator grant DROP" in output
    assert "glue delete-connection" not in calls
    assert "deregister-resource" not in calls
    assert "Waiting up to" not in output
    assert "whose connection is gone" not in output  # its connection is still there


def test_a_rerun_after_an_admin_dropped_the_catalogs_deletes_the_connections(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "glue_catalogdeny")
    assert code == 1, output
    (tmp_path / "state" / "glue-catalog-dropped").touch()  # an administrator ran the printed commands
    code, output, calls = _run(tmp_path, "glue_catalogdeny")
    assert code == 0, output
    assert f"lakeformation deregister-resource --resource-arn {_GLUE_ARN}" in calls
    assert f"glue delete-connection --connection-name {_GLUE_OURS}" in calls
    assert "lakeformation grant-permissions" not in calls


def test_a_lake_formation_admin_grants_itself_drop_and_deletes_everything(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_lfadmin")
    assert code == 0, output
    grant = (
        "lakeformation grant-permissions --region us-east-1 --principal"
        " DataLakePrincipalIdentifier=arn:aws:iam::123456789012:role/Admin"
        f" --resource {_GLUE_CATALOG} --permissions DROP"
    )
    delete = f"glue delete-connection --connection-name {_GLUE_OURS}"
    steps = [f"glue delete-catalog --catalog-id {_GLUE_OURS}", grant, delete]
    positions = [calls.find(step) for step in steps]
    assert -1 not in positions and positions == sorted(positions), calls
    assert calls.count(f"glue delete-catalog --catalog-id {_GLUE_OURS}") == 2
    assert "after granting arn:aws:iam::123456789012:role/Admin DROP on it" in output


def test_a_failed_delete_after_granting_drop_revokes_the_grant(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_lfadmin_dropfails")
    assert code == 1, output
    grants, revokes = calls.count("lakeformation grant-permissions"), calls.count("lakeformation revoke-permissions")
    assert grants >= 1 and revokes == grants, calls
    assert calls.index("lakeformation grant-permissions") < calls.index("lakeformation revoke-permissions")
    assert f"aws glue delete-catalog --region us-east-1 --catalog-id {_GLUE_OURS}" in output


def test_a_revoke_that_fails_after_a_failed_delete_reports_the_grant_left(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_lfadmin_revokefail")
    assert code == 1, output
    assert "so the grant is still on it" in output
    revoke = (
        "aws lakeformation revoke-permissions --region us-east-1 --permissions DROP --principal"
        f" DataLakePrincipalIdentifier=arn:aws:iam::123456789012:role/Admin --resource '{_GLUE_CATALOG}'"
    )
    assert f"ERROR:   {revoke}" in output


def test_a_catalog_gone_by_the_retry_after_the_grant_counts_as_dropped(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_lfadmin_retrynotfound")
    assert code == 0, output
    assert calls.count(f"glue delete-catalog --catalog-id {_GLUE_OURS}") == 2
    assert f"glue delete-connection --connection-name {_GLUE_OURS}" in calls
    assert "lakeformation revoke-permissions" not in calls  # the grant went with the catalog


def test_a_failure_step_8_clears_does_not_fail_the_run(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_listonce")
    assert code == 0, output
    assert "Could not list the Glue connections" in output  # step 6, throttled
    assert "could not delete or look up" not in output
    assert calls.count(f"glue delete-connection --connection-name {_GLUE_OURS}") == 1


def test_a_catalog_whose_connection_is_gone_is_reported_not_a_failure(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_orphancatalog")
    assert code == 0, output
    assert "Federated catalogs left whose connection is gone" in output
    # Matched by name alone: it may be an alias's, so the commands come with a warning.
    assert "they may belong to another" in output
    assert "deployment whose prefix and env sanitise to the same name: check that before running" in output
    assert f"aws glue delete-catalog --region us-east-1 --catalog-id {_GLUE_OURS}" in output


@pytest.mark.parametrize(
    ("scenario", "command"),
    [
        ("glue_deregdeny", f"aws lakeformation deregister-resource --region us-east-1 --resource-arn {_GLUE_ARN}"),
        ("glue_deletedeny", f"aws glue delete-connection --region us-east-1 --connection-name {_GLUE_OURS}"),
        ("glue_listdeny", "aws glue get-connections --region us-east-1"),  # not taken as "none"
    ],
)
def test_federated_glue_left_behind_fails_the_run_with_the_command(tmp_path: Path, scenario: str, command: str) -> None:
    code, output, calls = _run(tmp_path, scenario)
    assert code == 1, output
    assert command in output
    assert "No federated Glue connections" not in output
    if scenario == "glue_deregdeny":  # the connection still goes, so the network stack can
        assert calls.count(f"glue delete-connection --connection-name {_GLUE_OURS}") == 1
        assert calls.count("lakeformation deregister-resource") == 1


def test_a_registration_whose_connection_is_gone_is_deregistered(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_dangling")
    assert code == 0, output
    assert f"Deregistered {_GLUE_ARN} from Lake Formation" in output


def test_a_connection_still_being_created_is_deleted_once_ready(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_inprogress")
    assert code == 0, output
    assert "is still being created" in output
    assert calls.count("glue get-connection --name") == 3
    assert calls.rindex("glue get-connection --name") < calls.index("glue delete-connection")


def test_glue_enis_still_held_after_the_wait_fail_the_run(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_held")
    assert code == 1, output
    assert "Glue is still releasing the ENIs of deleted federated connections on sg-connector: eni-glue1" in output
    assert "Teardown deferred" not in output
    assert "unbound variable" not in output
    assert "delete-network-interface" not in calls  # attached: AWS's to release
    assert "delete-stack --stack-name coa-dev-network" in calls  # its NAT gateway and endpoints still go


def test_a_network_stack_without_a_connector_group_is_not_a_glue_failure(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_nosg")
    assert code == 0, output
    assert "No federated Glue connections of this deployment" in output
    assert "Values=sg-connector" not in calls


def test_a_failed_glue_eni_lookup_fails_the_run_without_waiting(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_enilookupfail")
    assert code == 1, output
    assert "Could not tell whether Glue still holds ENIs of federated connections on sg-connector" in output
    assert "unknown (the lookup failed: An error occurred (UnauthorizedOperation))" in output
    assert "Waiting up to" not in output
    assert calls.count("Values=sg-connector") == 1  # not polled for 30 minutes


def test_an_aliased_connection_on_the_connector_group_is_not_waited_for(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_rolealias_sg")
    assert code == 1, output
    assert "Leaving Glue connection coadevds_aaaaaaaaaaaaaaaa: named like this deployment's" in output
    assert "It uses the connector security group sg-connector: coa-dev-network cannot be deleted" in output
    assert "Waiting up to" not in output
    assert "glue delete-connection" not in calls


def test_no_glue_eni_is_deleted_while_a_connection_still_uses_the_group(tmp_path: Path) -> None:
    _, output, calls = _run(tmp_path, "glue_foreign_available_eni")
    assert "Glue connection demo-pg is not this deployment's but uses its connector security group" in output
    assert "delete-network-interface" not in calls  # the available ENI may be demo-pg's
    assert "Waiting up to" not in output


def test_an_orphaned_glue_eni_is_deleted_and_an_attached_one_awaited(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_orphan")
    assert code == 0, output
    assert "Glue released them" in output
    deleted = re.findall(r"delete-network-interface --network-interface-id (\S+)", calls)
    assert deleted == ["eni-glue-orphan"]  # neither the attached one nor one that is not Glue's
    assert calls.index("eni-glue-orphan") < calls.index("delete-stack --stack-name coa-dev-network")


def test_agentcore_alone_holding_after_the_glue_sweep_still_defers(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_agentcore")
    assert code == 3, output
    assert "Teardown deferred" in output
    assert f"glue delete-connection --connection-name {_GLUE_OURS}" in calls


def test_a_lambda_eni_holding_a_network_group_is_swept_and_the_stack_deleted_again(tmp_path: Path) -> None:
    # AgentCore holds the runtime groups too: still a deferral, once the Lambda ENI is gone.
    code, output, calls = _run(tmp_path, "lambdapinned")
    assert code == 3, output
    assert "delete-network-interface --network-interface-id eni-lambda1" in calls
    assert calls.count("delete-stack --stack-name coa-dev-network") == 2


def test_a_group_whose_stack_is_still_there_is_left_to_it(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "ownerlive")
    assert code == 1, output  # the verification reports the live stack
    assert "delete-security-group --group-id sg-mcp" not in calls
    assert "delete-security-group --group-id sg-serve" in calls


def test_already_deleted_security_group_is_not_pending(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "sgnotfound")
    assert code == 0, output


# An imported VPC needs its OpenSearch Serverless endpoint: synth fails without it.
_IMPORTED_VPC = {"SCL_VPC_ID": "vpc-imported", "SCL_AOSS_VPC_ENDPOINT_ID": "vpce-0abc123def4567890"}


def test_imported_vpc_deletes_the_network_stack_and_waits_only_for_the_groups(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "imported", **_IMPORTED_VPC)
    assert code == 3, output
    assert "delete-stack --stack-name coa-dev-network" in calls
    assert "aws ec2 delete-security-group --region us-east-1 --group-id sg-mcp" in output


def test_imported_vpc_rerun_command_keeps_the_vpc_variables(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "imported", **_IMPORTED_VPC)
    assert code == 3, output
    assert "SCL_VPC_ID=vpc-imported SCL_AOSS_VPC_ENDPOINT_ID=vpce-0abc123def4567890 ./scripts/destroy.sh" in output


def test_imported_vpc_without_endpoint_fails_before_synth(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "imported", SCL_VPC_ID="vpc-imported")
    assert code == 1, output
    assert "also set SCL_AOSS_VPC_ENDPOINT_ID" in output
    assert "cdk" not in calls


def test_imported_vpc_waits_for_the_enis_too(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "imported", **_IMPORTED_VPC, SCL_ENI_WAIT_MAX_SECONDS="1")
    assert code == 3, output
    assert "Waiting up to 1s" in output


def test_region_split_is_refused(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", AWS_DEFAULT_REGION="eu-west-1")
    assert code == 1, output
    assert "set them to the same region" in output
    assert "delete-agent-runtime" not in calls


def test_the_aoss_inspect_stack_is_deleted_before_the_network_stack(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "inspect")
    assert code == 0, output
    delete_inspect = "delete-stack --stack-name coa-integ-aoss-inspect"
    assert calls.index(delete_inspect) < calls.index("delete-stack --stack-name coa-dev-network")
    # Awaited in step 8, and its detached Lambda ENIs are swept like the deployment's own.
    assert calls.rindex("describe-stacks --stack-name coa-integ-aoss-inspect") > calls.index(delete_inspect)
    assert "AWS Lambda VPC ENI-coa-integ-aoss-inspect*" in calls


def test_a_deployment_without_the_inspect_stack_never_mentions_it(tmp_path: Path) -> None:
    # The inspect stack is internal test infrastructure; customers never have it.
    code, output, _ = _run(tmp_path, "clean")
    assert code == 0, output
    assert "aoss-inspect" not in output


def test_an_aoss_inspect_stack_that_will_not_delete_fails_the_teardown(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "inspectfail")
    assert code == 1, output
    assert calls.count("delete-stack --stack-name coa-integ-aoss-inspect") == 2  # again after the ENI sweep
    assert "coa-integ-aoss-inspect\tDELETE_FAILED" in output


def test_a_failed_inspect_stack_lookup_does_not_mark_a_customer_run_unverified(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "inspectunknown")
    assert code == 0, output
    assert "Could not check for the integ test inspect stack" in output
    assert "delete-stack --stack-name coa-integ-aoss-inspect" not in calls


def test_an_inspect_stack_hidden_by_a_failed_lookup_is_still_reported(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "inspectflaky")
    assert code == 1, output
    assert "coa-integ-aoss-inspect\tCREATE_COMPLETE" in output
    assert "delete-stack --stack-name coa-integ-aoss-inspect" not in calls


def test_the_vkg_drain_wait_describes_more_than_ten_services_in_batches(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_many")
    assert code == 0, output
    describes = [line for line in calls.splitlines() if "ecs describe-services" in line]
    assert len(describes) == 2  # 11 services: one call of 10, one of 1
    assert all(line.count("service/coa-dev-vkg-cluster/") <= 10 for line in describes)
    assert "All VKG services INACTIVE." in output
    assert "describe-services failed" not in output


def test_a_cli_warning_on_a_successful_describe_is_not_a_failure(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_warning")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 1
    assert "All VKG services INACTIVE." in output
    assert "describe-services failed" not in output


def test_a_failed_describe_is_reported_with_its_error_on_one_line(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_throttled")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 2  # retried after the failure
    assert (
        "WARN:  describe-services failed: An error occurred (ThrottlingException) when calling the"
        " DescribeServices operation: Rate exceeded\n"
    ) in output
    assert "All VKG services INACTIVE." in output


def test_a_describe_that_returns_no_count_is_not_reported_as_a_failed_call(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_none")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 2
    assert "describe-services returned unexpected output instead of a count: 'None'" in output
    assert "describe-services failed" not in output
    assert "All VKG services INACTIVE." in output


def test_the_vkg_drain_wait_sums_the_batches_until_every_service_is_inactive(tmp_path: Path) -> None:
    # 23 services in batches of 10, 10 and 3. Still active per poll: 7+10+3, 3+10+0, 0+10+0, then 0.
    # The middle batch drains last, so counting only the first batch would stop after the third
    # poll, and counting only the last one after the second.
    code, output, calls = _run(tmp_path, "vkg_drain")
    assert code == 0, output
    describes = [line for line in calls.splitlines() if "ecs describe-services" in line]
    assert len(describes) == 12  # 4 polls of 3 batches
    assert [line.count("service/coa-dev-vkg-cluster/") for line in describes] == [10, 10, 3] * 4
    for k in range(1, 24):  # every service in exactly one batch per poll
        assert sum(bool(re.search(rf"/coa-dev-vkg-ns{k} ", line)) for line in describes) == 4, k
    assert "All VKG services INACTIVE." in output
    assert "still not INACTIVE" not in output


def test_a_vkg_cluster_gone_during_the_drain_wait_counts_as_no_services_left(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_clustergone")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 1  # no retries for the whole wait budget
    assert "VKG cluster 'coa-dev-vkg-cluster' no longer exists, so no services remain" in output
    assert "ClusterNotFoundException" in output
    assert "describe-services failed" not in output


@pytest.mark.parametrize(
    ("scenario", "warning"),
    [
        ("vkg_batchfail", "describe-services failed: An error occurred (ThrottlingException)"),
        ("vkg_batchnone", "describe-services returned unexpected output instead of a count: 'None'"),
    ],
)
def test_a_later_batch_failing_discards_the_poll_instead_of_using_the_partial_count(
    tmp_path: Path, scenario: str, warning: str
) -> None:
    # 11 services: batch 1 is drained from the start, batch 2 fails on the first poll,
    # has 1 left on the second and none on the third. Batch 1's 0 alone must not end the wait.
    code, output, calls = _run(tmp_path, scenario)
    assert code == 0, output
    describes = [line for line in calls.splitlines() if "ecs describe-services" in line]
    assert [line.count("service/coa-dev-vkg-cluster/") for line in describes] == [10, 1] * 3
    assert output.count(warning) == 1
    assert "Treating the services as still active and retrying" in output
    assert "All VKG services INACTIVE." in output  # only after the third, complete poll


def test_describe_failures_through_the_whole_wait_budget_go_on_to_cdk_destroy(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_alwaysthrottled", SCL_ECS_WAIT_MAX_SECONDS="0")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 1  # the budget ends the retries
    assert "Could not count the VKG services through the 0s" in output
    assert "All VKG services INACTIVE." not in output
    assert "cdk destroy" in calls


def test_an_error_that_only_mentions_cluster_not_found_is_retried(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_clustermention")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 2
    assert "describe-services failed: An error occurred (AccessDeniedException)" in output
    assert "no longer exists" not in output
    assert "All VKG services INACTIVE." in output


def test_the_namespaces_task_definitions_are_deregistered_once_each(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_taskdefs")
    assert code == 0, output
    deregistered = re.findall(r"deregister-task-definition --task-definition \S+/(\S+)", calls)
    assert sorted(deregistered) == sorted(["coa-dev-vkg-ns1:1", "coa-dev-vkg-ns1:2", "coa-dev-vkg-ns10:1"])
    assert "Deregistered 3 VKG task definition(s)." in output


def test_a_failed_listing_ends_with_the_warning_not_the_success_line(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_taskdefsdenied")
    assert code == 0, output  # leftover revisions don't block the teardown
    assert "Could not list the VKG task definitions" in output
    assert "1 VKG task-definition listing(s) or deregistration(s) failed" in output
    assert "Deregistered 0 VKG task definition(s)" not in output
    assert "ecs deregister-task-definition" not in calls


def test_a_bucket_name_the_stack_does_not_own_is_never_emptied(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "bucketname")
    assert code == 1, output
    assert f"not emptying coa-dev-sources-logs-{_ACCOUNT}: not one of this stack's access-log buckets" in output
    assert "s3api" not in calls
    assert "delete-stack --stack-name coa-dev-network" not in calls


def test_a_stack_in_another_account_gets_no_bucket_emptied(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "bucketstack")
    assert code == 1, output
    assert "the stack is in account '999999999999', not 123456789012" in output
    assert "s3api" not in calls


_NO_PROMPT = "Destroying without the prompt needs SCL_DESTROY_YES=1 and SCL_DESTROY_ACCOUNT=123456789012"


@pytest.mark.parametrize(
    ("approval", "message"),
    [
        pytest.param({"SCL_DESTROY_YES": ""}, _NO_PROMPT, id="no SCL_DESTROY_YES"),
        pytest.param({"SCL_DESTROY_ACCOUNT": ""}, _NO_PROMPT, id="no SCL_DESTROY_ACCOUNT"),
        pytest.param(
            {"SCL_DESTROY_ACCOUNT": "999999999999"},
            "SCL_DESTROY_ACCOUNT is 999999999999, but the credentials are for account 123456789012",
            id="another account",
        ),
    ],
)
def test_a_run_without_the_prompt_needs_yes_and_the_account(
    tmp_path: Path, approval: dict[str, str], message: str
) -> None:
    code, output, calls = _run(tmp_path, "clean", **approval)
    assert code == 1, output
    assert message in output
    # It stops before the first deletion, and before the synth too.
    assert calls.strip(), "expected the identity lookup"
    assert all(line.startswith("aws sts get-caller-identity") for line in calls.splitlines()), calls


def test_a_bucket_it_refused_gets_no_manual_fix_in_the_report(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "bucketname")
    assert code == 1, output
    assert f"NOT EMPTIED: coa-dev-storage/AccessLogsBucketCD784A59 — coa-dev-sources-logs-{_ACCOUNT}" in output
    assert _s3_commands(output) == []


@pytest.mark.parametrize(
    ("scenario", "refusal"),
    [
        pytest.param(
            "webflaky", f"not emptying coa-dev-cf-logs-{_ACCOUNT}: could not read", id="the second lookup fails"
        ),
        pytest.param("webname", f"not emptying {_STORAGE_LOGS}: not one of", id="the second is not the stack's"),
    ],
)
def test_one_refused_bucket_leaves_the_other_unemptied_too(tmp_path: Path, scenario: str, refusal: str) -> None:
    # The web stack owns two access-log buckets; every one is checked before any is emptied.
    code, output, calls = _run(tmp_path, scenario)
    assert code == 1, output
    assert refusal in output
    assert "s3api" not in calls


def test_a_warning_from_the_stack_lookup_does_not_refuse_the_stacks_bucket(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "bucketwarn")
    assert code == 0, output
    assert calls.count(f"s3api delete-objects --bucket {_STORAGE_LOGS}") == 1
    assert "not emptying" not in output


def test_an_unreadable_stack_account_is_reported_as_a_lookup_failure(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "bucketlookup")
    assert code == 1, output
    assert "could not read the stack's account: An error occurred (Throttling)" in output
    assert "s3api" not in calls


def _s3_commands(output: str) -> list[str]:
    """The printed lines of an S3 command for the operator to run, continuation lines included."""
    command = re.compile(r"\baws s3(api)? |--expected-bucket-owner|--delete |--tagging |--query '\{Objects|^\s*\(b=")
    return [line for line in output.splitlines() if command.search(line)]


_UNCONFIRMED = f"NOT EMPTIED: coa-dev-storage/AccessLogsBucketCD784A59 — {_STORAGE_LOGS}"


# Emptying a bucket, by the script or by hand, deletes every old version for good: both need a
# resource failing now, the stack's own bucket name, the stack's account confirmed, and no prod.
@pytest.mark.parametrize(
    ("scenario", "notice"),
    [
        pytest.param("bucketlookup", _UNCONFIRMED, id="the stack's account could not be read"),
        pytest.param("bucketstack", _UNCONFIRMED, id="the stack is in another account"),
        pytest.param("bucketpast", None, id="only an earlier DELETE_FAILED event"),
        pytest.param(
            "bucketname",
            f"NOT EMPTIED: coa-dev-storage/AccessLogsBucketCD784A59 — coa-dev-sources-logs-{_ACCOUNT}",
            id="another stack's bucket name",
        ),
        pytest.param(
            "webname", f"NOT EMPTIED: coa-dev-web/CfAccessLogsBucket5E6F7A8B — {_STORAGE_LOGS}", id="web: one foreign"
        ),
        pytest.param(
            "webflaky",
            f"NOT EMPTIED: coa-dev-web/CfAccessLogsBucket5E6F7A8B — coa-dev-cf-logs-{_ACCOUNT}",
            id="web: the second lookup fails",
        ),
    ],
)
def test_an_unconfirmed_bucket_is_not_emptied_and_gets_no_command(
    tmp_path: Path, scenario: str, notice: str | None
) -> None:
    code, output, calls = _run(tmp_path, scenario)
    assert code == 1, output
    assert "s3api" not in calls
    assert _s3_commands(output) == []
    # The report reads what fails now, never a stack's events (the fake still has an earlier
    # run's event for bucketpast, which a report reading events would turn into a notice).
    assert "describe-stack-events" not in calls
    if notice:
        assert notice in output
        assert "Check by hand" in output
    else:
        assert "NOT EMPTIED" not in output


def test_a_bucket_confirmed_all_four_ways_is_emptied_and_gets_the_command(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "bucketdeny")  # S3 keeps refusing one version
    assert code == 1, output
    assert calls.count(f"s3api delete-objects --bucket {_STORAGE_LOGS}") == 3
    commands = "\n".join(_s3_commands(output))
    assert f"(b={_STORAGE_LOGS} r=us-east-1 a={_ACCOUNT} prev=" in commands
    for call in ("list-object-versions", "delete-objects"):
        assert f'aws s3api {call} --bucket "$b" --region "$r" --expected-bucket-owner "$a"' in commands
    assert "NOT EMPTIED" not in output


def test_every_confirmed_bucket_gets_the_command_when_emptying_one_fails(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "webdeny")  # both web buckets confirmed; ui-logs will not empty
    assert code == 1, output
    assert calls.count(f"s3api delete-objects --bucket coa-dev-ui-logs-{_ACCOUNT}") == 3
    commands = "\n".join(_s3_commands(output))
    for bucket in (f"coa-dev-ui-logs-{_ACCOUNT}", f"coa-dev-cf-logs-{_ACCOUNT}"):
        assert f"(b={bucket} r=us-east-1 a={_ACCOUNT} prev=" in commands
    assert "NOT EMPTIED" not in output


# Re-tagging replaces every tag on the bucket and lets the next delete empty it, staging buckets
# and prod ones included: a tag race gets what to check, never a write command. Nothing in the
# report confirms the bucket may be emptied, and the reason is what the custom resource saw then,
# not the tags now, so no case is told to put the tag back either.
_DENIED = "Reading the bucket's tags was denied"
_UNTAGGED = "The custom resource found no tags on the bucket when it ran"
_UNKNOWN_BUCKET = "Bucket: could not tell from the stack's resources which bucket it is."
_FIND_THE_BUCKET = "The custom resource's BucketName in the stack's template is a Ref to its bucket's logical id"
_CHECK_BY_HAND = "Before changing anything, read the bucket's owner account and its tags now."
_SAME_FAILURE = "While it has no tags, running this script again fails the same way."
# A denied read can be the policy race, which a re-run may get past; a bucket without tags cannot.
_NO_TAGS_CLOSING = (
    "A NoSuchTagSet above fails the same way on a re-run while the bucket has no tags; "
    "for anything else, re-run this script"
)
_RETAG_ANYWHERE = ("put aws-cdk:auto-delete-objects", "put-bucket-tagging", "--tagging")


def _flat(text: str) -> str:
    """The output with every run of whitespace one space, so a sentence is found across its echo lines."""
    return " ".join(text.split())


@pytest.mark.parametrize(
    ("scenario", "bucket_line", "cause"),
    [
        pytest.param("buckettag", f"Bucket: {_STORAGE_LOGS}", _DENIED, id="the tag lookup was denied"),
        pytest.param("buckettagset", f"Bucket: {_STORAGE_LOGS}", _UNTAGGED, id="NoSuchTagSet"),
        pytest.param("buckettagnone", _UNKNOWN_BUCKET, _DENIED, id="no bucket of the stack matches"),
        pytest.param("buckettagtwo", _UNKNOWN_BUCKET, _DENIED, id="two buckets match"),
        pytest.param("buckettagsetnone", _UNKNOWN_BUCKET, _UNTAGGED, id="NoSuchTagSet, no bucket matches"),
        pytest.param("buckettagsettwo", _UNKNOWN_BUCKET, _UNTAGGED, id="NoSuchTagSet, two buckets match"),
    ],
)
def test_a_tag_race_gets_what_to_check_and_no_write_command(
    tmp_path: Path, scenario: str, bucket_line: str, cause: str
) -> None:
    code, output, calls = _run(tmp_path, scenario)
    assert code == 1, output
    assert "s3api" not in calls
    assert _s3_commands(output) == []
    flat = _flat(output)
    known = "KNOWN ISSUE: coa-dev-storage/AccessLogsBucketAutoDeleteObjectsCustomResource1A2B3C4D"
    assert known in flat
    # Up to the next resource's report or the closing lines.
    block = flat.split(known, 1)[1].split("KNOWN ISSUE:", 1)[0].split("Check aws cloudformation describe-stack", 1)[0]
    assert bucket_line in block
    assert flat.count(_FIND_THE_BUCKET) == 1
    assert cause in block and ({_DENIED, _UNTAGGED} - {cause}).pop() not in flat
    assert not [advice for advice in _RETAG_ANYWHERE if advice in flat], block
    assert "re-run this script" not in block and "run this again" not in block, block
    assert (_CHECK_BY_HAND in block and _SAME_FAILURE in block) == (cause == _UNTAGGED), block
    assert ("race" in block) == (cause == _DENIED), block  # a bucket without tags is no race
    assert (_NO_TAGS_CLOSING in flat) == (cause == _UNTAGGED)
    assert _TAG_RACE_REQUEST_ID not in output


def test_a_warning_from_the_reports_own_lookup_keeps_the_fix(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "bucketreportwarn")
    assert code == 1, output
    assert "KNOWN ISSUE: coa-dev-storage/AccessLogsBucketCD784A59 — bucket not empty" in output
    assert f"(b={_STORAGE_LOGS} r=us-east-1 a={_ACCOUNT} prev=" in output


def test_a_report_that_cannot_read_the_stack_says_so_and_prints_no_command(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "bucketreportfail")
    assert code == 1, output
    assert "Could not read what fails in coa-dev-storage: An error occurred (Throttling)" in output
    assert _s3_commands(output) == []


def test_credentials_without_a_readable_account_stop_the_run(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "stsgarbage")
    assert code == 1, output
    assert "Could not read the account of the credentials (got 'None')" in output
    assert all(line.startswith("aws sts get-caller-identity") for line in calls.splitlines()), calls


# A versioned bucket as the AWS CLI shows it: list-object-versions gives one page with --no-paginate
# (--max-keys entries) and every page merged without, --query is applied client-side, and
# delete-objects has S3's limits. State: a JSON list of [key, version id, is a delete marker, S3 refuses
# its delete: false, true (always) or "once" (a transient error)]; each delete-objects call adds a line to
# <state>.deletes.
_FAKE_S3 = textwrap.dedent(
    r"""
    import json, os, sys

    import jmespath

    state, args = sys.argv[1], sys.argv[2:]
    if any(len(arg.encode()) > 131072 for arg in args):  # Linux's limit on one argument
        sys.exit("aws: Argument list too long")
    def opt(name, default=None):
        return args[args.index(name) + 1] if name in args else default
    if opt("--bucket") != os.environ["FAKE_S3_BUCKET"] or opt("--expected-bucket-owner") != os.environ["FAKE_S3_OWNER"]:
        sys.exit("An error occurred (AccessDenied): not this bucket, or not this owner")
    with open(state) as fh:
        entries = json.load(fh)
    if args[:2] == ["s3api", "list-object-versions"]:
        page = entries[: int(opt("--max-keys", "1000"))] if "--no-paginate" in args else entries
        response = {}
        versions = [{"Key": k, "VersionId": v, "IsLatest": False} for k, v, marker, _ in page if not marker]
        markers = [{"Key": k, "VersionId": v, "IsLatest": True} for k, v, marker, _ in page if marker]
        if versions:
            response["Versions"] = versions
        if markers:
            response["DeleteMarkers"] = markers
        query = opt("--query")
        print(json.dumps(jmespath.search(query, response) if query else response))
    elif args[:2] == ["s3api", "delete-objects"]:
        spec = opt("--delete")
        spec = json.loads(sys.stdin.read() if spec == "file:///dev/stdin" else spec)
        objects = spec.get("Objects")
        if not isinstance(objects, list):
            sys.exit("Parameter validation failed: Invalid type for parameter Delete.Objects, value: None")
        if not objects or len(objects) > 1000:
            sys.exit("An error occurred (MalformedXML) when calling the DeleteObjects operation")
        with open(state + ".deletes", "a") as fh:
            fh.write("delete\n")
        asked = {(o["Key"], o["VersionId"]) for o in objects}
        refused = [e for e in entries if (e[0], e[1]) in asked and e[3]]
        kept = [e for e in entries if (e[0], e[1]) not in asked or e[3]]
        for e in kept:
            if e[3] == "once":
                e[3] = False
        with open(state, "w") as fh:
            json.dump(kept, fh)
        if refused:
            print(json.dumps({"Errors": [{"Key": e[0], "VersionId": e[1], "Code": "InternalError"} for e in refused]}))
    else:
        sys.exit("unexpected: aws " + " ".join(args))
    """
).lstrip()


@pytest.fixture(scope="module")
def printed_fix(tmp_path_factory: pytest.TempPathFactory) -> str:
    """The emptying command the closing report prints for a confirmed bucket it could not empty."""
    code, output, _ = _run(tmp_path_factory.mktemp("bucketdeny"), "bucketdeny")
    assert code == 1, output
    block = output.split("— bucket not empty", 1)[1].split("then re-run this script:\n", 1)[1]
    return textwrap.dedent(block.split("\n\n", 1)[0])


def _empty_by_hand(tmp_path: Path, command: str, shell: str, entries: list) -> tuple[subprocess.CompletedProcess, list]:
    bin_dir = tmp_path / "s3bin"
    bin_dir.mkdir()
    state = tmp_path / "bucket.json"
    state.write_text(json.dumps(entries))
    (tmp_path / "fake_s3.py").write_text(_FAKE_S3)
    aws = bin_dir / "aws"
    aws.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{tmp_path / "fake_s3.py"}" "{state}" "$@"\n')
    aws.chmod(0o755)
    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n")  # the 5 s waits between retries
    (bin_dir / "sleep").chmod(0o755)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "FAKE_S3_BUCKET": _STORAGE_LOGS,
        "FAKE_S3_OWNER": _ACCOUNT,
    }
    proc = subprocess.run([shell, "-c", command], env=env, capture_output=True, text=True, timeout=120, check=False)
    return proc, json.loads(state.read_text())


_SHELLS = [s for s in ("bash", "sh", "zsh") if shutil.which(s)]
_LONG_KEY = "k" * 190


@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize(
    "entries",
    [
        pytest.param(
            [[f"logs/{i:05d}.log", f"v{i}", i % 5 == 0, False] for i in range(2500)], id="2500 versions and markers"
        ),
        pytest.param([["a.log", "m1", True, False], ["b.log", "m2", True, False]], id="delete markers only"),
        pytest.param(
            [[f"{_LONG_KEY}{i:05d}.log", f"v{i}", False, False] for i in range(900)], id="900 long keys, over 128 KiB"
        ),
    ],
)
def test_the_printed_fix_empties_the_bucket(tmp_path: Path, printed_fix: str, shell: str, entries: list) -> None:
    proc, left = _empty_by_hand(tmp_path, printed_fix, shell, entries)
    assert left == [], proc.stdout + proc.stderr
    assert proc.returncode == 0
    assert f"Emptied {_STORAGE_LOGS}." in proc.stdout


def test_the_printed_fix_turns_the_cli_pager_off_for_its_deletes(printed_fix: str) -> None:
    # The delete prints the keys S3 refuses; past a screenful, CLI v2's pager would stop every try.
    # An empty AWS_PAGER turns it off in every v2 and is ignored by v1 (--no-cli-pager is v2.0.43+).
    assert "| AWS_PAGER= aws s3api delete-objects --bucket" in printed_fix
    assert "--no-cli-pager" not in printed_fix


def test_the_deployment_guide_gives_the_same_fix(printed_fix: str) -> None:
    guide = (_REPO / "external-docs" / "content" / "deploying.md").read_text(encoding="utf-8")
    section = guide.split('### A bucket fails to delete because it\'s "not empty"', 1)[1]
    block = section.split("```bash\n", 1)[1].split("```", 1)[0]
    placeholders = printed_fix.replace(
        f"(b={_STORAGE_LOGS} r=us-east-1 a={_ACCOUNT} prev=", "(b=<bucket-name> r=<REGION> a=<ACCOUNT_ID> prev="
    )
    assert block == placeholders + " && make destroy-dev\n"


_TAG_RACE_HEADING = "### `GetBucketTagging: AccessDenied` or `NoSuchTagSet` on a bucket cleanup custom resource\n"


def _tag_race_section(guide: str) -> str:
    assert guide.count(_TAG_RACE_HEADING) == 1
    return guide.split(_TAG_RACE_HEADING, 1)[1].split("\n### ", 1)[0]


def test_the_deployment_guide_gives_no_command_for_a_tag_race() -> None:
    # As the report, the guide's tag-race section gives no command: putting the tag back lets the
    # next delete empty the bucket for good, so none may come back there.
    section = _tag_race_section((_REPO / "external-docs" / "content" / "deploying.md").read_text(encoding="utf-8"))
    assert not re.search(r"```(bash|sh|shell|console)\b", section), section
    assert "put-bucket-tagging" not in section and "--tagging" not in section, section


def test_the_printed_fix_retries_a_transient_refusal(tmp_path: Path, printed_fix: str) -> None:
    proc, left = _empty_by_hand(
        tmp_path, printed_fix, "bash", [["a.log", "v1", False, "once"], ["a.log", "m1", True, "once"]]
    )
    assert left == [], proc.stdout + proc.stderr
    assert proc.returncode == 0


def test_the_printed_fix_gives_up_on_a_version_s3_keeps_and_fails(tmp_path: Path, printed_fix: str) -> None:
    proc, left = _empty_by_hand(
        tmp_path, printed_fix, "bash", [["a.log", "v1", False, True], ["b.log", "v2", False, False]]
    )
    assert left == [["a.log", "v1", False, True]]
    assert proc.returncode == 1
    assert f"Could not delete every version in {_STORAGE_LOGS}" in proc.stdout
    # The page holding only the kept version is deleted three times, as empty_versioned_bucket does.
    assert (tmp_path / "bucket.json.deletes").read_text().count("delete") == 4

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""CloudFormation precondition for the one-time OSI import owner format upgrade."""

import boto3


def handler(event, context):
    """Allow the owner-format update once all admitted imports have finished."""
    props = event["ResourceProperties"]
    identity = {"PhysicalResourceId": event.get("PhysicalResourceId", props["Table"])}
    if event["RequestType"] == "Delete":
        return identity
    pages = (
        boto3.client("dynamodb")
        .get_paginator("scan")
        .paginate(
            TableName=props["Table"],
            ConsistentRead=True,
            Select="COUNT",
            FilterExpression="begins_with(SK, :import) AND #status = :active",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":import": {"S": "IMPORT#"}, ":active": {"S": "IN_PROGRESS"}},
        )
    )
    if any(page["Count"] for page in pages):
        raise RuntimeError("Pause new OSI imports and drain active import jobs before upgrading metric grants.")
    return identity

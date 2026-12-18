# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Provision emulator resources for a local lane run. Refuses to touch anything but a loopback endpoint."""

from __future__ import annotations

import os
import uuid
from contextlib import suppress
from urllib.parse import urlsplit

import boto3

from coa_local_aws.guard import is_local_host

RUN_ID = uuid.uuid4().hex[:8]


class NotLocalError(RuntimeError):
    """A provisioning call was made without a loopback AWS_ENDPOINT_URL."""


def local_endpoint() -> str:
    """The lane endpoint, or raise if AWS_ENDPOINT_URL is not loopback."""
    endpoint = os.environ.get("AWS_ENDPOINT_URL", "")
    if not is_local_host(urlsplit(endpoint).hostname):
        raise NotLocalError(f"AWS_ENDPOINT_URL={endpoint!r} is not loopback; provisioning runs only in the local lane")
    return endpoint


def resource_name(base: str) -> str:
    """A name unique to this test run, so parallel or repeated runs never share emulator resources."""
    return f"coa-local-{RUN_ID}-{base}"


def ensure_dynamodb_table(name: str, hash_key: str, range_key: str | None = None) -> str:
    """Create a PAY_PER_REQUEST table with string keys unless it exists, and wait until it is active."""
    keys = [(hash_key, "HASH")]
    if range_key:
        keys.append((range_key, "RANGE"))
    client = boto3.client("dynamodb", endpoint_url=local_endpoint())
    with suppress(client.exceptions.ResourceInUseException):
        client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": key, "KeyType": kind} for key, kind in keys],
            AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"} for key, _ in keys],
            BillingMode="PAY_PER_REQUEST",
        )
    client.get_waiter("table_exists").wait(TableName=name, WaiterConfig={"Delay": 1, "MaxAttempts": 30})
    return name


def ensure_s3_bucket(name: str) -> str:
    """Create a bucket on the lane endpoint unless this run already owns it, and wait until it exists."""
    client = boto3.client("s3", endpoint_url=local_endpoint())
    with suppress(client.exceptions.BucketAlreadyOwnedByYou):
        client.create_bucket(Bucket=name)
    client.get_waiter("bucket_exists").wait(Bucket=name, WaiterConfig={"Delay": 1, "MaxAttempts": 30})
    return name

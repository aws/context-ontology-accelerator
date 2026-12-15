# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Put the SQL affinity demo tables in S3 and the Glue Data Catalog, for Athena.

Reads the CSV folders ``affinity_sql.py`` writes. Creates (or updates) a private, encrypted bucket, one CSV object
per table, a Glue database tagged ``coa:namespace=<namespace id>`` so the namespace may register it as a source,
and one external CSV table per folder. Every bucket and database carries ``Project=<project tag>``. Idempotent.

Run: ``python load_glue.py <csv dir> --profile P --region R --bucket B --database D --namespace-id N``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError

COLUMN_TYPES = {"housemate_id": "string", "dma": "string", "target": "string", "score": "decimal(3,2)"}
PREFIX = "affinity"


def _ensure_bucket(s3: Any, bucket: str, region: str, tags: dict[str, str]) -> None:
    try:
        s3.head_bucket(Bucket=bucket)
    except ClientError:
        s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": region})
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )
    s3.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    deny_insecure = {
        "Effect": "Deny",
        "Principal": "*",
        "Action": "s3:*",
        "Resource": [f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{bucket}/*"],
        "Condition": {"Bool": {"aws:SecureTransport": "false"}},
    }
    s3.put_bucket_policy(Bucket=bucket, Policy=json.dumps({"Version": "2012-10-17", "Statement": [deny_insecure]}))
    s3.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": [{"Key": k, "Value": v} for k, v in tags.items()]})


def _columns(header: list[str]) -> list[dict[str, str]]:
    return [{"Name": name, "Type": COLUMN_TYPES[name]} for name in header]


def _table_input(name: str, header: list[str], location: str) -> dict[str, Any]:
    return {
        "Name": name,
        "TableType": "EXTERNAL_TABLE",
        "Parameters": {"classification": "csv", "skip.header.line.count": "1"},
        "StorageDescriptor": {
            "Columns": _columns(header),
            "Location": location,
            "InputFormat": "org.apache.hadoop.mapred.TextInputFormat",
            "OutputFormat": "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
            "SerdeInfo": {
                "SerializationLibrary": "org.apache.hadoop.hive.serde2.lazy.LazySimpleSerDe",
                "Parameters": {"field.delim": ",", "serialization.format": ","},
            },
        },
    }


def _ensure_database(glue: Any, account: str, database: str, tags: dict[str, str]) -> None:
    try:
        glue.get_database(Name=database)
    except glue.exceptions.EntityNotFoundException:
        glue.create_database(DatabaseInput={"Name": database}, Tags=tags)
        return
    glue.tag_resource(ResourceArn=f"arn:aws:glue:{glue.meta.region_name}:{account}:database/{database}", TagsToAdd=tags)


def _ensure_table(glue: Any, database: str, table: dict[str, Any]) -> None:
    try:
        glue.create_table(DatabaseName=database, TableInput=table)
    except glue.exceptions.AlreadyExistsException:
        glue.update_table(DatabaseName=database, TableInput=table)


def load(args: argparse.Namespace) -> dict[str, Any]:
    """Upload every table folder and catalog it; return what was written."""
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    account = session.client("sts").get_caller_identity()["Account"]
    s3, glue = session.client("s3"), session.client("glue")
    _ensure_bucket(s3, args.bucket, args.region, {"Project": args.project_tag})
    _ensure_database(glue, account, args.database, {"Project": args.project_tag, "coa:namespace": args.namespace_id})
    written: dict[str, Any] = {}
    for folder in sorted(p for p in args.csv_dir.iterdir() if p.is_dir()):
        csv_file = folder / f"{folder.name}.csv"
        lines = csv_file.read_text().splitlines()
        key = f"{PREFIX}/{folder.name}/{csv_file.name}"
        s3.put_object(Bucket=args.bucket, Key=key, Body=csv_file.read_bytes(), ContentType="text/csv")
        location = f"s3://{args.bucket}/{PREFIX}/{folder.name}/"
        _ensure_table(glue, args.database, _table_input(folder.name, lines[0].split(","), location))
        written[folder.name] = {"rows": len(lines) - 1, "object": f"s3://{args.bucket}/{key}"}
    return {"account": account, "region": args.region, "database": args.database, "tables": written}


def main() -> None:
    """Load the demo tables."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_dir", type=Path)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--namespace-id", required=True)
    parser.add_argument("--project-tag", default="coa-g9-acceptance")
    print(json.dumps(load(parser.parse_args()), indent=1))


if __name__ == "__main__":
    main()

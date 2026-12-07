// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";

/**
 * Resolve an explicit CloudFormation export reference, preserving the deployed
 * import when an independently managed stack already supplies this value.
 */
export function contextExport(value: string, key: string): string | undefined {
  if (!value.startsWith("export:")) return undefined;
  const name = value.slice("export:".length);
  if (!/^[A-Za-z0-9][A-Za-z0-9:._/-]{0,254}$/.test(name)) {
    throw new Error(`${key}: export: must name a CloudFormation export`);
  }
  return cdk.Fn.importValue(name);
}

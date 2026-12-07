// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/// <reference types="vite/client" />

interface ImportMetaEnv {
  /**
   * SHACL developer trace. When "true", the Chat answer renders the technical
   * "Validation details" panel (per-shape / per-constraint SHACL summary) under
   * the "Why this result was flagged" warning. Default OFF — this is a developer
   * diagnostic surface, not an end-user feature. Set VITE_SHACL_DEV_TRACE=true
   * in the dev environment to enable.
   */
  readonly VITE_SHACL_DEV_TRACE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}

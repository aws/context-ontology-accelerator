// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useListPrincipalGrants } from "./use-list-principal-grants";

/** Authoring actions whose controls the console offers only to a caller who may hold them. */
export type AuthoringAction =
  | "manageMetric"
  | "manageNamespace"
  | "grantPermissions";

function roleAllows(
  role: string | undefined,
  action: AuthoringAction,
): boolean {
  switch (role) {
    case "data-analyst":
    case "platform-viewer":
      return false;
    case "data-steward":
      return action === "manageMetric";
    default:
      // Custom policies are decided by the server.
      return true;
  }
}

/** Controls are advisory. Custom policies and deployments allowing callers without roles are decided by the server. */
export function useMayAuthor(
  namespaceId: string,
  action: AuthoringAction,
): boolean {
  const { data, error } = useListPrincipalGrants();
  if (!data) return Boolean(error);
  const grants = data.grants ?? [];
  return (
    grants.length === 0 ||
    grants.some(
      (g) =>
        (g.namespaceId === namespaceId || g.namespaceId === "GLOBAL") &&
        roleAllows(g.role, action),
    )
  );
}

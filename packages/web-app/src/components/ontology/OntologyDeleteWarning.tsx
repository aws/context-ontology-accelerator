// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import SpaceBetween from "@cloudscape-design/components/space-between";
import { ontologyTypeGroup } from "@utils/ontology-display";
import { useAppI18n } from "../../i18n/LocaleProvider";

/**
 * The warning shown inside every ontology delete-confirm modal.
 *
 * Single home for the delete-warning header and body. Deleting the induced
 * ontology also retires the namespace's versions and stops serving, so its
 * warning says so.
 */
export function OntologyDeleteWarning({
  ontologyType,
  name,
}: {
  ontologyType: string;
  /** Display name of the ontology, emphasised inline in the first sentence. */
  name: string;
}) {
  const { t } = useAppI18n();
  const group = ontologyTypeGroup(ontologyType);
  const header =
    group === "foundational"
      ? t("Remove this foundational ontology?")
      : t("This action cannot be undone");

  return (
    <Alert type="warning" header={header}>
      {group === "foundational" ? (
        <>
          {t("Removing ")}
          <b>{name}</b>
          {t(
            " deletes its graph triples and vector embeddings from this namespace, so it will no longer be available for grounding. It's a curated reference, so you can re-load it from the catalog afterward if needed.",
          )}
        </>
      ) : group === "induced" ? (
        <SpaceBetween size="s">
          <Box variant="span">
            {t("Deleting ")}
            <b>{name}</b>
            {t(
              " permanently removes its classes, properties, graph triples, and vector embeddings from this namespace, so it can no longer ground future inductions and queries using its classes will stop returning results.",
            )}
          </Box>
          <Box variant="span">
            {t(
              "It also deletes the proposals tied to it, both those that produced it and any grounded against it, with their Ontology designer drafts. This is generated content and cannot be recovered; re-creating it means re-running induction.",
            )}
          </Box>
          {/* What the engine's delete does to versions and serving: it moves the
              reset floor past the newest version, clears what is served and
              leaves the next publish without a parent. A draft of a proposal it
              keeps was built on a retired version, so accepting it needs an
              update first. */}
          <Box variant="span">
            {t(
              "Deleting the ontology retires all its versions. They stay in the list but can't be deployed. Nothing is served until a new proposal is accepted and deployed. The next proposal you accept starts a new history, numbered on from the newest version. Any other open Ontology designer draft has to be updated before you can accept it.",
            )}
          </Box>
        </SpaceBetween>
      ) : (
        <>
          {t("Deleting ")}
          <b>{name}</b>
          {t(
            " permanently removes its graph triples, vector embeddings, and registry entry from this namespace. This is your own content and cannot be recovered.",
          )}
        </>
      )}
    </Alert>
  );
}

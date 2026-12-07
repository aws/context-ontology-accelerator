// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The warning is rendered standalone rather than through the delete modal:
 * driving a Cloudscape Modal open in happy-dom is flaky, and the copy is the
 * part worth pinning. These assertions keep the copy from drifting.
 */
import { render, screen } from "@testing-library/react";
import { describe, it, expect } from "vitest";
import { OntologyDeleteWarning } from "./OntologyDeleteWarning";

describe("OntologyDeleteWarning", () => {
  it("frames a foundational removal as reversible", () => {
    render(<OntologyDeleteWarning ontologyType="foundational" name="FIBO" />);
    expect(
      screen.getByText(/Remove this foundational ontology\?/),
    ).toBeInTheDocument();
    expect(screen.getByText("FIBO")).toBeInTheDocument();
    expect(screen.getByText(/re-load it from the catalog/)).toBeInTheDocument();
    expect(screen.queryByText(/versions/)).not.toBeInTheDocument();
  });

  it("warns that an induced ontology takes its proposals and their designer drafts with it", () => {
    render(<OntologyDeleteWarning ontologyType="induced" name="hcp360" />);
    expect(
      screen.getByText(/This action cannot be undone/),
    ).toBeInTheDocument();
    expect(screen.getByText("hcp360")).toBeInTheDocument();
    // The induced-only half: deleting also removes the proposals tied to it,
    // with their drafts.
    expect(
      screen.getByText(
        "It also deletes the proposals tied to it, both those that produced it and any grounded against it, with their Ontology designer drafts. This is generated content and cannot be recovered; re-creating it means re-running induction.",
      ),
    ).toBeInTheDocument();
  });

  it("says what deleting an induced ontology does to its versions, to serving and to other open drafts", () => {
    render(<OntologyDeleteWarning ontologyType="induced" name="hcp360" />);
    // As the engine's delete does it: the versions are kept but retired,
    // nothing is served, the next accept starts without a parent and is
    // numbered on, and a kept proposal's draft needs an update to be accepted.
    expect(
      screen.getByText(
        "Deleting the ontology retires all its versions. They stay in the list but can't be deployed. Nothing is served until a new proposal is accepted and deployed. The next proposal you accept starts a new history, numbered on from the newest version. Any other open Ontology designer draft has to be updated before you can accept it.",
      ),
    ).toBeInTheDocument();
  });

  it("treats an uploaded ontology as unrecoverable user content", () => {
    render(<OntologyDeleteWarning ontologyType="user_uploaded" name="acme" />);
    expect(
      screen.getByText(/This action cannot be undone/),
    ).toBeInTheDocument();
    expect(screen.getByText(/registry entry/)).toBeInTheDocument();
    // Induced-specific copy must not leak into the uploaded case: an uploaded
    // ontology has no versions and is never what the namespace serves.
    expect(screen.queryByText(/re-running induction/)).not.toBeInTheDocument();
    expect(screen.queryByText(/versions/)).not.toBeInTheDocument();
  });

  it("falls back to the unrecoverable wording for an unknown type", () => {
    render(<OntologyDeleteWarning ontologyType="something_else" name="x" />);
    expect(
      screen.getByText(/This action cannot be undone/),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/re-load it from the catalog/),
    ).not.toBeInTheDocument();
  });
});

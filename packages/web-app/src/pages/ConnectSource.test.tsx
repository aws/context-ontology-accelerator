// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { readFileSync } from "node:fs";
import path from "node:path";
import {
  ConnectSource,
  validateCrossAccountRoleArn as validateRoleArn,
  buildExtractionConfig,
  initialModel,
  validateStep2,
  safeOntologyUploadFilename,
} from "./ConnectSource";
import { formatEnglishMessage } from "../i18n/appMessages";
// The shim defined by the vi.mock factory below, so `instanceof` inside the page
// sees the same class a real service error would present.
import { ControlPlaneServiceServiceException } from "@coa/control-plane-client";

// Wizard tests drive Cloudscape through userEvent and run near vitest's 5s default under CI load.
vi.setConfig({ testTimeout: 15000 });

const NS_ID = "550e8400-e29b-41d4-a716-446655440000";

const mockCreate = vi.fn();
const mockCreateAsync = vi.fn();
// The upload-URL request is the first network call on the document-upload path.
// No URLs, so the PUT loop is skipped and the create call runs next.
const UPLOAD_URLS_OK = {
  uploadId: "11111111-1111-4111-8111-111111111111",
  s3Prefix: "s3://bucket/prefix",
  uploadUrls: [],
};
const mockUploadUrls = vi.fn();

// Matches the server-side derivation: `{resource-prefix}{namespaceId}`.
const DERIVED_EXTERNAL_ID = "coa-dev-550e8400-e29b-41d4-a716-446655440000";
const DERIVED_RESOURCE_PREFIX = "coa-dev-";

// Overridable per test: loading, no ExternalId, or one that does not end with the
// namespace id.
let namespaceExternalId: string | undefined = DERIVED_EXTERNAL_ID;
let namespaceIsLoading = false;
// A failed GET is a different state from a namespace that carries no ExternalId.
let namespaceIsError = false;

function resetNamespaceQuery() {
  namespaceExternalId = DERIVED_EXTERNAL_ID;
  namespaceIsLoading = false;
  namespaceIsError = false;
}

let createSourceError: Error | null = null;

vi.mock("@api-hooks", () => ({
  useCreateSource: ({
    onSuccess,
  }: {
    onSuccess?: (result: { body: { sourceId: string } }) => void;
  } = {}) => ({
    mutate: (args: unknown) => {
      mockCreate(args);
      onSuccess?.({ body: { sourceId: "src-new" } });
    },
    mutateAsync: async (args: unknown) => {
      // Awaited so a test can reject it, the way a failing create does.
      await mockCreateAsync(args);
      return { body: { sourceId: "src-new" } };
    },
    isPending: false,
    error: createSourceError,
  }),
  useGetSourceUploadUrls: () => ({
    mutateAsync: (args: unknown) => mockUploadUrls(args),
    isPending: false,
  }),
  // The cross-account External ID is derived server-side and read from the
  // namespace detail — the page never accepts one as input.
  useGetNamespace: () => ({
    data: { namespace: { datasourceExternalId: namespaceExternalId } },
    isLoading: namespaceIsLoading,
    isError: namespaceIsError,
    error: null,
  }),
}));

// Shim only what the page imports from the client.
vi.mock("@coa/control-plane-client", () => ({
  SourceType: { DATABASE: "DATABASE", DOCUMENTS: "DOCUMENTS" },
  SparqlStore: { NEPTUNE: "neptune" },
  PdfTextExtraction: {
    EMBEDDED_TEXT: "embedded_text",
    VISION_LLM: "vision_llm",
  },
  ControlPlaneServiceServiceException: class extends Error {
    constructor(msg = "ControlPlaneServiceServiceException") {
      super(msg);
      this.name = "ControlPlaneServiceServiceException";
    }
  },
}));

// Partial mock: the upload constraints are stubbed to keep this suite independent
// of the real MIME list.
vi.mock("@coa/shared", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@coa/shared")>()),
  SUPPORTED_UPLOAD_CONTENT_TYPES: new Set<string>([
    "application/pdf",
    "text/plain",
  ]),
  MAX_UPLOAD_FILES: 100,
}));

vi.mock("@utils/helpers", () => ({
  S3_ARN_RE: /^arn:aws:s3:::[a-z0-9.-]+$/,
  validateS3Prefix: () => null,
}));

// Client identity must be stable across renders — see OntologyPage.test.tsx's
// identical note; the namespace-ontology fetch effect lists `apiClient` in its
// deps, so a fresh object per call would re-run it (and re-run the mocked
// listOntologies call count assertions) on every render.
const stableApiClient = { get: vi.fn() };
vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => stableApiClient,
}));

const mockListOntologies = vi.fn();
const mockDownloadOntology = vi.fn();
vi.mock("../services/ontology-engine", () => ({
  listOntologies: (...args: unknown[]) => mockListOntologies(...args),
  downloadOntology: (...args: unknown[]) => mockDownloadOntology(...args),
}));

// LocaleProvider sits at the app root in production and supplies the wizard's
// and file upload's built-in Cloudscape strings ("Next", "Choose file", …).
const wrapper = ({ children }: { children: React.ReactNode }) => (
  <LocaleProvider>
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[`/namespaces/${NS_ID}/sources/connect`]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/sources/connect"
            element={children}
          />
          <Route
            path="/namespaces/:namespaceId/sources/:sourceId"
            element={<div>SOURCE_DETAIL</div>}
          />
          <Route
            path="/namespaces/:namespaceId/sources"
            element={<div>SOURCE_LIST</div>}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  </LocaleProvider>
);

const user = userEvent.setup({ delay: null });

// The mock state above is module-level, so an override would leak into later tests.
afterEach(() => {
  resetNamespaceQuery();
  createSourceError = null;
});

beforeEach(() => {
  mockUploadUrls.mockReset().mockResolvedValue(UPLOAD_URLS_OK);
  mockListOntologies.mockReset().mockResolvedValue([]);
  mockDownloadOntology.mockReset();
});

/** Click the wizard's "Next" button. Cloudscape renders it with that label. */
async function clickNext() {
  await user.click(screen.getByRole("button", { name: /^next$/i }));
}

/** Walk the Glue wizard from step 1 → step 3 (enrichment) with valid inputs. */
async function navigateToEnrichmentStep() {
  await clickNext();
  await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
  await user.type(screen.getByPlaceholderText("123456789012"), "123456789012");
  await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
  await clickNext();
}

const CONNECTOR_ARN =
  "arn:aws:lambda:us-east-1:123456789012:function:my-connector";

/** Select the custom connector tile and fill its required step-2 fields. */
async function fillCustomConnectorStep() {
  await user.click(screen.getByLabelText("Custom connector"));
  await clickNext();
  await user.type(
    screen.getByPlaceholderText("My Custom Connector"),
    "my-connector",
  );
  await user.type(screen.getByPlaceholderText(CONNECTOR_ARN), CONNECTOR_ARN);
  await user.type(screen.getByPlaceholderText("my_connector_db"), "my_db");
}

const DATABRICKS_HOST = "dbc-a1b2345c-d6e7.cloud.databricks.com";
const DATABRICKS_HTTP_PATH = "/sql/1.0/warehouses/abc123def456";
const DATABRICKS_SECRET_ARN =
  "arn:aws:secretsmanager:us-east-1:123456789012:secret:databricks-abc123";
const DATABRICKS_ROLE_ARN =
  "arn:aws:iam::222222222222:role/coa-dev-datasource-access-databricks";

/** Every field on this form is required, including the role ARN. */
async function fillDatabricksStep(
  overrides: {
    host?: string;
    httpPath?: string;
    catalog?: string;
    schema?: string;
    secretArn?: string;
    roleArn?: string;
  } = {},
) {
  await user.click(screen.getByLabelText("Databricks SQL Warehouse"));
  await clickNext();
  await user.type(
    screen.getByPlaceholderText("My Databricks Warehouse"),
    "my-warehouse",
  );
  await user.type(
    screen.getByPlaceholderText(DATABRICKS_HOST),
    overrides.host ?? DATABRICKS_HOST,
  );
  await user.type(
    screen.getByPlaceholderText(DATABRICKS_HTTP_PATH),
    overrides.httpPath ?? DATABRICKS_HTTP_PATH,
  );
  await user.type(
    screen.getByPlaceholderText("main"),
    overrides.catalog ?? "main",
  );
  await user.type(
    screen.getByPlaceholderText("sales"),
    overrides.schema ?? "sales",
  );
  await user.type(
    screen.getByPlaceholderText(DATABRICKS_SECRET_ARN),
    overrides.secretArn ?? DATABRICKS_SECRET_ARN,
  );
  const roleArn = overrides.roleArn ?? DATABRICKS_ROLE_ARN;
  if (roleArn)
    await user.type(screen.getByPlaceholderText(DATABRICKS_ROLE_ARN), roleArn);
}

/** Select the Documents tile, name the source, and attach one file.
 *
 *  Cloudscape's file input mirrors its value prop onto the native control by
 *  assigning `input.files`, and happy-dom exposes that property with a getter
 *  only. Redefining it as writable is what lets the control take a file;
 *  `user.upload` installs a getter of its own and hits the same wall.
 */
async function fillDocumentUploadStep() {
  await user.click(screen.getByLabelText("Documents"));
  await clickNext();
  await user.type(screen.getByPlaceholderText("e.g. product-docs"), "my-docs");
  const input = screen.getByLabelText(/Choose files/);
  Object.defineProperty(input, "files", {
    configurable: true,
    writable: true,
    value: [new File(["hello"], "doc.txt", { type: "text/plain" })],
  });
  fireEvent.change(input);
}

describe("ConnectSource — metadata enrichment toggle", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("renders the AI metadata enrichment toggle in the enrichment step", async () => {
    render(<ConnectSource />, { wrapper });

    await navigateToEnrichmentStep();

    expect(
      screen.getByText(/Enable AI metadata enrichment/i),
    ).toBeInTheDocument();
  });

  it("submits metadataEnrichmentEnabled=true when the toggle is left on", async () => {
    render(<ConnectSource />, { wrapper });

    await navigateToEnrichmentStep();
    // Step 3 — leave the toggle in its default (on) state, advance to review.
    await clickNext();
    // Step 4 — submit. The Wizard's submit button uses i18nStrings text.
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const body = mockCreate.mock.calls[0][0].body;
    expect(body.databaseSource.metadataEnrichmentEnabled).toBe(true);
  });

  it("submits metadataEnrichmentEnabled=false after toggling the switch off", async () => {
    render(<ConnectSource />, { wrapper });

    await navigateToEnrichmentStep();

    // Cloudscape Toggle exposes a checkbox-role input under the hood; clicking
    // the visible label flips it.
    await user.click(screen.getByText(/Enable AI metadata enrichment/i));

    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const body = mockCreate.mock.calls[0][0].body;
    expect(body.databaseSource.metadataEnrichmentEnabled).toBe(false);
  });

  it("review step reflects the toggle state in the enrichment summary", async () => {
    render(<ConnectSource />, { wrapper });

    await navigateToEnrichmentStep();
    await user.click(screen.getByText(/Enable AI metadata enrichment/i));
    await clickNext();

    // Review step renders a "Metadata enrichment" KeyValuePair whose value
    // is "Disabled" when the toggle is off.
    expect(screen.getByText("Metadata enrichment")).toBeInTheDocument();
    expect(screen.getByText("Disabled")).toBeInTheDocument();
  });
});

describe("ConnectSource — advanced configuration", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("renders required field indicators on JDBC form", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();

    expect(
      screen.getByText("Source name", { exact: false }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Database engine", { exact: false }),
    ).toBeInTheDocument();
    expect(screen.getByText("Host", { exact: false })).toBeInTheDocument();
  });

  it("renders advanced configuration section for JDBC with new filter fields", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();

    const advancedSection = screen.getByText("Advanced configuration");
    expect(advancedSection).toBeInTheDocument();

    await user.click(advancedSection);

    expect(screen.getByText("Schema exclude filter")).toBeInTheDocument();
    expect(screen.getByText("Table exclude filter")).toBeInTheDocument();
  });

  it("submits schemaExcludeFilter and tableExcludeFilter for JDBC when provided", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();

    await user.type(screen.getByPlaceholderText("My JDBC Database"), "test-db");
    await user.click(screen.getByText("Select an engine"));
    await user.click(screen.getAllByText("PostgreSQL")[0]);
    await user.type(screen.getByPlaceholderText("db.example.com"), "localhost");
    await user.type(screen.getByPlaceholderText("my_database"), "testdb");
    await user.type(
      screen.getByPlaceholderText("arn:aws:secretsmanager:..."),
      "arn:aws:secretsmanager:us-east-1:123456789012:secret:db",
    );

    await user.click(screen.getByText("Advanced configuration"));

    await user.type(
      screen.getByPlaceholderText("temp_*|staging_*"),
      "temp_*|test_*",
    );
    await user.type(
      screen.getByPlaceholderText("tmp_*|staging_*"),
      "tmp_*|scratch_*",
    );

    await clickNext(); // → enrichment
    await clickNext(); // → review
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.jdbcConfiguration;
    expect(cfg.schemaExcludeFilter).toBe("temp_*|test_*");
    expect(cfg.tableExcludeFilter).toBe("tmp_*|scratch_*");
  });

  it("renders tableExcludeFilter for Glue in advanced config", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();

    await user.type(screen.getByPlaceholderText("My Glue Database"), "test-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "testdb");

    await user.click(screen.getByText("Advanced configuration"));

    expect(screen.getByText("Table exclude filter")).toBeInTheDocument();
  });

  it("submits tableExcludeFilter for Glue when provided", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    await user.type(screen.getByPlaceholderText("My Glue Database"), "test-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "testdb");

    await user.click(screen.getByText("Advanced configuration"));
    await user.type(
      screen.getByPlaceholderText("tmp_*|staging_*"),
      "tmp_*|backup_*",
    );

    await clickNext(); // → enrichment
    await clickNext(); // → review
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.glueConfiguration;
    expect(cfg.tableExcludeFilter).toBe("tmp_*|backup_*");
  });

  it("offers every engine in the picker", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();
    await user.click(screen.getByText("Select an engine"));

    // All engines are offered in the picker.
    expect(screen.getAllByText("Snowflake")[0]).toBeInTheDocument();
    expect(screen.getAllByText("Oracle")[0]).toBeInTheDocument();
    expect(screen.getAllByText("PostgreSQL")[0]).toBeInTheDocument();
    expect(screen.getAllByText("SQL Server")[0]).toBeInTheDocument();
  });

  it("advertises all engines in the JDBC source description", () => {
    render(<ConnectSource />, { wrapper });

    const description = screen.getByText(/Supported engines:/);
    expect(description.textContent).toContain("PostgreSQL");
    expect(description.textContent).toContain("Oracle");
    expect(description.textContent).toContain("Snowflake");
  });
});

describe("ConnectSource — cross-account IAM role validation", () => {
  const validateCrossAccountRoleArn = (arn: string) =>
    validateRoleArn(arn, (message) => message);

  it("accepts empty role ARN (optional field)", () => {
    expect(validateCrossAccountRoleArn("")).toBeUndefined();
    expect(validateCrossAccountRoleArn("   ")).toBeUndefined();
  });

  it("accepts valid role ARN with datasource-access pattern", () => {
    expect(
      validateCrossAccountRoleArn(
        "arn:aws:iam::123456789012:role/coa-dev-datasource-access-acme",
      ),
    ).toBeUndefined();
    expect(
      validateCrossAccountRoleArn(
        "arn:aws:iam::222222222222:role/coa-dev-datasource-access-glue-catalog",
      ),
    ).toBeUndefined();
  });

  it.each([
    [
      "rejects role ARN missing datasource-access infix",
      "arn:aws:iam::123456789012:role/coa-dev-my-role",
    ],
    [
      "rejects role ARN with datasource-access but no prefix",
      "arn:aws:iam::123456789012:role/datasource-access-acme",
    ],
    [
      "rejects role ARN with datasource-access but no suffix",
      "arn:aws:iam::123456789012:role/coa-dev-datasource-access-",
    ],
    [
      "rejects invalid account number",
      "arn:aws:iam::12345:role/coa-dev-datasource-access-acme",
    ],
  ] as const)("%s", (_title, arn) => {
    const error = validateCrossAccountRoleArn(arn);
    expect(error).toBe(
      "Role ARN must match pattern: arn:aws:iam::ACCOUNT:role/{prefix}-datasource-access-*",
    );
  });
});

describe("ConnectSource — cross-account IAM role", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("submits the Glue cross-account role ARN and never sends an external ID", async () => {
    render(<ConnectSource />, { wrapper });

    // Step 1 — Glue is the default tile.
    await clickNext();
    // Step 2 — required fields + cross-account fields.
    await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
    await user.type(
      screen.getByPlaceholderText(
        "arn:aws:iam::222222222222:role/coa-dev-datasource-access-acme",
      ),
      "arn:aws:iam::222222222222:role/coa-dev-datasource-access-acme",
    );
    await clickNext(); // → enrichment step
    await clickNext(); // → review step
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.glueConfiguration;
    expect(cfg.crossAccountRoleArn).toBe(
      "arn:aws:iam::222222222222:role/coa-dev-datasource-access-acme",
    );
    // A caller-supplied ExternalId would defeat the namespace binding, so the
    // form has no such input and the payload must never carry one.
    expect(cfg.externalId).toBeUndefined();
  });

  it("shows the namespace-derived External ID for the role's trust policy", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();

    expect(screen.getByText(DERIVED_EXTERNAL_ID)).toBeInTheDocument();
    // It is displayed, never entered — an input would hand the caller back
    // control of the value that binds the assume to this namespace.
    expect(
      screen.queryByPlaceholderText("optional-external-id"),
    ).not.toBeInTheDocument();
  });

  it("blocks navigation to next step when Glue cross-account role ARN is invalid", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
    // Type an invalid role ARN (missing datasource-access infix)
    await user.type(
      screen.getByPlaceholderText(
        "arn:aws:iam::222222222222:role/coa-dev-datasource-access-acme",
      ),
      "arn:aws:iam::222222222222:role/coa-dev-my-role",
    );
    await clickNext();

    expect(
      screen.getByText(/Role ARN must match pattern/i),
    ).toBeInTheDocument();
    // Still on step 2 — enrichment toggle not visible (only appears on enrichment step)
    expect(
      screen.queryByText(/Enable AI metadata enrichment/i),
    ).not.toBeInTheDocument();
  });

  it("blocks navigation to next step when JDBC cross-account role ARN is invalid", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();
    await user.type(screen.getByPlaceholderText("My JDBC Database"), "test-db");
    await user.click(screen.getByText("Select an engine"));
    await user.click(screen.getAllByText("PostgreSQL")[0]);
    await user.type(screen.getByPlaceholderText("db.example.com"), "localhost");
    await user.type(screen.getByPlaceholderText("my_database"), "testdb");
    await user.type(
      screen.getByPlaceholderText("arn:aws:secretsmanager:..."),
      "arn:aws:secretsmanager:us-east-1:123456789012:secret:db",
    );

    await user.click(screen.getByText("Advanced configuration"));

    // Type an invalid role ARN (no prefix before datasource-access)
    await user.type(
      screen.getByPlaceholderText(
        "arn:aws:iam::222222222222:role/coa-dev-datasource-access-acme",
      ),
      "arn:aws:iam::222222222222:role/datasource-access-acme",
    );
    await clickNext();

    expect(
      screen.getByText(/Role ARN must match pattern/i),
    ).toBeInTheDocument();
    // Still on step 2 — enrichment toggle not visible (only appears on enrichment step)
    expect(
      screen.queryByText(/Enable AI metadata enrichment/i),
    ).not.toBeInTheDocument();
  });

  it("omits cross-account fields from the Glue payload when left blank", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.glueConfiguration;
    expect(cfg.crossAccountRoleArn).toBeUndefined();
    expect(cfg.externalId).toBeUndefined();
  });
});

describe("ConnectSource — Glue execution engine", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("defaults to Athena — omits executionEngine/redshiftWorkgroup from the payload", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.glueConfiguration;
    expect(cfg.executionEngine).toBeUndefined();
    expect(cfg.redshiftWorkgroup).toBeUndefined();
  });

  it("does not show the Redshift workgroup field until Redshift is selected", async () => {
    render(<ConnectSource />, { wrapper });
    await clickNext();
    expect(
      screen.queryByPlaceholderText("my-workgroup"),
    ).not.toBeInTheDocument();
  });

  it("submits executionEngine=REDSHIFT and the workgroup when Redshift is chosen", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");

    await user.click(screen.getByText("Athena (default)"));
    await user.click(screen.getByText("Redshift Serverless"));

    await user.type(
      screen.getByPlaceholderText("my-workgroup"),
      "my-workgroup",
    );

    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.glueConfiguration;
    expect(cfg.executionEngine).toBe("REDSHIFT");
    expect(cfg.redshiftWorkgroup).toBe("my-workgroup");
  });

  it("blocks Next when Redshift is selected but no workgroup is entered", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
    await user.click(screen.getByText("Athena (default)"));
    await user.click(screen.getByText("Redshift Serverless"));

    // Attempt to advance without a workgroup — validation must surface an error
    // and NOT submit.
    await clickNext();
    expect(
      screen.getByText(/Redshift workgroup is required/i),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });

  it("hides the Athena DataCatalog field when Redshift is selected (Athena-only concept)", async () => {
    render(<ConnectSource />, { wrapper });
    await clickNext();

    // Under the default Athena engine the Athena DataCatalog field is present.
    expect(
      screen.getByPlaceholderText("my_federated_catalog"),
    ).toBeInTheDocument();

    // Switch to Redshift — the Athena DataCatalog field disappears (it does not
    // apply to the awsdatacatalog auto-mount path), and the workgroup appears.
    await user.click(screen.getByText("Athena (default)"));
    await user.click(screen.getByText("Redshift Serverless"));

    expect(
      screen.queryByPlaceholderText("my_federated_catalog"),
    ).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("my-workgroup")).toBeInTheDocument();
  });

  it("omits athenaDataCatalogName from the payload on the Redshift path", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
    await user.click(screen.getByText("Athena (default)"));
    await user.click(screen.getByText("Redshift Serverless"));
    await user.type(
      screen.getByPlaceholderText("my-workgroup"),
      "my-workgroup",
    );

    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.glueConfiguration;
    expect(cfg.executionEngine).toBe("REDSHIFT");
    expect(cfg.athenaDataCatalogName).toBeUndefined();
  });
});

describe("ConnectSource — Athena Query Federation connector", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("offers the connector as a step-1 source kind", () => {
    render(<ConnectSource />, { wrapper });

    expect(screen.getByText(/Athena Query Federation SDK/)).toBeInTheDocument();
  });

  it("treats the connector as a database source — the enrichment step is present", async () => {
    render(<ConnectSource />, { wrapper });

    await fillCustomConnectorStep();
    await clickNext();

    expect(
      screen.getByText(/Enable AI metadata enrichment/i),
    ).toBeInTheDocument();
  });

  it("submits customConnectorConfiguration and nothing else", async () => {
    render(<ConnectSource />, { wrapper });

    await fillCustomConnectorStep();
    await clickNext(); // → enrichment
    await clickNext(); // → review
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const databaseSource = mockCreate.mock.calls[0][0].body.databaseSource;
    expect(databaseSource.name).toBe("my-connector");
    expect(databaseSource.customConnectorConfiguration).toEqual({
      connectorFunctionArn: CONNECTOR_ARN,
      databaseName: "my_db",
      tableFilter: undefined,
      tableExcludeFilter: undefined,
    });
    // The backend 400s when more than one configuration is present — the
    // configuration sent is what selects the sub-type.
    expect(databaseSource.glueConfiguration).toBeUndefined();
    expect(databaseSource.jdbcConfiguration).toBeUndefined();
  });

  it("asks for exactly one connector ARN, with no metadata/record split", async () => {
    render(<ConnectSource />, { wrapper });

    await fillCustomConnectorStep();

    // Pins the single-field contract rather than merely not exercising a second
    // field. Athena itself accepts a split metadata/record pair, so this is what
    // stops one being reintroduced and asking every customer to choose between two
    // adjacent ARNs — where the wrong choice fails at query time, not here.
    expect(screen.queryByText(/record function arn/i)).not.toBeInTheDocument();
    expect(
      screen.queryByText(/metadata function arn/i),
    ).not.toBeInTheDocument();
    expect(screen.getByText(/connector function arn/i)).toBeInTheDocument();
  });

  it("submits the table filters when provided", async () => {
    render(<ConnectSource />, { wrapper });

    await fillCustomConnectorStep();
    await user.click(screen.getByText("Advanced configuration"));
    await user.type(
      screen.getByPlaceholderText("orders|customers"),
      "orders|customers",
    );
    await user.type(
      screen.getByPlaceholderText("tmp_*|staging_*"),
      "tmp_*|scratch_*",
    );
    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource
        .customConnectorConfiguration;
    expect(cfg.tableFilter).toBe("orders|customers");
    expect(cfg.tableExcludeFilter).toBe("tmp_*|scratch_*");
  }, 20000);

  it("blocks Next when the metadata function ARN is missing", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("Custom connector"));
    await clickNext();
    await user.type(
      screen.getByPlaceholderText("My Custom Connector"),
      "my-connector",
    );
    await user.type(screen.getByPlaceholderText("my_connector_db"), "my_db");
    await clickNext();

    expect(
      screen.getByText(/Connector function ARN is required/i),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });

  it("rejects a partial Lambda ARN — an unqualified name resolves to the wrong account", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("Custom connector"));
    await clickNext();
    await user.type(
      screen.getByPlaceholderText("My Custom Connector"),
      "my-connector",
    );
    await user.type(
      screen.getByPlaceholderText(CONNECTOR_ARN),
      "123456789012:function:my-connector",
    );
    await user.type(screen.getByPlaceholderText("my_connector_db"), "my_db");
    await clickNext();

    expect(
      screen.getByText(/Must be a full Lambda function ARN/i),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  }, 20000);

  it("blocks Next when the database name is missing", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("Custom connector"));
    await clickNext();
    await user.type(
      screen.getByPlaceholderText("My Custom Connector"),
      "my-connector",
    );
    await user.type(screen.getByPlaceholderText(CONNECTOR_ARN), CONNECTOR_ARN);
    await clickNext();

    expect(screen.getByText(/Database name is required/i)).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  }, 20000);

  it("summarises the connector on the review step", async () => {
    render(<ConnectSource />, { wrapper });

    await fillCustomConnectorStep();
    await clickNext();
    await clickNext();

    expect(screen.getByText("my-connector")).toBeInTheDocument();
    expect(screen.getByText(CONNECTOR_ARN)).toBeInTheDocument();
    // The review step mirrors the form, and the form has no record-handler field —
    // so it must not report a composite/split distinction the customer was never
    // asked about.
    expect(screen.queryByText(/composite handler/i)).not.toBeInTheDocument();
    expect(screen.queryByText("Record function ARN")).not.toBeInTheDocument();
  });
});

describe("ConnectSource — Databricks SQL Warehouse", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("offers the warehouse as a step-1 source kind, named for the connection surface", () => {
    render(<ConnectSource />, { wrapper });

    expect(
      screen.getByLabelText("Databricks SQL Warehouse"),
    ).toBeInTheDocument();
  });

  it("selects the tile and shows the warehouse form", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("Databricks SQL Warehouse"));
    await clickNext();

    expect(screen.getByText("SQL Warehouse")).toBeInTheDocument();
    expect(screen.getByPlaceholderText(DATABRICKS_HOST)).toBeInTheDocument();
    expect(
      screen.getByPlaceholderText(DATABRICKS_HTTP_PATH),
    ).toBeInTheDocument();
  });

  it("treats the warehouse as a database source — the enrichment step is present", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep();
    await clickNext();

    expect(
      screen.getByText(/Enable AI metadata enrichment/i),
    ).toBeInTheDocument();
  }, 25000);

  it("submits databricksSqlWarehouseConfiguration and nothing else", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep();
    await clickNext(); // → enrichment
    await clickNext(); // → review
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const databaseSource = mockCreate.mock.calls[0][0].body.databaseSource;
    expect(databaseSource.name).toBe("my-warehouse");
    expect(databaseSource.databricksSqlWarehouseConfiguration).toEqual({
      workspaceHostname: DATABRICKS_HOST,
      httpPath: DATABRICKS_HTTP_PATH,
      databricksCatalog: "main",
      databaseName: "sales",
      credentialSecretArn: DATABRICKS_SECRET_ARN,
      crossAccountRoleArn: DATABRICKS_ROLE_ARN,
      tableFilter: undefined,
      tableExcludeFilter: undefined,
    });
    // The backend 400s when more than one configuration is present — the
    // configuration sent is what selects the sub-type.
    expect(databaseSource.glueConfiguration).toBeUndefined();
    expect(databaseSource.jdbcConfiguration).toBeUndefined();
    expect(databaseSource.customConnectorConfiguration).toBeUndefined();
  }, 25000);

  it("shows the namespace-derived External ID read-only and never submits one", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep();

    expect(screen.getByText(DERIVED_EXTERNAL_ID)).toBeInTheDocument();
    // A caller-supplied value would let a steward name another namespace's role
    // and have its credential read on their behalf.
    expect(
      screen.queryByDisplayValue(DERIVED_EXTERNAL_ID),
    ).not.toBeInTheDocument();

    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource
        .databricksSqlWarehouseConfiguration;
    expect(cfg.externalId).toBeUndefined();
  }, 25000);

  it("rejects an empty credential access role ARN and names the reserved prefix", async () => {
    render(<ConnectSource />, { wrapper });

    // Unlike the Glue and JDBC forms, an empty role ARN is an error rather than
    // "no cross-account access requested": the connector holds no Secrets Manager
    // permission of its own.
    await fillDatabricksStep({ roleArn: "" });
    await clickNext();

    expect(
      screen.getByText(
        `Credential access role ARN is required, and the role's name must start with '${DERIVED_RESOURCE_PREFIX}datasource-access-' — the assume grant is scoped to that prefix.`,
      ),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  }, 25000);

  it("rejects a role ARN outside the reserved name prefix", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep({
      roleArn: "arn:aws:iam::222222222222:role/coa-dev-my-role",
    });
    await clickNext();

    expect(
      screen.getByText(/Role ARN must match pattern/i),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  }, 25000);

  it("rejects a role under another deployment's prefix, naming this deployment's", async () => {
    render(<ConnectSource />, { wrapper });

    // Well-formed and passes a generic `*-datasource-access-*` check, but the API
    // scopes its assume grant to THIS deployment's prefix, so the role is unusable.
    await fillDatabricksStep({
      roleArn: "arn:aws:iam::222222222222:role/coa-prod-datasource-access-dbx",
    });
    await clickNext();

    expect(
      screen.getByText(
        new RegExp(
          `Role name must start with '${DERIVED_RESOURCE_PREFIX}datasource-access-'`,
        ),
      ),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  }, 25000);

  it("falls back to the shape check when the namespace carries no External ID", async () => {
    namespaceExternalId = undefined;
    render(<ConnectSource />, { wrapper });

    // A prefix the page could not derive must not block a submission; the API
    // applies the exact rule anyway.
    await fillDatabricksStep({
      roleArn: "arn:aws:iam::222222222222:role/coa-prod-datasource-access-dbx",
    });
    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource
        .databricksSqlWarehouseConfiguration;
    expect(cfg.crossAccountRoleArn).toBe(
      "arn:aws:iam::222222222222:role/coa-prod-datasource-access-dbx",
    );
  }, 25000);

  it("falls back to the shape check while the namespace detail is still loading", async () => {
    namespaceExternalId = undefined;
    namespaceIsLoading = true;
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep({
      roleArn: "arn:aws:iam::222222222222:role/coa-prod-datasource-access-dbx",
    });
    await clickNext();

    expect(screen.queryByText(/Role name must start with/)).toBeNull();
    expect(
      screen.getByText(/Enable AI metadata enrichment/i),
    ).toBeInTheDocument();
  }, 25000);

  it("falls back rather than mis-slicing an External ID that is not {prefix}{namespaceId}", async () => {
    // Not the documented derivation, so slicing a prefix out of it would reject
    // valid role names.
    namespaceExternalId = "coa-dev-some-other-namespace";
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep({
      roleArn: "arn:aws:iam::222222222222:role/coa-prod-datasource-access-dbx",
    });

    // The form states the rule as prose rather than quoting a prefix sliced out of
    // a value it could not verify. Naming one would send the steward to rename a
    // role after a string this deployment never uses.
    expect(
      screen.getByText(
        /this deployment's resource prefix followed by 'datasource-access-'/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Role name must start with/)).toBeNull();

    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    // The API applies the real rule; a prefix the page could not derive must not
    // block a submit. Submission is deliberately not refused on this path.
    expect(mockCreate).toHaveBeenCalledTimes(1);
  }, 25000);

  it("rejects a workspace hostname outside the three Databricks clouds", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep({ host: "my-workspace.example.com" });
    await clickNext();

    expect(
      screen.getByText(/lowercase Databricks workspace host/i),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  }, 25000);

  it("accepts an Azure workspace hostname", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep({
      host: "adb-1234567890123456.7.azuredatabricks.net",
    });
    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource
        .databricksSqlWarehouseConfiguration;
    expect(cfg.workspaceHostname).toBe(
      "adb-1234567890123456.7.azuredatabricks.net",
    );
  }, 25000);

  it("rejects an HTTP path that is not a warehouse path", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep({ httpPath: "/sql/protocolv1/o/0/abc123" });
    await clickNext();

    expect(
      screen.getByText(/Must be the warehouse's HTTP path/i),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  }, 25000);

  it("accepts the older /sql/1.0/endpoints/ spelling", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep({ httpPath: "/sql/1.0/endpoints/abc123def456" });
    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource
        .databricksSqlWarehouseConfiguration;
    expect(cfg.httpPath).toBe("/sql/1.0/endpoints/abc123def456");
  }, 25000);

  it("rejects a Unity Catalog catalog that is not a SQL identifier", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep({ catalog: "main-prod" });
    await clickNext();

    expect(screen.getAllByText(/Must be a SQL identifier/i).length).toBe(1);
    expect(mockCreate).not.toHaveBeenCalled();
  }, 25000);

  it("rejects a Unity Catalog schema that is not a SQL identifier", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep({ schema: "2sales" });
    await clickNext();

    expect(screen.getAllByText(/Must be a SQL identifier/i).length).toBe(1);
    expect(mockCreate).not.toHaveBeenCalled();
  }, 25000);

  it("rejects a credential secret ARN that is not a Secrets Manager ARN", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep({
      secretArn: "arn:aws:ssm:us-east-1:123456789012:parameter/databricks",
    });
    await clickNext();

    expect(
      screen.getByText(/Must be a Secrets Manager secret ARN/i),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  }, 25000);

  it("submits the table filters when provided", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep();
    await user.click(screen.getByText("Advanced configuration"));
    await user.type(
      screen.getByPlaceholderText("orders|customers"),
      "orders|customers",
    );
    await user.type(
      screen.getByPlaceholderText("tmp_*|staging_*"),
      "tmp_*|scratch_*",
    );
    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource
        .databricksSqlWarehouseConfiguration;
    expect(cfg.tableFilter).toBe("orders|customers");
    expect(cfg.tableExcludeFilter).toBe("tmp_*|scratch_*");
  }, 30000);

  it("explains that the secret's JSON shape selects the auth mode, and recommends M2M", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("Databricks SQL Warehouse"));
    await clickNext();

    expect(screen.getByText(/"client_secret"/)).toBeInTheDocument();
    expect(
      screen.getByText(/Machine-to-machine is the recommendation/i),
    ).toBeInTheDocument();
  });

  it("says the warehouse must be running, and what a stopped one looks like", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("Databricks SQL Warehouse"));
    await clickNext();

    expect(
      screen.getByText(/turns the first query into a resume/i),
    ).toBeInTheDocument();
  });

  it("summarises the warehouse and both custody ARNs on the review step", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDatabricksStep();
    await clickNext();
    await clickNext();

    expect(screen.getByText("my-warehouse")).toBeInTheDocument();
    expect(screen.getByText(DATABRICKS_HOST)).toBeInTheDocument();
    expect(screen.getByText(DATABRICKS_HTTP_PATH)).toBeInTheDocument();
    expect(screen.getByText(DATABRICKS_SECRET_ARN)).toBeInTheDocument();
    expect(screen.getByText(DATABRICKS_ROLE_ARN)).toBeInTheDocument();
  }, 25000);
});

describe("ConnectSource — server-formatted registration errors", () => {
  // Shaped like a real wiring verdict: the two causes STS cannot distinguish, and
  // the exact sts:ExternalId value to paste.
  const ASSUME_DENIED_MESSAGE = [
    "crossAccountRoleArn could not be assumed by sts:AssumeRole (AccessDenied). STS returns the same AccessDenied for two different causes and cannot distinguish them, so check BOTH:",
    "  1. the trust policy's Principal must name this deployment's SOURCES-API role, which is the caller of this check.",
    `  2. the trust policy must carry Condition StringEquals sts:ExternalId = "${DERIVED_EXTERNAL_ID}".`,
    "Do NOT drop the ExternalId condition to get past this.",
  ].join("\n");

  it("renders the error's newlines as written instead of one run-on line", async () => {
    createSourceError = new Error(ASSUME_DENIED_MESSAGE);
    render(<ConnectSource />, { wrapper });

    await navigateToEnrichmentStep();
    await clickNext(); // → review, where the create error surfaces

    const message = screen.getByText(/could not be assumed by sts:AssumeRole/);
    expect(message.textContent).toBe(ASSUME_DENIED_MESSAGE);
    // Collapsed onto one line, the customer cannot tell which cause applies.
    expect(message).toHaveClass("coa-preserve-newlines");
  });

  it("backs the class with a newline-preserving rule", () => {
    // Vitest runs with `css: false`, so there is no computed style and no bundled
    // text — read the stylesheet directly, from the package root.
    const css = readFileSync(
      path.join(process.cwd(), "src/pages/pages.css"),
      "utf8",
    );
    expect(css).toMatch(
      /\.coa-preserve-newlines\s*\{[^}]*white-space:\s*pre-wrap/,
    );
  });
});

describe("ConnectSource — document upload failures", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("reports a service exception from the upload-URL request", async () => {
    // Nothing else can report it: the page reads only mutateAsync and isPending
    // from that mutation, so its error state is never rendered.
    mockUploadUrls.mockRejectedValue(
      new ControlPlaneServiceServiceException(
        "Upload quota exceeded for this namespace.",
      ),
    );
    render(<ConnectSource />, { wrapper });

    await fillDocumentUploadStep();
    await clickNext(); // → review (documents skip the enrichment step)
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(
      await screen.findByText("Upload quota exceeded for this namespace."),
    ).toBeInTheDocument();
    expect(screen.getByText("Upload failed")).toBeInTheDocument();
    expect(mockCreateAsync).not.toHaveBeenCalled();
  });

  it("leaves a failed create to the mutation's alert and adds no second one", async () => {
    const failure = new ControlPlaneServiceServiceException(
      "A source named my-docs already exists.",
    );
    mockCreateAsync.mockRejectedValue(failure);
    // react-query records a rejected mutateAsync on the mutation's error state,
    // which is what feeds the "Failed to connect source" alert.
    createSourceError = failure;
    render(<ConnectSource />, { wrapper });

    await fillDocumentUploadStep();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreateAsync).toHaveBeenCalledTimes(1);
    expect(
      await screen.findByText("A source named my-docs already exists."),
    ).toBeInTheDocument();
    expect(screen.getByText("Failed to connect source")).toBeInTheDocument();
    // Two alerts carrying the same sentence read as two separate failures.
    expect(screen.queryByText("Upload failed")).toBeNull();
  });
});

describe("ConnectSource — document chunk size", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  /** Fill the upload step and open the collapsed "Advanced options" section. */
  async function openAdvancedOptions() {
    await fillDocumentUploadStep();
    await user.click(screen.getByText("Advanced options"));
  }

  async function submitDocuments() {
    await clickNext(); // → review (documents skip the enrichment step)
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));
  }

  function submittedExtractionConfig(): Record<string, unknown> {
    expect(mockCreateAsync).toHaveBeenCalledTimes(1);
    return mockCreateAsync.mock.calls[0][0].body.documentSource
      .extractionConfig;
  }

  it("sends no chunk fields when the default is left alone", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDocumentUploadStep();
    await submitDocuments();

    const cfg = submittedExtractionConfig();
    expect(cfg).not.toHaveProperty("chunkSize");
    expect(cfg).not.toHaveProperty("chunkOverlap");
  });

  it("sends 1024 and no overlap for the large preset", async () => {
    render(<ConnectSource />, { wrapper });

    await openAdvancedOptions();
    await user.click(screen.getByText("Default (256 tokens)"));
    await user.click(
      screen.getByText("Large, for tabular or CJK text (1024 tokens)"),
    );
    await submitDocuments();

    const cfg = submittedExtractionConfig();
    expect(cfg.chunkSize).toBe(1024);
    expect(cfg).not.toHaveProperty("chunkOverlap");
  });

  it("sends the custom size and overlap as numbers", async () => {
    render(<ConnectSource />, { wrapper });

    await openAdvancedOptions();
    await user.click(screen.getByText("Default (256 tokens)"));
    await user.click(screen.getByText("Custom"));
    await user.type(screen.getByPlaceholderText("1024"), "2048");
    await user.type(screen.getByPlaceholderText("25"), "100");
    await submitDocuments();

    const cfg = submittedExtractionConfig();
    expect(cfg.chunkSize).toBe(2048);
    expect(cfg.chunkOverlap).toBe(100);
  });

  it("leaves the overlap out when the custom overlap is empty", async () => {
    render(<ConnectSource />, { wrapper });

    await openAdvancedOptions();
    await user.click(screen.getByText("Default (256 tokens)"));
    await user.click(screen.getByText("Custom"));
    await user.type(screen.getByPlaceholderText("1024"), "512");
    await submitDocuments();

    const cfg = submittedExtractionConfig();
    expect(cfg.chunkSize).toBe(512);
    expect(cfg).not.toHaveProperty("chunkOverlap");
  });

  it.each([
    ["an empty size", "", "", "Enter a whole number from 1 to 4096."],
    [
      "a size above the range",
      "5000",
      "",
      "Enter a whole number from 1 to 4096.",
    ],
    ["a decimal size", "10.5", "", "Enter a whole number from 1 to 4096."],
    // 0 means "use the toolkit default" in the model, so accepting it here
    // would silently give 256-token chunks to a user who chose Custom.
    ["a zero size", "0", "", "Enter a whole number from 1 to 4096."],
    ["an exponent size", "1e3", "", "Enter a whole number from 1 to 4096."],
    ["a negative size", "-1", "", "Enter a whole number from 1 to 4096."],
    [
      "a zero overlap",
      "1024",
      "0",
      "Enter a whole number from 1 to 512, or leave it empty.",
    ],
    [
      "a non-numeric overlap",
      "1024",
      "abc",
      "Enter a whole number from 1 to 512, or leave it empty.",
    ],
    [
      "a size not above the default overlap",
      "20",
      "",
      "Must be larger than the overlap (25 tokens).",
    ],
    [
      "a size not above its own overlap",
      "100",
      "100",
      "Must be larger than the overlap (100 tokens).",
    ],
    [
      "an overlap above the range",
      "1024",
      "600",
      "Enter a whole number from 1 to 512, or leave it empty.",
    ],
  ])("blocks submit for %s", async (_case, size, overlap, message) => {
    render(<ConnectSource />, { wrapper });

    await openAdvancedOptions();
    await user.click(screen.getByText("Default (256 tokens)"));
    await user.click(screen.getByText("Custom"));
    if (size) await user.type(screen.getByPlaceholderText("1024"), size);
    if (overlap) await user.type(screen.getByPlaceholderText("25"), overlap);
    await clickNext();

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(mockCreateAsync).not.toHaveBeenCalled();
    expect(mockUploadUrls).not.toHaveBeenCalled();
  });

  // Leaving Custom must drop what was typed there: an invalid leftover must not
  // block submit, and a valid one must not be sent under another option.
  it.each([
    [
      "Large",
      "Large, for tabular or CJK text (1024 tokens)",
      { chunkSize: 1024 },
    ],
    ["Default", "Default (256 tokens)", {}],
  ])(
    "drops the custom values after switching back to %s",
    async (_case, optionLabel, expected) => {
      render(<ConnectSource />, { wrapper });

      await openAdvancedOptions();
      await user.click(screen.getByText("Default (256 tokens)"));
      await user.click(screen.getByText("Custom"));
      await user.type(screen.getByPlaceholderText("1024"), "5000");
      await user.type(screen.getByPlaceholderText("25"), "100");
      await user.click(screen.getByText("Custom"));
      await user.click(screen.getByText(optionLabel));
      await submitDocuments();

      const cfg = submittedExtractionConfig();
      expect(cfg).not.toHaveProperty("chunkOverlap");
      if ("chunkSize" in expected) {
        expect(cfg.chunkSize).toBe(expected.chunkSize);
      } else {
        expect(cfg).not.toHaveProperty("chunkSize");
      }
    },
  );
});

describe("ConnectSource — reserved role-name prefix in help text", () => {
  it("names the deployment's derived prefix on the Glue form", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();

    expect(
      screen.getByText(
        new RegExp(
          `Its name must start with '${DERIVED_RESOURCE_PREFIX}datasource-access-'`,
        ),
      ),
    ).toBeInTheDocument();
    // The API enforces the reserved-name rule only on the Databricks path, so a Glue
    // steward who copies a literal template fails at first scan, not here.
    expect(screen.queryByText(/\{prefix\}/)).toBeNull();
  });

  it("names the deployment's derived prefix on the JDBC form", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();

    expect(
      screen.getByText(
        new RegExp(
          `Its name must start with '${DERIVED_RESOURCE_PREFIX}datasource-access-'`,
        ),
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\{prefix\}/)).toBeNull();
  });

  it("falls back to prose, not a literal template, when no prefix can be derived", async () => {
    namespaceExternalId = undefined;
    render(<ConnectSource />, { wrapper });

    await clickNext();

    expect(
      screen.getByText(
        /this deployment's resource prefix followed by 'datasource-access-'/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\{prefix\}/)).toBeNull();
  });
});

describe("ConnectSource — External ID unavailable state", () => {
  it("reports a failed namespace load as a field error", async () => {
    namespaceExternalId = undefined;
    namespaceIsError = true;
    render(<ConnectSource />, { wrapper });

    await clickNext();

    // errorText renders into an assertive live region, so the state reaches a
    // screen reader even though nothing in the field is focusable.
    expect(
      screen.getByText(
        "Unavailable — the namespace could not be loaded. Reload the page to retrieve it.",
      ),
    ).toBeInTheDocument();
  });

  it("distinguishes a namespace that loaded but carries no External ID", async () => {
    namespaceExternalId = undefined;
    render(<ConnectSource />, { wrapper });

    await clickNext();

    // The request succeeded, so reloading changes nothing.
    expect(screen.getByText(/carries no External ID/)).toBeInTheDocument();
    expect(screen.queryByText(/Reload the page/)).toBeNull();
  });

  it("shows a loading placeholder, not an error, while the namespace is in flight", async () => {
    namespaceExternalId = undefined;
    namespaceIsLoading = true;
    render(<ConnectSource />, { wrapper });

    await clickNext();

    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByText(/Unavailable/)).toBeNull();
  });
});

const SPARQL_ENDPOINT_PLACEHOLDER =
  "my-graph.cluster-xxxx.us-east-1.neptune.amazonaws.com";

async function fillSparqlStep(
  endpoint = "db.cluster-abc.us-east-1.neptune.amazonaws.com",
) {
  await user.click(screen.getByLabelText("Graph database (SPARQL)"));
  await clickNext();
  await user.type(
    screen.getByPlaceholderText("support-graph"),
    "support-graph",
  );
  await user.type(
    screen.getByPlaceholderText(SPARQL_ENDPOINT_PLACEHOLDER),
    endpoint,
  );
}

async function submitFromReview() {
  await clickNext(); // → review (no enrichment step for a graph source)
  await user.click(screen.getByRole("button", { name: /^connect source$/i }));
}

describe("ConnectSource — RDF_SPARQL graph source", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("offers the graph source as a step-1 source kind", () => {
    render(<ConnectSource />, { wrapper });
    expect(
      screen.getByText(/queried natively with SPARQL/),
    ).toBeInTheDocument();
  });

  it("goes straight to review — a graph source is not enriched", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep();
    await clickNext();
    expect(
      screen.queryByText(/Enable AI metadata enrichment/i),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^connect source$/i }),
    ).toBeInTheDocument();
    expect(screen.getByText(/coa_import:dataSourceName/)).toBeInTheDocument();
  });

  it("submits only sparqlConfiguration with the API field names", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep();
    await submitFromReview();

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const body = mockCreate.mock.calls[0][0].body;
    expect(body.sourceType).toBe("DATABASE");
    const { databaseSource } = body;
    expect(databaseSource.name).toBe("support-graph");
    expect(databaseSource.sparqlConfiguration).toEqual({
      store: "neptune",
      dataEndpoint: "db.cluster-abc.us-east-1.neptune.amazonaws.com",
      port: 8182,
      region: undefined,
      dataNamedGraph: undefined,
    });
    expect(databaseSource.glueConfiguration).toBeUndefined();
    expect(databaseSource.jdbcConfiguration).toBeUndefined();
    expect(databaseSource.customConnectorConfiguration).toBeUndefined();
    expect(databaseSource.databricksSqlWarehouseConfiguration).toBeUndefined();
    expect(databaseSource.metadataEnrichmentEnabled).toBeUndefined();
  });

  it("sends the optional region and named graph when given", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep();
    await user.type(screen.getByPlaceholderText("us-east-1"), "eu-west-1");
    await user.type(
      screen.getByPlaceholderText("https://example.com/graphs/support"),
      "https://coa.example.com/graphs/support",
    );
    await submitFromReview();
    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.sparqlConfiguration;
    expect(cfg.region).toBe("eu-west-1");
    expect(cfg.dataNamedGraph).toBe("https://coa.example.com/graphs/support");
  });

  it("sends the allowed predicates, one IRI per line", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep();
    await user.click(screen.getByLabelText("Allowed predicates"));
    await user.paste(
      "  https://example.test/s/appAffinity \n\nhttps://example.test/s/dma\n",
    );
    await submitFromReview();
    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.sparqlConfiguration;
    expect(cfg.allowedPredicates).toEqual([
      "https://example.test/s/appAffinity",
      "https://example.test/s/dma",
    ]);
  }, 15000);

  it("sends predicate declarations in the create API shape", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep();
    await user.click(screen.getByLabelText("Allowed predicates"));
    await user.paste("https://example.test/schema/dma");
    await user.click(screen.getByLabelText("Predicate policy"));
    await user.paste(
      JSON.stringify({
        "https://example.test/schema/dma": { functional: true },
      }),
    );
    await submitFromReview();
    expect(
      mockCreate.mock.calls[0][0].body.databaseSource.sparqlConfiguration
        .predicatePolicy,
    ).toEqual({
      "https://example.test/schema/dma": { functional: true },
    });
  }, 15000);

  it.each([
    "not-json",
    "[]",
    JSON.stringify({
      "https://example.test/schema/dma": { functional: "yes" },
    }),
    JSON.stringify({
      "https://example.test/not-allowed": { functional: true },
    }),
  ])(
    "refuses invalid predicate policy before connect: %s",
    async (policy) => {
      render(<ConnectSource />, { wrapper });
      await fillSparqlStep();
      await user.click(screen.getByLabelText("Allowed predicates"));
      await user.paste("https://example.test/schema/dma");
      await user.click(screen.getByLabelText("Predicate policy"));
      await user.paste(policy);
      await clickNext();
      expect(screen.getByText(/Predicate policy must be/)).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: /^connect source$/i }),
      ).not.toBeInTheDocument();
      expect(mockCreate).not.toHaveBeenCalled();
    },
    15000,
  );

  it("sends no allowed predicates when none are given", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep();
    await submitFromReview();
    expect(
      mockCreate.mock.calls[0][0].body.databaseSource.sparqlConfiguration,
    ).not.toHaveProperty("allowedPredicates", expect.anything());
  }, 15000);

  it("omits the port when it is cleared, so the server default applies", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep();
    await user.clear(screen.getByPlaceholderText("8182"));
    await submitFromReview();
    expect(
      mockCreate.mock.calls[0][0].body.databaseSource.sparqlConfiguration.port,
    ).toBeUndefined();
  });

  it("warns that only port 8182 is accepted", async () => {
    render(<ConnectSource />, { wrapper });
    await user.click(screen.getByLabelText("Graph database (SPARQL)"));
    await clickNext();
    expect(screen.getByText(/accepts only port 8182/)).toBeInTheDocument();
  }, 15000);

  it("shows authentication as read-only SigV4 / IAM", async () => {
    render(<ConnectSource />, { wrapper });
    await user.click(screen.getByLabelText("Graph database (SPARQL)"));
    await clickNext();
    expect(screen.getByDisplayValue("SigV4 / IAM")).toHaveAttribute("readonly");
  });

  it("blocks Next without an endpoint", async () => {
    render(<ConnectSource />, { wrapper });
    await user.click(screen.getByLabelText("Graph database (SPARQL)"));
    await clickNext();
    await user.type(
      screen.getByPlaceholderText("support-graph"),
      "support-graph",
    );
    await clickNext();
    expect(
      screen.getByText("SPARQL endpoint is required."),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });

  it("rejects an endpoint that is not a host or https URL", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep("http://db.example.com");
    await clickNext();
    expect(screen.getByText(/Must be a host/)).toBeInTheDocument();
  });

  it("rejects a named graph that could break out of an IRI", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep();
    await user.type(
      screen.getByPlaceholderText("https://example.com/graphs/support"),
      "https://x/a>b",
    );
    await clickNext();
    expect(
      screen.getByText(/Must be an absolute http\(s\) IRI/),
    ).toBeInTheDocument();
  });

  it("rejects an out-of-range port", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep();
    const port = screen.getByPlaceholderText("8182");
    await user.clear(port);
    await user.type(port, "70000");
    await clickNext();
    expect(screen.getByText(/between 1 and 65535/)).toBeInTheDocument();
  }, 15000);

  it("says Neptune accepts only port 8182", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep();
    expect(
      screen.getByText(
        "Neptune accepts only port 8182; registration refuses any other port.",
      ),
    ).toBeInTheDocument();
  }, 15000);

  it("refuses a port other than 8182 before submitting, as registration would", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep();
    const port = screen.getByPlaceholderText("8182");
    await user.clear(port);
    await user.type(port, "9999");
    await clickNext();
    expect(
      screen.getByText("Must be 8182, the only port a Neptune source accepts."),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  }, 15000);

  it.each([
    "https://db.cluster-abc.us-east-1.neptune.amazonaws.com:9999",
    "db.cluster-abc.us-east-1.neptune.amazonaws.com:443/sparql",
  ])(
    "refuses an endpoint naming a port other than 8182 before submitting, as registration would (%s)",
    async (endpoint) => {
      render(<ConnectSource />, { wrapper });
      await fillSparqlStep(endpoint);
      await clickNext();
      expect(
        screen.getByText(
          "The endpoint's port must be 8182, the only port a Neptune source accepts.",
        ),
      ).toBeInTheDocument();
      expect(mockCreate).not.toHaveBeenCalled();
    },
    15000,
  );

  it("accepts an endpoint that names port 8182", async () => {
    render(<ConnectSource />, { wrapper });
    await fillSparqlStep(
      "https://db.cluster-abc.us-east-1.neptune.amazonaws.com:8182",
    );
    await clickNext();
    expect(
      screen.queryByText(
        "The endpoint's port must be 8182, the only port a Neptune source accepts.",
      ),
    ).not.toBeInTheDocument();
  }, 15000);
});

describe("ConnectSource — Japanese document configuration", () => {
  beforeEach(() => {
    window.localStorage.setItem("scl.locale", "ja");
  });

  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("localizes the entity classes and topics section", async () => {
    render(<ConnectSource />, { wrapper });

    await waitFor(() => {
      expect(
        screen.getAllByText("データソースの種類を選択").length,
      ).toBeGreaterThan(0);
    });
    await user.click(screen.getByLabelText("文書"));
    await user.click(screen.getByRole("button", { name: "次へ" }));

    expect(
      await screen.findByText("エンティティクラスとトピック（任意）"),
    ).toBeInTheDocument();
    expect(screen.getByText("エンティティクラス")).toBeInTheDocument();
    expect(screen.getByText("トピック")).toBeInTheDocument();
    expect(
      screen.queryByText("Entity classes and topics (optional)"),
    ).not.toBeInTheDocument();
  });

  it("localizes the chunk size control", async () => {
    render(<ConnectSource />, { wrapper });

    await waitFor(() => {
      expect(
        screen.getAllByText("データソースの種類を選択").length,
      ).toBeGreaterThan(0);
    });
    await user.click(screen.getByLabelText("文書"));
    await user.click(screen.getByRole("button", { name: "次へ" }));
    await user.click(await screen.findByText("詳細オプション"));

    expect(screen.getByText("チャンクサイズ")).toBeInTheDocument();
    await user.click(screen.getByText("既定（256 トークン）"));
    expect(
      screen.getByText("大（表や CJK のテキスト向け、1024 トークン）"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Default (256 tokens)")).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// PDF text extraction mode
// ---------------------------------------------------------------------------

/** Walk the wizard to the DOCUMENTS → S3 form with the minimum valid inputs. */
async function navigateToDocumentsS3Step() {
  // Step 1 — pick Documents, then advance.
  await user.click(screen.getByText(/^Documents$/));
  await clickNext();
  // Step 2 — the S3 tab.
  await user.click(screen.getByRole("tab", { name: /s3/i }));
  await user.type(screen.getByPlaceholderText("e.g. product-docs"), "my-docs");
  await user.type(
    screen.getByPlaceholderText("arn:aws:s3:::my-bucket"),
    "arn:aws:s3:::my-bucket",
  );
  await user.type(screen.getByPlaceholderText("documents/"), "docs/");
}

describe("ConnectSource — PDF text extraction mode", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("defaults to embedded_text so an ingestion's cost profile never changes silently", async () => {
    render(<ConnectSource />, { wrapper });

    await navigateToDocumentsS3Step();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const body = mockCreate.mock.calls[0][0].body;
    expect(body.documentSource.extractionConfig.pdfTextExtraction).toBe(
      "embedded_text",
    );
  });

  it("offers both modes and no third one", async () => {
    // Two modes deliberately: an earlier draft had a `hybrid` that fell back to
    // the model when the text layer "yields nothing", and the trigger is wrong in
    // the case it exists for — a dimension drawing returns bare integers, which is
    // a non-empty result, so the fallback never fires. Asserting the absence keeps
    // it from being reintroduced as a well-meaning default.
    render(<ConnectSource />, { wrapper });

    await navigateToDocumentsS3Step();
    await user.click(screen.getByText(/Advanced options/i));
    await user.click(screen.getByRole("button", { name: /Text layer only/i }));

    expect(screen.getByText(/LLM reads every page/i)).toBeInTheDocument();
    expect(screen.queryByText(/fall back to LLM/i)).not.toBeInTheDocument();
  });

  it("submits the selected mode", async () => {
    render(<ConnectSource />, { wrapper });

    await navigateToDocumentsS3Step();
    await user.click(screen.getByText(/Advanced options/i));
    await user.click(screen.getByRole("button", { name: /Text layer only/i }));
    await user.click(screen.getByText(/LLM reads every page/i));

    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const body = mockCreate.mock.calls[0][0].body;
    expect(body.documentSource.extractionConfig.pdfTextExtraction).toBe(
      "vision_llm",
    );
  });

  it("shows the per-page cost implication of the selected mode", async () => {
    // The vision mode bills per page, so a user must not be able to start a paid
    // ingestion without the cost having been on screen at the moment of choosing.
    render(<ConnectSource />, { wrapper });

    await navigateToDocumentsS3Step();
    await user.click(screen.getByText(/Advanced options/i));

    expect(
      screen.getByText(/Free, but a dimension drawing/i),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Text layer only/i }));
    await user.click(screen.getByText(/LLM reads every page/i));

    expect(screen.getByText(/every page is billed/i)).toBeInTheDocument();
  });
});

describe("buildExtractionConfig — ontology guide", () => {
  it("emits ontologyGuide whenever an ontology source is chosen with a URI, independent of vocabularyMode", () => {
    const resolved = buildExtractionConfig({
      ...initialModel,
      ontologySource: "namespace",
      ontologyS3Uri: "ns1/raw/u1/contracts.ttl",
      ontologyAuthority: "strict",
    });
    expect(resolved.ontologyGuide).toEqual({
      ontologyS3Uri: "ns1/raw/u1/contracts.ttl",
      authority: "strict",
    });

    const defaultAuthority = buildExtractionConfig({
      ...initialModel,
      ontologySource: "namespace",
      ontologyS3Uri: "ns1/raw/u1/other.ttl",
    });
    // Authority defaults to align.
    expect(defaultAuthority.ontologyGuide).toEqual({
      ontologyS3Uri: "ns1/raw/u1/other.ttl",
      authority: "align",
    });
  });

  it("coexists with the class vocabulary — infer mode + ontology emits BOTH", () => {
    const cfg = buildExtractionConfig({
      ...initialModel,
      vocabularyMode: "infer",
      ontologySource: "namespace",
      ontologyS3Uri: "ns1/raw/u1/o.ttl",
    });
    expect(cfg.inferEntityClassifications).toBe(true);
    expect(cfg.ontologyGuide).toEqual({
      ontologyS3Uri: "ns1/raw/u1/o.ttl",
      authority: "align",
    });
  });

  it("keeps custom classes alongside an ontology (no forced infer-off, no dropped classes)", () => {
    const cfg = buildExtractionConfig({
      ...initialModel,
      vocabularyMode: "custom",
      preferredEntityClassifications: ["Policy", "Claim"],
      ontologySource: "namespace",
      ontologyS3Uri: "ns1/raw/u1/o.ttl",
    });
    expect(cfg.preferredEntityClassifications).toEqual(["Policy", "Claim"]);
    expect(cfg.inferEntityClassifications).toBe(false);
    expect(cfg.ontologyGuide).toEqual({
      ontologyS3Uri: "ns1/raw/u1/o.ttl",
      authority: "align",
    });
  });

  it("omits ontologyGuide when the source is None, or chosen but no URI supplied", () => {
    expect(buildExtractionConfig(initialModel).ontologyGuide).toBeUndefined();
    expect(
      buildExtractionConfig({
        ...initialModel,
        ontologySource: "namespace",
        ontologyS3Uri: "",
      }).ontologyGuide,
    ).toBeUndefined();
  });

  it("fails Step-2 validation when an ontology source is chosen with no resolved URI", () => {
    const base = {
      ...initialModel,
      sourceKind: "DOCUMENTS" as const,
      docUploadName: "docs",
      docUploadFiles: [new File(["x"], "a.txt", { type: "text/plain" })],
    };
    const bad = validateStep2(
      { ...base, ontologySource: "namespace", ontologyS3Uri: "" },
      "upload",
      formatEnglishMessage,
    );
    expect(bad.ontologyS3Uri).toBeTruthy();

    const ok = validateStep2(
      {
        ...base,
        ontologySource: "namespace",
        ontologyS3Uri: "ns1/raw/u1/o.ttl",
      },
      "upload",
      formatEnglishMessage,
    );
    expect(ok.ontologyS3Uri).toBeUndefined();
  });
});

function ontologyRecord(overrides: Record<string, unknown> = {}) {
  return {
    ontologyId: "onto-1",
    uri: "http://ex.org/o",
    title: "Insurance Ontology",
    ontologyType: "foundational",
    format: "turtle",
    domainTags: [],
    classCount: 0,
    propertyCount: 0,
    axiomCount: 0,
    embeddingCount: 1,
    parseStatus: "ok",
    createdAt: "",
    updatedAt: "",
    ...overrides,
  };
}

describe("safeOntologyUploadFilename", () => {
  it("passes through an already-safe slug", () => {
    expect(safeOntologyUploadFilename("bird-omni-catalog")).toBe(
      "bird-omni-catalog.ttl",
    );
  });

  it("strips the scheme/host/path slashes and colons from a full IRI", () => {
    expect(
      safeOntologyUploadFilename("https://example.org/bird-omni-catalog/"),
    ).toBe("https_example.org_bird-omni-catalog.ttl");
  });

  it("breaks up a '..' sequence so the upload-url traversal guard can't fire", () => {
    const result = safeOntologyUploadFilename("../../etc/passwd");
    expect(result).not.toContain("..");
    expect(result).not.toContain("/");
  });

  it("never starts with '.' or '_' even when the id does", () => {
    expect(safeOntologyUploadFilename(".hidden")).toBe("hidden.ttl");
    expect(safeOntologyUploadFilename("___onto")).toBe("onto.ttl");
  });

  it("falls back to a non-empty name when the id sanitizes to nothing", () => {
    expect(safeOntologyUploadFilename("###")).toBe("ontology.ttl");
    expect(safeOntologyUploadFilename("")).toBe("ontology.ttl");
  });

  it("caps the length for a pathologically long IRI", () => {
    const result = safeOntologyUploadFilename("a".repeat(500));
    expect(result.length).toBeLessThanOrEqual(104); // 100 + ".ttl"
  });

  it("never produces a filename the backend's path-traversal guard rejects", () => {
    const inputs = [
      "https://example.org/bird-omni-catalog/",
      "urn:coa:induced:ns1:abc123",
      "http://ex.org/onto#Fragment",
      "../../../etc/passwd",
      "..",
      ".",
      "a/b\\c\0d",
    ];
    for (const id of inputs) {
      const filename = safeOntologyUploadFilename(id);
      const decoded = decodeURIComponent(filename);
      expect(decoded).not.toMatch(/[/\\\0]/);
      expect(decoded).not.toContain("..");
      expect(decoded.startsWith(".")).toBe(false);
    }
  });
});

describe("ConnectSource — namespace ontology picker", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  async function openOntologyPicker() {
    await fillDocumentUploadStep();
    await user.click(screen.getByText("Advanced options"));
    await user.click(screen.getByText("Select a namespace ontology"));
  }

  it("lists the namespace's registered ontologies, disabling not-ready rows", async () => {
    mockListOntologies.mockResolvedValue([
      ontologyRecord({ ontologyId: "ready-1", title: "Ready Ontology" }),
      ontologyRecord({
        ontologyId: "failed-1",
        title: "Failed Ontology",
        parseStatus: "parse_error",
        embeddingCount: 0,
      }),
    ]);
    render(<ConnectSource />, { wrapper });

    await openOntologyPicker();
    await user.click(screen.getByText("Choose an ontology"));

    expect(await screen.findByText("Ready Ontology")).toBeInTheDocument();
    const failedOption = screen.getByText("Failed Ontology");
    expect(failedOption).toBeInTheDocument();
    expect(screen.getByText("⚠️ Ingest failed")).toBeInTheDocument();
  });

  it("downloads the picked ontology's Turtle and uploads it, resolving ontologyS3Uri", async () => {
    mockListOntologies.mockResolvedValue([
      ontologyRecord({ ontologyId: "ready-1", title: "Ready Ontology" }),
    ]);
    mockDownloadOntology.mockResolvedValue("@prefix ex: <http://ex.org/> .");
    mockUploadUrls.mockResolvedValue({
      uploadId: "11111111-1111-4111-8111-111111111111",
      s3Prefix: `${NS_ID}/raw/11111111-1111-4111-8111-111111111111/`,
      uploadUrls: [
        { filename: "ready-1.ttl", uploadUrl: "https://upload.example/put" },
      ],
    });
    const putSpy = vi
      .spyOn(global, "fetch")
      .mockResolvedValue({ ok: true } as Response);
    render(<ConnectSource />, { wrapper });

    await openOntologyPicker();
    await user.click(screen.getByText("Choose an ontology"));
    await user.click(await screen.findByText("Ready Ontology"));

    await waitFor(() => {
      expect(mockDownloadOntology).toHaveBeenCalledWith(
        stableApiClient,
        NS_ID,
        "ready-1",
      );
    });
    await waitFor(() => {
      expect(mockUploadUrls).toHaveBeenCalledWith({
        files: [{ filename: "ready-1.ttl", contentType: "text/plain" }],
      });
    });
    expect(await screen.findByText("Uploaded.")).toBeInTheDocument();
    expect(putSpy).toHaveBeenCalledWith(
      "https://upload.example/put",
      expect.objectContaining({ method: "PUT" }),
    );
    putSpy.mockRestore();
  });

  it("sanitizes a URI-shaped ontologyId into a safe filename, even when the title is a plain slug", async () => {
    // Regression: the Select's label is the ontology's title ("bird-omni-
    // catalog"), but its id — what actually gets uploaded — is often the full
    // IRI the upload modal asks for. Passing the id through unsanitized used
    // to produce a filename with "/" in it, rejected by the upload-url
    // endpoint's path-traversal guard.
    mockListOntologies.mockResolvedValue([
      ontologyRecord({
        ontologyId: "https://example.org/bird-omni-catalog/",
        title: "bird-omni-catalog",
      }),
    ]);
    mockDownloadOntology.mockResolvedValue("@prefix ex: <http://ex.org/> .");
    mockUploadUrls.mockResolvedValue({
      uploadId: "11111111-1111-4111-8111-111111111111",
      s3Prefix: `${NS_ID}/raw/11111111-1111-4111-8111-111111111111/`,
      uploadUrls: [
        {
          filename: "https_example.org_bird-omni-catalog.ttl",
          uploadUrl: "https://upload.example/put",
        },
      ],
    });
    const putSpy = vi
      .spyOn(global, "fetch")
      .mockResolvedValue({ ok: true } as Response);
    render(<ConnectSource />, { wrapper });

    await openOntologyPicker();
    await user.click(screen.getByText("Choose an ontology"));
    await user.click(await screen.findByText("bird-omni-catalog"));

    await waitFor(() => {
      expect(mockDownloadOntology).toHaveBeenCalledWith(
        stableApiClient,
        NS_ID,
        "https://example.org/bird-omni-catalog/",
      );
    });
    await waitFor(() => {
      expect(mockUploadUrls).toHaveBeenCalledWith({
        files: [
          {
            filename: "https_example.org_bird-omni-catalog.ttl",
            contentType: "text/plain",
          },
        ],
      });
    });
    expect(await screen.findByText("Uploaded.")).toBeInTheDocument();
    putSpy.mockRestore();
  });

  it("surfaces a download failure instead of silently guiding with no ontology", async () => {
    mockListOntologies.mockResolvedValue([
      ontologyRecord({ ontologyId: "ready-1", title: "Ready Ontology" }),
    ]);
    mockDownloadOntology.mockRejectedValue(new Error("download exploded"));
    render(<ConnectSource />, { wrapper });

    await openOntologyPicker();
    await user.click(screen.getByText("Choose an ontology"));
    await user.click(await screen.findByText("Ready Ontology"));

    expect(await screen.findByText("download exploded")).toBeInTheDocument();
  });

  it("surfaces a listOntologies failure", async () => {
    mockListOntologies.mockRejectedValue(new Error("registry unreachable"));
    render(<ConnectSource />, { wrapper });

    await openOntologyPicker();

    expect(await screen.findByText("registry unreachable")).toBeInTheDocument();
  });

  it("surfaces an upload PUT failure rather than silently guiding with no ontology", async () => {
    mockListOntologies.mockResolvedValue([
      ontologyRecord({ ontologyId: "ready-1", title: "Ready Ontology" }),
    ]);
    mockDownloadOntology.mockResolvedValue("@prefix ex: <http://ex.org/> .");
    mockUploadUrls.mockResolvedValue({
      uploadId: "11111111-1111-4111-8111-111111111111",
      s3Prefix: `${NS_ID}/raw/11111111-1111-4111-8111-111111111111/`,
      uploadUrls: [
        { filename: "ready-1.ttl", uploadUrl: "https://upload.example/put" },
      ],
    });
    const putSpy = vi.spyOn(global, "fetch").mockResolvedValue({
      ok: false,
      status: 403,
      statusText: "Forbidden",
    } as Response);
    render(<ConnectSource />, { wrapper });

    await openOntologyPicker();
    await user.click(screen.getByText("Choose an ontology"));
    await user.click(await screen.findByText("Ready Ontology"));

    expect(await screen.findByText("403 Forbidden")).toBeInTheDocument();
    putSpy.mockRestore();
  });

  it("clears the resolved ontology and upload state when switching back to None", async () => {
    mockListOntologies.mockResolvedValue([
      ontologyRecord({ ontologyId: "ready-1", title: "Ready Ontology" }),
    ]);
    mockDownloadOntology.mockResolvedValue("@prefix ex: <http://ex.org/> .");
    mockUploadUrls.mockResolvedValue({
      uploadId: "11111111-1111-4111-8111-111111111111",
      s3Prefix: `${NS_ID}/raw/11111111-1111-4111-8111-111111111111/`,
      uploadUrls: [
        { filename: "ready-1.ttl", uploadUrl: "https://upload.example/put" },
      ],
    });
    const putSpy = vi
      .spyOn(global, "fetch")
      .mockResolvedValue({ ok: true } as Response);
    render(<ConnectSource />, { wrapper });

    await openOntologyPicker();
    await user.click(screen.getByText("Choose an ontology"));
    await user.click(await screen.findByText("Ready Ontology"));
    expect(await screen.findByText("Uploaded.")).toBeInTheDocument();

    await user.click(screen.getByText("None"));

    expect(screen.queryByText("Uploaded.")).not.toBeInTheDocument();
    expect(screen.queryByText("Namespace ontology")).not.toBeInTheDocument();
    putSpy.mockRestore();
  });

  it("fetches the namespace's ontologies only once across repeated opens", async () => {
    mockListOntologies.mockResolvedValue([
      ontologyRecord({ ontologyId: "ready-1", title: "Ready Ontology" }),
    ]);
    render(<ConnectSource />, { wrapper });

    await openOntologyPicker();
    await screen.findByText("Namespace ontology");
    await user.click(screen.getByText("None"));
    await user.click(screen.getByText("Select a namespace ontology"));
    await screen.findByText("Namespace ontology");

    expect(mockListOntologies).toHaveBeenCalledTimes(1);
  });
});

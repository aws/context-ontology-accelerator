// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import type { RuntimeContext } from "@components/RuntimeContext";
import { McpPage } from "./McpPage";
import { LocaleProvider } from "../i18n/LocaleProvider";

// McpPage reads the active namespace via useCurrentNamespace (router + data
// hooks under the hood). Mock it so the page can render without a full
// NamespaceProvider/router tree.
const POPULATED_NS = {
  current: { namespaceId: "ns-123", name: "Sales" },
  namespaceId: "ns-123",
  namespaces: [],
  setNamespace: vi.fn(),
  isLoading: false,
};
const EMPTY_NS = {
  current: undefined,
  namespaceId: "",
  namespaces: [],
  setNamespace: vi.fn(),
  isLoading: false,
};
let mockNamespace: typeof POPULATED_NS | typeof EMPTY_NS = POPULATED_NS;
vi.mock("@components", async (orig) => {
  const actual = await orig<typeof import("@components")>();
  return { ...actual, useCurrentNamespace: () => mockNamespace };
});

const arn =
  "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/coa-mcp-abc123";

// BundleChecksum fetches the .sha256 sidecar on mount. Stub fetch so it
// resolves a known digest (and restore it after) — happy-dom has no network.
const SHA_FIXTURE =
  "ef7e2654d33c6c7475dccdcad20b4f1dc87157af555a80291da047a28ccc8b6e";
beforeEach(() => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({
      ok: true,
      text: async () => `${SHA_FIXTURE}  coa-mcp-proxy-src.zip\n`,
    })),
  );
});
afterEach(() => {
  window.localStorage.removeItem("scl.locale");
  vi.unstubAllGlobals();
});

const baseCtx: RuntimeContext = {
  region: "us-east-1",
  authority: "https://issuer.example.com",
  clientId: "client-abc",
  oidcConfig: {
    authority: "https://issuer.example.com",
    clientId: "client-abc",
  },
};

/** The generated config's autoApprove list, narrowed from the parsed JSON (empty when absent or malformed). */
function autoApproveOf(parsed: unknown): string[] {
  const field = (value: unknown, key: string): unknown =>
    typeof value === "object" && value !== null && key in value
      ? Object.entries(value).find(([k]) => k === key)?.[1]
      : undefined;
  const list = field(field(field(parsed, "mcpServers"), "coa"), "autoApprove");
  return Array.isArray(list)
    ? list.filter((item): item is string => typeof item === "string")
    : [];
}

const SERVER_PY = join(__dirname, "../../../mcp-server/src/coa_mcp/server.py");

/** The metric tools server.py lists in METRIC_<group>_TOOLS. */
function metricTools(src: string, group: "READ" | "WRITE"): string[] {
  const block = src.match(
    new RegExp(`^METRIC_${group}_TOOLS = \\(([\\s\\S]*?)\\n\\)`, "m"),
  );
  if (!block) throw new Error(`METRIC_${group}_TOOLS not found in server.py`);
  return [...block[1].matchAll(/^\s*(\w+),/gm)].map((m) => m[1]);
}

/** The tools packages/mcp-server can register: its @mcp.tool() functions and both metric tool lists, sorted. */
function serverTools(): string[] {
  const src = readFileSync(SERVER_PY, "utf8");
  const decorated = [
    ...src.matchAll(/^@mcp\.tool\([^\n]*\)\n(?:async )?def (\w+)/gm),
  ].map((m) => m[1]);
  return [
    ...decorated,
    ...metricTools(src, "READ"),
    ...metricTools(src, "WRITE"),
  ].sort();
}

/** The tools that change a namespace: registered only with mcp_metric_write_tools, never auto-approved. */
const WRITE_TOOLS = [
  "create_metric",
  "update_metric",
  "import_metric_model",
  "delete_metric",
  "delete_segment",
];

function renderPage(ctx: RuntimeContext | undefined) {
  return render(
    <RuntimeConfigContext.Provider value={ctx}>
      <McpPage />
    </RuntimeConfigContext.Provider>,
  );
}

describe("McpPage", () => {
  describe("when mcpRuntimeArn is configured", () => {
    const ctx: RuntimeContext = {
      ...baseCtx,
      mcpRuntimeArn: arn,
    };

    it("renders the AgentCore endpoint URL built from the ARN + region", () => {
      renderPage(ctx);
      expect(
        screen.getByText(
          `https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/${encodeURIComponent(arn)}/invocations?qualifier=DEFAULT`,
        ),
      ).toBeInTheDocument();
    });

    it("lists every MCP tool the server registers, and no other", () => {
      renderPage(ctx);
      const tools = serverTools();
      expect(
        screen.getByText(`Available tools (${tools.length})`),
      ).toBeInTheDocument();
      for (const tool of tools)
        expect(screen.getAllByText(tool).length).toBeGreaterThanOrEqual(1);
    });

    it("labels exactly the server's opt-in write tools as opt-in", () => {
      expect(
        metricTools(readFileSync(SERVER_PY, "utf8"), "WRITE").sort(),
      ).toEqual([...WRITE_TOOLS].sort());
      renderPage(ctx);
      for (const tool of serverTools()) {
        const row = screen
          .getAllByText(tool)
          .map((cell) => cell.closest("tr"))
          .find((tr): tr is HTMLTableRowElement => tr !== null);
        expect(row).toBeDefined();
        const label = WRITE_TOOLS.includes(tool)
          ? "Opt-in: only with mcp_metric_write_tools"
          : "Always";
        expect(row?.textContent).toContain(label);
      }
    });

    it("never auto-approves a tool that writes", () => {
      const { container } = renderPage(ctx);
      const config = Array.from(container.querySelectorAll("pre, code"))
        .map((node) => node.textContent ?? "")
        .find((text) => text.includes("autoApprove"));
      expect(config).toBeDefined();
      const autoApprove = autoApproveOf(JSON.parse(config ?? "{}"));
      expect(autoApprove).toContain("compile_metrics");
      expect(autoApprove).toContain("get_metric");
      expect(autoApprove).toContain("list_namespaces");
      for (const write of WRITE_TOOLS) expect(autoApprove).not.toContain(write);
      expect([...autoApprove, ...WRITE_TOOLS].sort()).toEqual(serverTools());
    });

    it("leads with 'Add the MCP server' as the primary action in do-order", () => {
      renderPage(ctx);
      expect(
        screen.getByText("2. Add the MCP server to your client"),
      ).toBeInTheDocument();
      expect(screen.getByText("1. Before you start")).toBeInTheDocument();
      expect(screen.getByText("3. Verify it works")).toBeInTheDocument();
    });

    it("renders a per-client tab set (Kiro / Claude Code / Claude Desktop / Cursor)", () => {
      renderPage(ctx);
      for (const client of [
        "Kiro",
        "Claude Code",
        "Claude Desktop",
        "Cursor",
      ]) {
        expect(screen.getAllByText(client).length).toBeGreaterThanOrEqual(1);
      }
    });

    it("surfaces the active namespace id in the verify step", () => {
      renderPage(ctx);
      // The switcher is hidden on narrow screens, so the id must appear here
      // (it shows in the namespace label and the copy-paste verify prompt).
      expect(screen.getAllByText(/ns-123/).length).toBeGreaterThanOrEqual(1);
    });

    it("shows a no-namespace placeholder when none exists yet", () => {
      mockNamespace = EMPTY_NS;
      try {
        renderPage(ctx);
        // No blank copy box — a helpful empty state instead.
        expect(screen.getByText(/No namespace yet/)).toBeInTheDocument();
        // The verify prompt degrades to the open-a-namespace-first guidance.
        expect(screen.getByText(/Open a namespace first/)).toBeInTheDocument();
      } finally {
        mockNamespace = POPULATED_NS;
      }
    });

    it("describes the PKCE browser-login auth (not a shared account)", () => {
      renderPage(ctx);
      expect(screen.getByText(/Cognito PKCE/)).toBeInTheDocument();
      expect(
        screen.getAllByText(/not a shared account/).length,
      ).toBeGreaterThanOrEqual(1);
    });

    it("does not plant an AWS_PROFILE placeholder that breaks default creds", () => {
      renderPage(ctx);
      expect(screen.queryByText(/your-aws-profile/)).toBeNull();
      expect(screen.queryByText(/your-profile/)).toBeNull();
    });

    it("renders the troubleshooting section", () => {
      renderPage(ctx);
      expect(screen.getByText("Troubleshooting")).toBeInTheDocument();
    });

    it("offers a raw-source download bundle (no repo access needed)", () => {
      renderPage(ctx);
      const link = screen
        .getByText("Download proxy source (.zip)")
        .closest("a");
      expect(link).not.toBeNull();
      expect(link).toHaveAttribute("href", "/downloads/coa-mcp-proxy-src.zip");
      // Raw source, not a prebuilt binary — the auditability point.
      expect(screen.getByText(/TypeScript/).textContent).toMatch(/source/i);
    });

    it("tells users to build the bundle with its build script, not npx tsc", () => {
      renderPage(ctx);
      // `npx tsc` after a failed install downloads an unrelated npm package
      // named `tsc`; `npm run build` uses the bundled TypeScript or fails.
      expect(
        screen.getByText("cd coa-mcp-proxy && npm install && npm run build"),
      ).toBeInTheDocument();
      expect(screen.queryByText(/npx tsc/)).toBeNull();
    });

    it("says what the checksum covers and how to build from a repo checkout", () => {
      renderPage(ctx);
      // The zip pins only the direct dependencies; npm install resolves the
      // rest, and the .sha256 comes from the same site as the zip.
      expect(
        screen.getByText(/not the packages those dependencies pull in/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/does not prove who published it/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          "pnpm install && pnpm --dir packages/mcp-proxy run build",
        ),
      ).toBeInTheDocument();
    });

    it("surfaces the bundle SHA-256 so the download can be verified", async () => {
      renderPage(ctx);
      // Fetched from the .sha256 sidecar (stubbed), shown for sha256sum -c.
      expect(await screen.findByText(SHA_FIXTURE)).toBeInTheDocument();
      expect(
        screen.getByText(/SHA-256 \(verify your download\)/),
      ).toBeInTheDocument();
    });

    it("hides the checksum when the sidecar falls back to the SPA index.html", async () => {
      // A missing static file is served as index.html with HTTP 200 (not 404),
      // so ok=true must not be trusted: a non-hex body degrades to hidden
      // rather than rendering "<!DOCTYPE" as the checksum.
      vi.stubGlobal(
        "fetch",
        vi.fn(async () => ({
          ok: true,
          text: async () =>
            '<!DOCTYPE html>\n<html lang="en"><head></head></html>',
        })),
      );
      renderPage(ctx);
      await Promise.resolve();
      expect(
        screen.queryByText(/SHA-256 \(verify your download\)/),
      ).not.toBeInTheDocument();
      expect(screen.queryByText(/DOCTYPE/)).not.toBeInTheDocument();
    });
  });

  describe("when mcpRuntimeArn is absent", () => {
    it("shows the not-configured guidance instead of a broken endpoint", () => {
      renderPage(baseCtx);
      expect(
        screen.getByText(/MCP endpoint not configured/i),
      ).toBeInTheDocument();
    });

    it("shows not-configured when the region is malformed (endpoint build fails)", () => {
      renderPage({
        ...baseCtx,
        region: "not a region",
        mcpRuntimeArn: arn,
      });
      expect(
        screen.getByText(/MCP endpoint not configured/i),
      ).toBeInTheDocument();
    });
  });
});

describe("MCP metric terminology", () => {
  it("has no governed metric wording in its rendered text or accessible labels", () => {
    const { container } = renderPage({
      ...baseCtx,
      mcpRuntimeArn: arn,
    });
    expect(container).not.toHaveTextContent(/governed/i);
    for (const element of container.querySelectorAll("[aria-label]")) {
      expect(element.getAttribute("aria-label")).not.toMatch(/governed/i);
    }
    for (const text of [
      "List metric definitions in the namespace.",
      "Create a metric definition in the namespace.",
      "Show the SQL or SPARQL a metric call would run, without running it.",
      "A working setup returns a list of metrics for the namespace you chose.",
    ])
      expect(screen.getByText(text)).toBeInTheDocument();
  });

  it("translates the metric descriptions and verification advice into Japanese", async () => {
    window.localStorage.setItem("scl.locale", "ja");
    render(
      <LocaleProvider>
        <RuntimeConfigContext.Provider
          value={{ ...baseCtx, mcpRuntimeArn: arn }}
        >
          <McpPage />
        </RuntimeConfigContext.Provider>
      </LocaleProvider>,
    );
    for (const text of [
      "名前空間内のメトリクス定義を一覧表示します。",
      "名前空間にメトリクス定義を作成します。",
      "メトリクス呼び出しが実行する SQL または SPARQL を、実行せずに表示します。",
      "設定が正しく動作すると、選択した名前空間のメトリクス一覧が返されます。",
    ])
      expect(await screen.findByText(text)).toBeInTheDocument();
  });
});

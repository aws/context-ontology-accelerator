// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, {
  createContext,
  PropsWithChildren,
  useContext,
  useMemo,
} from "react";
import { RuntimeConfigContext } from "../RuntimeContext";
import { OIDCProvider } from "@auth";
import { exactJsonParse, exactJsonStringify } from "../../utils/exact-json";
import { isRecord } from "@utils/type-guards";

export interface ApiClient {
  get: <T>(path: string) => Promise<T>;
  post: <T>(path: string, body: unknown) => Promise<T>;
  put: <T>(path: string, body: unknown) => Promise<T>;
  del: <T>(path: string) => Promise<T>;
  /** Fetch a non-JSON `text/*` response body as a raw string (e.g. an
   *  ontology exported as `text/turtle` from `/download`). Optional so the
   *  many JSON-only mock clients in tests stay valid. */
  getText?: (path: string) => Promise<string>;
}

/** Structured API error with status code and optional server-provided details. */
/** An item an import would not store, as a refusal lists it. */
export interface ApiLoss {
  object: string;
  path: string;
  reason: string;
  message: string;
}

export class ApiError extends Error {
  /** The well-formed losses the body lists (see `lossesOf`); [] when it lists
   *  none. A bare list given as the body is read as the losses themselves, so
   *  a caller can still pass just the losses. */
  public readonly losses: ApiLoss[];

  constructor(
    public readonly status: number,
    public readonly code: string,
    message: string,
    /** Parsed JSON error body, when the response had one. Lets callers read
     *  structured fields such as a 409's `detail.breakingMetrics`. */
    public readonly body?: unknown,
  ) {
    super(message);
    this.name = "ApiError";
    this.losses = lossesOf(Array.isArray(body) ? { losses: body } : body);
  }
}

/** `value[key]` when `value` is an object holding a string there. */
function stringField(value: unknown, key: string): string | undefined {
  if (!value || typeof value !== "object" || !(key in value)) return undefined;
  const field: unknown = Reflect.get(value, key);
  return typeof field === "string" ? field : undefined;
}

/**
 * `code` / `message` from a parsed JSON error body. Top-level fields win; else
 * they come from FastAPI's HTTPException `detail` (e.g. ontology-engine), which
 * is `"<message>"` or `{"message": ..., "code"?: ...}`.
 */
function errorFields(parsed: unknown): { code?: string; message?: string } {
  const detail: unknown =
    parsed && typeof parsed === "object" && "detail" in parsed
      ? Reflect.get(parsed, "detail")
      : undefined;
  return {
    code: stringField(parsed, "code") ?? stringField(detail, "code"),
    message:
      stringField(parsed, "message") ??
      (typeof detail === "string" ? detail : stringField(detail, "message")),
  };
}

function isLoss(value: unknown): value is ApiLoss {
  return (
    isRecord(value) &&
    ["object", "path", "reason", "message"].every(
      (k) => typeof value[k] === "string",
    )
  );
}

/** The well-formed losses a refusal or an import report lists; [] when it lists none. */
export function lossesOf(parsed: unknown): ApiLoss[] {
  const listed = isRecord(parsed) ? parsed.losses : undefined;
  return Array.isArray(listed) ? listed.filter(isLoss) : [];
}

const ApiClientContext = createContext<ApiClient | undefined>(undefined);

export const useApiClient = (): ApiClient => {
  const ctx = useContext(ApiClientContext);
  if (!ctx)
    throw new Error("useApiClient must be used within ApiClientProvider");
  return ctx;
};

export const ApiClientProvider: React.FC<PropsWithChildren> = ({
  children,
}) => {
  const runtimeContext = useContext(RuntimeConfigContext);

  const client = useMemo<ApiClient | undefined>(() => {
    if (!runtimeContext?.apiEndpoint || !runtimeContext?.oidcConfig)
      return undefined;
    const baseUrl = runtimeContext.apiEndpoint.replace(/\/$/, "");
    const provider = OIDCProvider.build(runtimeContext.oidcConfig);
    const request = async <T,>(
      method: string,
      path: string,
      body?: unknown,
    ): Promise<T> => {
      const token = await provider.getIdToken();
      const headers: Record<string, string> = {
        Authorization: `Bearer ${token}`,
      };
      if (body) {
        headers["Content-Type"] = "application/json";
      }
      const res = await fetch(`${baseUrl}${path}`, {
        method,
        headers,
        body: body ? exactJsonStringify(body) : undefined,
      });
      if (!res.ok) {
        const text = await res.text().catch(() => "");
        const rawFallback = `API ${method} ${path} failed (${res.status}): ${text}`;
        // Undefined until the body supplies them, so the 403 default below
        // applies when the server said nothing.
        let code: string | undefined;
        let message: string | undefined;
        let errorBody: unknown;

        try {
          const parsed = JSON.parse(text);
          // `ApiError` reads the listed losses from this body.
          errorBody = parsed;
          // Smithy-modeled errors carry `message`; a FastAPI `HTTPException`
          // uses `detail` instead, and most ontology-engine 4xx responses are
          // the latter. Reading only `message` left those falling through to
          // the raw fallback, so a caller that surfaced `error.message` showed
          // the user `API POST … failed (409): {"detail":"…"}` with the real
          // sentence buried in JSON. An object `detail` contributes only its
          // string `message` and `code` (see `errorFields`); a `detail` with no
          // string message (such as FastAPI's validation list) keeps the
          // fallback rather than rendering "[object Object]".
          const fields = errorFields(parsed);
          code = fields.code;
          message = fields.message;
          // Fold string entries of a structured `errors` array (e.g. OSI
          // import parse errors) into the message.
          if (Array.isArray(parsed.errors)) {
            const details = parsed.errors.filter(
              (e: unknown): e is string => typeof e === "string",
            );
            if (details.length > 0) {
              message = `${message ?? rawFallback}: ${details.join("; ")}`;
            }
          }
        } catch {
          // not JSON, use defaults
        }

        if (res.status === 403) {
          throw new ApiError(
            403,
            code ?? "FORBIDDEN",
            message ?? "You are not authorized to perform this action.",
            errorBody,
          );
        }

        throw new ApiError(
          res.status,
          code ?? "UNKNOWN_ERROR",
          message ?? rawFallback,
          errorBody,
        );
      }
      if (res.status === 204 || res.headers.get("content-length") === "0") {
        return undefined as T;
      }
      // Numbers beyond a double's precision keep their digits (as strings).
      const text = await res.text();
      return exactJsonParse(text) as T;
    };

    return {
      get: <T,>(path: string) => request<T>("GET", path),
      post: <T,>(path: string, body: unknown) => request<T>("POST", path, body),
      put: <T,>(path: string, body: unknown) => request<T>("PUT", path, body),
      del: <T,>(path: string) => request<T>("DELETE", path),
      getText: async (path: string): Promise<string> => {
        const token = await provider.getIdToken();
        const res = await fetch(`${baseUrl}${path}`, {
          method: "GET",
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!res.ok) {
          const text = await res.text().catch(() => "");
          let code = "UNKNOWN_ERROR";
          let message = `API GET ${path} failed (${res.status}): ${text}`;
          let errorBody: unknown;
          try {
            const parsed = JSON.parse(text);
            errorBody = parsed;
            // Same two envelopes as `request`; see the comment there.
            const fields = errorFields(parsed);
            code = fields.code ?? code;
            message = fields.message ?? message;
          } catch {
            // not JSON, use defaults
          }
          throw new ApiError(res.status, code, message, errorBody);
        }
        return res.text();
      },
    };
  }, [runtimeContext]);

  return (
    <ApiClientContext.Provider value={client}>
      {children}
    </ApiClientContext.Provider>
  );
};

/** Supplies a given client, e.g. the Evaluate panel's mock API in tests and demo rehearsal. */
export const StaticApiClientProvider: React.FC<
  PropsWithChildren<{ client: ApiClient }>
> = ({ client, children }) => (
  <ApiClientContext.Provider value={client}>
    {children}
  </ApiClientContext.Provider>
);

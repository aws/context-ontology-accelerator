# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""DEV-ONLY local API for the COA web-app demo. Not for deployment.

The metric-service Lambda handlers are served over HTTP on a loopback address so the web app's dev server
can call them, with no cloud:

- main's metric graph and the governed store are one in-memory RDFLib dataset (E3), not Neptune;
- a demo catalog (governed-model documents, ``legacy.import_namespace`` form) is imported at start;
- EvaluateMetrics graph calls use the demo-only graph seam (``api.graph_source``) on a local RDFLib dataset;
- SQL calls have no engine here and are refused typed (``engine_error``) by the tier1 seam;
- the console's graph metric create: ImportMetrics, with dryRun and then without it, go to the deployed
  handlers, and ``GET /namespaces/{ns}/sources`` lists the sources the local registry holds, in the ListSources shape;
- CORS allows only the web app's origin, with the headers its generated Smithy client sends;
- this server's own requests read unrestricted (there is no grant table locally): this process routes
  ``metric_grant.for_caller`` through the server, so the deployed code carries no dev branch.

Run, from the repository root::

    python packages/metric-service/scripts/local_api.py --demo-folder <prototype demo/> \\
        [--extra-demo NS=<folder>]... [--port 8787]
"""

from __future__ import annotations

import argparse
import contextvars
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from coa_metrics import demo_catalog, metric_grant
from coa_metrics.api import graph_source, metric_api_handler
from coa_metrics.demo_catalog import LocalSources, LocalSparql, discovery, install, load_demo_catalog

DEFAULT_PORT = 8787
DEFAULT_ORIGIN = "http://localhost:5173"
DEFAULT_NAMESPACE = "7c6f0e5a-0000-4000-8000-000000000001"
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_NS = r"/namespaces/(?P<namespaceId>[^/]+)"
_ROUTES = (
    (re.compile(rf"^{_NS}/evaluate-metrics$"), "/namespaces/{namespaceId}/evaluate-metrics"),
    (re.compile(rf"^{_NS}/evaluate-metrics/compile$"), "/namespaces/{namespaceId}/evaluate-metrics/compile"),
    (re.compile(rf"^{_NS}/metrics/validate$"), "/namespaces/{namespaceId}/metrics/validate"),
    (re.compile(rf"^{_NS}/metrics/(?P<name>[^/]+)$"), "/namespaces/{namespaceId}/metrics/{name}"),
    (re.compile(rf"^{_NS}/metrics$"), "/namespaces/{namespaceId}/metrics"),
    (re.compile(rf"^{_NS}/segments/(?P<segmentId>[^/]+)$"), "/namespaces/{namespaceId}/segments/{segmentId}"),
    (re.compile(rf"^{_NS}/segments$"), "/namespaces/{namespaceId}/segments"),
    (re.compile(rf"^{_NS}/import-metrics$"), "/namespaces/{namespaceId}/import-metrics"),
    (re.compile(rf"^{_NS}/export-metrics$"), "/namespaces/{namespaceId}/export-metrics"),
)
_SOURCES = re.compile(rf"^{_NS}/sources$")
_CORS_HEADERS = "Content-Type, Authorization, x-amz-user-agent, amz-sdk-invocation-id, amz-sdk-request"
_DISCOVERY = re.compile(rf"^{_NS}/evaluate-metrics/catalog$")


_SERVING = contextvars.ContextVar("local_api_serving", default=False)
_grant_saved: dict[str, Any] = {}


def _local_for_caller(event: dict[str, Any], namespace: str, surface: str) -> metric_grant.MetricGrant:
    """Unrestricted for this server's own requests (there is no grant table locally); the real rule otherwise."""
    if _SERVING.get():
        return metric_grant.MetricGrant(surface=surface, namespace=namespace, allowed=None, strict=True)
    return _grant_saved["for_caller"](event, namespace, surface)


def install_unrestricted_grant() -> None:
    """Route ``metric_grant.for_caller`` through this server in this process only; the deployed code is unchanged."""
    _grant_saved.setdefault("for_caller", metric_grant.for_caller)
    metric_grant.for_caller = _local_for_caller  # type: ignore[assignment]


def uninstall() -> None:
    """Restore what ``build_server`` installed: the local stand-ins and the grant."""
    demo_catalog.uninstall()
    if "for_caller" in _grant_saved:
        metric_grant.for_caller = _grant_saved.pop("for_caller")  # type: ignore[assignment]


def proxy_event(method: str, target: str, body: str | None) -> dict[str, Any] | None:
    """The API Gateway proxy event for one request, or None when no metric route matches."""
    parts = urlsplit(target)
    for pattern, resource in _ROUTES:
        match = pattern.match(parts.path)
        if match is not None:
            query = {k: v[0] for k, v in parse_qs(parts.query).items()} or None
            return {
                "httpMethod": method,
                "resource": resource,
                "path": parts.path,
                "pathParameters": match.groupdict(),
                "queryStringParameters": query,
                "body": body,
                "requestContext": {
                    "authorizer": {"principalId": "local-demo", "userId": "local-demo", "sub": "local-demo"}
                },
            }
    return None


class _Handler(BaseHTTPRequestHandler):
    server: _LocalServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  (the base class names it format)
        return

    def _cors(self) -> dict[str, str]:
        return {
            "Access-Control-Allow-Origin": self.server.origin,
            "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": _CORS_HEADERS,
        }

    def _send(self, status: int, body: object, headers: dict[str, str] | None = None) -> None:
        text = body if isinstance(body, str) else json.dumps(body)
        self.send_response(status)
        for key, value in {"Content-Type": "application/json", **(headers or {}), **self._cors()}.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(text.encode())

    def _foreign(self) -> bool:
        """A cross-site Origin, or a Host that is not a loopback name (DNS rebinding): refused."""
        origin = self.headers.get("Origin")
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        return (origin is not None and origin != self.server.origin) or host not in _LOOPBACK

    def _refuse_foreign(self) -> bool:
        if self._foreign():
            self._send(403, {"message": "the local API serves only its configured origin on a loopback host"})
            return True
        return False

    def do_OPTIONS(self) -> None:  # noqa: N802  (http.server's handler naming)
        if self._refuse_foreign():
            return
        self.send_response(204)
        for key, value in self._cors().items():
            self.send_header(key, value)
        self.end_headers()

    def _dispatch(self, method: str) -> None:
        if self._refuse_foreign():
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else None
        found = _DISCOVERY.match(urlsplit(self.path).path)
        if found is not None and method == "GET":
            self._send(200, discovery(found["namespaceId"]))
            return
        listing = _SOURCES.match(urlsplit(self.path).path)
        if listing is not None and method == "GET":
            source_type = parse_qs(urlsplit(self.path).query).get("sourceType", [None])[0]
            self._send(200, self.server.sources.listed(listing["namespaceId"], source_type))
            return
        event = proxy_event(method, self.path, body)
        if event is None:
            self._send(404, {"message": f"no local route for {method} {urlsplit(self.path).path}"})
            return
        token = _SERVING.set(True)
        try:
            response = metric_api_handler.handler(event, None)
        finally:
            _SERVING.reset(token)
        self._send(response["statusCode"], response.get("body") or "", response.get("headers"))

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")


class _LocalServer(ThreadingHTTPServer):
    origin: str
    sources: LocalSources


def build_server(
    *,
    port: int = DEFAULT_PORT,
    origin: str = DEFAULT_ORIGIN,
    namespace: str = DEFAULT_NAMESPACE,
    demo_manifest: Path | None = None,
    demo_catalog: Path | None = None,
    demos: dict[str, Path] | None = None,
    host: str = "127.0.0.1",
) -> _LocalServer:
    """A loopback-only server with the local stand-ins installed and each demo catalog loaded.

    ``demos`` maps each demo namespace to its catalog; ``namespace``/``demo_catalog`` is the one-demo form.
    """
    if host not in _LOOPBACK:
        raise ValueError(f"the local API binds loopback only, not {host!r}")
    demo = {graph_source.DEMO_ENV: str(demo_manifest), graph_source.DEMO_FLAG: "1"} if demo_manifest else {}
    env = {"ALLOWED_ORIGIN": origin, **demo}
    catalogs = dict(demos or {}) or ({namespace: demo_catalog} if demo_catalog is not None else {})
    store, sources = LocalSparql(), LocalSources(frozenset(catalogs) or frozenset({namespace}))
    try:
        install(store, sources, env)
        install_unrestricted_grant()
        for served, catalog in catalogs.items():
            load_demo_catalog(served, catalog, sources)
        httpd = _LocalServer((host, port), _Handler)
    except BaseException:
        uninstall()
        raise
    httpd.origin = origin
    httpd.sources = sources
    return httpd


def _demo_inputs(folders: dict[str, Path], scratch: Path) -> tuple[Path, dict[str, Path]]:
    """One manifest over the prototype's demo folder layout (prototype/ files plus demo_catalog.json), per namespace."""
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    manifest = scratch / "local-api-demo-manifest.json"
    entries = {
        ns: {k: str((_prototype_dir(folder) / v).resolve()) for k, v in files.items()} for ns, folder in folders.items()
    }
    manifest.write_text(json.dumps({"namespaces": entries}))
    return manifest, {ns: folder / "demo_catalog.json" for ns, folder in folders.items()}


def _prototype_dir(folder: Path) -> Path:
    """The graph prototype's layout keeps the prototype files in prototype/; the repo fixtures keep them flat."""
    nested = folder / "prototype"
    return nested if nested.is_dir() else folder


def _extra_demo(text: str) -> tuple[str, Path]:
    namespace, sep, folder = text.partition("=")
    if not sep or not namespace or not folder:
        raise argparse.ArgumentTypeError(f"expected NAMESPACE=FOLDER, not {text!r}")
    return namespace, Path(folder)


def main(argv: list[str] | None = None) -> int:
    """Serve until interrupted."""
    parser = argparse.ArgumentParser(description="DEV-ONLY local metric-service API for the web-app demo")
    parser.add_argument("--demo-folder", type=Path, required=True)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--origin", default=DEFAULT_ORIGIN)
    parser.add_argument("--namespace", default=DEFAULT_NAMESPACE)
    parser.add_argument("--scratch", type=Path, default=Path(os.environ.get("TMPDIR", "/tmp")))
    parser.add_argument("--extra-demo", type=_extra_demo, action="append", default=[], metavar="NAMESPACE=FOLDER")
    args = parser.parse_args(argv)
    named = [args.namespace] + [ns for ns, _ in args.extra_demo]
    if len(set(named)) != len(named):
        parser.error(
            f"each demo namespace takes one folder; {sorted(n for n in set(named) if named.count(n) > 1)} repeat"
        )
    folders = {args.namespace: args.demo_folder, **dict(args.extra_demo)}
    manifest, catalogs = _demo_inputs(folders, args.scratch)
    httpd = build_server(port=args.port, origin=args.origin, demo_manifest=manifest, demos=catalogs)
    print(f"local API on http://127.0.0.1:{httpd.server_address[1]} namespaces {sorted(folders)}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        uninstall()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

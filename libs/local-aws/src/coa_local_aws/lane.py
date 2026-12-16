# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local AWS lane: hermetic credentials, a loopback-only emulator endpoint and the no-egress guard.

Loaded by ``coa_local_aws.pytest_entry`` when ``COA_AWS_TARGET=local``. Code under test reaches the emulator
through botocore's own ``AWS_ENDPOINT_URL`` setting, so no product code is patched. Set ``COA_AWS_ENDPOINT_URL``
to a loopback URL to use another emulator (DynamoDB Local, MiniStack) instead of the built-in moto server.
"""

from __future__ import annotations

import os
import threading
import warnings
from collections.abc import Callable, Mapping, MutableMapping
from urllib.parse import urlsplit

import pytest
from moto.moto_server.werkzeug_app import DomainDispatcherApplication, create_backend_app
from werkzeug.serving import BaseWSGIServer, make_server

from coa_local_aws.guard import block_external_network, is_local_host

ENDPOINT_ENV = "COA_AWS_ENDPOINT_URL"
SKIP_BUDGET_ENV = "COA_LANE_MAX_SKIPS"
REGION = "us-east-1"
FAKE_SECRET = "coa-local-aws-fake"

# Every variable that could point botocore at real credentials or a non-local endpoint.
_AMBIENT = (
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_ROLE_ARN",
    "AWS_ROLE_SESSION_NAME",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
    "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS",
    "AWS_CA_BUNDLE",
    "AWS_SECURITY_TOKEN",
    "AWS_CREDENTIAL_EXPIRATION",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
LOOPBACK_NO_PROXY = "127.0.0.1,localhost,::1"


class LocalAwsError(RuntimeError):
    """The local lane could not be set up safely."""


def hermetic_env(endpoint: str) -> dict[str, str]:
    """Fake credentials, a fixed region and ``endpoint`` as the only AWS endpoint; config files point at devnull."""
    return {
        "AWS_ACCESS_KEY_ID": "coa-local-aws-fake-key",
        "AWS_SECRET_ACCESS_KEY": FAKE_SECRET,
        "AWS_SESSION_TOKEN": FAKE_SECRET,
        "AWS_REGION": REGION,
        "AWS_DEFAULT_REGION": REGION,
        "AWS_CONFIG_FILE": os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_ENDPOINT_URL": endpoint,
        "NO_PROXY": LOOPBACK_NO_PROXY,
        "no_proxy": LOOPBACK_NO_PROXY,
    }


def apply_env(env: dict[str, str], environ: MutableMapping[str, str]) -> Callable[[], None]:
    """Drop ambient credential sources, proxies and per-service endpoint overrides, then set ``env``.

    Returns a function that puts every changed variable back as it was.
    """
    names = {*_AMBIENT, *env, *(key for key in environ if key.startswith("AWS_ENDPOINT_URL_"))}
    saved = {name: environ.get(name) for name in names}
    for name in names - env.keys():
        environ.pop(name, None)
    environ.update(env)

    def restore() -> None:
        for name, value in saved.items():
            if value is None:
                environ.pop(name, None)
            else:
                environ[name] = value

    return restore


def skip_budget_error(skipped: int, environ: Mapping[str, str]) -> str | None:
    """Why a lane run that skipped ``skipped`` integ tests must fail, or None within ``COA_LANE_MAX_SKIPS``.

    A lane-ready module that cannot reach its emulator resources skips instead of failing, so without a budget a
    broken lane run could pass while exercising nothing.
    """
    budget = environ.get(SKIP_BUDGET_ENV, "").strip()
    if not budget:
        return None
    if not budget.isdigit():
        raise pytest.UsageError(f"{SKIP_BUDGET_ENV} must be a whole number, got {budget!r}")
    if skipped <= int(budget):
        return None
    return f"{skipped} integ tests skipped, more than {SKIP_BUDGET_ENV}={budget}: a lane-ready test did not run"


def require_loopback_url(url: str) -> str:
    """Return ``url`` without a trailing slash, or raise unless it is http(s) on a loopback host."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not is_local_host(parts.hostname):
        raise LocalAwsError(f"{ENDPOINT_ENV} must be an http(s) URL on loopback, got {url!r}")
    return url.rstrip("/")


class MotoServer:
    """moto's server app on 127.0.0.1 with an ephemeral port, bound in the caller's thread so bind errors raise."""

    def __init__(self) -> None:
        """Bind now, so a bind failure raises here rather than in the serving thread."""
        app = DomainDispatcherApplication(create_backend_app)
        self._server: BaseWSGIServer = make_server("127.0.0.1", 0, app, threaded=True)
        self._thread = threading.Thread(target=self._server.serve_forever, name="coa-local-aws", daemon=True)

    @property
    def url(self) -> str:
        """The base URL clients use as ``endpoint_url``."""
        return f"http://{self._server.host}:{self._server.port}"

    def start(self) -> None:
        """Serve requests on a daemon thread."""
        self._thread.start()

    def stop(self) -> None:
        """Stop serving and release the port; warn if the serving thread is still running after 10 s."""
        if self._thread.is_alive():
            self._server.shutdown()
            self._thread.join(timeout=10)
            if self._thread.is_alive():
                warnings.warn(
                    f"{self._thread.name} at {self.url} did not stop within 10 s", RuntimeWarning, stacklevel=2
                )
        self._server.server_close()


class Lane:
    """Lane state for one pytest session: the endpoint and what to undo at exit."""

    def __init__(self) -> None:
        """Start empty; ``start`` fills the endpoint."""
        self.endpoint = ""
        self.active = False
        self._cleanups: list[Callable[[], None]] = []

    def start(self, config: pytest.Config, environ: MutableMapping[str, str] = os.environ) -> None:
        """Install the guard, start or adopt the emulator, then make the environment hermetic.

        A nested session (pytester in-process) finds the lane running and leaves it to the outer session.
        """
        if self.active:
            return
        self.active = True
        config.add_cleanup(self.stop)
        self._cleanups.append(block_external_network())
        configured = environ.get(ENDPOINT_ENV, "")
        if configured:
            self.endpoint = require_loopback_url(configured)
        else:
            server = MotoServer()
            server.start()
            self._cleanups.append(server.stop)
            self.endpoint = server.url
        self._cleanups.append(apply_env(hermetic_env(self.endpoint), environ))

    def stop(self) -> None:
        """Undo everything ``start`` did, newest first; run every step even if one fails, then raise the first error."""
        errors: list[Exception] = []
        while self._cleanups:
            try:
                self._cleanups.pop()()
            except Exception as exc:
                errors.append(exc)
        self.active = False
        if errors:
            raise errors[0]


_LANE = Lane()


def start(config: pytest.Config) -> None:
    """Start the lane for this session (called by ``coa_local_aws.pytest_entry``)."""
    _LANE.start(config)


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Fail the run when more integ tests skipped than ``COA_LANE_MAX_SKIPS`` allows."""
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    reports = reporter.stats.get("skipped", []) if reporter is not None else []
    # A module-level skip is a CollectReport, which carries no keywords; it skips every test in the module.
    skipped = sum(
        1
        for report in reports
        if isinstance(report, pytest.CollectReport) or "integ" in getattr(report, "keywords", {})
    )
    error = skip_budget_error(skipped, os.environ)
    if error:
        if reporter is not None:
            reporter.write_line(f"coa-local-aws: {error}", red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_report_header() -> str:
    """Show the endpoint so a run log proves which backend served it."""
    return f"coa-local-aws: endpoint {_LANE.endpoint} (hermetic credentials, loopback-only network)"


@pytest.fixture(scope="session")
def local_aws_endpoint() -> str:
    """The loopback endpoint every boto3 client in this session talks to."""
    return _LANE.endpoint

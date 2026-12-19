# Build context must be the repo root:
#   docker build -f packages/context-manager/Dockerfile .
# Pin to digest to prevent supply-chain attacks via tag mutation. The pin is for
# supply-chain integrity only, NOT patch currency — see the dnf upgrade below.
# amazonlinux:2023-minimal (not Debian python:3.12-slim, whose OS findings are
# mostly unfixed upstream), digest resolved from the tag on 2026-12-10.
FROM --platform=linux/arm64 public.ecr.aws/amazonlinux/amazonlinux:2023-minimal@sha256:8593714071eb75a20fc307c831d4330a4270ebb3b6a9eb0f0f3d0b4ed4f51166

WORKDIR /app

# Apply AL2023 security updates on top of the pinned base. shadow-utils provides useradd.
# python3.12 comes from the AL2023 repos; `python`/`pip` are symlinked because
# the CMD/ENTRYPOINT and the pip steps below call them unversioned.
# `--releasever=latest` is what makes the upgrade effective: AL2023 locks dnf to
# the repo snapshot the base image was cut from, so without it a stale pin
# freezes the OS patch level exactly as it did on the Debian base.
RUN dnf upgrade -y --releasever=latest && \
    dnf install -y --releasever=latest python3.12 python3.12-pip shadow-utils && \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python && \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python3 && \
    ln -sf /usr/bin/pip3.12 /usr/local/bin/pip && \
    dnf clean all && rm -rf /var/cache/dnf

RUN useradd --no-create-home --shell /bin/false appuser

# Every project dependency install below is constrained to the versions uv.lock pins, which the tests ran on: the query service's SQL and graph parsing depends on those versions, so an untested release inside a pyproject
# range can change query behavior. The script needs only the standard library.
#
# uv is only the build-time installer. Each RUN that uses it installs it first and uninstalls it last, so no
# layer keeps /usr/local/bin/uv or uvx: their statically linked Rust crates (rustls, rsa, ...) carry open
# advisories, and nothing at runtime calls uv. Each such RUN ends by failing the build if uv or uvx is still
# on PATH (`hash -r` first: the shell would otherwise report the path it cached when uv ran).
COPY uv.lock scripts/uv_lock_constraints.py /tmp/lock/
RUN python /tmp/lock/uv_lock_constraints.py /tmp/lock/uv.lock > /tmp/constraints.txt && \
    rm -rf /tmp/lock/

# Install shared common library (changes less often -> better layer caching)
COPY libs/common/ /tmp/common/
RUN pip install --no-cache-dir uv==0.13.4 && \
    uv pip install --system --python /usr/bin/python3.12 --no-cache --constraint /tmp/constraints.txt /tmp/common/ && \
    rm -rf /tmp/common/ && \
    pip uninstall -y uv && \
    hash -r && ! command -v uv && ! command -v uvx

# Install package with dependencies.
COPY packages/context-manager/pyproject.toml ./
COPY packages/context-manager/src/ ./src/

# Include MCP server package (same image, different entrypoint for MCP protocol runtime)
COPY packages/mcp-server/pyproject.toml /tmp/mcp-server/pyproject.toml
COPY packages/mcp-server/src/ /tmp/mcp-server/src/

# setuptools stays at the lock's version through the constraints.
# pip is NOT upgraded: installs run on the python3.12-pip RPM; see scripts/pip_sbom_check.py for why.
# spaCy (pulled in by graphrag-lexical-graph) ships a test suite whose spacy/tests/package/requirements.txt pins
# black==22.3.0, which scanners report as an installed package (CVE-2026-31900, CVE-2026-32274) although black is
# never installed. Nothing at runtime imports spacy.tests, so it is deleted in this layer, the one that installs spaCy;
# the delete fails the build if the directory is missing or survives.
RUN pip install --no-cache-dir uv==0.13.4 && \
    sed -i '/\[tool.uv.sources\]/,$ d' pyproject.toml && \
    sed -i '/\[tool.uv.sources\]/,$ d' /tmp/mcp-server/pyproject.toml && \
    uv pip install --system --python /usr/bin/python3.12 --no-cache --constraint /tmp/constraints.txt . /tmp/mcp-server/ && \
    rm -rf /tmp/mcp-server/ && \
    pip install --no-cache-dir -c /tmp/constraints.txt --upgrade "setuptools>=84.2.1" && \
    pip uninstall -y msgpack && \
    python -c "import os, shutil, spacy; d = os.path.join(os.path.dirname(spacy.__file__), 'tests'); shutil.rmtree(d); assert not os.path.exists(d)" && \
    pip uninstall -y uv && \
    hash -r && ! command -v uv && ! command -v uvx

EXPOSE 8080

# Only in this image does python -m coa_serve.main listen on every interface, where AgentCore
# reaches it; a local run listens on 127.0.0.1. It also marks a deployed run: serve does not start
# with its local-run switch for body identity on while it is set (coa_serve/identity.py).
ENV COA_SERVE_LISTEN_ALL=1

# Prefer IPv4 unless built with PREFER_IPV4=false. In a dual-stack subnet
# without IPv6 egress to AWS, IPv6-first connects stall for minutes, long
# enough to expire a request's SigV4 signature. Kept before USER (needs root).
ARG PREFER_IPV4=true
RUN if [ "$PREFER_IPV4" = "true" ]; then echo "precedence ::ffff:0:0/96 100" >> /etc/gai.conf; fi

USER appuser

# Fail the build if the code this image runs imports anything the image cannot (scripts/image_import_check.py).
COPY scripts/image_import_check.py /tmp/
RUN python /tmp/image_import_check.py coa_serve.main coa_mcp.__main__

# Fail the build if the image's python can import a pip with a vendored SBOM (scripts/pip_sbom_check.py).
COPY scripts/pip_sbom_check.py /tmp/
RUN python /tmp/pip_sbom_check.py

# Health probe for container orchestrators (ECS, etc.) to detect unresponsive processes.
# BedrockAgentCoreApp exposes GET /ping per the AgentCore protocol.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/ping')" || exit 1

# Default: Context Manager (HTTP protocol, port 8080)
# When SCL_MCP_MODE=true: MCP Server (MCP protocol, port 8000)
CMD ["sh", "-c", "if [ \"$SCL_MCP_MODE\" = \"true\" ]; then python -m coa_mcp; else python -m coa_serve.main; fi"]

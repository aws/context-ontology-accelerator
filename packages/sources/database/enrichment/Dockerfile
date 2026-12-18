# Build context must be the repo root:
#   docker build -f packages/sources/database/enrichment/Dockerfile .
# Pin to digest to prevent supply-chain attacks via tag mutation. The pin is for
# supply-chain integrity only, NOT patch currency — see the dnf upgrade below.
# amazonlinux:2023-minimal (not Debian python:3.12-slim, whose OS findings are
# mostly unfixed upstream), digest resolved from the tag on 2026-12-10.
FROM --platform=linux/amd64 public.ecr.aws/amazonlinux/amazonlinux:2023-minimal@sha256:8593714071eb75a20fc307c831d4330a4270ebb3b6a9eb0f0f3d0b4ed4f51166

WORKDIR /app

# Apply AL2023 security updates on top of the pinned base. Runs as numeric UID 1000, so no useradd.
# python3.12 comes from the AL2023 repos; `python`/`pip` are symlinked because
# the CMD/ENTRYPOINT and the pip steps below call them unversioned.
# `--releasever=latest` is what makes the upgrade effective: AL2023 locks dnf to
# the repo snapshot the base image was cut from, so without it a stale pin
# freezes the OS patch level exactly as it did on the Debian base.
RUN dnf upgrade -y --releasever=latest && \
    dnf install -y --releasever=latest python3.12 python3.12-pip && \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python && \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python3 && \
    ln -sf /usr/bin/pip3.12 /usr/local/bin/pip && \
    dnf clean all && rm -rf /var/cache/dnf

# Install shared common library
COPY libs/common/ /tmp/common/
RUN pip install --no-cache-dir /tmp/common/ && rm -rf /tmp/common/

# Install smithy-generated models
COPY smithy-generated/control-plane-python-server/ /tmp/server/
RUN pip install --no-cache-dir /tmp/server/ && rm -rf /tmp/server/

# Install the database package, then remediate scanner findings in the SAME final layer:
# upgrade setuptools (CVE-2025-47273, GHSA-xmj3-9gf7-h52w; build toolchain, not a declared dep), and
# REMOVE msgpack — an orphan that nothing imports or declares (verified via grep +
# pipdeptree --reverse), pulled in transiently and left behind. `pip uninstall -y` is a
# no-op exit 0 if it is absent, so this stays safe.
# pip is NOT upgraded: installs run on the python3.12-pip RPM; see scripts/pip_sbom_check.py for why.
COPY packages/sources/ /tmp/sources/
RUN pip install --no-cache-dir /tmp/sources/ && rm -rf /tmp/sources/ && \
    pip install --no-cache-dir --upgrade "setuptools>=84.2.1" && \
    pip uninstall -y msgpack

# Prefer IPv4 unless built with PREFER_IPV4=false. In a dual-stack subnet
# without IPv6 egress to AWS, IPv6-first connects stall for minutes, long
# enough to expire a request's SigV4 signature. Kept before USER (needs root).
ARG PREFER_IPV4=true
RUN if [ "$PREFER_IPV4" = "true" ]; then echo "precedence ::ffff:0:0/96 100" >> /etc/gai.conf; fi

USER 1000

# Fail the build if the code this image runs imports anything the image cannot (scripts/image_import_check.py).
# llama_index is optional: coa_common.embeddings imports it lazily, for kg-build and serve only.
COPY scripts/image_import_check.py /tmp/
RUN python /tmp/image_import_check.py coa_sources.database.pipeline.enrichment_handler --optional llama_index

# Fail the build if the image's python can import a pip with a vendored SBOM (scripts/pip_sbom_check.py).
COPY scripts/pip_sbom_check.py /tmp/
RUN python /tmp/pip_sbom_check.py
ENTRYPOINT ["python", "-m", "coa_sources.database.pipeline.enrichment_handler"]

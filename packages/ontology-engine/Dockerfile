# Build context: monorepo root ($CI_PROJECT_DIR)
#   docker build -f packages/ontology-engine/Dockerfile .
# Pin to digest to prevent supply-chain attacks via tag mutation. The pin is for
# supply-chain integrity only, NOT patch currency — see the dnf upgrade below.
# amazonlinux:2023-minimal (not Debian python:3.12-slim, whose OS findings are
# mostly unfixed upstream), digest resolved from the tag on 2026-12-10.
FROM --platform=linux/amd64 public.ecr.aws/amazonlinux/amazonlinux:2023-minimal@sha256:8593714071eb75a20fc307c831d4330a4270ebb3b6a9eb0f0f3d0b4ed4f51166

WORKDIR /app

# Java runtime for owlready2 HermiT reasoner (tier-1 validation) — Corretto 21,
# matching the OpenJDK 21 that Debian's default-jre-headless shipped. curl-minimal
# (already in the base) provides curl, findutils the `find` the Pellet strip below
# needs, and shadow-utils useradd.
# python3.12 comes from the AL2023 repos; `python`/`pip` are symlinked because
# the CMD/ENTRYPOINT and the pip steps below call them unversioned.
# `--releasever=latest` is what makes the upgrade effective: AL2023 locks dnf to
# the repo snapshot the base image was cut from, so without it a stale pin
# freezes the OS patch level exactly as it did on the Debian base.
RUN dnf upgrade -y --releasever=latest && \
    dnf install -y --releasever=latest python3.12 python3.12-pip java-21-amazon-corretto-headless findutils shadow-utils && \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python && \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python3 && \
    ln -sf /usr/bin/pip3.12 /usr/local/bin/pip && \
    dnf clean all && rm -rf /var/cache/dnf

RUN useradd --no-create-home --shell /bin/false appuser

# Install shared common library
COPY libs/common/ /tmp/common/
RUN pip install --no-cache-dir /tmp/common/ && rm -rf /tmp/common/

# Install Smithy-generated control-plane server package
# (provides shared API enums/models — single source of truth for control-plane contracts)
COPY smithy-generated/control-plane-python-server/ /tmp/control-plane-server/
RUN pip install --no-cache-dir /tmp/control-plane-server/ && rm -rf /tmp/control-plane-server/

# Install ontology-engine dependencies, then remediate the two packages scanners flag
# as HIGH, in the SAME final layer (a separate RUN would leave the old versions in a
# lower layer that scanners still attribute to the image):
#   - setuptools (CVE-2025-47273, GHSA-xmj3-9gf7-h52w): build toolchain, not a declared dependency — bump it.
#     pip is NOT upgraded (see scripts/pip_sbom_check.py).
#   - msgpack: an ORPHAN — nothing in first-party code or any installed package imports
#     or declares it (verified via grep + pipdeptree --reverse); it is pulled in
#     transiently during resolution and left behind. Remove it outright rather than ship
#     a patched-but-dead package (`pip uninstall -y` is a no-op exit 0 if it is absent).
COPY packages/ontology-engine/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && \
    pip install --no-cache-dir --upgrade "setuptools>=84.2.1" && \
    pip uninstall -y msgpack

# Strip the unused Pellet reasoner that owlready2 vendors. Tier-1 validation uses
# HermiT only (sync_reasoner_hermit, see validation/validators/tier1.py); Pellet
# is never invoked. Its bundled JARs (jena-core, log4j 2.19, httpclient 4.2,
# xercesImpl, …) carry Critical/High CVEs that have no bearing on our code path —
# emptying the directory deletes them from the image. HermiT.jar (in ../hermit)
# is self-contained and untouched.
#
# The directory itself MUST survive: owlready2/reasoning.py runs
# os.listdir(<pkg>/pellet) at *import time* (to build the Pellet classpath), so
# deleting the whole dir makes `import owlready2` raise FileNotFoundError and
# breaks HermiT too — surfacing as REASONER_ERROR at runtime. An empty dir makes
# os.listdir return [] (empty classpath), which is fine since Pellet is unused.
RUN PELLET_DIR="$(python -c 'import owlready2, os; print(os.path.join(os.path.dirname(owlready2.__file__), "pellet"))')" && \
    find "$PELLET_DIR" -mindepth 1 -delete
# Fail the build loudly if owlready2 can't import after the Pellet strip (e.g. a
# future change removes the pellet dir), instead of degrading to REASONER_ERROR
# at runtime.
RUN python -c "import owlready2; print('owlready2', owlready2.VERSION, 'OK')"
# requirements.txt only sets a floor for owlready2, so a rebuild can pull a newer
# release than uv.lock tests. Tier 1 sets the 300 s HermiT limit through
# owlready2.reasoning._subprocess_kargs, a private dict owlready2 passes to its JVM
# subprocess. Fail the build if a release renames it or stops passing it, instead of
# failing every tier-1 run or silently losing the limit.
RUN python -c "import inspect, owlready2.reasoning as r; assert isinstance(r._subprocess_kargs, dict) and '**_subprocess_kargs' in inspect.getsource(r), 'owlready2 no longer passes reasoning._subprocess_kargs to its HermiT subprocess'; print('owlready2 reasoning hook OK')"

# Copy application source
COPY --chown=appuser:appuser packages/ontology-engine/src/ ./src/
COPY --chown=appuser:appuser packages/ontology-engine/tests/fixtures/data-catalog/sample_data/ ./fixtures/sample_data/
RUN mkdir -p /app/output /app/data && chown appuser:appuser /app/output /app/data
ENV PYTHONPATH=/app/src

# Prefer IPv4 unless built with PREFER_IPV4=false. In a dual-stack subnet
# without IPv6 egress to AWS, IPv6-first connects stall for minutes, long
# enough to expire a request's SigV4 signature. Kept before USER (needs root).
ARG PREFER_IPV4=true
RUN if [ "$PREFER_IPV4" = "true" ]; then echo "precedence ::ffff:0:0/96 100" >> /etc/gai.conf; fi

USER appuser

# Fail the build if the code this image runs imports anything the image cannot (scripts/image_import_check.py).
# llama_index is optional: coa_common.embeddings imports it lazily, for kg-build and serve only.
COPY scripts/image_import_check.py /tmp/
RUN python /tmp/image_import_check.py coa_ontology.main --optional llama_index

# Fail the build if the image's python can import a pip with a vendored SBOM (scripts/pip_sbom_check.py).
COPY scripts/pip_sbom_check.py /tmp/
RUN python /tmp/pip_sbom_check.py
EXPOSE 8001

CMD ["sh", "-c", "uvicorn coa_ontology.main:app --host 0.0.0.0 --port ${PORT:-8001}"]

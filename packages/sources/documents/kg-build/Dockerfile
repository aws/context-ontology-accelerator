# Build context must be the repo root:
#   docker build -f packages/sources/documents/kg-build/Dockerfile .
# Pin to digest to prevent supply-chain attacks via tag mutation. The pin is for
# supply-chain integrity only, NOT patch currency — see the dnf upgrade below.
# amazonlinux:2023-minimal (not Debian python:3.12-slim, whose OS findings are
# mostly unfixed upstream), digest resolved from the tag on 2026-10-13.
FROM --platform=linux/amd64 public.ecr.aws/amazonlinux/amazonlinux:2023-minimal@sha256:fe18d1ee02440b6480eb4a045be052e9aeaf9bf5029368f09d3425ddab2bfa0a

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

# Install shared common library (changes less often -> better layer caching)
# Constrain boto3 here so it doesn't install latest then get downgraded by
# graphrag-lexical-graph (whose transitive deps cap botocore < 1.41).
COPY libs/common/ /tmp/common/
COPY packages/sources/documents/kg-build/requirements.txt /tmp/constraints.txt
RUN pip install --no-cache-dir --constraint /tmp/constraints.txt /tmp/common/ && rm -rf /tmp/common/

# Install smithy-generated control-plane models
COPY smithy-generated/control-plane-python-server/ /tmp/server/
RUN pip install --no-cache-dir /tmp/server/ && rm -rf /tmp/server/

# Install KG Build-specific dependencies
COPY packages/sources/documents/kg-build/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install the documents package, then remediate scanner findings in the SAME final layer:
# upgrade setuptools (CVE-2025-47273, GHSA-xmj3-9gf7-h52w; build toolchain, not a declared dep;
# unconstrained — does not touch the boto3/botocore cap above), and REMOVE msgpack — an
# orphan that nothing imports or declares (verified via grep + pipdeptree --reverse),
# pulled in transiently and left behind. `pip uninstall -y` is a no-op exit 0 if absent.
# Also delete spaCy's bundled test suite: spacy/tests/package/requirements.txt pins
# black==22.3.0, which scanners report as an installed package (CVE-2026-31900,
# CVE-2026-32274) although black is never installed; nothing imports spacy.tests.
# pip is NOT upgraded: installs run on the python3.12-pip RPM; see scripts/pip_sbom_check.py for why.
COPY packages/sources/ /tmp/sources/
RUN pip install --no-cache-dir /tmp/sources/ && rm -rf /tmp/sources/ && \
    pip install --no-cache-dir --upgrade "setuptools>=84.2.1" && \
    pip uninstall -y msgpack && \
    python -c "import os, shutil, spacy; shutil.rmtree(os.path.join(os.path.dirname(spacy.__file__), 'tests'), ignore_errors=True)"

# Prefer IPv4 unless built with PREFER_IPV4=false. In a dual-stack subnet
# without IPv6 egress to AWS, IPv6-first connects stall for minutes, long
# enough to expire a request's SigV4 signature. Kept before USER (needs root).
ARG PREFER_IPV4=true
RUN if [ "$PREFER_IPV4" = "true" ]; then echo "precedence ::ffff:0:0/96 100" >> /etc/gai.conf; fi

USER appuser

# Fail the build if the code this image runs imports anything the image cannot (scripts/image_import_check.py).
COPY scripts/image_import_check.py /tmp/
RUN python /tmp/image_import_check.py coa_sources.documents.kg_build.graph_build coa_sources.documents.kg_build.graph_cleanup

# Fail the build if the image's python can import a pip with a vendored SBOM (scripts/pip_sbom_check.py).
COPY scripts/pip_sbom_check.py /tmp/
RUN python /tmp/pip_sbom_check.py

CMD ["python", "-m", "coa_sources.documents.kg_build.graph_build"]

# Build context must be the repo root:
#   docker build -f packages/sources/documents/preprocessing/Dockerfile .
#
# Runs as a Fargate task, not a Lambda. Reading a page with a vision model takes
# ~3.5s, so a few thousand pages exceed Lambda's hard 15-minute ceiling, and that
# ceiling cannot be raised. Base image and layer order mirror
# packages/sources/documents/kg-build/Dockerfile so the two document tasks stay
# consistent.
#
# Pin to digest to prevent supply-chain attacks via tag mutation. The pin is for
# supply-chain integrity only, NOT patch currency — see the dnf upgrade below.
# amazonlinux:2023-minimal, the same digest as kg-build/Dockerfile.
FROM --platform=linux/amd64 public.ecr.aws/amazonlinux/amazonlinux:2023-minimal@sha256:fe18d1ee02440b6480eb4a045be052e9aeaf9bf5029368f09d3425ddab2bfa0a

WORKDIR /app

# Apply AL2023 security updates on top of the pinned base, then install python3.12
# (with `python`/`pip` symlinked, as in kg-build/Dockerfile) and the system deps:
# poppler for PDF text extraction, file-libs for libmagic (file type detection),
# and glib2, which opencv needs even in the headless build installed below.
# shadow-utils provides useradd. `--releasever=latest` is what makes the upgrade
# effective: AL2023 locks dnf to the repo snapshot the base image was cut from.
#
# main's Lambda-based image removes python3-setuptools 59.6.0 (CVE-2026-59890), the
# system python3's setuptools, a weak dependency nothing here requires; the task runs
# on python3.12. It is removed here only if one of the installs above brought it in.
# The build fails if the RPM is still installed, or if the removal took one of the
# packages installed here with it.
RUN dnf upgrade -y --releasever=latest && \
    dnf install -y --releasever=latest \
        python3.12 python3.12-pip shadow-utils \
        poppler-utils file-libs glib2 && \
    { ! rpm -q python3-setuptools || dnf remove -y python3-setuptools; } && \
    ! rpm -q python3-setuptools && \
    rpm -q python3.12 python3.12-pip shadow-utils poppler-utils file-libs glib2 && \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python && \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python3 && \
    ln -sf /usr/bin/pip3.12 /usr/local/bin/pip && \
    dnf clean all && rm -rf /var/cache/dnf

RUN useradd --no-create-home --shell /bin/false appuser

# Install shared common library (changes less often -> better layer caching)
COPY libs/common/ /tmp/common/
RUN pip install --no-cache-dir /tmp/common/ && rm -rf /tmp/common/

# CPU-only PyTorch — unstructured[pdf] pulls in torch via unstructured-inference
# (requires torch>=2.10.0). Without constraints, pip installs the full CUDA
# variant (~4 GB nvidia-* packages). Pre-install CPU torch, then constrain the
# requirements install so pip can't upgrade it. torch is also what brings in
# setuptools (it declares setuptools>=77.0.3), so both installs use the
# constraints, whose setuptools floor (CVE-2026-59890) applies where it lands.
COPY packages/sources/documents/preprocessing/constraints.txt /tmp/constraints.txt
RUN pip install --no-cache-dir \
    -c /tmp/constraints.txt \
    torch \
    --extra-index-url https://download.pytorch.org/whl/cpu

# Install remaining deps (constrained to keep CPU torch), then:
#  - Swap opencv-python → headless (the full build needs libGL, absent here)
#  - Pin spaCy (unstructured depends on it) and pre-install its model so the task
#    does not fetch it on every run
#  - Only the opencv-python uninstall may fail; any other failure stops the build
#  - Lift filelock past unstructured's `filelock<4` cap to 4.2.1+ (CVE-2026-112940).
#    Every unstructured release still declares the cap, but its only use is
#    `FileLock(path, timeout=-1)` in unstructured/nlp/tokenize.py, an API 4.x keeps;
#    the CVE itself is in ReadWriteLock, which nothing here uses. `--no-deps` stops
#    pip from re-resolving against the cap, and doing it in this layer keeps the
#    3.x copy out of the image. `<5` makes a new major a deliberate bump. The check
#    builds a FileLock with the same arguments unstructured passes (`timeout=-1`)
#    and acquires/releases it, so a 4.x API change fails the build instead of the
#    first tokenize call at runtime.
#  - Delete spaCy's bundled test suite after the model download: its
#    spacy/tests/package/requirements.txt pins black==22.3.0, which scanners report as an
#    installed package (CVE-2026-31900, CVE-2026-32274) although black is never installed.
#    Nothing at runtime imports spacy.tests, and doing it in this layer keeps the file out
#    of every layer. The delete fails the build if the directory is missing or survives.
COPY packages/sources/documents/preprocessing/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir \
    -c /tmp/constraints.txt \
    --extra-index-url https://download.pytorch.org/whl/cpu \
    -r /tmp/requirements.txt && \
    { pip uninstall -y opencv-python 2>/dev/null || true; } && \
    pip install --no-cache-dir opencv-python-headless && \
    pip install --no-cache-dir spacy==3.8.7 && \
    python -m spacy download en_core_web_sm && \
    python -c "import os, shutil, spacy; d = os.path.join(os.path.dirname(spacy.__file__), 'tests'); shutil.rmtree(d); assert not os.path.exists(d)" && \
    pip install --no-cache-dir --no-deps "filelock>=4.2.1,<5" && \
    python -c "import unstructured.nlp.tokenize, filelock; lock = filelock.FileLock('/tmp/filelock-check.lock', timeout=-1); lock.acquire(); assert lock.is_locked; lock.release(); assert not lock.is_locked; print('filelock', filelock.__version__, 'OK')" && \
    rm -f /tmp/filelock-check.lock

# Install the documents package so the handler can be run as a module
COPY smithy-generated/control-plane-python-server/ /tmp/server/
RUN pip install --no-cache-dir /tmp/server/ && rm -rf /tmp/server/
COPY packages/sources/ /tmp/sources/
# Install the documents package. pip is NOT upgraded: installs run on the python3.12-pip
# RPM; see scripts/pip_sbom_check.py for why.
# setuptools >= 83 (the constraints' floor) has no pkg_resources, which setuptools 82
# removed, so the build then imports the unstructured partitioners the handler loads
# lazily: a dependency that imports pkg_resources at module level fails the build
# instead of the first invocation. The later installs here don't use the
# constraints, so the build also checks the setuptools floor still holds.
# msgpack is not installed here.
RUN pip install --no-cache-dir /tmp/sources/ && rm -rf /tmp/sources/ && \
    python -c "import unstructured.partition.auto, unstructured.partition.pdf, unstructured.partition.docx" && \
    python -c "import setuptools; assert int(setuptools.__version__.split('.')[0]) >= 83, setuptools.__version__"

# numba's @njit(cache=True), matplotlib and fontconfig all need writable dirs.
# appuser has no home directory, so point them at /tmp and create them eagerly —
# numba raises at import time if its cache dir cannot be created.
ENV NUMBA_CACHE_DIR=/tmp/numba_cache \
    MPLCONFIGDIR=/tmp/matplotlib \
    FONTCONFIG_PATH=/tmp/fonts \
    HOME=/tmp
RUN mkdir -p /tmp/numba_cache /tmp/matplotlib /tmp/fonts && chown -R appuser /tmp

# Prefer IPv4 unless built with PREFER_IPV4=false. In a dual-stack subnet
# without IPv6 egress to AWS, IPv6-first connects stall for minutes, long
# enough to expire a request's SigV4 signature. Kept before USER (needs root).
ARG PREFER_IPV4=true
RUN if [ "$PREFER_IPV4" = "true" ]; then echo "precedence ::ffff:0:0/96 100" >> /etc/gai.conf; fi

USER appuser

# Fail the build if the code this image runs imports anything the image cannot (scripts/image_import_check.py).
# llama_index is optional: coa_common.embeddings imports it lazily, for kg-build and serve only.
COPY scripts/image_import_check.py /tmp/
RUN python /tmp/image_import_check.py coa_sources.documents.preprocessing.handler --optional llama_index

# Fail the build if the image's python can import a pip with a vendored SBOM (scripts/pip_sbom_check.py).
COPY scripts/pip_sbom_check.py /tmp/
RUN python /tmp/pip_sbom_check.py
CMD ["python", "-m", "coa_sources.documents.preprocessing.handler"]

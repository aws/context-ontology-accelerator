# Documents

Document ingestion pipeline for the Context Ontology Accelerator. Lives in the `coa_sources.documents` submodule.

## Package Structure

```text
packages/sources/documents/       ← deployment unit artifacts (Dockerfiles, requirements)
├── preprocessing/                 # Dockerfile + requirements for preprocessing ECS task
├── kg-build/                      # Dockerfile + requirements for KG Build ECS task
├── deletion/                      # requirements for deletion Lambda
└── trigger/                       # requirements for trigger Lambda

packages/sources/src/
└── coa_sources/
    └── documents/                 ← Python source (importable package)
        ├── api/                   # Doc source CRUD Lambda handler
        ├── preprocessing/         # PDF/DOCX → text conversion
        ├── kg_build/              # GraphRAG KG build + cleanup
        ├── deletion/              # S3 cleanup
        └── trigger/               # SQS → Step Functions trigger
```

### Running the preprocessing image locally

The preprocessing image runs as a Fargate task on `amazonlinux:2023-minimal`, not on the Lambda base image, so there is no Lambda Runtime Interface Emulator to mount. Its command, `python -m coa_sources.documents.preprocessing.handler`, processes one document source and takes everything from environment variables: the task definition in `infra/lib/stacks/services/sources-stack.ts` sets the deployment's (`BUCKET_NAME`, `DOC_SOURCES_TABLE` and the rest), and the state machine adds the source's (`DOC_SOURCE_ID`, `NAMESPACE_ID`, `S3_PREFIXES`, …) as container overrides. To run it with `docker run`, pass both sets plus `AWS_REGION`; `main()` and the module-level settings in `src/coa_sources/documents/preprocessing/handler.py` list what each one does.

### Running preprocessing outside the image

`preprocessing/requirements.txt` alone is not enough to run the step; the `Dockerfile` adds the rest. On a host without the image (for example Amazon Linux 2023), run these steps from the repository root:

```bash
# System packages: poppler for PDF text, file-libs for libmagic file-type detection
sudo dnf install -y poppler-utils file-libs

# First-party library the handler imports
pip install libs/common/

# CPU-only torch first, constrained so the next install can't pull the ~4 GB CUDA build
pip install -c packages/sources/documents/preprocessing/constraints.txt \
  torch==2.13.0+cpu --extra-index-url https://download.pytorch.org/whl/cpu
pip install -c packages/sources/documents/preprocessing/constraints.txt \
  --extra-index-url https://download.pytorch.org/whl/cpu \
  -r packages/sources/documents/preprocessing/requirements.txt

# unstructured pulls in opencv-python, which needs libGL.so.1 (not on AL2023);
# the headless build doesn't
pip uninstall -y opencv-python && pip install opencv-python-headless

# unstructured loads spaCy's English model at runtime
pip install spacy==3.8.7 && python -m spacy download en_core_web_sm

# Lift unstructured's filelock<4 cap past CVE-2026-112940
pip install --no-deps "filelock>=4.2.1,<5"

# The generated server models and the sources package, which holds the handler
# (run `make generate` first if smithy-generated/ is empty)
pip install smithy-generated/control-plane-python-server/ packages/sources/
```

The `Dockerfile` is the source of truth; check it for the current versions.

The step logs `No languages specified, defaulting to English.` for DOCX files and for text-native PDFs, including Japanese ones. Those go through `unstructured`, and preprocessing passes it no language. Text-native PDFs use its `fast` strategy, which reads the PDF's embedded text layer without OCR. Scanned PDFs, and every PDF when `enableTableExtraction` is on, go to Textract instead and don't log this line. The namespace language is applied later, during extraction and enrichment (see [Namespace Language](../../../external-docs/content/namespaces.md#namespace-language)).

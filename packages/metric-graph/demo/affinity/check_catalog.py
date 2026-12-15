# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Load demo_catalog.json through libs/common's import_namespace (a structure check; no API).

Usage: python check_catalog.py <libs/common/src> [--strip-time]
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from coa_common.governed_model.catalog import Catalog  # noqa: E402
from coa_common.governed_model.legacy import import_namespace  # noqa: E402
from coa_common.governed_model.sources import Source  # noqa: E402

raw = json.loads((Path(__file__).parent / "demo_catalog.json").read_text())
docs = raw["documents"]
if "--strip-time" in sys.argv:  # branches without timeSemantics/timezone on metrics
    docs = [
        {**d, "document": {k: v for k, v in d["document"].items() if k not in {"timeSemantics", "timezone"}}}
        for d in docs
    ]
catalog = Catalog()
catalog.register_source("DEMO", Source("affinity_graph", "sparql", "1.1"))
print(import_namespace(catalog, "DEMO", {"documents": docs, "loss": []}, principal="demo"))

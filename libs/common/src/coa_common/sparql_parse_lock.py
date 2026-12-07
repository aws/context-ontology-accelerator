# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The one process-wide lock around RDFLib's SPARQL parser, whose pyparsing grammar is not thread-safe.

RDFLib parses SPARQL with one pyparsing grammar per process, and that grammar is not thread-safe: two threads parsing
at once can corrupt it for the life of the process. Every parse reachable from the local API and the metric engine
holds this lock (the guards and firewall, the local store, the measure probe and the query runtime); the parse runs
under it and the evaluation outside it. Work no local-API thread reaches does not hold it yet: metric-graph's load
runner parses its updates under it but translates them outside it, and no serve code takes it at all, so serve's
SPARQL firewall, validators, response assembler and Tier 3 ontology queries parse outside it. A fork waits for the
lock too, so a child never inherits a grammar caught halfway through a parse.
"""

from __future__ import annotations

import os
import threading

PARSE_LOCK = threading.RLock()
os.register_at_fork(before=PARSE_LOCK.acquire, after_in_parent=PARSE_LOCK.release, after_in_child=PARSE_LOCK.release)

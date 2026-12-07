# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run cleanup workflow — graph step: delete one ingestion run's rows.

The run cleanup workflow starts this module on the KG-build task definition
with ``CLEANUP_RUN_ID`` set. It deletes the rows tagged with that run and
verifies none are left (``graph_cleanup.main(run_id=...)``).

It is a module of its own, rather than a mode the deletion module reads from
the environment, because the task runs whatever KG-build image the deployment
supplies. An image older than run cleanup ignores unknown environment
variables, so a mode switch there would silently run the source-wide delete
and remove the committed run too. Such an image has no ``run_graph_cleanup``,
so the task fails, and the stop ends ``STOP_FAILED`` with nothing deleted.
"""

from __future__ import annotations

import os

from coa_sources.documents.kg_build import graph_cleanup


def main() -> None:
    """ECS entry point of the run cleanup's graph step."""
    graph_cleanup.main(run_id=os.environ.get("CLEANUP_RUN_ID", ""))


if __name__ == "__main__":
    main()

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One committed document source, for the committed-run tests of the Deep Reasoning tools."""

from __future__ import annotations

from coa_common.run_visibility import RunVisibility, build_run_visibility

SOURCE_ID = "4c3e4ba1-6a0f-4a49-8d52-abd6b42e2b22"
RUN_ID = "11111111-1111-4111-8111-111111111111"


def committed_view() -> RunVisibility:
    """The view of a namespace with one document source, whose committed run is ``RUN_ID``."""
    return build_run_visibility(
        [
            {
                "SK": f"SRC#{SOURCE_ID}",
                "sourceId": SOURCE_ID,
                "sourceType": "DOCUMENTS",
                "status": "COMPLETED",
                "committedRunId": RUN_ID,
            }
        ]
    )

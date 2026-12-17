# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Installed local command for validation, export, compilation and execution."""

from __future__ import annotations

import argparse
import json
import sys

from coa_metric_graph.admission import export_catalog, load_catalog, read_json
from coa_metric_graph.compiler import compile_request
from coa_metric_graph.models import AdmissionError
from coa_metric_graph.runtime import execute


def main() -> int:
    """Run the selected local operation with typed refusal exit status two."""
    parser = argparse.ArgumentParser(prog="coa-metric-graph")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "export", "compile", "run"):
        command = commands.add_parser(name)
        command.add_argument("--metrics", required=True)
        if name in {"compile", "run"}:
            command.add_argument("--sources", required=True)
            command.add_argument("--request", required=True)
    arguments = parser.parse_args()
    try:
        if arguments.command == "export":
            sys.stdout.write(export_catalog(load_catalog(arguments.metrics)))
            return 0
        if arguments.command == "validate":
            catalog = load_catalog(arguments.metrics)
            payload: dict[str, object] = {"status": "ok", "metrics": [metric.name for metric in catalog.metrics]}
        elif arguments.command == "compile":
            compiled = compile_request(arguments.metrics, arguments.sources, read_json(arguments.request))
            payload = compiled.model_dump(mode="json", exclude={"source"})
        else:
            payload = execute(arguments.metrics, arguments.sources, read_json(arguments.request))
    except AdmissionError as error:
        payload = error.payload.model_dump(mode="json")
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
    return 2 if payload["status"] == "refused" else 0

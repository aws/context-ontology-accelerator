# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Imports in the rules modules sit at module top, not inside new functions."""

from __future__ import annotations

import ast
import inspect

import pytest
from coa_ontology import rules_store
from coa_ontology.catalog.routers import ontologies
from coa_ontology.validation.shapes import nl_generator

pytestmark = pytest.mark.unit

_FUNCTIONS = [
    (rules_store, "_norm_value"),
    (rules_store, "_turtle_atoms"),
    (rules_store, "published_rules_state"),
    (rules_store, "clear_published_rules"),
    (rules_store, "ontology_class_iris"),
    (rules_store, "compile_and_publish"),
    (nl_generator, "ontology_property_labels"),
    (ontologies, "_clear_rules_if_no_ontology_left"),
]


@pytest.mark.parametrize(("module", "name"), _FUNCTIONS, ids=[f"{m.__name__}.{n}" for m, n in _FUNCTIONS])
def test_function_has_no_local_import(module, name):
    """A module-level import is used, so the function body holds none."""
    tree = ast.parse(inspect.getsource(getattr(module, name)).lstrip())
    local = [n for n in ast.walk(tree) if isinstance(n, ast.Import | ast.ImportFrom)]
    assert local == []

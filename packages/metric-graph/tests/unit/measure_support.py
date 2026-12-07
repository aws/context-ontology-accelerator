# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synthetic graph measure inputs: dataset, segments, source policy and measures."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

SCHEMA = "https://example.test/fm/schema/"
ID = "https://example.test/fm/id/"
GRAPH = "https://example.test/fm/graph"
XSD = "http://www.w3.org/2001/XMLSchema#"
PLACED, AMOUNT, PRODUCT, WEIGHT, REGION, AFFINITY, TARGET, SKU, SCORE, UNITS = (
    SCHEMA + name
    for name in ("placed", "amount", "product", "weight", "region", "affinity", "target", "sku", "score", "units")
)
JAZZ, OPERA, BLUES = ID + "jazz", ID + "opera", ID + "blues"
CREDIT = SCHEMA + "credit"
CUSTOMER = SCHEMA + "Customer"  # the fixture's member class: every measure-route read needs one
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
DEFAULT = object()
MEMBER_SUBJECT = re.compile(r"(?<![\w:])((?:id:|_:)[A-Za-z0-9]+)\s+ex:(?:placed|affinity|region|accountType|credit)\b")
FLAG = SCHEMA + "flag"
CHANNEL, KIND, ACCOUNT, ORDER_TS, ORDER_DATE, LOCAL_TS = (
    SCHEMA + name for name in ("channel", "orderKind", "accountType", "orderTs", "orderDate", "orderLocalTs")
)
FILTER_PREDICATES = (CHANNEL, KIND, ACCOUNT, ORDER_TS, ORDER_DATE, LOCAL_TS)

BASE = """
id:C1 ex:region "West" ; ex:affinity id:i1 , id:i2 , id:i4 ; ex:placed id:O1 , id:O2 .
id:C2 ex:region "East" ; ex:affinity id:i3 ; ex:placed id:O3 , id:O5 .
id:C3 ex:region "West" ; ex:placed id:O4 .
id:i1 ex:target id:jazz ; ex:score "0.9"^^xsd:decimal . id:i2 ex:target id:jazz ; ex:score "0.6"^^xsd:decimal .
id:i3 ex:target id:jazz ; ex:score "0.8"^^xsd:decimal . id:i4 ex:target id:soccer ; ex:score "0.5"^^xsd:decimal .
id:O1 ex:amount "100.00"^^xsd:decimal ; ex:product id:P1 ; ex:weight "1.5"^^xsd:double ; ex:sku "A" .
id:O2 ex:amount "50.00"^^xsd:decimal ; ex:product id:P2 ; ex:weight "2.25"^^xsd:double ; ex:sku "B" .
id:O3 ex:amount "30.00"^^xsd:decimal ; ex:product id:P1 ; ex:weight "0.125"^^xsd:double ; ex:sku "A" .
id:O4 ex:amount "20.00"^^xsd:decimal ; ex:product id:P3 ; ex:weight "4.0"^^xsd:double ; ex:sku "C" .
id:O5 ex:product id:P2 ; ex:sku "B" .
"""

VARIANTS = {
    "FM": "",
    "SHARED_ORDER": "id:C2 ex:placed id:O1 .",
    "TWO_AMOUNTS": 'id:O1 ex:amount "90.00"^^xsd:decimal .',
    "MULTI_REGION": 'id:C1 ex:region "East" .',
    "NON_NUMERIC": 'id:C2 ex:placed id:O6 . id:O6 ex:amount "n/a" ; ex:product id:P1 .',
    "ILL_TYPED": 'id:C2 ex:placed id:O7 . id:O7 ex:amount "abc"^^xsd:decimal ; ex:product id:P1 .',
    "MISSING_REGION": "id:C5 ex:affinity id:i5 ; ex:placed id:O9 . id:i5 ex:target id:jazz . "
    'id:O9 ex:amount "40.00"^^xsd:decimal ; ex:product id:P1 .',
    "ALL_MISSING": "id:C6 ex:affinity id:i6 ; ex:placed id:O10 . id:i6 ex:target id:blues . "
    'id:O10 ex:amount "10.00"^^xsd:decimal ; ex:product id:P1 .',
    "BNODE_MEMBER": "_:anon ex:affinity id:i7 ; ex:placed id:O11 . id:i7 ex:target id:jazz . "
    'id:O11 ex:amount "5.00"^^xsd:decimal ; ex:product id:P1 .',
    "EAST_DUP_WEST_BNODE": 'id:O3 ex:amount "31.00"^^xsd:decimal . '
    '_:w ex:region "West" ; ex:affinity id:iw ; ex:placed id:Ow . id:iw ex:target id:jazz . '
    'id:Ow ex:amount "5.00"^^xsd:decimal .',
    "EAST_DUP_WEST_NA": 'id:O3 ex:amount "31.00"^^xsd:decimal . id:C1 ex:placed id:On . id:On ex:amount "n/a" .',
    "CANCEL_OUT": 'id:C1 ex:region "East" . id:C5 ex:affinity id:i5 ; ex:placed id:O9 . id:i5 ex:target id:jazz . '
    'id:O9 ex:amount "40.00"^^xsd:decimal ; ex:product id:P1 .',
    "DECIMAL_EXPONENT": 'id:C2 ex:placed id:Oe . id:Oe ex:amount "1e5"^^xsd:decimal ; ex:product id:P1 .',
    "UNITS": 'id:O1 ex:units "3"^^xsd:integer . id:O2 ex:units "2"^^xsd:integer . id:O3 ex:units "1.5"^^xsd:integer .',
    "FILTERS": 'id:O1 ex:channel "web" ; ex:orderKind "sale" . id:O2 ex:channel "store" ; ex:orderKind "sale" . '
    'id:O3 ex:channel "web" ; ex:orderKind "sale" . id:O4 ex:channel "store" ; ex:orderKind "sale" . '
    'id:O5 ex:channel "web" ; ex:orderKind "sale" . '
    'id:C1 ex:accountType "customer" ; ex:placed id:O11 . id:C2 ex:accountType "customer" . '
    'id:C3 ex:accountType "customer" . id:O11 ex:amount "5.00"^^xsd:decimal ; ex:channel "store" ; '
    'ex:orderKind "staff_comp" ; ex:product id:P1 . '
    'id:C4 ex:accountType "test" ; ex:region "West" ; ex:affinity id:i9 ; ex:placed id:O7 . id:i9 ex:target id:jazz ; '
    'ex:score "0.9"^^xsd:decimal . id:O7 ex:amount "999.00"^^xsd:decimal ; ex:channel "web" ; ex:orderKind "sale" ; '
    "ex:product id:P1 .",
    "TIMES": 'id:O1 ex:orderTs "2026-03-31T23:30:00Z"^^xsd:dateTime ; ex:orderDate "2026-03-31"^^xsd:date ; '
    'ex:orderLocalTs "2026-04-01T00:30:00"^^xsd:dateTime . '
    'id:O2 ex:orderTs "2026-06-30T23:30:00+00:00"^^xsd:dateTime ; ex:orderDate "2026-04-01"^^xsd:date ; '
    'ex:orderLocalTs "2026-04-15T12:00:00"^^xsd:dateTime . '
    'id:O3 ex:orderTs "2026-04-15T12:00:00+01:00"^^xsd:dateTime ; ex:orderDate "2026-04-15"^^xsd:date ; '
    'ex:orderLocalTs "2026-05-02T00:00:00"^^xsd:dateTime . '
    'id:O4 ex:orderTs "2026-02-10T10:00:00Z"^^xsd:dateTime ; ex:orderDate "2026-05-01"^^xsd:date ; '
    'ex:orderLocalTs "2026-02-10T10:00:00"^^xsd:dateTime . '
    'id:O5 ex:orderTs "2026-04-20T00:00:00Z"^^xsd:dateTime ; ex:orderDate "2026-04-10"^^xsd:date ; '
    'ex:orderLocalTs "2026-05-20T00:00:00"^^xsd:dateTime .',
    "SNAPSHOTS": 'id:O1 ex:orderDate "2026-04-30"^^xsd:date . id:O2 ex:orderDate "2026-06-30"^^xsd:date . '
    'id:O3 ex:orderDate "2026-06-30"^^xsd:date . id:O4 ex:orderDate "2026-08-31"^^xsd:date .',
    "CREDIT": 'id:C1 ex:credit "1000.00"^^xsd:decimal . id:C2 ex:credit "500.00"^^xsd:decimal . '
    'id:C3 ex:credit "200.00"^^xsd:decimal .',
    "CREDIT_TWICE": 'id:C1 ex:credit "1000.00"^^xsd:decimal , "900.00"^^xsd:decimal . '
    'id:C2 ex:credit "500.00"^^xsd:decimal .',
    "SKU_INT": 'id:C2 ex:placed id:O8 . id:O8 ex:amount "60.00"^^xsd:decimal ; ex:sku "7"^^xsd:integer .',
    "UNITS_CLEAN": 'id:O1 ex:units "3"^^xsd:integer . id:O2 ex:units "2"^^xsd:integer .',
    "AMOUNT_INT50": 'id:C2 ex:placed id:O9 . id:O9 ex:amount "50"^^xsd:integer .',
    "FLAGS": 'id:O1 ex:flag "true"^^xsd:boolean . id:O2 ex:flag "false"^^xsd:boolean . '
    'id:O3 ex:flag "maybe"^^xsd:boolean .',
    "FLAGS_CLEAN": 'id:O1 ex:flag "true"^^xsd:boolean . id:O2 ex:flag "false"^^xsd:boolean . '
    'id:O3 ex:flag "0"^^xsd:boolean .',
    "AVG_ROUNDING": "id:C7 ex:affinity id:i8 ; ex:placed id:D1 , id:D2 , id:D3 . id:i8 ex:target id:blues . "
    'id:D1 ex:amount "10.00"^^xsd:decimal . id:D2 ex:amount "10.00"^^xsd:decimal . '
    'id:D3 ex:amount "10.01"^^xsd:decimal .',
}

O3_TS = 'id:O3 ex:orderTs "2026-04-15T12:00:00+01:00"^^xsd:dateTime ;'
O3_DATE = 'ex:orderDate "2026-04-15"^^xsd:date ;'
O4_SNAPSHOT = 'id:O4 ex:orderDate "2026-08-31"^^xsd:date .'
O2_LOCAL = 'ex:orderLocalTs "2026-04-15T12:00:00"^^xsd:dateTime .'
VARIANTS.update(
    {
        "TIMES_NO_OFFSET": VARIANTS["TIMES"].replace(O3_TS, 'id:O3 ex:orderTs "2026-04-15T11:00:00"^^xsd:dateTime ;'),
        "TIMES_STRING": VARIANTS["TIMES"].replace(O3_TS, 'id:O3 ex:orderTs "2026-04-15T12:00:00+01:00" ;'),
        "TIMES_DATE": VARIANTS["TIMES"].replace(O3_TS, 'id:O3 ex:orderTs "2026-04-15"^^xsd:date ;'),
        "TIMES_ILL": VARIANTS["TIMES"].replace(O3_TS, 'id:O3 ex:orderTs "April"^^xsd:dateTime ;'),
        **{
            f"TIMES_TS_{name}": VARIANTS["TIMES"].replace(O3_TS, f'id:O3 ex:orderTs "{value}"^^xsd:dateTime ;')
            for name, value in (
                ("DAY30", "2026-02-30T12:00:00+01:00"),
                ("HOUR25", "2026-04-15T25:00:00+01:00"),
                ("MONTH13", "2026-13-15T12:00:00+01:00"),
                ("MINUTE61", "2026-04-15T12:61:00+01:00"),
                ("OFFSET99", "2026-04-15T12:00:00+99:00"),
            )
        },
        **{
            f"TIMES_DATE_{name}": VARIANTS["TIMES"].replace(O3_DATE, f"ex:orderDate {value} ;")
            for name, value in (
                ("DAY30", '"2026-02-30"^^xsd:date'),
                ("ZONE", '"2026-04-01Z"^^xsd:date'),
                ("DATETIME", '"2026-04-15T00:00:00Z"^^xsd:dateTime'),
            )
        },
        **{
            f"SNAPSHOTS_{name}": VARIANTS["SNAPSHOTS"].replace(O4_SNAPSHOT, f"id:O4 ex:orderDate {value} .")
            for name, value in (
                ("STRING", '"2026-08-31"'),
                ("STRING_LATE", '"2027-01-01"'),
                ("DATETIME", '"2026-08-31T00:00:00Z"^^xsd:dateTime'),
                ("DAY30", '"2026-02-30"^^xsd:date'),
            )
        },
        "TIMES_BAD_DATE_FACT": VARIANTS["TIMES"]
        + ' id:C1 ex:placed id:O8 . id:O8 ex:amount "60.00"^^xsd:decimal ; ex:orderDate "2026-13-45"^^xsd:date .',
        "TIMES_TWO_TS": VARIANTS["TIMES"] + ' id:O2 ex:orderTs "2026-05-01T00:00:00Z"^^xsd:dateTime .',
        "TIMES_LOCAL_OFFSET": VARIANTS["TIMES"].replace(
            O2_LOCAL, 'ex:orderLocalTs "2026-04-15T12:00:00Z"^^xsd:dateTime .'
        ),
    }
)
assert all(
    VARIANTS[name] != VARIANTS[name.split("_")[0]] for name in VARIANTS if name.startswith(("TIMES_", "SNAPSHOTS_"))
), "a time variant did not change its base"

POLICY = {
    PLACED: {"inverseFunctional": True},
    AMOUNT: {"functional": True, "datatypes": [XSD + "decimal"]},
    PRODUCT: {"functional": True, "iriValued": True},
    WEIGHT: {"functional": True, "datatypes": [XSD + "double"]},
    REGION: {"functional": True, "datatypes": [XSD + "string"]},
    AFFINITY: {"inverseFunctional": True},
    TARGET: {"functional": True, "iriValued": True},
    SCORE: {"functional": True, "datatypes": [XSD + "decimal"]},
}

MEASURES = {
    "measures": {
        "sum_amount": {"aggregate": "SUM", "fact": PLACED, "value": AMOUNT, "valueScale": 2},
        "avg_amount": {"aggregate": "AVG", "fact": PLACED, "value": AMOUNT, "valueScale": 2},
        "avg_amount_s2": {"aggregate": "AVG", "fact": PLACED, "value": AMOUNT, "valueScale": 2, "scale": 2},
        "min_amount": {"aggregate": "MIN", "fact": PLACED, "value": AMOUNT, "valueScale": 2},
        "max_amount": {"aggregate": "MAX", "fact": PLACED, "value": AMOUNT, "valueScale": 2},
        "order_count": {"aggregate": "COUNT_FACTS", "fact": PLACED},
        "product_count": {"aggregate": "COUNT_DISTINCT", "fact": PLACED, "key": PRODUCT},
        "sku_count": {"aggregate": "COUNT_DISTINCT", "fact": PLACED, "key": SKU},
        "sum_weight": {"aggregate": "SUM", "fact": PLACED, "value": WEIGHT},
        "avg_weight": {"aggregate": "AVG", "fact": PLACED, "value": WEIGHT},
        "min_weight": {"aggregate": "MIN", "fact": PLACED, "value": WEIGHT},
        "max_weight": {"aggregate": "MAX", "fact": PLACED, "value": WEIGHT},
    },
    "dimensions": {"region": {"predicate": REGION}},
}

ENTITY = {"type": "entity", "binding": {"kind": "iri"}}
SEGMENTS = [
    {
        "queryBackend": "SPARQL",
        "dataSourceId": "fm",
        "memberKey": "?member",
        "name": "interest",
        "body": f"?member <{AFFINITY}> ?helper .\n?helper <{TARGET}> ?topic .",
        "parameters": {"topic": ENTITY},
    },
    {
        "queryBackend": "SPARQL",
        "dataSourceId": "fm",
        "memberKey": "?member",
        "name": "interested_in",
        "body": f"?member <{AFFINITY}> ?helper .\n?helper <{TARGET}> ?topic .\n?helper <{SCORE}> ?score .\n"
        "FILTER (?score >= ?threshold)",
        "parameters": {
            "topic": ENTITY,
            "threshold": {
                "type": "number",
                "default": 0.5,
                "minimum": 0,
                "maximum": 1,
                "binding": {"kind": "literal", "datatype": XSD + "decimal"},
            },
        },
    },
    {
        "queryBackend": "SPARQL",
        "dataSourceId": "fm",
        "memberKey": "?member",
        "name": "buyers",
        "body": f"?member <{PLACED}> ?order .",
        "parameters": {},
    },
]


def catalog_yaml(extra_segments: tuple[dict[str, object], ...] = ()) -> str:
    bodies = " ".join(str(item["body"]) for item in (*SEGMENTS, *extra_segments))
    predicates = sorted({AFFINITY, TARGET, PLACED, SCORE, *re.findall(r"<([^>]+)>", bodies)})
    payload = {
        "profile": "coa.parameterized-metrics",
        "profileVersion": "0.1.0",
        "source": {"id": "fm", "graph": GRAPH, "allowedPredicates": predicates},
        "metrics": [*SEGMENTS, *extra_segments],
    }
    anchors = ", ".join(f"<{item}>" for item in sorted(set(re.findall(r"\?member <([^>]+)>", bodies))))
    metadata = (
        f"SELECT DISTINCT ?member WHERE {{ GRAPH <{GRAPH}> {{ ?member ?predicate ?object . "
        f"FILTER (?predicate IN ({anchors})) }} }}"
    )
    envelope = {
        "version": "0.2.0.dev0",
        "name": "fm_measures",
        "datasets": [{"name": "members", "source": metadata}],
        "custom_extensions": [{"vendor_name": "COA", "data": json.dumps(payload)}],
    }
    return yaml.safe_dump(envelope, sort_keys=False)


def write_fixture(
    tmp_path: Path,
    variant: str = "FM",
    *,
    policy: dict[str, object] | None = None,
    measures: dict[str, object] | None = None,
    max_groups: int = 1000,
    extra_predicates: tuple[str, ...] = (),
    extra_segments: tuple[dict[str, object], ...] = (),
    member_class: object = DEFAULT,
) -> tuple[Path, Path, Path]:
    """Write metrics YAML, source policy JSON, measure catalog JSON and the variant dataset; return the three paths.

    Every member (a subject of placed, affinity, region, accountType or credit) is typed CUSTOMER. A measure catalog
    that names no memberClass gets CUSTOMER, unless member_class=None leaves it out.
    """
    trig = tmp_path / "fm.trig"
    data = f"{BASE}\n{VARIANTS[variant]}"
    typed = " ".join(sorted({f"{member} a <{CUSTOMER}> ." for member in MEMBER_SUBJECT.findall(data)}))
    trig.write_text(
        f"@prefix ex: <{SCHEMA}> . @prefix id: <{ID}> . @prefix xsd: <{XSD}> .\n<{GRAPH}> {{\n{data}\n{typed}\n}}\n"
    )
    metrics = tmp_path / "metrics.yaml"
    metrics.write_text(catalog_yaml(extra_segments))
    sources = tmp_path / "sources.json"
    trusted = sorted(
        {PLACED, AMOUNT, PRODUCT, WEIGHT, REGION, AFFINITY, TARGET, SKU, SCORE, UNITS, RDF_TYPE, *extra_predicates}
    )
    sources.write_text(
        json.dumps(
            {
                "sources": {
                    "fm": {
                        "dataset_path": str(trig),
                        "graph": GRAPH,
                        "allowed_predicates": trusted,
                        "max_rows": 100,
                        "timeout_seconds": 20,
                        "predicate_policy": POLICY if policy is None else policy,
                        "max_groups": max_groups,
                    }
                }
            }
        )
    )
    catalog = tmp_path / "measures.json"
    chosen = dict(MEASURES if measures is None else measures)
    if member_class is DEFAULT:
        chosen.setdefault("memberClass", CUSTOMER)
    elif member_class is not None:
        chosen["memberClass"] = member_class
    catalog.write_text(json.dumps(chosen))
    return metrics, sources, catalog


def interest(topic: str = JAZZ) -> dict[str, object]:
    return {"segment": "interest", "params": {"topic": topic}}


def request(metric: str, *segments: dict[str, object], group_by: str | None = None) -> dict[str, object]:
    value: dict[str, object] = {"segments": list(segments) or [interest()], "metrics": [metric]}
    if group_by is not None:
        value["groupBy"] = [{"field": group_by}]
    return value

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Entities (member spaces) with a typed identity.

The identity is a tagged union. Each kind has its own members, and a kind the server
does not implement is refused rather than read as one it does: an SQL key is never an
IRI, and the reverse.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from coa_common.governed_model import _shape
from coa_common.governed_model.refusals import UNSUPPORTED_KIND, ModelError


@dataclass(frozen=True)
class SqlKeyIdentity:
    """Members are the key values of one dataset."""

    dataset: str
    key: tuple[str, ...]


@dataclass(frozen=True)
class RdfIriIdentity:
    """Members are the IRIs of one graph class, bound to one variable."""

    class_iri: str
    member_variable: str


Identity = SqlKeyIdentity | RdfIriIdentity


@dataclass(frozen=True)
class Entity:
    """A stored member space: identity, member-level dimensions and matching hints."""

    entity_id: str
    name: str
    identity: Identity
    dimensions: tuple[str, ...] = ()
    subject: tuple[str, ...] = ()
    numeric: tuple[str, ...] = ()


def _sql_key(doc: Any) -> SqlKeyIdentity:
    _shape.members(doc, "identity", ("kind", "dataset", "key"))
    key = tuple(_shape.ident(k, "identity.key[]") for k in _shape.listed(doc["key"], "identity.key"))
    return SqlKeyIdentity(_shape.ident(doc["dataset"], "identity.dataset"), key)


def _rdf_iri(doc: Any) -> RdfIriIdentity:
    _shape.members(doc, "identity", ("kind", "class", "memberVariable"))
    return RdfIriIdentity(_shape.iri(doc["class"], "identity.class"), _shape.ident(doc["memberVariable"], "variable"))


_IDENTITY_DECODERS: dict[str, Callable[[Any], Identity]] = {"SQL_KEY": _sql_key, "RDF_IRI": _rdf_iri}


def decode_identity(value: Any) -> Identity:
    """Decode one identity by its exact kind tag."""
    doc = _shape.mapping(value, "identity")
    kind = doc.get("kind")
    decoder = _IDENTITY_DECODERS.get(kind) if isinstance(kind, str) else None
    if decoder is None:
        raise ModelError(UNSUPPORTED_KIND, f"identity kind {doc.get('kind')!r} is not implemented")
    return decoder(doc)


def _names(value: Any, where: str) -> tuple[str, ...]:
    return tuple(_shape.text(v, f"{where}[]") for v in _shape.listed(value, where, allow_empty=True))


def decode_entity(value: Any, entity_id: str) -> Entity:
    """Admit an entity document (lookup-free checks only), or raise ``ModelError``."""
    doc = _shape.mapping(value, "entity")
    _shape.members(doc, "entity", ("name", "identity"), ("dimensions", "matching"))
    matching = _shape.mapping(doc.get("matching", {}), "entity.matching")
    _shape.members(matching, "entity.matching", (), ("subject", "numeric"))
    return Entity(
        entity_id=entity_id,
        name=_shape.ident(doc["name"], "entity.name"),
        identity=decode_identity(doc["identity"]),
        dimensions=tuple(_shape.qualified(d, "entity.dimensions[]") for d in _names(doc.get("dimensions", []), "dims")),
        subject=_names(matching.get("subject", []), "entity.matching.subject"),
        numeric=_names(matching.get("numeric", []), "entity.matching.numeric"),
    )


def encode_identity(identity: Identity) -> dict[str, Any]:
    """The tagged stored form of an identity."""
    if isinstance(identity, SqlKeyIdentity):
        return {"kind": "SQL_KEY", "dataset": identity.dataset, "key": list(identity.key)}
    return {"kind": "RDF_IRI", "class": identity.class_iri, "memberVariable": identity.member_variable}


def encode_entity(entity: Entity) -> dict[str, Any]:
    """The canonical stored document (the id lives on the envelope, not in the document)."""
    return {
        "name": entity.name,
        "identity": encode_identity(entity.identity),
        "dimensions": list(entity.dimensions),
        "matching": {"subject": list(entity.subject), "numeric": list(entity.numeric)},
    }

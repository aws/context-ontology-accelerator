# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Security tests for the ontologies router: error opacity and storage path containment."""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit


class TestHTTPErrorMessageSanitization:
    """CWE-209: httpx errors must be caught and NOT appear in 502 response body."""

    def test_fetch_error_returns_opaque_502(self):
        import httpx
        from coa_ontology.catalog.routers import ontologies
        from fastapi import HTTPException

        graph = MagicMock()
        graph.get_ontology.return_value = {"format": "turtle", "uri": "o", "source_url": "https://example.com/o.ttl"}
        with (
            patch.object(ontologies, "_graph", return_value=graph),
            patch.object(
                ontologies,
                "_resolve_and_validate_url",
                return_value=("https://93.184.216.34:443/o.ttl", "example.com", "443"),
            ),
            patch("httpx.Client") as client_cls,
            pytest.raises(HTTPException) as exc,
        ):
            client_cls.return_value.__enter__.return_value.stream.side_effect = httpx.ConnectError(
                "Connection refused to internal IP 10.0.1.42:443"
            )
            ontologies.fetch_ontology_from_source("o", None, namespace="ns")

        assert exc.value.status_code == 502
        assert exc.value.detail == "Failed to fetch source_url: upstream request failed"


class TestStorageRootContainment:
    """``_is_within_storage_root`` is the single containment predicate.

    Two call sites depend on it: the ``/download`` local-file fallback and
    ``_persist_upload`` (which the ``source_url`` fetch also writes through).
    """

    def test_sibling_directory_sharing_the_root_prefix_is_outside(self, tmp_path, monkeypatch):
        """The case a ``startswith`` check gets wrong."""
        from coa_ontology.catalog.routers import ontologies

        root = tmp_path / "ontologies"
        root.mkdir()
        evil = tmp_path / "ontologies-evil"
        evil.mkdir()
        monkeypatch.setattr(ontologies, "ONTOLOGY_STORAGE_PATH", str(root))

        assert ontologies._is_within_storage_root(str(evil / "x.ttl")) is False
        assert str(evil).startswith(str(root)), "precondition: prefix check would pass"

    def test_paths_inside_the_root_are_accepted(self, tmp_path, monkeypatch):
        from coa_ontology.catalog.routers import ontologies

        root = tmp_path / "ontologies"
        (root / "ns").mkdir(parents=True)
        monkeypatch.setattr(ontologies, "ONTOLOGY_STORAGE_PATH", str(root))

        assert ontologies._is_within_storage_root(str(root)) is True
        assert ontologies._is_within_storage_root(str(root / "ns" / "o.ttl")) is True

    def test_symlink_escaping_the_root_is_rejected(self, tmp_path, monkeypatch):
        from coa_ontology.catalog.routers import ontologies

        root = tmp_path / "ontologies"
        root.mkdir()
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        (root / "link.ttl").symlink_to(outside / "secret.ttl")
        monkeypatch.setattr(ontologies, "ONTOLOGY_STORAGE_PATH", str(root))

        assert ontologies._is_within_storage_root(str(root / "link.ttl")) is False


class TestPersistUploadPathTraversal:
    """CWE-22: ``_persist_upload`` writes to a caller-influenced path.

    ``namespace`` and ``identifier`` both originate from request input, so the
    resolved destination must always stay inside ``ONTOLOGY_STORAGE_PATH``.
    """

    @pytest.fixture()
    def storage_root(self, tmp_path, monkeypatch):
        from coa_ontology.catalog.routers import ontologies

        root = tmp_path / "ontologies"
        root.mkdir()
        monkeypatch.setattr(ontologies, "ONTOLOGY_STORAGE_PATH", str(root))
        return root

    @pytest.mark.parametrize(
        "namespace",
        [
            "../escape",
            "..",
            "a/../../b",
            "ns/sub",
            "ns\x00",
            "/abs",
            ".",
            # Python's ``$`` also matches just before a trailing newline, so an
            # unanchored ``re.match`` would accept this and create a directory
            # whose name ends in a newline.
            "ns\n",
        ],
    )
    def test_traversal_namespaces_are_rejected(self, namespace, storage_root):
        from coa_ontology.catalog.routers.ontologies import _persist_upload

        with pytest.raises(ValueError):
            _persist_upload(namespace, "ont", b"data", "turtle")

    @pytest.mark.parametrize(
        "identifier",
        [
            "../../../etc/passwd",
            "..",
            ".",
            "/etc/passwd",
            "sub/../../../evil",
            "",
        ],
    )
    def test_traversal_identifiers_stay_inside_the_namespace_dir(self, identifier, storage_root):
        """A hostile ontology id must never escape — it is slugified, not honoured."""
        from coa_ontology.catalog.routers.ontologies import _persist_upload

        dest = _persist_upload("myns", identifier, b"data", "turtle")

        root = os.path.realpath(str(storage_root))
        ns_dir = os.path.realpath(str(storage_root / "myns"))
        # Containment asserted via commonpath rather than by recomputing the
        # source's own dirname check, which would be circular.
        assert os.path.commonpath([root, os.path.realpath(dest)]) == root
        # The file landed in the namespace dir, and the id contributed only a
        # single flat filename component (no separators survived slugification).
        assert os.path.realpath(dest) == os.path.join(ns_dir, os.path.basename(dest))
        assert os.sep not in os.path.basename(dest)
        assert os.path.isfile(dest)

    def test_symlinked_namespace_escaping_to_sibling_prefix_is_rejected(self, tmp_path, monkeypatch):
        """A namespace symlinked to ``/…/ontologies-evil`` must be rejected.

        This is the input that separates the two containment strategies. With a
        root of ``/…/ontologies``, the resolved ``/…/ontologies-evil`` still
        satisfies ``ns_dir.startswith(root)`` — a sibling whose name merely
        begins with the root — but fails a component-wise ``commonpath``
        comparison. Without the symlink the two agree, so a plain
        ``mkdir``-based test would pass against either implementation and prove
        nothing.
        """
        from coa_ontology.catalog.routers import ontologies

        root = tmp_path / "ontologies"
        root.mkdir()
        evil = tmp_path / "ontologies-evil"
        evil.mkdir()
        (root / "ns").symlink_to(evil)
        monkeypatch.setattr(ontologies, "ONTOLOGY_STORAGE_PATH", str(root))

        with pytest.raises(ValueError, match="Path traversal"):
            ontologies._persist_upload("ns", "ont", b"data", "turtle")
        assert not list(evil.iterdir()), "nothing may be written outside the storage root"

    def test_distinct_ontology_iris_do_not_collide_on_one_filename(self, storage_root):
        """Ontology ids are IRIs that often differ only before the last ``/``.

        Slugifying just the basename would map ``https://schema.org/``,
        ``http://purl.org/dc/terms/`` and ``http://xmlns.com/foaf/0.1/`` all to
        the same file, so each upload would silently overwrite the previous
        ontology's bytes and every registry row would point at one file.
        """
        from coa_ontology.catalog.routers.ontologies import _persist_upload

        ids = [
            "https://schema.org/",
            "http://purl.org/dc/terms/",
            "http://xmlns.com/foaf/0.1/",
            "http://ex.org/induced#",
            "http://other.org/x/induced#",
        ]
        dests = {i: _persist_upload("myns", i, i.encode(), "turtle") for i in ids}

        assert len(set(dests.values())) == len(ids), f"slug collision: {dests}"
        # Each file still holds its own ontology's bytes.
        for identifier, path in dests.items():
            with open(path, "rb") as fh:
                assert fh.read() == identifier.encode()

    def test_ids_sharing_a_200_char_prefix_do_not_collide(self, storage_root):
        """Truncation alone would merge ids that differ only past 200 chars."""
        from coa_ontology.catalog.routers.ontologies import _persist_upload

        prefix = "http://example.com/" + "x" * 195
        a = _persist_upload("myns", f"{prefix}/alpha", b"A", "turtle")
        b = _persist_upload("myns", f"{prefix}/beta", b"B", "turtle")

        assert a != b
        with open(a, "rb") as fh:
            assert fh.read() == b"A"
        with open(b, "rb") as fh:
            assert fh.read() == b"B"

    def test_short_ids_keep_their_natural_filename(self, storage_root):
        """The digest suffix must apply ONLY when truncation happens.

        Appending it unconditionally would rename every existing ontology file.
        """
        from coa_ontology.catalog.routers.ontologies import _persist_upload

        dest = _persist_upload("myns", "https://schema.org/", b"data", "turtle")
        assert os.path.basename(dest) == "https_schema.org_.ttl"

    def test_valid_upload_round_trips(self, storage_root):
        from coa_ontology.catalog.routers.ontologies import _persist_upload

        dest = _persist_upload("myns", "http://example.com/my-ont", b"payload", "turtle")

        assert os.path.isfile(dest)
        with open(dest, "rb") as fh:
            assert fh.read() == b"payload"
        assert dest.endswith(".ttl")


class TestFetchDestinationIsNamespaceScoped:
    """CWE-668: ``/fetch`` must cache bytes under the caller's namespace dir."""

    def _fetch(self, ontology_id, namespace, body_bytes):
        """Drive ``fetch_ontology_from_source`` with the network stubbed out.

        Returns the ``file_path`` the endpoint recorded on the registry.
        """
        from coa_ontology.catalog.routers import ontologies

        graph = MagicMock()
        graph.get_ontology.return_value = {
            "format": "turtle",
            "uri": ontology_id,
            "source_url": "https://example.com/o.ttl",
        }

        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {"content-type": "text/turtle"}
        resp.iter_bytes.return_value = [body_bytes]

        with (
            patch.object(ontologies, "_graph", return_value=graph),
            patch.object(
                ontologies,
                "_resolve_and_validate_url",
                return_value=("https://93.184.216.34:443/o.ttl", "example.com", "443"),
            ),
            patch("httpx.Client") as client_cls,
        ):
            client_cls.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = resp
            ontologies.fetch_ontology_from_source(ontology_id, None, namespace=namespace)

        return graph.update_ontology.call_args[0][1]["file_path"]

    @pytest.fixture()
    def storage_root(self, tmp_path, monkeypatch):
        from coa_ontology.catalog.routers import ontologies

        root = tmp_path / "ontologies"
        root.mkdir()
        monkeypatch.setattr(ontologies, "ONTOLOGY_STORAGE_PATH", str(root))
        return root

    def test_two_namespaces_fetching_one_id_do_not_share_a_file(self, storage_root):
        ontology_id = "https://schema.org/"

        a = self._fetch(ontology_id, "nsa", b"<http://a> a <http://x> .")
        b = self._fetch(ontology_id, "nsb", b"<http://b> a <http://x> .")

        assert a != b, "both namespaces cached the same ontology id to one file"
        assert os.path.dirname(a) == os.path.realpath(str(storage_root / "nsa"))
        assert os.path.dirname(b) == os.path.realpath(str(storage_root / "nsb"))
        # Each namespace still holds its own bytes (the leak is a content swap,
        # not just a shared name).
        with open(a, "rb") as fh:
            assert fh.read() == b"<http://a> a <http://x> ."
        with open(b, "rb") as fh:
            assert fh.read() == b"<http://b> a <http://x> ."
        # Nothing loose in the shared root.
        assert sorted(p.name for p in storage_root.iterdir()) == ["nsa", "nsb"]

    def test_traversal_namespace_is_rejected_before_any_write(self, storage_root):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            self._fetch("https://schema.org/", "../escape", b"<http://a> a <http://x> .")

        assert exc.value.status_code == 400
        assert not list(storage_root.iterdir())

    def test_traversal_ontology_id_is_slugified_not_rejected(self, storage_root):
        """A traversal-shaped ontology id is neutralised, not refused.

        Unlike the namespace (matched against ``[a-zA-Z0-9_\\-]+`` and rejected
        outright), the id is caller-supplied IRI text that must survive as a
        filename, so ``/`` is substituted away — ``../../etc/passwd`` becomes the
        flat name ``.._.._etc_passwd.ttl``. The write therefore succeeds INSIDE
        the namespace dir. What matters is that no separator survives to escape.
        """
        dest = self._fetch("../../etc/passwd", "validns", b"<http://a> a <http://x> .")

        ns_dir = os.path.realpath(str(storage_root / "validns"))
        assert os.path.dirname(dest) == ns_dir
        assert os.sep not in os.path.basename(dest)
        assert sorted(p.name for p in storage_root.iterdir()) == ["validns"]

    def test_symlinked_destination_file_is_rejected(self, storage_root, tmp_path):
        """The resolved-dest check is what actually yields a 400 for the id.

        A symlink planted at the destination filename resolves outside the
        namespace dir, so ``dirname(dest) != ns_dir`` trips and the endpoint
        must refuse rather than write through the link. This is the only
        reachable path to that branch — see the slugification test above.
        """
        from fastapi import HTTPException

        outside = tmp_path / "outside.ttl"
        ns_dir = storage_root / "validns"
        ns_dir.mkdir()
        (ns_dir / "https_schema.org_.ttl").symlink_to(outside)

        with pytest.raises(HTTPException) as exc:
            self._fetch("https://schema.org/", "validns", b"<http://a> a <http://x> .")

        assert exc.value.status_code == 400
        assert not outside.exists(), "nothing may be written through the symlink"

    def test_filesystem_failure_returns_500_not_a_bare_oserror(self, storage_root, monkeypatch):
        """A disk/permission failure must surface as a handled 500."""
        from coa_ontology.catalog.routers import ontologies
        from fastapi import HTTPException

        def boom(*_args, **_kwargs):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(ontologies, "_persist_upload", boom)

        with pytest.raises(HTTPException) as exc:
            self._fetch("https://schema.org/", "validns", b"<http://a> a <http://x> .")

        assert exc.value.status_code == 500
        assert "No space left" not in str(exc.value.detail), "OS error text must not reach the client"


class TestFetchRefusesRemoteJsonLdContext:
    """CWE-918: a fetched JSON-LD document must not make rdflib fetch its @context.

    The fetch itself goes to a checked, pinned public address; a context by reference
    would be loaded by rdflib with none of those checks, so the parse is refused and
    recorded as a parse error.
    """

    def test_a_context_by_reference_is_not_loaded(self, tmp_path, monkeypatch):
        import json

        from coa_ontology.catalog.routers import ontologies

        monkeypatch.setattr(ontologies, "ONTOLOGY_STORAGE_PATH", str(tmp_path))
        graph = MagicMock()
        graph.get_ontology.return_value = {
            "format": "json-ld",
            "uri": "https://example.com/o",
            "source_url": "https://example.com/o.jsonld",
        }
        body = json.dumps(
            {
                "@context": "http://169.254.169.254/latest/meta-data/",
                "@graph": [{"@id": "https://example.com/o#A", "@type": "http://www.w3.org/2002/07/owl#Class"}],
            }
        ).encode()
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {"content-type": "application/ld+json"}
        resp.iter_bytes.return_value = [body]

        with (
            patch.object(ontologies, "_graph", return_value=graph),
            patch.object(
                ontologies,
                "_resolve_and_validate_url",
                return_value=("https://93.184.216.34:443/o.jsonld", "example.com", "443"),
            ),
            patch("httpx.Client") as client_cls,
            patch(
                "rdflib.plugins.shared.jsonld.context.source_to_json",
                side_effect=AssertionError("rdflib loaded a remote context"),
            ) as loader,
        ):
            client_cls.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = resp
            ontologies.fetch_ontology_from_source("https://example.com/o", None, namespace="nsa")

        loader.assert_not_called()
        assert graph.update_ontology.call_args[0][1]["parse_status"] == "parse_error"


class TestDownloadFallbackContainment:
    """CWE-22: ``/download`` local-file fallback opens a registry-supplied path.

    When the graph backend has no Turtle to export, ``download_ontology_file``
    falls back to reading the ``file_path`` recorded on the ontology registry.
    That path is resolved with ``realpath`` and checked against
    ``ONTOLOGY_STORAGE_PATH`` before the ``open(real_fp)`` sink — a path that
    escapes the storage root is refused with 403, never read or offloaded.
    ``TestStorageRootContainment`` covers the predicate; this exercises the
    route wiring to it at the actual sink.
    """

    @pytest.fixture()
    def storage_root(self, tmp_path, monkeypatch):
        from coa_ontology.catalog.routers import ontologies

        root = tmp_path / "ontologies"
        root.mkdir()
        monkeypatch.setattr(ontologies, "ONTOLOGY_STORAGE_PATH", str(root))
        return root

    def test_registry_file_path_escaping_the_root_is_refused(self, storage_root, tmp_path):
        """An existing file outside the storage root must not be read out."""
        from coa_ontology.catalog.routers import ontologies
        from fastapi import HTTPException

        outside = tmp_path / "secret.ttl"
        outside.write_text("@prefix ex: <http://ex/> . ex:S a ex:Secret .", encoding="utf-8")

        graph = MagicMock()
        graph.get_graph_turtle.return_value = None  # force the local-file fallback

        with (
            patch.object(ontologies, "_graph", return_value=graph),
            patch.object(
                ontologies.dynamo_store,
                "get_ontology_registry",
                return_value={"file_path": str(outside)},
            ),
            patch.object(ontologies.dynamo_store, "write_and_presign_ontology_download") as offload,
            pytest.raises(HTTPException) as exc,
        ):
            ontologies.download_ontology_file("http://ex/onto", namespace="ns")

        assert exc.value.status_code == 403
        offload.assert_not_called()  # nothing outside the root is read or offloaded

    @pytest.mark.parametrize(
        ("where", "namespace"),
        [
            pytest.param("nsb", "nsa", id="another namespace's directory"),
            pytest.param("", "nsa", id="loose in the shared root"),
            pytest.param("nsb", "nsa/../nsb", id="namespace with a traversal"),
        ],
    )
    def test_registry_file_path_outside_the_namespace_is_refused(self, storage_root, where, namespace):
        """Inside the storage root is not enough: the file must be in the caller's namespace dir."""
        from coa_ontology.catalog.routers import ontologies
        from fastapi import HTTPException

        other = storage_root / where / "o.ttl"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("@prefix ex: <http://ex/> . ex:B a ex:Secret .", encoding="utf-8")

        graph = MagicMock()
        graph.get_graph_turtle.return_value = None

        with (
            patch.object(ontologies, "_graph", return_value=graph),
            patch.object(ontologies.dynamo_store, "get_ontology_registry", return_value={"file_path": str(other)}),
            patch.object(ontologies.dynamo_store, "write_and_presign_ontology_download") as offload,
            pytest.raises(HTTPException) as exc,
        ):
            ontologies.download_ontology_file("http://ex/onto", namespace=namespace)

        assert exc.value.status_code == 403
        assert "not in this namespace's storage directory" in exc.value.detail
        offload.assert_not_called()

    def test_registry_file_path_inside_the_root_is_served(self, storage_root):
        """In-root case still works — the guard is containment, not a blanket deny."""
        from coa_ontology.catalog.routers import ontologies

        inside = storage_root / "ns" / "o.ttl"
        inside.parent.mkdir(parents=True)
        inside.write_text("@prefix ex: <http://ex/> . ex:A a ex:Class .", encoding="utf-8")

        graph = MagicMock()
        graph.get_graph_turtle.return_value = None

        with (
            patch.object(ontologies, "_graph", return_value=graph),
            patch.object(
                ontologies.dynamo_store,
                "get_ontology_registry",
                return_value={"file_path": str(inside)},
            ),
            patch.object(
                ontologies.dynamo_store,
                "write_and_presign_ontology_download",
                return_value="https://s3.example/presigned",
            ) as offload,
        ):
            result = ontologies.download_ontology_file("http://ex/onto", namespace="ns")

        assert result["downloadUrl"] == "https://s3.example/presigned"
        # The bytes offloaded are the in-root file's own contents.
        assert "ex:A" in offload.call_args[0][2]

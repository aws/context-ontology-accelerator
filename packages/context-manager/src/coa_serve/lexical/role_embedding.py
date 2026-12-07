# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The lexical retriever's LlamaIndex embedding on the dedicated Bedrock role.

Serve-local on purpose: coa_common's picklable adapter stays factory-free, and this one is never pickled.
"""

from __future__ import annotations

import threading

from coa_common.embeddings import BedrockEmbedder
from llama_index.core.base.embeddings.base import BaseEmbedding
from pydantic import PrivateAttr

from ..clients.bedrock import role_embedder

# One lock for every instance: racing lexical threads build one embedder.
_BUILD_LOCK = threading.Lock()


class RoleEmbedding(BaseEmbedding):
    """Query and text embeddings through serve's role embedder."""

    embed_model_id: str
    embed_dimensions: int
    embed_region: str
    _embedder: BedrockEmbedder | None = PrivateAttr(default=None)

    def _get_embedder(self) -> BedrockEmbedder:
        if self._embedder is None:
            with _BUILD_LOCK:
                if self._embedder is None:
                    self._embedder = role_embedder(self.embed_model_id, self.embed_region, self.embed_dimensions)
        return self._embedder

    def _get_query_embedding(self, query: str) -> list[float]:
        return self._get_embedder().embed_query(query)

    async def _aget_query_embedding(self, query: str) -> list[float]:
        return self._get_embedder().embed_query(query)

    def _get_text_embedding(self, text: str) -> list[float]:
        return self._get_embedder().embed_document(text)

    async def _aget_text_embedding(self, text: str) -> list[float]:
        return self._get_embedder().embed_document(text)

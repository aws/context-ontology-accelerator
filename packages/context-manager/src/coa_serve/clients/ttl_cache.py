# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Re-export shim: ``TtlLruCache`` moved to ``coa_common.ttl_cache``.

The bounded, TTL-expiring LRU cache now lives in the shared ``coa-common`` library
so the relocated runtime SHACL validator core (``coa_common.shacl``) can use it
without depending on serve. This shim ALIASES the serve module name onto the relocated
``coa_common`` module object (not an ``import *`` copy): after import,
``coa_serve.clients.ttl_cache`` IS ``coa_common.ttl_cache`` — the same module object —
so ``from ..clients.ttl_cache import TtlLruCache`` and
``from coa_serve.clients.ttl_cache import TtlLruCache`` both still resolve and any
monkeypatch of a module-level name shares one namespace. Import from
``coa_common.ttl_cache`` in new code.
"""

from __future__ import annotations

import sys

from coa_common import ttl_cache as _relocated

sys.modules[__name__] = _relocated

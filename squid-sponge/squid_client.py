"""squid_client: compatibility shim.

The squid-os input-gateway client now lives in squid-core. Existing
imports (`import squid_client`) keep working; this module is a thin alias
for `squid_core.client` so attribute writes (BIN, send, ...) stay visible
to every importer.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'squid-core'))
from squid_core import client as _client  # noqa: F401

sys.modules[__name__] = _client

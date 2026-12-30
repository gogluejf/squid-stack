"""squid_client: compatibility shim.

The squid-os input-gateway client now lives in stack-core. Existing
imports (`import squid_client`) keep working; this module is a thin alias
for `stack_core.client` so attribute writes (BIN, send, ...) stay visible
to every importer.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'stack-core'))
from stack_core import client as _client  # noqa: F401

sys.modules[__name__] = _client

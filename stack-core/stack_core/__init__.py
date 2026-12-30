"""stack-core: the shared voice pipeline, in one place.

Skins (squid-sponge on the desktop, squid-gateway on a server) trigger
captures; this package does Hex capture, transcription, and Squid-OS
delivery. No display, no audio math, no filesystem inbox.

    from stack_core import Coordinator, HexCapture, Delivery

    core = Coordinator(HexCapture(), Delivery(), mode_check=my_mode_check)
    core.start()                    # hex dictation start (live mic)
    result = core.stop()            # hex dictation stop --print -> deliver
    result = core.transcribe_bytes(wav)   # hex transcribe --json -> deliver
"""

from .client import *  # noqa: F401,F403  (squid-os input gateway client)
from .delivery import (  # noqa: F401
    Delivery,
    append_outbox,
    update_outbox,
    purge_outbox,
    STATE_DIR,
    DEFAULT_OUTBOX,
    DEFAULT_CONSUMED,
    LEGACY_STATUSES,
    RETRYABLE_STATUSES,
    TERMINAL_STATUSES,
)
from .hex_capture import (  # noqa: F401
    HexCapture,
    NO_SPEECH_EXIT,
    uses_custom_microphone,
)
from .coordinator import (  # noqa: F401
    Coordinator,
    CaptureResult,
    CaptureError,
)

__all__ = [
    'Coordinator', 'CaptureResult', 'CaptureError',
    'HexCapture', 'NO_SPEECH_EXIT', 'uses_custom_microphone',
    'Delivery', 'append_outbox', 'update_outbox', 'purge_outbox',
    'STATE_DIR', 'DEFAULT_OUTBOX', 'DEFAULT_CONSUMED',
    'LEGACY_STATUSES', 'RETRYABLE_STATUSES', 'TERMINAL_STATUSES',
]

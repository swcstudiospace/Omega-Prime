"""VPS leaf publisher: outbox-backed daemon and its feed sources.

The leaf is produce-only. Sources append CloudEvents to one durable
SQLite outbox; the daemon relays them to the hub through the tunnel
endpoint with the Phase 105 library's delivery semantics (broker dedup
by outbox sequence id, event-woken relay, no polling anywhere).
"""

from __future__ import annotations

#: Producer identity shared by the leaf daemon's outbox and the job wrapper.
LEAF_PRODUCER_NAME = "omega-eventstream-leaf"

__all__ = ["LEAF_PRODUCER_NAME"]

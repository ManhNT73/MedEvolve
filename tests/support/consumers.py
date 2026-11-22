"""Fake downstream consumer used only for contract/idempotency tests."""
import json

from medevolve.ingestion.handoff import validate_event
from medevolve.ingestion.models import utcnow


def consume_outbox(state, artifacts):
    counts = {"extraction": 0, "revalidation": 0}
    for row in state.rows("SELECT * FROM outbox_events ORDER BY created_at,event_id"):
        event = json.loads(row["payload"])
        if row["event_type"] == "document.version.created":
            kind = "extraction"
        elif row["event_type"] in {"document.version.superseded", "document.current_version.changed", "document.source_removed"}:
            kind = "revalidation"
        else:
            continue
        validate_event(state, artifacts, event)
        with state.transaction():
            if state.one("SELECT event_id FROM consumer_receipts WHERE consumer=? AND event_id=?", (kind, row["event_id"])):
                continue
            state.db.execute("INSERT INTO consumer_receipts VALUES(?,?,?)", (kind, row["event_id"], utcnow()))
            state.db.execute("UPDATE outbox_events SET delivery_status='ACKED' WHERE event_id=?", (row["event_id"],))
            counts[kind] += 1
    return counts

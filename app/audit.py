"""Minimal structured order audit output; never include credentials or request bodies."""
import json
from datetime import datetime, timezone


def audit_order(action, outcome, user_id=None, order_id=None, reason=None, **fields):
    event = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "outcome": outcome,
        "user_id": user_id,
        "order_id": order_id,
        "reason": reason,
        **fields,
    }
    print(json.dumps(event, ensure_ascii=True), flush=True)

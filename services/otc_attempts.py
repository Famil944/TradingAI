"""Persisted cycle length keeps old forecasts on their original rules."""
LIVE_ATTEMPTS = 4

def attempt_limit(row):
    seconds = row.get("seconds") or row.get("cycle_seconds")
    if seconds and row.get("expires_at") is not None and row.get("entry_at") is not None:
        count = (row["expires_at"]-row["entry_at"])/seconds
        if count in (3,4,5):
            return int(count)
    return 3

"""Back off idempotent card edits; never retry an ambiguous new signal send."""
from aiogram.exceptions import TelegramBadRequest


def edit_unavailable(exc):
    return isinstance(exc, TelegramBadRequest) and any(
        reason in str(exc).lower() for reason in (
            "message to edit not found", "message can't be edited", "message_id_invalid"
        )
    )


class EditRetry:
    def __init__(self):
        self.failures = 0
        self.next_at = 0

    def ready(self, now):
        return now >= self.next_at

    def success(self):
        self.failures = 0
        self.next_at = 0

    def failed(self, now, exc):
        self.failures += 1
        delay = min(60, 5 * 2 ** min(self.failures - 1, 4))
        retry_after = getattr(exc, "retry_after", 0)
        if isinstance(retry_after, (float, int)):
            delay = max(delay, retry_after)
        self.next_at = now + delay

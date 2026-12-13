"""Manual production gate; never automatically promote an in-sample winner."""
from datetime import datetime
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
SCHEDULE_NOTICE = "Первые входы с 12:00 до 13:00 МСК на паузе. В 13:00 входы разрешены."


def entry_allowed(entry_at):
    return datetime.fromtimestamp(entry_at, MSK).hour != 12


LIVE_VERSION = "selected-triple-s2-m1-four-v1"
S5_LIVE_VERSION = "selected-s5-m1-four-v1"
ACTIVE_METHODS = ("triple_agreement", "bb_reentry", "exhaustion")
PAUSED_METHODS = frozenset(("main", "bollinger_live", "break_retest", "ema_pullback"))
PAUSE_NOTICE = "Основа: Тройное согласование, S2 и S5 · M1 · 4 попытки всего.\n" + SCHEDULE_NOTICE


def live_version(method):
    return S5_LIVE_VERSION if method == "exhaustion" else LIVE_VERSION

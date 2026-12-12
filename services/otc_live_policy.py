"""Manual production gate; never automatically promote an in-sample winner."""
LIVE_VERSION = "selected-triple-s2-m1-four-v1"
ACTIVE_METHODS = ("triple_agreement", "bb_reentry")
PAUSED_METHODS = frozenset(("main", "bollinger_live", "break_retest", "ema_pullback", "exhaustion"))
PAUSE_NOTICE = "Основа: Тройное согласование и S2 · M1 · 4 попытки всего."

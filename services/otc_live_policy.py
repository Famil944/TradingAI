"""Manual production gate; never automatically promote an in-sample winner."""
PAUSED_METHODS = frozenset(("bb_reentry", "break_retest", "ema_pullback", "exhaustion"))
PAUSE_NOTICE = "S2–S5 временно только в фоне: проверяем улучшения. В основе — S1."

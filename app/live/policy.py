from __future__ import annotations


FAIL_WORDS = ("خطا", "ناموفق", "کافی نیست", "عدم", "رد شد", "حداقل ارزش")
# Avoid bare "موفق" — queued-to-core toasts also contain "موفقیت" / "با موفقیت ارسال".
OK_WORDS = ("با موفقیت ثبت شد", "با موفقیت انجام شد", "انجام شد", "معامله شد", "اجرا شد")
PENDING_WORDS = (
    "در حال ارسال",
    "ثبت سفارش در هسته",
    "ارسال شد",
    "ارسال سفارش",
)

# Do not reclaim these for another broker click (crash-safe).
NO_RECLAIM_STATUSES = frozenset(
    {"FILLED", "DRY_RUN", "PARTIAL", "SUBMITTED", "AWAITING_FILL"}
)
# Signals with these LiveOrder statuses are not offered again as pending rotations.
CLAIMED_SIGNAL_STATUSES = frozenset(
    {"FILLED", "DRY_RUN", "PARTIAL", "SUBMITTED", "AWAITING_FILL", "PENDING"}
)


def notification_ok(text: str | None) -> tuple[bool, str]:
    """True only for a clear accept — never for 'queued to core' toasts."""
    if not text:
        return False, "NO_BROKER_NOTIFICATION"
    if order_rejected(text):
        return False, text
    if order_only_queued(text):
        return False, "QUEUED_NOT_FILLED"
    if any(word in text for word in OK_WORDS):
        return True, text
    return False, text


def order_rejected(text: str | None) -> bool:
    """True when the broker refused the ticket (min notional, insufficient power, ...)."""
    if not text:
        return False
    return any(word in text for word in FAIL_WORDS)


def order_only_queued(text: str | None) -> bool:
    """Toast says the order reached the core, not that it traded."""
    if not text:
        return False
    if order_rejected(text):
        return False
    return any(word in text for word in PENDING_WORDS)

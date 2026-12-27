"""Bank accounts whose VietQR can go into the debt reminder emails.

Saved accounts live in `bank_qrs`. The account configured through env vars is
always available under DEFAULT_ID and is never stored. The one account being
sent is kept in `_settings/bank_qr`, shared by the scheduled and manual reminders.
"""

from app.core.config import settings

COLLECTION = "bank_qrs"
DEFAULT_ID = 0
_SELECTION_DOC = "_settings/bank_qr"


def default_account() -> dict:
    return {
        "id": DEFAULT_ID,
        "bank_code": settings.bank_id,
        "bank_name": settings.bank_name,
        "account_number": settings.bank_account,
        "account_name": settings.bank_account_name,
    }


def list_accounts(db) -> list[dict]:
    """Default account first, then the saved ones in the order they were added."""
    saved = sorted((s.to_dict() for s in db.collection(COLLECTION).stream()), key=lambda a: a["id"])
    return [default_account(), *saved]


def with_selection(db) -> list[dict]:
    """Every account plus `selected` (exactly one is). Falls back to the default
    account when the selected one was deleted or nothing was ever selected."""
    accounts = list_accounts(db)
    snap = db.document(_SELECTION_DOC).get()
    selected_id = snap.to_dict().get("selected_id") if snap.exists else DEFAULT_ID
    if selected_id not in {a["id"] for a in accounts}:
        selected_id = DEFAULT_ID
    return [{**a, "selected": a["id"] == selected_id} for a in accounts]


def selected_account(db) -> dict:
    return next(a for a in with_selection(db) if a["selected"])


def save_selection(db, account_id: int) -> None:
    db.document(_SELECTION_DOC).set({"selected_id": account_id})

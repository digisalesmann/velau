"""
Practice balance for demo accounts.

Deriv demo accounts always start with $10,000, so the bot sized demo trades
for $10k and the app showed $10k: nothing like a $300-$500 real account. A
user can instead choose a practice balance. We store the amount and the real
Deriv demo balance at that moment (the anchor); from then on

    practice balance = amount + (Deriv demo balance now - anchor)

i.e. the chosen amount plus every gain or loss since, with no separate
ledger. It is used for sizing, the daily loss limit and display, and ONLY
on a Deriv virtual account.

Decided by the ACTUAL account Deriv connected, not by the user's demo/real
setting: when a token has no demo account the connection falls back to the
real one (brokers/deriv_ws.py), and applying a practice amount there would
size real-money trades on a made-up balance. "Virtual" means Deriv labels the
connected account "demo" (new API ids look like DOT94957369), or, for older
accounts, its id starts with "VRT".
"""

PRACTICE_MIN = 100.0
PRACTICE_MAX = 10_000.0
PRACTICE_PRESETS = (300.0, 500.0, 1_000.0, 5_000.0)


def is_virtual(account_id: str | None, account_type: str | None = None) -> bool:
    if account_type is not None:
        return account_type == "demo"          # Deriv's own label wins
    return str(account_id or "").upper().startswith("VRT")


def practice_balance(user: dict | None, account_id: str | None, deriv_balance: float,
                     account_type: str | None = None) -> float | None:
    """The practice balance, or None when it doesn't apply (not a Deriv
    virtual account, or no practice amount set)."""
    if not user or not is_virtual(account_id, account_type):
        return None
    amount, anchor = user.get("practice_balance"), user.get("practice_anchor")
    if amount is None or anchor is None:
        return None
    return round(max(0.0, float(amount) + float(deriv_balance) - float(anchor)), 2)


def effective_balance(user: dict | None, account_id: str | None, deriv_balance: float,
                      account_type: str | None = None) -> float:
    """What the bot and the app treat as the balance."""
    pb = practice_balance(user, account_id, deriv_balance, account_type)
    return pb if pb is not None else float(deriv_balance)

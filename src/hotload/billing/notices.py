"""The emails a customer gets about their money: a receipt when a payment is granted, and a notice whenever something
later changes it (held, refunded, disputed, restored, charged back).

Each builder returns (subject, body) like the helpers in `mail.py`. Bodies are plain text and hold no secrets, so they
are safe to keep: the receipt says so, because it is the customer's proof of purchase.
"""

import time

from .catalog import PLANS, to_major

PROVIDER_NAMES = {"paystack": "Paystack", "btcpay": "Bitcoin (BTCPay)"}


def _date(ts: float | None) -> str:
    return time.strftime("%d %B %Y", time.gmtime(ts if ts is not None else time.time())).lstrip("0")


def _amount(payment) -> str:
    return f"{to_major(payment.amount_minor, payment.currency)} {payment.currency}"


def _label(payment) -> str:
    plan = PLANS.get(payment.plan)
    return plan.label if plan else payment.plan


def _plan_line(user) -> str:
    """What the customer has now, read from the account after the change."""
    if user.tier in ("free", "anonymous"):
        return "Your account is now on the free plan."
    if user.tier_expires is None:
        return f"Your {user.tier.capitalize()} plan has no end date."
    if user.tier_expires <= time.time():
        return "Your account is now on the free plan."
    return f"Your {user.tier.capitalize()} plan is active until {_date(user.tier_expires)} (UTC)."


def _footer(account_url: str, seller: str | None) -> str:
    lines = [f"\nYour payments and plan: {account_url}\n"]
    if seller:
        lines.append("\nSold by:\n" + seller.replace("\\n", "\n").strip() + "\n")
    return "".join(lines)


def receipt(payment, user, account_url: str, seller: str | None) -> tuple[str, str]:
    return (f"Receipt for your Hotload payment ({_label(payment)})",
            "Thank you. Your payment went through and your plan is active.\n\n"
            f"Receipt reference: {payment.id}\n"
            f"Date: {_date(payment.paid_at)}\n"
            f"Item: {_label(payment)}\n"
            f"Amount paid: {_amount(payment)}\n"
            f"Paid with: {PROVIDER_NAMES.get(payment.provider, payment.provider)}\n\n"
            f"{_plan_line(user)}\n\n"
            "Keep this email as your receipt. Quote the reference if you contact us about this payment.\n"
            + _footer(account_url, seller))


def held(payment, user, account_url: str, seller: str | None) -> tuple[str, str]:
    return ("We received your Hotload payment and are checking it",
            f"We received your payment of {_amount(payment)} for {_label(payment)} (reference {payment.id}).\n\n"
            "It has not been added to your account yet, because your account already has a higher plan active, and "
            "adding a lower plan's days to it would not give you what you paid for. Someone will look at it and refund "
            "you or contact you. You do not need to do anything.\n\n"
            f"{_plan_line(user)}\n" + _footer(account_url, seller))


def _effect(entitlement: str) -> str:
    """One sentence on what the change did to the plan, from Database.reverse_payment's own answer (never assumed)."""
    if entitlement in ("shortened", "revoked"):
        return "The time this payment bought has been taken off your plan.\n\n"
    if entitlement == "skipped_higher_plan":
        return "You have a higher plan active now, so it was left as it is.\n\n"
    return ""  # nothing to take back (already taken, a lapsed or manually granted plan): the plan line says where things stand


def refunded(payment, user, account_url: str, seller: str | None, entitlement: str = "none") -> tuple[str, str]:
    return ("Your Hotload payment was refunded",
            f"We refunded your payment of {_amount(payment)} for {_label(payment)} (reference {payment.id}).\n\n"
            "Depending on your bank or payment provider, the money can take several days to show in your account.\n\n"
            f"{_effect(entitlement)}{_plan_line(user)}\n" + _footer(account_url, seller))


def disputed(payment, user, account_url: str, seller: str | None, entitlement: str = "none") -> tuple[str, str]:
    paused = entitlement in ("shortened", "revoked")
    return ("Your Hotload plan is paused while a payment dispute is open" if paused else "A dispute was opened about your Hotload payment",
            f"Your bank or card issuer told us that you disputed your payment of {_amount(payment)} for "
            f"{_label(payment)} (reference {payment.id}).\n\n"
            + ("While the dispute is open, the time this payment bought is taken off your plan. If the dispute is settled "
               "in favour of the payment, it is given back. " if paused else _effect(entitlement))
            + "If you did not mean to dispute it, contact your bank, or reply to us with the reference above.\n\n"
            f"{_plan_line(user)}\n" + _footer(account_url, seller))


def restored(payment, user, account_url: str, seller: str | None, entitlement: str = "granted") -> tuple[str, str]:
    if entitlement == "held":
        return ("The dispute about your Hotload payment is closed",
                f"The dispute about your payment of {_amount(payment)} for {_label(payment)} (reference {payment.id}) is "
                "closed and the payment stands. You have a higher plan active now, so its time was not added to it: "
                "someone will look at it and credit or refund you. You do not need to do anything.\n\n"
                f"{_plan_line(user)}\n" + _footer(account_url, seller))
    return ("Your Hotload plan is restored",
            f"The dispute about your payment of {_amount(payment)} for {_label(payment)} (reference {payment.id}) is "
            "closed and the payment stands, so the time it bought is back on your plan.\n\n"
            f"{_plan_line(user)}\n" + _footer(account_url, seller))


def charged_back(payment, user, account_url: str, seller: str | None, entitlement: str = "none") -> tuple[str, str]:
    return ("Your Hotload payment was reversed by your bank",
            f"Your bank or card issuer reversed your payment of {_amount(payment)} for {_label(payment)} "
            f"(reference {payment.id}) and returned the money to you.\n\n"
            f"{_effect(entitlement)}{_plan_line(user)}\n" + _footer(account_url, seller))


# Which notice a reversal sends, given the action. Called only when the reversal actually changed something, with the
# entitlement effect Database.reverse_payment reported.
FOR_REVERSAL = {"refund": refunded, "dispute": disputed, "dispute_won": restored, "chargeback": charged_back}

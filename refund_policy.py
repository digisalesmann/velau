"""Velau Subscription Refund Policy (BUILD WITH VICTOR letterhead, 22 October 2026).

Source of truth for the policy text. The app (mobile/lib/config/refund_policy.dart) and the
web portals (velau-web packages/portal-kit/src/refund-policy.ts) carry generated copies:
change the text here and regenerate them, never edit them by hand.

Each section is (title, intro, items, outro); items are bullet points, any part may be empty.
"""

REFUND_POLICY_DATE = "22 October 2026"
REFUND_POLICY_TITLE = "Velau Subscription Refund Policy"

REFUND_POLICY: list[tuple[str, str, list[str], str]] = [
    ("1. Purpose and scope",
     'This policy explains when and how BUILD WITH VICTOR ("we", "us") refunds payments made for a Velau '
     'subscription ("Subscription"). It applies to all plans offered in the Velau app, whether paid by bank '
     'transfer or cryptocurrency, and forms part of the Velau Terms of Service.', [], ""),
    ("2. What you are paying for",
     "A Velau Subscription gives you access to the Velau software, including automated trading, signals, "
     "analytics and support, for the period of your plan. Your Subscription payment is separate from your "
     "trading funds. Your trading money stays in your own Deriv account, and we never hold, receive or control it.",
     [], ""),
    ("3. Refund amounts",
     "You may request a refund of your Subscription, measured from the date your Subscription was activated:",
     ["Within 14 days: a refund of 100% of the amount you paid.",
      "From day 15 to day 30: a refund of 50% of the amount you paid.",
      "After 30 days: payments are non-refundable."],
     "Only one refund is available per account."),
    ("4. Payment errors",
     "Regardless of the time limits in section 3, you will receive a full refund of the amount involved if:",
     ["you were charged more than once for the same order;",
      "you paid more than the price shown for your order, in which case we refund the difference; or",
      "we confirm we received your payment but cannot activate your Subscription within 5 business days for "
      "reasons on our side."], ""),
    ("5. Service interruptions",
     "If Velau is unavailable for more than 72 consecutive hours because of a fault on our side while the gold "
     "market is open, we will extend your Subscription by the time lost, at no cost. Service interruptions are "
     "compensated with extra Subscription time, not money. Planned maintenance announced in advance, market "
     "closures, and outages at Deriv, your bank, your internet provider or app stores are not faults on our side.",
     [], ""),
    ("6. What is not refundable",
     "Except as stated in sections 3 and 4, the following are not refundable:",
     ["Trading results. Trading involves risk. Losses, periods without trades, or results below your "
      "expectations do not entitle you to a refund beyond section 3. Past performance and backtests do not "
      "guarantee future results.",
      "Free time, including complimentary access, plans granted by us, and Quiet Month Cover or Red Year Cover "
      "extensions.",
      "Accounts suspended or closed for fraud, abuse, chargeback misuse or a breach of our Terms.",
      "Fees charged by third parties, such as bank, transfer, exchange or blockchain network fees. These are "
      "deducted from any refund."], ""),
    ("7. Subscription Cover is not a refund",
     "Quiet Month Cover and Red Year Cover add free Subscription time when their conditions are met. They do "
     "not entitle you to money back.", [], ""),
    ("8. Renewals and cancellation",
     "Velau Subscriptions do not renew automatically. Each new period requires a new payment that you make "
     "yourself, so there is nothing to cancel. Your access continues until the end of the period you paid for. "
     "When a refund is issued, your access to the Subscription ends on the day the refund is approved.", [], ""),
    ("9. How to request a refund",
     "Contact us through Help & Support in the Velau app, or by email at velau.app@gmail.com or "
     "buildwithvictorhq@gmail.com. Please include:",
     ["the email address on your Velau account;",
      "the date, amount and method of payment;",
      "your payment reference or transaction hash; and",
      "the reason for your request."],
     "The date we receive your request decides which refund amount in section 3 applies."),
    ("10. Our timelines", "",
     ["Acknowledgement: we acknowledge your request within 2 business days.",
      "Decision: we give you a decision within 5 business days of receiving everything we need.",
      "Approved refunds: approved refunds are paid within 10 business days of the decision."], ""),
    ("11. How refunds are paid",
     "Refunds are paid to the original payment method wherever possible:",
     ["Bank transfer: to an account in the same name as the original payer, in the currency you originally "
      "paid. We are not responsible for exchange-rate changes between payment and refund.",
      "Cryptocurrency: in the same coin and network you paid with, to a wallet address you confirm in writing. "
      "Network fees are deducted from the amount refunded."],
     "We may ask you to verify your identity before paying a refund, to protect you against fraud."),
    ("12. Referral partners",
     "Where a refunded payment earned a commission for a Velau Referral Partner, that commission is withdrawn "
     "under the Partnership Terms.", [], ""),
    ("13. Chargebacks and disputes",
     "Please contact us before raising a dispute with your bank or payment provider. Most issues are resolved "
     "faster directly. We may suspend access to an account while a chargeback or payment dispute is open.", [], ""),
    ("14. Changes to this policy",
     "We may update this policy from time to time. Changes apply to payments made after the new version takes "
     "effect, and we will announce material changes in the app.", [], ""),
    ("15. Your statutory rights",
     "Nothing in this policy limits any rights you have under applicable consumer protection law, including the "
     "Federal Competition and Consumer Protection Act 2018 of Nigeria.", [], ""),
]

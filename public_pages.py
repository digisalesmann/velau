"""Public web pages required for the Google Play listing.

/privacy         the privacy policy (Play's "Privacy policy" URL)
/delete-account  how to delete an account (Play's "Delete account" URL)
/refund-policy   the subscription refund policy (text lives in refund_policy.py)
/track-record    live and backtest results of the strategy (data: track_record.py)

Keep the policy text in sync with mobile/lib/screens/privacy_policy_screen.dart.
"""
from html import escape

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from refund_policy import REFUND_POLICY, REFUND_POLICY_DATE, REFUND_POLICY_TITLE

router = APIRouter()

CONTACT = "velau.app@gmail.com"

_POLICY = [
    (None, "Velau is a trading tool that connects to your own broker account. This policy explains exactly what we collect, why, and who we share it with."),
    ("1. Information We Collect", [
        "Account information: email address, hashed password, and (if you use Google Sign-In) your name and email from your Google account.",
        "Broker credentials: your Deriv API token, stored on our secured servers with restricted access, used solely to place trades and read your account balance/history on your behalf.",
        "Trading data: signals generated, trades placed, contract outcomes, and profit/loss history associated with your account.",
        "Device & push data: your Firebase Cloud Messaging token, used to deliver trade and account notifications.",
        "Payment data: for subscription payments, the payment method you chose, transaction references, and the payment screenshot you upload as proof. We do not collect card numbers.",
        "Usage & diagnostic data: app version, device type, crash logs, and which steps of the app you complete (for example finishing sign-up, viewing plans or connecting Deriv), recorded with a random ID created when you install the app and kept for up to 180 days. We use this to fix bugs and improve the service. We collect it ourselves: no third-party analytics service receives it.",
        "Support conversations: the messages and screenshots you send us from Help & Support, together with your app version, device type and a summary of your account settings (plan, bot on or off, risk settings, open positions) so we can help without asking twice.",
        "Partner programme (only if you apply): your full name, phone number, how you plan to share Velau, and the bank account or USDT wallet where you want commission paid.",
        "Referrals: if you sign up with a partner's referral code or link, we record which partner referred you. When you install from a partner's link, the app reads the referral code that Google Play passes along.",
    ]),
    ("2. How We Use Your Information", "We use the information above to: operate and maintain your account; execute trades you've authorized on connected broker accounts; send you push notifications about trade activity; process subscription payments; run the partner programme, including crediting referrals and paying commission; detect fraud and abuse; provide customer support; and improve the reliability and performance of the service."),
    ("3. Legal Basis for Processing", "We process your data on the basis of: performance of our contract with you (providing the trading service you signed up for); your consent (e.g. push notifications, optional biometric login); and our legitimate interest in keeping the service secure and reliable."),
    ("4. Who We Share Data With", [
        "We do not sell your personal data. We share limited data only with the service providers that make Velau work:",
        "Deriv: our servers use your API token to execute trades and read your balance on your behalf. Velau never has your Deriv password.",
        "Firebase (Google): authentication, push notifications, and crash diagnostics.",
        "Google Sign-In: if you choose to sign in with Google, Google authenticates your identity on our behalf.",
        "Our hosting and database providers: store your account, trade history, and app data securely.",
        "Payment providers: process and verify subscription payments.",
        "The partner who referred you (if any): a partly hidden version of your email, when you joined, whether you subscribe and to which plan, and the commission earned on your payments. Partners never see your trades, balance or Deriv account.",
        "Law enforcement or regulators: only where required by applicable law.",
    ]),
    ("5. Data Retention", f"We retain your account and trading data for as long as your account is active. You can delete your account at any time from Account > Delete Account in the app, or by emailing {CONTACT} from your registered email. Deletion permanently removes your account, Deriv token, trade history, signals and notification tokens. Deletion also removes your support conversations, partner profile and referral link. Subscription payment records, and partner commission and payout records, are kept for accounting and legal purposes, with your email removed."),
    ("6. Data Security", "We use industry-standard measures to protect your data, including encrypted connections (HTTPS), restricted access to stored broker tokens, password hashing, optional two-factor authentication, and optional biometric app lock. No system is 100% secure, and we cannot guarantee absolute security of information transmitted over the internet."),
    ("7. International Data Transfers", "Velau is offered globally. Your information may be processed and stored on servers located outside your country of residence, including in jurisdictions with different data protection laws than your own. By using Velau, you consent to this transfer and processing."),
    ("8. Your Rights", f"Depending on your location, you may have the right to: access the personal data we hold about you; request correction of inaccurate data; request deletion of your data; object to or restrict certain processing; and request a copy of your data in a portable format. To exercise any of these rights, contact us at {CONTACT}. We will respond within a reasonable timeframe."),
    ("9. Children's Privacy", "Velau is not intended for individuals under 18 years of age. We do not knowingly collect personal information from minors. If you believe a minor has provided us with personal data, please contact us so we can delete it."),
    ("10. Local Storage on Your Device", "The app stores some data locally on your device (such as your login session and preferences) to keep you signed in and remember your settings. This data is cleared if you log out or uninstall the app."),
    ("11. Changes to This Policy", "We may update this Privacy Policy from time to time to reflect changes in our practices or for legal reasons. Material changes will be communicated via in-app notification. Continued use of Velau after changes take effect constitutes acceptance of the revised policy."),
    ("12. Contact Us", f"If you have questions about this Privacy Policy or how your data is handled, contact us at {CONTACT}."),
]

_STYLE = """
:root { color-scheme: light dark; --bg:#fff; --fg:#1a1a1a; --muted:#666; --accent:#c9a227; }
@media (prefers-color-scheme: dark) { :root { --bg:#111; --fg:#eee; --muted:#aaa; } }
body { background:var(--bg); color:var(--fg); font:16px/1.6 -apple-system,system-ui,Segoe UI,Roboto,sans-serif;
       max-width:720px; margin:0 auto; padding:32px 16px 64px; }
h1 { margin-bottom:4px; } h2 { font-size:18px; margin-top:28px; }
.muted { color:var(--muted); font-size:14px; } a { color:var(--accent); }
ol li, ul li { margin-bottom:8px; }
"""


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)} | Velau</title><style>{_STYLE}</style></head>"
        f"<body>{body}</body></html>"
    )


@router.get("/privacy", response_class=HTMLResponse, include_in_schema=False)
def privacy_page():
    parts = ["<h1>Privacy Policy</h1><p class='muted'>Velau. Last updated: December 2026.</p>"]
    for heading, content in _POLICY:
        if heading:
            parts.append(f"<h2>{escape(heading)}</h2>")
        if isinstance(content, list):
            parts.append("<ul>" + "".join(f"<li>{escape(c)}</li>" for c in content) + "</ul>")
        else:
            parts.append(f"<p>{escape(content)}</p>")
    return _page("Privacy Policy", "".join(parts))


@router.get("/delete-account", response_class=HTMLResponse, include_in_schema=False)
def delete_account_page():
    body = f"""
<h1>Delete your Velau account</h1>
<p class='muted'>Velau</p>
<h2>In the app</h2>
<ol>
  <li>Open Velau and sign in.</li>
  <li>Go to <b>Account</b>, then tap <b>Delete Account</b>.</li>
  <li>Confirm it's you (password or Google sign-in, plus your authenticator code if two-factor sign-in is on), then slide to delete.</li>
</ol>
<p>You can't delete your account while the bot has trades open. Wait for them to close,
or close them yourself in the app or on Deriv, then try again.</p>
<h2>By email</h2>
<p>If you can't open the app, email <a href='mailto:{CONTACT}?subject=Delete%20my%20Velau%20account'>{CONTACT}</a>
from the email address you registered with and ask us to delete your account.
We complete requests within 7 days.</p>
<h2>What gets deleted</h2>
<ul>
  <li>Your account and login details</li>
  <li>Your connected Deriv API token</li>
  <li>Your trade history, signals and risk settings</li>
  <li>Your notification tokens</li>
  <li>Your support conversations, partner profile and referral link</li>
</ul>
<h2>What we keep</h2>
<p>Subscription payment records, and partner commission and payout records, are kept for accounting and legal purposes, with your email removed.
Your Deriv account and its money are separate from Velau and are not affected.</p>
<p><a href='/privacy'>Privacy Policy</a> · <a href='/refund-policy'>Refund Policy</a></p>
"""
    return _page("Delete your account", body)


@router.get("/refund-policy", response_class=HTMLResponse, include_in_schema=False)
def refund_policy_page():
    parts = [f"<h1>{escape(REFUND_POLICY_TITLE)}</h1>"
             f"<p class='muted'>BUILD WITH VICTOR · RC 9065320 · {escape(REFUND_POLICY_DATE)}</p>"]
    for title, intro, items, outro in REFUND_POLICY:
        parts.append(f"<h2>{escape(title)}</h2>")
        if intro:
            parts.append(f"<p>{escape(intro)}</p>")
        if items:
            parts.append("<ul>" + "".join(f"<li>{escape(i)}</li>" for i in items) + "</ul>")
        if outro:
            parts.append(f"<p>{escape(outro)}</p>")
    parts.append("<p><a href='/privacy'>Privacy Policy</a></p>")
    return _page("Refund Policy", "".join(parts))


# ── Track record ───────────────────────────────────────────────────────────────
# Live and backtest results of the trend strategy (data and rules: track_record.py).

_TR_STYLE = """
.tiles { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; margin:14px 0; }
.tile { border:1px solid rgba(128,128,128,.25); border-radius:12px; padding:12px 14px; }
.tile b { display:block; font-size:22px; line-height:1.25; margin-bottom:2px; } .tile > span { color:var(--muted); font-size:13px; }
.up { color:#1f9d55; } .down { color:#d64545; }
table { width:100%; border-collapse:collapse; font-size:14px; margin:10px 0; }
td, th { padding:6px 8px; border-bottom:1px solid rgba(128,128,128,.18); text-align:left; }
td.n, th.n { text-align:right; font-variant-numeric:tabular-nums; }
.bar { display:inline-block; height:8px; border-radius:4px; vertical-align:middle; }
.badge { display:inline-block; font-size:12px; padding:2px 8px; border-radius:99px;
         border:1px solid rgba(128,128,128,.35); color:var(--muted); margin-left:6px; vertical-align:middle; }
.note { border-left:3px solid var(--accent); padding:4px 12px; margin:16px 0; }
svg { width:100%; height:auto; display:block; margin:10px 0; }
"""


def _pct(v: float, dp: int = 1) -> str:
    v = round(v, dp) + 0.0          # no "-0.0%"
    cls = "up" if v > 0 else "down" if v < 0 else ""
    sign = "+" if v > 0 else ""
    return f"<span class='{cls}'>{sign}{v:.{dp}f}%</span>"


def _month_name(m: str) -> str:
    from datetime import datetime
    return datetime.strptime(m, "%Y-%m").strftime("%b %Y")


def _curve_svg(curve: list[dict]) -> str:
    """Growth of the account (%), month by month, as a plain SVG line."""
    if len(curve) < 2:
        return ""
    w, h, pad = 700, 200, 6
    vals = [0.0] + [c["v"] for c in curve]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    pts = [(pad + i * (w - 2 * pad) / (len(vals) - 1), pad + (hi - v) * (h - 2 * pad) / span)
           for i, v in enumerate(vals)]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    zero = pad + hi * (h - 2 * pad) / span
    return (f"<svg viewBox='0 0 {w} {h}' role='img' aria-label='Account growth, month by month'>"
            f"<line x1='0' x2='{w}' y1='{zero:.1f}' y2='{zero:.1f}' stroke='currentColor' stroke-opacity='.2' stroke-dasharray='4 4'/>"
            f"<polyline points='{line}' fill='none' stroke='#1f9d55' stroke-width='2.5' stroke-linejoin='round'/></svg>")


@router.get("/track-record.json", include_in_schema=False)
def track_record_json():
    import track_record
    return track_record.get()


@router.get("/track-record", response_class=HTMLResponse, include_in_schema=False)
def track_record_page():
    import track_record
    tr = track_record.get()
    live, bt = tr["live"], tr["backtest"]
    p = [f"<style>{_TR_STYLE}</style><h1>Velau track record</h1>"
         f"<p class='muted'>Gold (XAU/USD) trend strategy on Deriv Multipliers · updated {escape(tr['updated'])}</p>"
         "<p>Every result is here, including the losing months. All figures are % of an account "
         f"at the default {tr['risk_pct']:g}% risk per signal, after Deriv's commission.</p>"]

    p.append(f"<h2>Live results <span class='badge'>since {_month_name(live['from'][:7])}</span></h2>")
    if live["signals"]:
        p.append("<div class='tiles'>"
                 f"<div class='tile'><b>{_pct(live['total_pct'])}</b><span>Total since going live</span></div>"
                 f"<div class='tile'><b>{live['wins']} of {live['signals']}</b><span>Signals that made money</span></div>"
                 f"<div class='tile'><b>{_pct(live['avg_win_pct'], 2)} / {_pct(live['avg_loss_pct'], 2)}</b><span>Average win / average loss</span></div>"
                 f"<div class='tile'><b>{_pct(live['worst_drop_pct'])}</b><span>Worst drop from a high</span></div>"
                 "</div>")
        p.append("<table><tr><th>Month</th><th class='n'>Result</th></tr>"
                 + "".join(f"<tr><td>{_month_name(m)}</td><td class='n'>{_pct(r, 2)}</td></tr>"
                           for m, r in reversed(list(live["monthly"].items())))
                 + "</table>")
        p.append("<h3>Latest signals</h3><table><tr><th>Closed</th><th>Side</th><th class='n'>Result</th></tr>"
                 + "".join(f"<tr><td>{escape(s['closed'])}</td><td>{'Buy' if s['side'] == 'long' else 'Sell'}</td>"
                           f"<td class='n'>{_pct(s['result_pct'], 2)}</td></tr>" for s in live["recent"])
                 + "</table>")
        if live["open_signals"]:
            p.append(f"<p class='muted'>{live['open_signals']} signal{'s are' if live['open_signals'] != 1 else ' is'} still open and will be added when closed.</p>")
        p.append("<p class='muted'>A signal is one entry the bot takes on every account at once. Its result combines all "
                 "accounts that took it, demo and real, weighted by the amount risked, so no single account is shown. "
                 "Trades a user closed by hand are left out, because the bot didn't choose those exits.</p>")
    else:
        p.append("<p>No closed live signals yet.</p>")

    p.append(f"<h2>Backtest <span class='badge'>simulated</span></h2>"
             f"<p>The same rules run on gold's price history from {_month_name(bt['from'])} to {_month_name(bt['to'])}, "
             "compounding, with the 3% daily loss limit.</p>")
    p.append("<div class='tiles'>"
             f"<div class='tile'><b>{_pct(bt['per_year_pct'])}</b><span>Average per year</span></div>"
             f"<div class='tile'><b>{_pct(bt['worst_drop_pct'])}</b><span>Worst drop from a high</span></div>"
             f"<div class='tile'><b>{bt['losing_years']} of {len(bt['yearly'])}</b><span>Years that lost money</span></div>"
             f"<div class='tile'><b>{bt['win_rate_pct']:g}%</b><span>Trades that won</span></div>"
             "</div>")
    p.append(_curve_svg(bt["curve"]))
    top = max(abs(v) for v in bt["yearly"].values()) or 1
    p.append("<table><tr><th>Year</th><th style='width:45%'></th><th class='n'>Result</th></tr>"
             + "".join(f"<tr><td>{y}{' (to ' + _month_name(bt['to'])[:3] + ')' if y == bt['to'][:4] else ''}</td>"
                       f"<td><span class='bar' style='width:{abs(v) / top * 100:.0f}%;"
                       f"background:{'#1f9d55' if v >= 0 else '#d64545'}'></span></td>"
                       f"<td class='n'>{_pct(v)}</td></tr>" for y, v in bt["yearly"].items())
             + "</table>")
    p.append("<div class='note'><b>Why fewer than half the trades win.</b> This is a trend strategy: it cuts losing "
             "trades small and lets winners run, so most losses are small and the money comes from fewer, bigger wins. "
             "Losing weeks and months are a normal part of how it works.</div>")
    p.append("<h2>Please read</h2><ul>"
             "<li>Backtest results are simulated. They were not earned by real accounts and can't fully reflect real "
             "trading, such as price gaps, delays or changes in Deriv's conditions.</li>"
             "<li>Past results, live or simulated, don't promise future results. You can lose money, including in "
             "losing months or years like the ones above.</li>"
             "<li>Your own results depend on your risk setting, your balance and when you start.</li>"
             "</ul><p><a href='/refund-policy'>Refund Policy</a> · <a href='/privacy'>Privacy Policy</a></p>")
    return _page("Track record", "".join(p))

"""Regenerate the app and web copies of the refund policy from refund_policy.py.

    .venv/bin/python scripts/gen_refund_policy.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from refund_policy import REFUND_POLICY, REFUND_POLICY_DATE, REFUND_POLICY_TITLE  # noqa: E402

HEAD = "Generated from trading_bot/refund_policy.py by scripts/gen_refund_policy.py. Do not edit by hand."


def dart_str(s: str) -> str:
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'").replace("$", "\\$") + "'"


def dart() -> str:
    out = [f"// {HEAD}", "", "class RefundSection {",
           "  const RefundSection(this.title, this.intro, this.items, this.outro);",
           "  final String title;", "  final String intro;", "  final List<String> items;", "  final String outro;", "}", "",
           f"const kRefundPolicyTitle = {dart_str(REFUND_POLICY_TITLE)};",
           f"const kRefundPolicyDate = {dart_str(REFUND_POLICY_DATE)};", "", "const kRefundPolicy = <RefundSection>["]
    for t, i, items, o in REFUND_POLICY:
        its = "".join(f"\n      {dart_str(x)}," for x in items)
        out.append(f"  RefundSection(\n    {dart_str(t)},\n    {dart_str(i)},\n    [{its}{chr(10) + '    ' if items else ''}],\n    {dart_str(o)},\n  ),")
    out.append("];")
    return "\n".join(out) + "\n"


def ts() -> str:
    data = [{"title": t, "intro": i, "items": items, "outro": o} for t, i, items, o in REFUND_POLICY]
    return (f"/** {HEAD} */\n"
            "export type RefundSection = { title: string; intro: string; items: string[]; outro: string };\n"
            f"export const REFUND_POLICY_TITLE = {json.dumps(REFUND_POLICY_TITLE)};\n"
            f"export const REFUND_POLICY_DATE = {json.dumps(REFUND_POLICY_DATE)};\n"
            f"export const REFUND_POLICY: RefundSection[] = {json.dumps(data, indent=2, ensure_ascii=False)};\n")


targets = {
    ROOT / "mobile/lib/config/refund_policy.dart": dart(),
    ROOT.parent / "velau-web/packages/portal-kit/src/refund-policy.ts": ts(),
}
for path, text in targets.items():
    if path.parent.exists():
        path.write_text(text)
        print("wrote", path)
    else:
        print("skipped (missing)", path.parent)

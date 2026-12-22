"""Shared look for every email career-os sends the candidate (dev digest, urgent alerts, the daily digest's top
block). Email-safe: tables, inline CSS, no images/fonts/scripts, 600px card, dark-mode overrides in <style>. Always
send a plain-text part too. Pattern: verdict (one sentence), up to 3 number tiles, one callout with "Do this", then
detail sections."""
import html as _html

e = _html.escape
TONES = {  # accent, soft background, text on soft background
    "bad": ("#dc2626", "#fef2f2", "#991b1b"),
    "warn": ("#d97706", "#fffbeb", "#92400e"),
    "good": ("#16a34a", "#f0fdf4", "#166534"),
    "info": ("#2563eb", "#eff6ff", "#1e40af"),
}
FLAG_TONE = {"RED": "bad", "AMBER": "warn", "GREEN": "good"}


def _row(inner: str, pad: str = "16px 0 0") -> str:
    return f'<tr><td style="padding:{pad}">{inner}</td></tr>'


def verdict(text: str, tone: str = "info") -> str:
    """Big headline sentence with a coloured bar on the left."""
    a, bg, fg = TONES[tone]
    return _row(f'<div class="v" style="border-left:4px solid {a};background:{bg};border-radius:8px;padding:14px 16px;'
                f'font-size:18px;font-weight:700;line-height:1.35;color:{fg}">{e(text)}</div>')


def stats(items: list[tuple[str, str, str]]) -> str:
    """Up to 3 tiles: (big value, label, small note e.g. 'down 5 min vs last')."""
    w = 100 // max(len(items), 1)
    cells = "".join(
        f'<td width="{w}%" valign="top" style="padding:0 4px"><div class="tile" style="background:#f8fafc;border:1px solid #e2e8f0;'
        f'border-radius:8px;padding:12px">'
        f'<div class="t" style="font-size:24px;font-weight:700;line-height:1.1;color:#0f172a">{e(v)}</div>'
        f'<div class="m" style="padding-top:4px;font-size:12px;line-height:1.35;color:#475569">{e(label)}</div>'
        + (f'<div class="m" style="padding-top:2px;font-size:11px;color:#64748b">{e(note)}</div>' if note else "")
        + "</div></td>" for v, label, note in items)
    return _row(f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 -4px"><tr>{cells}</tr></table>')


def callout(title: str, body: str, action: str = "", tone: str = "warn") -> str:
    """The one thing to fix: title, explanation, and a 'Do this' line."""
    a, bg, fg = TONES[tone]
    act = (f'<div class="act" style="margin-top:10px;padding:10px 12px;background:#ffffff;border-radius:6px;font-size:14px;'
           f'line-height:1.4;color:#0f172a"><b>Do this:</b> {e(action)}</div>') if action else ""
    return _row(f'<div class="co" style="background:{bg};border:1px solid {a}33;border-radius:8px;padding:14px 16px">'
                f'<div style="font-size:12px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:{a}">{e(title)}</div>'
                f'<div style="padding-top:6px;font-size:14px;line-height:1.45;color:{fg}">{e(body)}</div>{act}</div>', "20px 0 0")


def section(heading: str, lines: list[str], flag: str = "") -> str:
    """Heading (with optional RED/AMBER/GREEN pill) and bullet-free lines."""
    pill = ""
    if flag:
        a, bg, _ = TONES[FLAG_TONE.get(flag, "info")]
        pill = (f' <span style="display:inline-block;margin-left:6px;padding:1px 8px;border-radius:10px;background:{bg};'
                f'color:{a};font-size:11px;font-weight:700;letter-spacing:.04em;vertical-align:middle">{e(flag)}</span>')
    body = "".join(f'<div class="m" style="padding:3px 0;font-size:14px;line-height:1.45;color:#334155">{e(l)}</div>' for l in lines)
    return _row(f'<div class="h" style="padding-bottom:6px;border-bottom:1px solid #e2e8f0;font-size:13px;font-weight:700;'
                f'letter-spacing:.04em;text-transform:uppercase;color:#475569">{e(heading)}{pill}</div>'
                f'<div style="padding-top:6px">{body}</div>', "24px 0 0")


def prompt(label: str, text: str) -> str:
    """Copyable text to paste into Claude (tap selects all on iOS)."""
    return _row(f'<div class="m" style="font-size:12px;color:#475569">{e(label)}</div>'
                f'<div class="p" style="margin-top:3px;padding:8px 10px;border-radius:6px;background:#f1f5f9;color:#0f172a;'
                f'font-family:ui-monospace,Menlo,monospace;font-size:12px;line-height:1.45;user-select:all;-webkit-user-select:all">'
                f'{e(text)}</div>', "8px 0 0")


def page(title: str, subtitle: str, blocks: list[str], footer: str = "") -> str:
    foot = (f'<tr><td class="m" style="padding:28px 0 0;font-size:12px;line-height:1.5;color:#64748b">{e(footer)}</td></tr>'
            if footer else "")
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">'
        f"<title>{e(title)}</title><style>"
        "@media (prefers-color-scheme: dark){body,.bg{background:#0b1220 !important}.card{background:#111a2e !important}"
        ".tile{background:#0f172a !important;border-color:#26334d !important}.h{color:#94a3b8 !important;border-color:#26334d !important}"
        ".act{background:#0f172a !important;color:#f8fafc !important}.m{color:#cbd5e1 !important}.t{color:#f8fafc !important}.p{background:#26334d !important;color:#e2e8f0 !important}}"
        "@media (max-width:620px){.card{padding:18px !important}}</style></head>"
        '<body class="bg" style="margin:0;padding:0;background:#f1f5f9;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" class="bg" style="background:#f1f5f9"><tr>'
        '<td align="center" style="padding:20px 8px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%"><tr>'
        '<td class="card" style="background:#ffffff;border-radius:12px;padding:28px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
        f'<tr><td class="t" style="font-size:22px;font-weight:700;line-height:1.3;color:#0f172a">{e(title)}</td></tr>'
        + (f'<tr><td class="m" style="padding-top:4px;font-size:13px;color:#64748b">{e(subtitle)}</td></tr>' if subtitle else "")
        + "".join(blocks) + foot + "</table></td></tr></table></td></tr></table></body></html>")


def button(label: str, url: str) -> str:
    """One link as a button (http/https only; anything else renders as plain text)."""
    if not url.startswith(("https://", "http://")):
        return section("", [url]) if url else ""
    return _row(f'<a href="{e(url, quote=True)}" style="display:inline-block;padding:10px 16px;border-radius:8px;'
                f'background:#1d4ed8;color:#ffffff;font-size:14px;font-weight:700;text-decoration:none">{e(label)}</a>')

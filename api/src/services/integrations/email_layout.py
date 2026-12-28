"""One shared look for the platform's own emails (verification, welcome, invitation, password reset).

Written for mail clients, not browsers: tables for structure and inline styles only. Many clients
drop <style> blocks, and they restyle links, so a button's label turns link-blue unless its colour
sits on the <a> itself. Colours and fonts follow the web app's theme (web/styles/globals.css).

Every function returns HTML. Arguments named ``html`` are inserted as given, so the caller escapes
any free text in them; all other arguments are escaped here.
"""

from datetime import datetime
from html import escape

INK = "#08240f"
INK_SOFT = "#3d5443"
INK_MUTE = "#5c7062"
PAPER = "#f6f7f2"
CREAM = "#fbfcf7"
LINE = "#dfe4dc"
LEAF = "#0d7a2a"
INFO_BACKGROUND = "#e4f7e0"
INFO_TEXT = "#12401d"

SANS = "ui-sans-serif, system-ui, -apple-system, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
DISPLAY = "'Iowan Old Style', 'Palatino Linotype', Palatino, Charter, 'Book Antiqua', Georgia, serif"
MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"

BRAND = "Synkora"


def paragraph(html: str) -> str:
    return f'<p style="margin:0 0 16px;font-family:{SANS};font-size:16px;line-height:26px;color:{INK_SOFT};">{html}</p>'


def subheading(text: str) -> str:
    return (
        f'<h2 style="margin:28px 0 12px;font-family:{DISPLAY};font-size:20px;line-height:28px;'
        f'font-weight:600;color:{INK};">{escape(text)}</h2>'
    )


def button(label: str, url: str) -> str:
    """The main action. The colour is on the cell and on the link, so it survives every client."""
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" align="center" '
        'style="margin:28px auto;"><tr>'
        f'<td align="center" bgcolor="{INK}" style="background-color:{INK};border-radius:999px;">'
        f'<a href="{escape(url, quote=True)}" target="_blank" style="display:inline-block;padding:15px 34px;'
        f"font-family:{SANS};font-size:16px;line-height:20px;font-weight:600;color:{PAPER};"
        f'text-decoration:none;border-radius:999px;">{escape(label)}</a>'
        "</td></tr></table>"
    )


def text_link(label: str, url: str) -> str:
    return (
        f'<p style="margin:0 0 16px;font-family:{SANS};font-size:15px;line-height:24px;text-align:center;">'
        f'<a href="{escape(url, quote=True)}" target="_blank" style="color:{LEAF};font-weight:600;'
        f'text-decoration:none;">{escape(label)}</a></p>'
    )


def link_box(url: str) -> str:
    """The same link as plain text, for when the button does not work."""
    safe_url = escape(url, quote=True)
    return (
        f'<p style="margin:0 0 8px;font-family:{SANS};font-size:14px;line-height:22px;color:{INK_MUTE};">'
        "Or copy and paste this link into your browser:</p>"
        f'<p style="margin:0 0 20px;padding:14px 16px;background-color:{CREAM};border:1px solid {LINE};'
        f'border-radius:14px;font-family:{MONO};font-size:13px;line-height:20px;word-break:break-all;">'
        f'<a href="{safe_url}" target="_blank" style="color:{LEAF};text-decoration:none;">{safe_url}</a></p>'
    )


def notice(html: str) -> str:
    return (
        f'<p style="margin:0;padding:12px 16px;background-color:{INFO_BACKGROUND};border-radius:14px;'
        f'font-family:{SANS};font-size:14px;line-height:22px;color:{INFO_TEXT};">{html}</p>'
    )


def details(rows: list[tuple[str, str]]) -> str:
    """A short list of label and value pairs."""
    cells = "".join(
        "<tr>"
        f'<td style="padding:6px 16px 6px 0;font-family:{SANS};font-size:14px;line-height:22px;'
        f'color:{INK_MUTE};white-space:nowrap;">{escape(label)}</td>'
        f'<td style="padding:6px 0;font-family:{SANS};font-size:14px;line-height:22px;font-weight:600;'
        f'color:{INK};">{escape(value)}</td>'
        "</tr>"
        for label, value in rows
    )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
        f'style="margin:4px 0 4px;padding:10px 16px;background-color:{CREAM};border:1px solid {LINE};'
        f'border-radius:14px;">{cells}</table>'
    )


def item(title: str, text: str) -> str:
    """A titled line of text, separated from the one above by a hairline."""
    return (
        f'<div style="padding:14px 0;border-top:1px solid {LINE};">'
        f'<p style="margin:0 0 4px;font-family:{SANS};font-size:15px;line-height:22px;font-weight:600;'
        f'color:{INK};">{escape(title)}</p>'
        f'<p style="margin:0;font-family:{SANS};font-size:14px;line-height:22px;color:{INK_SOFT};">'
        f"{escape(text)}</p></div>"
    )


def bullets(lines: list[str]) -> str:
    rows = "".join(f'<li style="margin:0 0 6px;">{escape(line)}</li>' for line in lines)
    return (
        f'<ul style="margin:0 0 8px;padding:0 0 0 20px;font-family:{SANS};font-size:15px;line-height:24px;'
        f'color:{INK_SOFT};">{rows}</ul>'
    )


def render_email(*, title: str, heading: str, body: str, footer_note: str = "", support_email: str = "") -> str:
    """The whole message: wordmark, one white card with the heading and ``body``, then the small print.

    ``support_email`` is printed only when one is configured, so a deployment without a support
    address never shows a made-up one.
    """
    small = f"margin:0 0 8px;font-family:{SANS};font-size:13px;line-height:20px;color:{INK_MUTE};"
    footer = ""
    if footer_note:
        footer += f'<p style="{small}">{escape(footer_note)}</p>'
    if support_email:
        safe_support = escape(support_email, quote=True)
        footer += (
            f'<p style="{small}">Need help? Contact us at '
            f'<a href="mailto:{safe_support}" style="color:{LEAF};text-decoration:none;">{safe_support}</a></p>'
        )
    footer += f'<p style="{small}">&copy; {datetime.now().year} {BRAND}</p>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<title>{escape(title)}</title>
</head>
<body style="margin:0;padding:0;background-color:{PAPER};">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" bgcolor="{PAPER}" style="background-color:{PAPER};">
<tr><td align="center" style="padding:40px 16px;">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="max-width:560px;">
<tr><td style="padding:0 8px 24px;font-family:{DISPLAY};font-size:26px;line-height:32px;font-weight:600;color:{INK};">{BRAND}</td></tr>
<tr><td bgcolor="#ffffff" style="padding:36px 32px;background-color:#ffffff;border:1px solid {LINE};border-radius:24px;">
<h1 style="margin:0 0 16px;font-family:{DISPLAY};font-size:30px;line-height:38px;font-weight:600;color:{INK};">{escape(heading)}</h1>
{body}
</td></tr>
<tr><td style="padding:24px 8px 0;">{footer}</td></tr>
</table>
</td></tr>
</table>
</body>
</html>"""

"""A channel's messages as one self-contained HTML page.

Pure text in, text out: no Discord calls, so it can be tested with stand-in
messages. Everything a person typed is escaped. Attachment and avatar links
point at Discord and stop working once the channel is deleted, so file names
are kept as text beside them.
"""
from html import escape

STYLE = """
body{margin:0;background:#313338;color:#dbdee1;font:15px/1.4 "gg sans","Segoe UI",Helvetica,Arial,sans-serif}
header{padding:20px 24px;border-bottom:1px solid #1e1f22;background:#2b2d31}
h1{margin:0 0 8px;font-size:20px;color:#f2f3f5}
dl{margin:0;display:grid;grid-template-columns:max-content 1fr;gap:2px 16px;color:#b5bac1}
dt{font-weight:600}dd{margin:0;white-space:pre-wrap;overflow-wrap:anywhere}
main{padding:12px 24px 32px}
.m{display:flex;gap:14px;padding:8px 0}
.m img.a{width:40px;height:40px;border-radius:50%;flex:none;background:#1e1f22}
.b{min-width:0;flex:1}
.n{font-weight:600;color:#f2f3f5}.bot{background:#5865f2;color:#fff;border-radius:3px;font-size:10px;padding:1px 4px;margin-left:4px;vertical-align:middle}
.t{color:#949ba4;font-size:12px;margin-left:8px}
.c{white-space:pre-wrap;overflow-wrap:anywhere}
.e{border-left:4px solid #4e5058;background:#2b2d31;border-radius:4px;padding:8px 12px;margin-top:4px;white-space:pre-wrap;overflow-wrap:anywhere}
.e b{display:block;color:#f2f3f5}.e small{display:block;color:#949ba4;margin-top:6px}
.f{margin-top:4px;color:#949ba4}.f a{color:#00a8fc}
"""


def _text(value):
    return escape(str(value)) if value else ''


def _embed(embed):
    parts = []
    if embed.title:
        parts.append(f'<b>{_text(embed.title)}</b>')
    if embed.description:
        parts.append(_text(embed.description))
    for field in getattr(embed, 'fields', None) or []:
        parts.append(f'<b>{_text(field.name)}</b>{_text(field.value)}')
    footer = getattr(getattr(embed, 'footer', None), 'text', None)
    if footer:
        parts.append(f'<small>{_text(footer)}</small>')
    return f'<div class="e">{"".join(parts)}</div>' if parts else ''


def _message(message):
    author = message.author
    avatar = getattr(getattr(author, 'display_avatar', None), 'url', '')
    body = []
    if message.clean_content:
        body.append(f'<div class="c">{_text(message.clean_content)}</div>')
    body.extend(_embed(embed) for embed in message.embeds)
    for attachment in message.attachments:
        body.append(f'<div class="f">Attachment: <a href="{escape(attachment.url, quote=True)}">'
                    f'{_text(attachment.filename)}</a></div>')
    badge = '<span class="bot">BOT</span>' if getattr(author, 'bot', False) else ''
    stamp = message.created_at.strftime('%Y-%m-%d %H:%M UTC')
    return (f'<div class="m"><img class="a" src="{escape(str(avatar), quote=True)}" alt="" loading="lazy">'
            f'<div class="b"><span class="n" title="{author.id}">{_text(author.display_name)}</span>{badge}'
            f'<span class="t">{stamp}</span>{"".join(body)}</div></div>')


def render_html(title, facts, messages):
    """`facts` is a list of (label, value) shown above the conversation; `messages` oldest first."""
    rows = ''.join(f'<dt>{_text(label)}</dt><dd>{_text(value)}</dd>' for label, value in facts if value)
    body = ''.join(_message(message) for message in messages) or '<p>No messages.</p>'
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{_text(title)}</title><style>{STYLE}</style></head><body>'
            f'<header><h1>{_text(title)}</h1><dl>{rows}</dl></header><main>{body}</main></body></html>\n')

"""Versioned, anonymous inline invitations. Never trust a client-supplied Telegram ID."""
import base64
import hashlib
import hmac
import os
import re
import time

TICKET = re.compile(r'gw_([A-Za-z0-9_-]{16})_([0-9]{10})_([A-Za-z0-9_-]{22})')


def valid_signature(message, supplied, size=32):
    key = os.getenv('INVITE_KEY', '')
    if len(key)<32 or not isinstance(supplied, str) or not supplied.isascii():
        return False
    mac = hmac.digest(key.encode(), message, hashlib.sha256)[:size]
    return hmac.compare_digest(base64.urlsafe_b64encode(mac).rstrip(b'='), supplied.encode())


class ExpiredTicket(TimeoutError):
    pass


def verify(ticket):
    match = TICKET.fullmatch(ticket) if isinstance(ticket,str) else None
    if not match:
        raise ValueError('invalid ticket')
    gid, issued, signature = match.groups()
    if not valid_signature(f'invite/{gid}/{issued}'.encode(), signature, 16):
        raise ValueError('invalid signature')
    if not -60 <= time.time()-int(issued) < 86400:
        raise ExpiredTicket('expired ticket')
    return gid, int(issued)


def materialize(conn, ticket, inline_id=''):
    gid, created = verify(ticket)
    # The existing anonymous challenge flow gives the first settings setter
    # ownership. No Telegram identifier is embedded in the public link.
    marker = 'gw:'+gid
    conn.execute('INSERT INTO telegram_invites(invite_id,owner_token,created,inline_sender_token) '
                 'VALUES(?,?,?,?) ON CONFLICT(invite_id) DO NOTHING',(gid,marker,created,marker))
    row=conn.execute('SELECT inline_sender_token FROM telegram_invites WHERE invite_id=?',(gid,)).fetchone()
    if not row or row['inline_sender_token']!=marker:
        raise ValueError('conflicting invitation')
    if inline_id:
        conn.execute("INSERT INTO arena_v77_inline(invite_id,inline_id,animated,stage,updated) "
                     "VALUES(?,?,0,'new',?) ON CONFLICT(invite_id) DO NOTHING",(gid,inline_id,time.time()))
    return gid

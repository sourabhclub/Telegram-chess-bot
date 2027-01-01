"""Versioned, anonymous inline invitations. Never trust a client-supplied Telegram ID."""
import base64
import hashlib
import hmac
import os
import re
import time

TICKET = re.compile(r'gw_([A-Za-z0-9_-]{16})_([0-9]{10})_([A-Za-z0-9_-]{22})')


BOUND = re.compile(r'g2_([A-Za-z0-9_-]{16})_([0-9]{10})_([A-Za-z0-9_-]{22})_([A-Za-z0-9_-]{22})')


def creator_marker(gid, token):
    key = os.getenv('INVITE_KEY', '')
    if len(key) < 32 or not re.fullmatch(r'tg:[1-9][0-9]*', token):
        return ''
    mac = hmac.digest(key.encode(), f'creator/{gid}/{token}'.encode(), hashlib.sha256)[:16]
    return 'g2:' + base64.urlsafe_b64encode(mac).rstrip(b'=').decode()


def valid_signature(message, supplied, size=32):
    key = os.getenv('INVITE_KEY', '')
    if len(key)<32 or not isinstance(supplied, str) or not supplied.isascii():
        return False
    mac = hmac.digest(key.encode(), message, hashlib.sha256)[:size]
    return hmac.compare_digest(base64.urlsafe_b64encode(mac).rstrip(b'='), supplied.encode())


class ExpiredTicket(TimeoutError):
    pass


def verify(ticket):
    if not isinstance(ticket, str):
        raise ValueError('invalid ticket')
    bound = BOUND.fullmatch(ticket)
    if bound:
        gid, issued, signature, proof = bound.groups()
        message = f'invite2/{gid}/{issued}/{proof}'
        marker = 'g2:' + proof
    else:
        match = TICKET.fullmatch(ticket)
        if not match:
            raise ValueError('invalid ticket')
        gid, issued, signature = match.groups()
        message = f'invite/{gid}/{issued}'
        marker = 'gw:' + gid
    if not valid_signature(message.encode(), signature, 16):
        raise ValueError('invalid signature')
    if not -60 <= time.time()-int(issued) < 86400:
        raise ExpiredTicket('expired ticket')
    return gid, int(issued), marker


def materialize(conn, ticket, inline_id='', *, legacy_proof=None):
    gid, created, marker = verify(ticket)
    # Preserve the immutable proof even after owner_token becomes a player.
    conn.execute('INSERT INTO telegram_invites(invite_id,owner_token,created,inline_sender_token) '
                 'VALUES(?,?,?,?) ON CONFLICT(invite_id) DO NOTHING',(gid,marker,created,marker))
    # A legacy launch can precede the signed chosen-result delivery.
    # Only that delivery may bind a still-unconfigured legacy row.
    legacy = marker.startswith('gw:')
    if legacy_proof is not None:
        if not legacy or not isinstance(legacy_proof, str) or not re.fullmatch(r'[A-Za-z0-9_-]{22}', legacy_proof):
            raise ValueError('invalid legacy proof')
        conn.execute("UPDATE telegram_invites SET inline_sender_token=? "
                     "WHERE invite_id=? AND inline_sender_token=? AND settings_json IS NULL AND status='waiting'",
                     ('g2:'+legacy_proof, gid, marker))
    row = conn.execute('SELECT inline_sender_token FROM telegram_invites WHERE invite_id=?',(gid,)).fetchone()
    stored = row['inline_sender_token'] if row else ''
    if stored != marker and not (legacy and (stored or '').startswith('g2:')
                                 and (legacy_proof is None or stored == 'g2:'+legacy_proof)):
        raise ValueError('conflicting invitation')
    if inline_id:
        conn.execute("INSERT INTO arena_v77_inline(invite_id,inline_id,animated,stage,updated) "
                     "VALUES(?,?,0,'new',?) ON CONFLICT(invite_id) DO NOTHING",(gid,inline_id,time.time()))
    return gid

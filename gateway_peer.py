"""Gateway rate-limit identity only; never grants authentication."""
import base64
import hashlib
import hmac
import re
import time


def verified_peer(secret, method, path, headers, now=None):
    if not secret or len(secret) < 32:
        return None
    peer = headers.get('X-Arena-Peer', '')
    stamp = headers.get('X-Arena-Peer-Time', '')
    mac = headers.get('X-Arena-Peer-Mac', '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{22}', peer) or not re.fullmatch(r'[0-9]{10}', stamp) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', mac):
        return None
    if abs((time.time() if now is None else now) - int(stamp)) > 90:
        return None
    message = '\n'.join(('peer-v1', method, path, stamp, peer))
    expected = base64.urlsafe_b64encode(hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()).decode().rstrip('=')
    return 'gateway:' + peer if hmac.compare_digest(expected, mac) else None


def wsgi_peer(secret, environ):
    """Use only verified gateway headers; otherwise retain the transport peer."""
    headers = {name: environ.get('HTTP_' + name.upper().replace('-', '_'), '')
               for name in ('X-Arena-Peer', 'X-Arena-Peer-Time', 'X-Arena-Peer-Mac')}
    return verified_peer(secret, environ.get('REQUEST_METHOD', ''),
                         environ.get('PATH_INFO', ''), headers) or environ.get('REMOTE_ADDR') or 'unknown'

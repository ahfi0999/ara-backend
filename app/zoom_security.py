"""Compatible with the existing Node AES-GCM envelope and Zoom signatures."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException
from .config import get_settings


def encryption_key():
    value = get_settings().zoom_token_encryption_key
    if not re.fullmatch(r'[a-fA-F0-9]{64}', value):
        raise HTTPException(503, 'Zoom token encryption is not configured')
    return bytes.fromhex(value)


def seal(value):
    nonce = secrets.token_bytes(12)
    encrypted = AESGCM(encryption_key()).encrypt(nonce, json.dumps(value, separators=(',', ':')).encode(), None)
    encode = lambda data: base64.urlsafe_b64encode(data).rstrip(b'=').decode()
    return '.'.join(('v1', encode(nonce), encode(encrypted[-16:]), encode(encrypted[:-16])))


def unseal(value):
    try:
        version, nonce, tag, ciphertext = value.split('.')
        decode = lambda data: base64.urlsafe_b64decode(data + '=' * (-len(data) % 4))
        if version != 'v1' or len(decode(nonce)) != 12 or len(decode(tag)) != 16:
            raise ValueError()
        return json.loads(AESGCM(encryption_key()).decrypt(decode(nonce), decode(ciphertext) + decode(tag), None))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, 'Reconnect this Zoom account') from None


def verify_webhook(raw, timestamp, signature, secret, now=None):
    if not secret or not re.fullmatch(r'\d{10}', timestamp) or not re.fullmatch(r'v0=[a-f0-9]{64}', signature):
        return False
    if abs((time.time() if now is None else now) - int(timestamp)) > 300:
        return False
    expected = 'v0=' + hmac.new(secret.encode(), b'v0:' + timestamp.encode() + b':' + raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)

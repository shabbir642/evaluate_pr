"""
GitHub tokens are encrypted before they reach the database.

AES-256-GCM with TOKEN_KEY, which exists only in the server's environment, and
bound to the owner's GitHub id: a row copied onto someone else does not open.
"""
import base64
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_NONCE = 12


class CannotOpen(Exception):
    """The stored token was sealed with another key or for another person."""


def _cipher():
    key = base64.urlsafe_b64decode(os.environ["TOKEN_KEY"])
    if len(key) != 32:
        raise RuntimeError("TOKEN_KEY must be 32 random bytes in base64url")
    return AESGCM(key)


def seal(token, github_id):
    nonce = os.urandom(_NONCE)
    return nonce + _cipher().encrypt(nonce, token.encode(), str(github_id).encode())


def unseal(sealed, github_id):
    sealed = bytes(sealed)
    try:
        return _cipher().decrypt(sealed[:_NONCE], sealed[_NONCE:], str(github_id).encode()).decode()
    except InvalidTag:
        raise CannotOpen() from None

"""Sealing secrets so only the worker can read them.

Secrets are sealed with an X25519 public key (libsodium sealed boxes). The web
app holds only the public key, so it can store a token a person enters but can
never read one back. The worker holds the private key and opens a secret only
when a run needs it.
"""

import base64
from dataclasses import dataclass

from nacl.public import PrivateKey, PublicKey, SealedBox
from nacl.secret import SecretBox
from nacl.utils import random


@dataclass(frozen=True)
class KeyPair:
    public: str
    private: str


def generate_keypair() -> KeyPair:
    key = PrivateKey.generate()
    return KeyPair(
        public=base64.b64encode(bytes(key.public_key)).decode(),
        private=base64.b64encode(bytes(key)).decode(),
    )


def seal(public_key_b64: str, plaintext: str) -> bytes:
    return SealedBox(PublicKey(base64.b64decode(public_key_b64))).encrypt(plaintext.encode())


def open_sealed(private_key_b64: str, sealed: bytes) -> str:
    return SealedBox(PrivateKey(base64.b64decode(private_key_b64))).decrypt(sealed).decode()


def generate_key() -> str:
    return base64.b64encode(random(SecretBox.KEY_SIZE)).decode()


def encrypt(key_b64: str, plaintext: str) -> bytes:
    """Encrypt something the same process reads back, with a key only it holds."""
    return bytes(SecretBox(base64.b64decode(key_b64)).encrypt(plaintext.encode()))


def decrypt(key_b64: str, encrypted: bytes) -> str:
    return SecretBox(base64.b64decode(key_b64)).decrypt(encrypted).decode()


def hint(plaintext: str) -> str:
    """The last four characters, for telling secrets apart in the UI."""
    return plaintext[-4:] if len(plaintext) >= 12 else ""

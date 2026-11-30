"""Sealing secrets so only the worker can read them.

Secrets are sealed with an X25519 public key (libsodium sealed boxes). The web
app holds only the public key, so it can store a token a person enters but can
never read one back. The worker holds the private key and opens a secret only
when a run needs it.
"""

import base64
from dataclasses import dataclass

from nacl.public import PrivateKey, PublicKey, SealedBox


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


def hint(plaintext: str) -> str:
    """The last four characters, for telling secrets apart in the UI."""
    return plaintext[-4:] if len(plaintext) >= 12 else ""

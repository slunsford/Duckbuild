"""A software passkey authenticator, so tests can run real WebAuthn ceremonies."""

import base64
import hashlib
import json
import os
import struct
from dataclasses import dataclass, field

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


UP, UV, AT = 0x01, 0x04, 0x40


@dataclass
class Passkey:
    rp_id: str
    user_handle: bytes
    credential_id: bytes = field(default_factory=lambda: os.urandom(16))
    key: ec.EllipticCurvePrivateKey = field(default_factory=lambda: ec.generate_private_key(ec.SECP256R1()))
    sign_count: int = 0


class Authenticator:
    def __init__(self, origin: str, aaguid: bytes = bytes(16)):
        self.origin = origin
        self.aaguid = aaguid
        self.passkeys: list[Passkey] = []

    def _client_data(self, kind: str, challenge: str) -> bytes:
        return json.dumps(
            {"type": kind, "challenge": challenge, "origin": self.origin, "crossOrigin": False}
        ).encode()

    def create(self, options: dict) -> dict:
        rp_id = options["rp"]["id"]
        pk = Passkey(rp_id=rp_id, user_handle=unb64url(options["user"]["id"]))
        numbers = pk.key.public_key().public_numbers()
        cose_key = cbor2.dumps(
            {1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")}
        )
        auth_data = (
            hashlib.sha256(rp_id.encode()).digest()
            + bytes([UP | UV | AT])
            + struct.pack(">I", 0)
            + self.aaguid
            + struct.pack(">H", len(pk.credential_id))
            + pk.credential_id
            + cose_key
        )
        self.passkeys.append(pk)
        return {
            "id": b64url(pk.credential_id),
            "rawId": b64url(pk.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64url(self._client_data("webauthn.create", options["challenge"])),
                "attestationObject": b64url(
                    cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
                ),
                "transports": ["internal"],
            },
            "clientExtensionResults": {},
        }

    def get(self, options: dict, passkey: Passkey | None = None) -> dict:
        pk = passkey or self.passkeys[-1]
        pk.sign_count += 1
        client_data = self._client_data("webauthn.get", options["challenge"])
        auth_data = (
            hashlib.sha256(pk.rp_id.encode()).digest() + bytes([UP | UV]) + struct.pack(">I", pk.sign_count)
        )
        signature = pk.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return {
            "id": b64url(pk.credential_id),
            "rawId": b64url(pk.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64url(client_data),
                "authenticatorData": b64url(auth_data),
                "signature": b64url(signature),
                "userHandle": b64url(pk.user_handle),
            },
            "clientExtensionResults": {},
        }

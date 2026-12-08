"""Jitsi Meet integration service: unpredictable room generation, JWT access, and lifecycle checks."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass

from app.config import Settings


@dataclass(frozen=True)
class JitsiJoinConfig:
    domain: str
    room_name: str
    jwt: str | None
    display_name: str
    role: str  # candidate | proctor
    embed_url: str


class JitsiIntegrationService:
    def __init__(self, settings: Settings):
        self.settings = settings

    @staticmethod
    def generate_room_name(session_id: str) -> str:
        """Generate an unpredictable room name containing no candidate PII."""
        suffix = secrets.token_hex(8)
        short = "".join(ch for ch in session_id if ch.isalnum())[-8:].lower() or "session"
        return f"vtab-{short}-{suffix}"

    def _sign_jitsi_jwt(self, *, room_name: str, display_name: str, email: str, is_moderator: bool, ttl_seconds: int = 7200) -> str | None:
        if not (self.settings.jitsi_app_id and self.settings.jitsi_jwt_secret):
            return None
        now = int(time.time())
        header = {"alg": "HS256", "typ": "JWT"}
        payload = {
            "aud": "jitsi",
            "iss": self.settings.jitsi_app_id,
            "sub": self.settings.jitsi_domain,
            "room": room_name,
            "iat": now,
            "exp": now + ttl_seconds,
            "context": {
                "user": {
                    "name": display_name,
                    "email": email,
                    "moderator": is_moderator,
                }
            },
        }
        def _enc(obj: dict) -> str:
            raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
            return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        signing_input = f"{_enc(header)}.{_enc(payload)}"
        sig = base64.urlsafe_b64encode(
            hmac.new(self.settings.jitsi_jwt_secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
        ).decode("ascii").rstrip("=")
        return f"{signing_input}.{sig}"

    def build_join_config(
        self,
        *,
        domain: str,
        room_name: str,
        room_closed: bool,
        display_name: str,
        email: str,
        role: str,
    ) -> JitsiJoinConfig:
        if room_closed:
            raise ValueError("Jitsi room is closed and cannot be reused.")
        is_mod = role == "proctor"
        jwt = self._sign_jitsi_jwt(room_name=room_name, display_name=display_name, email=email, is_moderator=is_mod)
        embed_url = f"https://{domain}/{room_name}"
        if jwt:
            embed_url = f"{embed_url}?jwt={jwt}"
        return JitsiJoinConfig(
            domain=domain,
            room_name=room_name,
            jwt=jwt,
            display_name=display_name,
            role=role,
            embed_url=embed_url,
        )

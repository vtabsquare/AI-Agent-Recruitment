"""Jitsi Meet integration service: unpredictable room generation, JWT access, and lifecycle checks.

Providers (``JITSI_PROVIDER``; Interview Workflow Improvements - Phase 4):

* ``jaas``        - Jitsi as a Service on ``8x8.vc``. RS256 JWT signed with the JaaS API key
                    (``JITSI_APP_ID`` = vpaas-magic-cookie tenant, ``JITSI_KID``, ``JITSI_PRIVATE_KEY_FILE``).
                    No ads / promo banners; room = ``<app_id>/<room>``; script ``https://8x8.vc/<app_id>/external_api.js``.
* ``self_hosted`` - own Jitsi deployment (``JITSI_DOMAIN``) with token auth (HS256, ``JITSI_JWT_SECRET``).
* ``public``      - ``meet.jit.si`` without a token (development only).
* ``auto``        - jaas when a JaaS key is configured, self_hosted for a non-public domain, else public.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from app.config import Settings
from app.logging_setup import get_logger

log = get_logger("interview.jitsi")
JAAS_DOMAIN = "8x8.vc"
PUBLIC_DOMAIN = "meet.jit.si"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _enc(obj: dict) -> str:
    return _b64(json.dumps(obj, separators=(",", ":")).encode("utf-8"))


@dataclass(frozen=True)
class JitsiJoinConfig:
    domain: str
    room_name: str
    jwt: str | None
    display_name: str
    role: str  # candidate | proctor
    embed_url: str
    provider: str = "public"
    api_room: str = ""        # roomName passed to JitsiMeetExternalAPI (JaaS: "<app_id>/<room>")
    script_url: str = ""      # external_api.js URL


class JitsiIntegrationService:
    def __init__(self, settings: Settings):
        self.settings = settings

    @staticmethod
    def generate_room_name(session_id: str) -> str:
        """Generate an unpredictable room name containing no candidate PII."""
        suffix = secrets.token_hex(8)
        short = "".join(ch for ch in session_id if ch.isalnum())[-8:].lower() or "session"
        return f"vtab-{short}-{suffix}"

    # ------------------------------------------------------------------ provider resolution
    def provider(self) -> str:
        st = self.settings
        p = (getattr(st, "jitsi_provider", "auto") or "auto").lower()
        if p != "auto":
            return p
        if st.jitsi_app_id and getattr(st, "jitsi_private_key_file", "") and getattr(st, "jitsi_kid", ""):
            return "jaas"
        if (st.jitsi_domain or PUBLIC_DOMAIN).lower() not in {PUBLIC_DOMAIN, JAAS_DOMAIN}:
            return "self_hosted"
        return "public"

    def domain(self, stored: str | None = None) -> str:
        if self.provider() == "jaas":
            return JAAS_DOMAIN
        return stored or self.settings.jitsi_domain or PUBLIC_DOMAIN

    # ------------------------------------------------------------------ tokens
    def _private_key(self):
        from cryptography.hazmat.primitives import serialization
        path = Path(self.settings.jitsi_private_key_file)
        return serialization.load_pem_private_key(path.read_bytes(), password=None)

    def _sign_jaas_jwt(self, *, room_name: str, display_name: str, email: str, is_moderator: bool, user_id: str,
                       ttl_seconds: int = 4 * 3600) -> str | None:
        """JaaS (8x8.vc) RS256 token. Room-scoped, features locked down (no recording / livestream / dial-out)."""
        st = self.settings
        try:
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import padding
            key = self._private_key()
        except Exception as e:  # missing file / bad PEM: never leak, fall back to an unauthenticated join failure
            log.error("JaaS private key unavailable (%s); cannot sign meeting token", type(e).__name__)
            return None
        now = int(time.time())
        header = {"alg": "RS256", "kid": st.jitsi_kid, "typ": "JWT"}
        payload = {
            "aud": "jitsi", "iss": "chat", "sub": st.jitsi_app_id, "room": room_name,
            "iat": now, "nbf": now - 10, "exp": now + ttl_seconds,
            "context": {
                "user": {"id": user_id, "name": display_name, "email": email,
                         "moderator": "true" if is_moderator else "false", "avatar": ""},
                "features": {"livestreaming": "false", "recording": "false", "transcription": "false",
                             "outbound-call": "false", "sip-outbound-call": "false"},
                "room": {"regex": False},
            },
        }
        signing_input = f"{_enc(header)}.{_enc(payload)}".encode("ascii")
        sig = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input.decode('ascii')}.{_b64(sig)}"

    def _sign_jitsi_jwt(self, *, room_name: str, display_name: str, email: str, is_moderator: bool, ttl_seconds: int = 4 * 3600) -> str | None:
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
        prov = self.provider()
        if prov == "jaas":
            app_id = self.settings.jitsi_app_id
            domain = JAAS_DOMAIN
            uid = hashlib.sha256(f"{room_name}|{role}|{email}".encode()).hexdigest()[:16]
            jwt = self._sign_jaas_jwt(room_name=room_name, display_name=display_name, email=email, is_moderator=is_mod, user_id=uid)
            api_room = f"{app_id}/{room_name}"
            script_url = f"https://{JAAS_DOMAIN}/{app_id}/external_api.js"
        else:
            domain = domain or self.domain()
            # HS256 token whenever JITSI_APP_ID + JITSI_JWT_SECRET are set (self-hosted token auth)
            jwt = self._sign_jitsi_jwt(room_name=room_name, display_name=display_name, email=email,
                                       is_moderator=is_mod)
            api_room = room_name
            script_url = f"https://{domain}/external_api.js"
        embed_url = f"https://{domain}/{api_room}"
        if jwt:
            embed_url = f"{embed_url}?jwt={jwt}"
        return JitsiJoinConfig(
            domain=domain,
            room_name=room_name,
            jwt=jwt,
            display_name=display_name,
            role=role,
            embed_url=embed_url,
            provider=prov,
            api_room=api_room,
            script_url=script_url,
        )

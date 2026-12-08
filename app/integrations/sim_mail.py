"""Simulation mailbox: reads .eml files from a folder, 'sends' by writing .eml files. No real email."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from app.config import Settings
from app.domain.schemas import InboundEmail, OutgoingEmail, SendResult
from app.integrations.mail_base import MailAuthError, MailProvider, MailTransientError, build_mime, parse_rfc822


class SimulationMailProvider(MailProvider):
    name = "simulation"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.inbox = settings.sim_inbox_dir
        self.outbox = settings.sim_outbox_dir
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.outbox.mkdir(parents=True, exist_ok=True)
        self._index: dict[str, Path] = {}
        # test hooks
        self.fail_next_sends = 0
        self.auth_broken = False

    def _scan(self) -> list[str]:
        ids = []
        for p in sorted(self.inbox.glob("*.eml"), key=lambda x: (x.stat().st_mtime, x.name)):
            mid = "sim-" + hashlib.sha256(p.read_bytes()).hexdigest()[:24]
            self._index[mid] = p
            ids.append(mid)
        return ids

    def fetch_new(self, checkpoint: dict) -> tuple[list[str], dict]:
        if self.auth_broken:
            raise MailAuthError("simulated OAuth expiry")
        seen = set(checkpoint.get("seen_files", []))
        ids = []
        for mid in self._scan():
            if self._index[mid].name not in seen:
                ids.append(mid)
        new_cp = {"seen_files": sorted(seen | {self._index[m].name for m in ids})[-5000:]}
        return ids, new_cp

    def reconcile(self) -> list[str]:
        return self._scan()

    def get_message(self, provider_message_id: str) -> InboundEmail:
        if self.auth_broken:
            raise MailAuthError("simulated OAuth expiry")
        if provider_message_id not in self._index:
            self._scan()
        p = self._index[provider_message_id]
        return parse_rfc822(p.read_bytes(), provider_message_id, thread_id=None)

    def send(self, msg: OutgoingEmail) -> SendResult:
        if self.auth_broken:
            raise MailAuthError("simulated OAuth expiry")
        if self.fail_next_sends > 0:
            self.fail_next_sends -= 1
            raise MailTransientError("simulated send failure")
        mime = build_mime(msg, self.settings.mailbox, self.settings.company_name + " Recruitment")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = self.outbox / f"{stamp}_{msg.outbox_id}.eml"
        path.write_bytes(bytes(mime))
        sent_index = self.outbox / "_sent_index.json"
        idx = json.loads(sent_index.read_text()) if sent_index.exists() else {}
        idx[msg.rfc822_message_id] = path.name
        sent_index.write_text(json.dumps(idx, indent=1))
        thread = msg.thread_id or "sim-thread-" + hashlib.sha256(msg.rfc822_message_id.encode()).hexdigest()[:16]
        return SendResult(provider_message_id="simsent-" + msg.outbox_id, thread_id=thread)

    def was_sent(self, rfc822_message_id: str) -> bool:
        sent_index = self.outbox / "_sent_index.json"
        return sent_index.exists() and rfc822_message_id in json.loads(sent_index.read_text())

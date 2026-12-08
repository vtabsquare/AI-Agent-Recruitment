"""Runtime context shared by all agents (dependency container)."""
from __future__ import annotations

from dataclasses import dataclass, field

from app.config import Mode, Settings
from app.db.session import Database
from app.integrations.calendar import CalendarProvider, build_calendar
from app.integrations.llm import LLMClient, build_llm
from app.integrations.mail_base import MailProvider
from app.integrations.ocr_scan import MalwareScanner, OCREngine, build_ocr, build_scanner
from app.integrations.storage import Storage, build_storage


@dataclass
class AppContext:
    settings: Settings
    db: Database
    mail: MailProvider
    llm: LLMClient
    storage: Storage
    ocr: OCREngine
    scanner: MalwareScanner
    calendar: CalendarProvider | None = None
    mail_auth_ok: bool = True
    calendar_auth_ok: bool = True
    flags: dict = field(default_factory=dict)


def build_mail(settings: Settings) -> MailProvider:
    """Simulation: folder mailbox. Test/production: Gmail inbound, Brevo or Gmail outbound."""
    if settings.mode == Mode.SIMULATION:
        from app.integrations.sim_mail import SimulationMailProvider
        return SimulationMailProvider(settings)
    from app.integrations.gmail_client import GmailProvider
    gmail = GmailProvider(settings)
    if settings.outbound_provider == "brevo":
        from app.integrations.brevo import BrevoMailSender, RoutedMailProvider
        return RoutedMailProvider(gmail, BrevoMailSender(settings))
    return gmail


def build_context(settings: Settings, db: Database | None = None, mail: MailProvider | None = None,
                  llm: LLMClient | None = None, calendar: CalendarProvider | None = None) -> AppContext:
    db = db or Database(settings.database_url)
    mail = mail or build_mail(settings)
    llm = llm or build_llm(settings)
    cal = calendar or (build_calendar(settings) if settings.scheduling_enabled else None)
    return AppContext(settings=settings, db=db, mail=mail, llm=llm, storage=build_storage(settings),
                      ocr=build_ocr(settings, llm), scanner=build_scanner(settings), calendar=cal)

"""Read the guardian account and publish the filtered school snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import keyring.errors

from infomentor_mcp.app.digest import DigestFilter, content_fingerprint, elapsed
from infomentor_mcp.app.muse_mail import MuseMail
from infomentor_mcp.auth.renewal import Renewal
from infomentor_mcp.errors import AuthenticationExpiredError, HubReadRedirected, InfoMentorError
from infomentor_mcp.features.attachments import AttachmentReader
from infomentor_mcp.features.calendar import Calendar
from infomentor_mcp.features.image_text import image_text
from infomentor_mcp.features.news import News
from infomentor_mcp.features.notifications import Notifications
from infomentor_mcp.hub.hub import Hub
from infomentor_mcp.hub.read_scope import check_read_request
from infomentor_mcp.hub.transport import HubTransport
from infomentor_mcp.models import STOCKHOLM, DateRange, Notification
from infomentor_mcp.storage.credentials import MobileCredentialStore
from infomentor_mcp.storage.session import SessionStore

NEWS_ROUTE = re.compile(r"/(?:communication/)?news/([A-Za-z0-9_-]+)", re.I)
EVENT_ID = re.compile(r"[A-Za-z0-9_-]+")
RECONCILE_SECONDS = 6 * 3600
DIGEST_HEARTBEAT_SECONDS = 24 * 3600
MAX_NEWS = 20
MAX_EVENTS = 120
MAX_OCR_IMAGES = 8


def notification_target(reference: str | None) -> tuple[str, str] | None:
    """Parse identifiers from known Hub routes. References are never requested as URLs."""
    if not reference:
        return None
    try:
        url = urlsplit(reference)
        if url.scheme or url.netloc:
            if url.scheme != "https" or url.netloc != "hub.infomentor.se":
                return None
        route = urlsplit("/" + url.fragment.lstrip("!/")) if url.fragment else url
        if match := NEWS_ROUTE.fullmatch(route.path.rstrip("/")):
            return "news", match[1]
        if route.path.lower().startswith(("/calendar/", "/calendarv2/")) or (
            route.path.lower().rstrip("/") in {"", "/calendar", "/calendarv2"}
        ):
            values = parse_qs(route.query).get("eventId", [])
            if len(values) == 1 and EVENT_ID.fullmatch(values[0]):
                return "calendar", values[0]
    except ValueError:
        pass
    return None


def write_json(path: Path, data: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".infomentor-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fchmod(file.fileno(), mode)
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class OCRBudget:
    def __init__(self) -> None:
        self.remaining = MAX_OCR_IMAGES

    def __call__(self, data: bytes) -> str | None:
        if self.remaining == 0:
            return None
        self.remaining -= 1
        return image_text(data)


class SchoolPublisher:
    def __init__(
        self, store: SessionStore, snapshot_path: Path, *,
        child_ids: list[str] | None = None, redact: list[str] | None = None,
        group_readable: bool = False,
    ) -> None:
        self.store = store
        self.snapshot_path = snapshot_path
        self.state_path = store.state_dir / "publisher.json"
        if snapshot_path.resolve().is_relative_to(store.state_dir.resolve()):
            raise ValueError("Put the published snapshot outside the publisher's private state.")
        self.child_ids = child_ids
        self.redact = redact or []
        self.snapshot_mode = 0o640 if group_readable else 0o600

    def publish(self, mail: MuseMail | None = None) -> dict:
        now = datetime.now(STOCKHOLM)
        with self.store.locked(timeout=0):
            previous = self._load_state()
            try:
                session = self.store.load()
                mobile = MobileCredentialStore(self.store).load() if session else None
                if (
                    session is None or mobile is None or not mobile.verified
                    or mobile.revocation_acknowledged or session.mobile_binding != mobile.binding
                ):
                    raise AuthenticationExpiredError("The publisher requires active mobile access.")
                with Hub(
                    self.store, Renewal(self.store),
                    transport=HubTransport(request_guard=check_read_request),
                ) as hub:
                    state, snapshot = hub.run(lambda: self._collect(hub, previous, now))
            except (InfoMentorError, httpx.HTTPError, keyring.errors.KeyringError, OSError):
                self._mark_stale(previous, now)
                raise

            write_json(self.state_path, state)
            write_json(self.snapshot_path, snapshot, self.snapshot_mode)
            sent = False
            if mail is not None:
                fingerprint = content_fingerprint(snapshot)
                if (
                    state.get("delivered_for") != mail.recipient
                    or state.get("delivered_digest") != fingerprint
                    or elapsed(state.get("delivered_at"), now, DIGEST_HEARTBEAT_SECONDS)
                ):
                    mail.send(snapshot, fingerprint)
                    state.update(
                        delivered_at=now.isoformat(), delivered_digest=fingerprint,
                        delivered_for=mail.recipient,
                    )
                    write_json(self.state_path, state)
                    sent = True
            return {"status": "current", "checked_at": now.isoformat(), "sent": sent}

    def _load_state(self) -> dict:
        try:
            with self.state_path.open(encoding="utf-8") as stream:
                state = json.load(stream)
            if isinstance(state, dict) and state.get("version") == 1:
                return state
        except (FileNotFoundError, ValueError):
            pass
        return {}

    def _mark_stale(self, previous: dict, now: datetime) -> None:
        snapshot = {
            "published_at": now.isoformat(), "checked_at": previous.get("checked_at"),
            "status": "stale", "events": [], "notices": [],
            "attention": ["The latest InfoMentor check failed. Open InfoMentor for current data."],
        }
        write_json(self.snapshot_path, snapshot, self.snapshot_mode)

    def _collect(self, hub: Hub, previous: dict, now: datetime) -> tuple[dict, dict]:
        notifications, news, calendar = Notifications(hub), News(hub), Calendar(hub)
        today = now.date()
        period = DateRange(today, today + timedelta(days=60))
        owners: dict[tuple[str, str], str] = {}
        with hub.pupils.visiting(self.child_ids) as children:
            scope = hashlib.sha256(json.dumps([
                hub.transport.mobile_binding,
                sorted(child.id for child in children),
                sorted(self.redact),
            ]).encode()).hexdigest()
            if previous.get("scope") != scope:
                previous = {}
            filters = DigestFilter([child.name for child in children], self.redact)
            signals = []
            for child in children:
                hub.pupils.select(child.id)
                signals.extend((child.id, row) for row in notifications.read_selected(
                    child.id, owners,
                ))

            signatures = {self._signature(child_id, row) for child_id, row in signals}
            new_signals = signatures - set(previous.get("signals", []))
            recent = [
                (child_id, row, notification_target(row.source_reference))
                for child_id, row in signals
                if row.states[child_id] in {"New", "Seen"}
                or self._signature(child_id, row) in new_signals
            ]
            sources = {
                target[0] for child_id, row, target in recent
                if target and self._signature(child_id, row) in new_signals
            }
            news_targets = {target[1] for _, _, target in recent if target and target[0] == "news"}
            full = elapsed(previous.get("reconciled_at"), now, RECONCILE_SECONDS)
            state = {
                **previous, "version": 1, "scope": scope, "checked_at": now.isoformat(),
                "signals": sorted(signatures),
            }
            if full or "news" in sources:
                state["notices"], state["news_ids"] = self._news(
                    hub, news, children, filters, news_targets,
                )
            if full or "calendar" in sources or previous.get("calendar_incomplete"):
                events, calendar_ids, incomplete = self._events(
                    hub, calendar, children, filters, period,
                )
                state.update(events=events, calendar_ids=calendar_ids,
                             calendar_incomplete=incomplete)
            if full:
                state["reconciled_at"] = now.isoformat()
            attention = self._attention(recent, state)
            events = [event for event in state["events"] if event["end"][:10] >= today.isoformat()]
            snapshot = {
                "published_at": now.isoformat(), "checked_at": now.isoformat(), "status": "current",
                "events": events, "notices": state["notices"], "attention": attention,
            }
            return state, snapshot

    @staticmethod
    def _signature(child_id: str, item: Notification) -> str:
        data = [child_id, item.id, item.sent_at, item.order_date, item.source_reference,
                item.title, item.subtitle, item.notification_type]
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()

    @staticmethod
    def _attention(recent: list, state: dict) -> list[str]:
        unmatched, other = set(), set()
        for child_id, row, target in recent:
            if target is None:
                other.add(row.id)
            elif target[1] not in state[f"{target[0]}_ids"].get(child_id, []):
                unmatched.add(row.id)
        attention = []
        if unmatched:
            attention.append(f"{len(unmatched)} updates refer to items outside the current feed.")
        if other:
            attention.append(f"{len(other)} notifications need attention in InfoMentor.")
        if state.get("calendar_incomplete"):
            attention.append("Calendar coverage is incomplete. Confirm dates in InfoMentor.")
        return attention

    @staticmethod
    def _news(hub, news, children, filters, targets) -> tuple[list[dict], dict[str, list[str]]]:
        available: dict[str, list[str]] = {}
        grouped = {}
        for child in children:
            hub.pupils.select(child.id)
            items = news.read_selected(child.id)
            available[child.id] = []
            for item in items:
                available[child.id].append(item.id)
                grouped.setdefault(item.id, (child.id, item))

        reader = AttachmentReader(hub.transport, ocr=OCRBudget(), allow_pdf=False)
        latest = sorted(
            grouped.values(),
            key=lambda pair: (pair[1].id in targets, pair[1].published_at or ""), reverse=True,
        )[:MAX_NEWS]
        for child_id, item in latest:
            if item.attachments:
                hub.pupils.select(child_id)
                reader.enrich([item])
        visible_ids = {item.id for _, item in latest}
        return [filters.news(item) for _, item in latest], {
            child_id: [item_id for item_id in ids if item_id in visible_ids]
            for child_id, ids in available.items()
        }

    @staticmethod
    def _events(
        hub, calendar, children, filters, period,
    ) -> tuple[list[dict], dict[str, list[str]], bool]:
        entries, available = {}, {}
        for child in children:
            hub.pupils.select(child.id)
            try:
                items = calendar.read_selected(child.id, period)
            except HubReadRedirected as error:
                if not error.redirected_within_hub:
                    raise
                # The authenticated homepage confirms this pupil's session still works.
                # A session failure here propagates to Hub's usual renewal and retry.
                home = hub.transport.get_page("/")
                if not hub.pupils.same_name(child.name, hub.pupils.selected_name(home)):
                    raise
                continue
            available[child.id] = [item.id for item in items]
            for item in items:
                entries.setdefault(item.id, item)
        upcoming = sorted(entries.values(), key=lambda item: (item.starts_at, item.id))[:MAX_EVENTS]
        visible_ids = {item.id for item in upcoming}
        return [filters.event(item) for item in upcoming], {
            child_id: [item_id for item_id in ids if item_id in visible_ids]
            for child_id, ids in available.items()
        }, len(available) != len(children)

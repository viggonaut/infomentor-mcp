"""Read the guardian account and publish the filtered school snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import keyring.errors

from infomentor_mcp.app.digest import (
    DigestFilter,
    content_fingerprint,
    diff_contacts,
    elapsed,
    is_weekly_letter,
)
from infomentor_mcp.app.muse_mail import MuseMail
from infomentor_mcp.auth.renewal import Renewal
from infomentor_mcp.errors import (
    AuthenticationExpiredError,
    HubReadRedirected,
    InfoMentorError,
    UnexpectedInfoMentorResponse,
)
from infomentor_mcp.features.attachments import AttachmentReader
from infomentor_mcp.features.calendar import Calendar
from infomentor_mcp.features.contacts import Contacts
from infomentor_mcp.features.image_text import image_text
from infomentor_mcp.features.news import News
from infomentor_mcp.features.notifications import Notifications
from infomentor_mcp.hub.hub import Hub
from infomentor_mcp.hub.read_scope import check_read_request
from infomentor_mcp.hub.transport import HubTransport
from infomentor_mcp.models import STOCKHOLM, Attachment, CalendarEntry, DateRange, Notification
from infomentor_mcp.storage.credentials import MobileCredentialStore
from infomentor_mcp.storage.session import SessionStore

NEWS_ROUTE = re.compile(r"/(?:communication/)?news/([A-Za-z0-9_-]+)", re.I)
EVENT_ID = re.compile(r"[A-Za-z0-9_-]+")
TILE_CODE_NAME = re.compile(r"""["']codeName["']\s*:\s*["']([a-z0-9_]+)["']""", re.I)
RECONCILE_SECONDS = 6 * 3600
CONTACTS_REFRESH_SECONDS = 30 * 24 * 3600
MAX_NEWS = 20
MAX_EVENTS = 120
MAX_WEEKLY_LETTERS = 30
MAX_CACHED_ATTACHMENTS = 100
CALENDAR_MAX_ATTACHMENTS = 20
CALENDAR_MAX_TEXT_CHARS = 150_000
ROLLING_LOOKBACK_DAYS = 14
MAX_OCR_IMAGES = 8
STATE_VERSION = 2


def _item_hash(item: dict) -> str:
    return hashlib.sha256(
        json.dumps(item, sort_keys=True, ensure_ascii=True).encode()
    ).hexdigest()


def _letter_fingerprint(filtered: dict, attachments: list[Attachment]) -> str:
    stable = {k: v for k, v in filtered.items() if k != "change"}
    att_meta = sorted(
        (att.id or "", att.status, att.content_sha256 or "")
        for att in attachments
    )
    payload = json.dumps(
        {"letter": stable, "attachments": att_meta},
        sort_keys=True,
        ensure_ascii=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _home_lacks_calendarv2(home_html: str) -> bool:
    tiles = {match.group(1).lower() for match in TILE_CODE_NAME.finditer(home_html)}
    return bool(tiles) and "calendarv2" not in tiles


def _load_attachment_cache(raw: object) -> dict[str, Attachment]:
    cache: dict[str, Attachment] = {}
    if not isinstance(raw, dict):
        return cache
    for att_id, item in raw.items():
        if not isinstance(att_id, str) or not isinstance(item, dict):
            continue
        try:
            attachment = Attachment.model_validate(item)
        except Exception:
            continue
        if attachment.is_settled and attachment.id == att_id:
            cache[att_id] = attachment
    return cache


def _dump_attachment_cache(cache: dict[str, Attachment]) -> dict[str, dict]:
    settled = [
        (att_id, attachment)
        for att_id, attachment in cache.items()
        if attachment.is_settled and attachment.id == att_id
    ]
    return {
        att_id: attachment.model_dump()
        for att_id, attachment in settled[-MAX_CACHED_ATTACHMENTS:]
    }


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
        backfill_start: date | None = None,
        include_contacts: bool = True,
    ) -> None:
        self.store = store
        self.snapshot_path = snapshot_path
        self.state_path = store.state_dir / "publisher.json"
        if snapshot_path.resolve().is_relative_to(store.state_dir.resolve()):
            raise ValueError("Put the published snapshot outside the publisher's private state.")
        self.child_ids = child_ids
        self.redact = redact or []
        self.snapshot_mode = 0o640 if group_readable else 0o600
        self.backfill_start = backfill_start
        self.include_contacts = include_contacts

    def publish(
        self, mail: MuseMail | None = None, *, refresh_baseline: bool = False,
    ) -> dict:
        now = datetime.now(STOCKHOLM)
        with self.store.locked(timeout=0):
            previous = self._load_state()
            if refresh_baseline:
                previous = {
                    **previous,
                    "reconciled_at": None,
                    "contacts_checked_at": None,
                    "contacts_baseline": None,
                    "contacts_changes": [],
                    "backfilled_from": None,
                }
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
                sent = self._deliver(
                    mail, state, snapshot, now, force_baseline=refresh_baseline,
                )
                if sent:
                    write_json(self.state_path, state)
            return {"status": "current", "checked_at": now.isoformat(), "sent": sent}

    def _deliver(
        self, mail: MuseMail, state: dict, snapshot: dict, now: datetime, *,
        force_baseline: bool = False,
    ) -> bool:
        initial = (
            force_baseline
            or state.get("delivered_for") != mail.recipient
            or state.get("delivered_at") is None
        )
        event_hashes = [_item_hash(item) for item in snapshot["events"]]
        notice_hashes = [_item_hash(item) for item in snapshot["notices"]]
        letter_records: dict[str, dict] = state.get("letter_records", {})
        pending_letter_ids = [
            eid for eid, rec in letter_records.items()
            if rec.get("delivered_fingerprint") != rec.get("fingerprint")
        ]
        contacts_changes = list(snapshot.get("contacts_changes", []))
        attention = list(snapshot["attention"])

        if initial:
            payload = snapshot
            fingerprint = content_fingerprint(payload)
            mail.send(payload, fingerprint, include_contacts_baseline=True)
        else:
            prev_events = Counter(state.get("delivered_event_hashes", []))
            prev_notices = Counter(state.get("delivered_notice_hashes", []))
            prev_attention = set(state.get("delivered_attention", []))
            added_events = Counter(event_hashes) - prev_events
            added_notices = Counter(notice_hashes) - prev_notices
            new_attention = [line for line in attention if line not in prev_attention]
            if not (
                pending_letter_ids
                or added_events
                or added_notices
                or contacts_changes
                or new_attention
            ):
                return False
            pending_letters = sorted(
                (letter_records[eid]["entry"] for eid in pending_letter_ids),
                key=lambda item: (item["date"], item["title"]),
            )
            payload = {
                "published_at": snapshot["published_at"],
                "checked_at": snapshot["checked_at"],
                "status": snapshot["status"],
                "weekly_letters": pending_letters,
                "events": snapshot["events"] if added_events else [],
                "notices": snapshot["notices"] if added_notices else [],
                "attention": attention,
            }
            if contacts_changes:
                payload["contacts_changes"] = contacts_changes
            fingerprint = content_fingerprint(payload)
            mail.send(payload, fingerprint, include_contacts_baseline=False)

        for eid in pending_letter_ids:
            rec = letter_records[eid]
            rec["delivered_fingerprint"] = rec["fingerprint"]
            rec["entry"] = {**rec["entry"], "change": "current"}
        state.update(
            delivered_at=now.isoformat(),
            delivered_digest=content_fingerprint(snapshot),
            delivered_for=mail.recipient,
            delivered_event_hashes=event_hashes,
            delivered_notice_hashes=notice_hashes,
            delivered_attention=attention,
        )
        if contacts_changes:
            state["contacts_summary_sent_at"] = now.isoformat()
            state["contacts_changes"] = []
        return True

    def record_delivery(self, recipient: str, snapshot: dict, now: datetime | None = None) -> None:
        """Record an out-of-band initial delivery (e.g. interactive setup) in publisher state."""
        moment = now or datetime.now(STOCKHOLM)
        with self.store.locked():
            state = self._load_state()
            if not state:
                return
            for rec in state.get("letter_records", {}).values():
                rec["delivered_fingerprint"] = rec.get("fingerprint")
                if isinstance(rec.get("entry"), dict):
                    rec["entry"] = {**rec["entry"], "change": "current"}
            state.update(
                delivered_at=moment.isoformat(),
                delivered_digest=content_fingerprint(snapshot),
                delivered_for=recipient,
                delivered_event_hashes=[_item_hash(item) for item in snapshot.get("events", [])],
                delivered_notice_hashes=[_item_hash(item) for item in snapshot.get("notices", [])],
                delivered_attention=list(snapshot.get("attention", [])),
            )
            if snapshot.get("contacts_changes"):
                state["contacts_summary_sent_at"] = moment.isoformat()
                state["contacts_changes"] = []
            write_json(self.state_path, state)

    def _load_state(self) -> dict:
        try:
            with self.state_path.open(encoding="utf-8") as stream:
                state = json.load(stream)
            if isinstance(state, dict) and state.get("version") == STATE_VERSION:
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
        needs_backfill = (
            self.backfill_start is not None
            and previous.get("backfilled_from") != self.backfill_start.isoformat()
        )
        if needs_backfill:
            cal_start = min(self.backfill_start, today - timedelta(days=ROLLING_LOOKBACK_DAYS))
        elif self.backfill_start is not None:
            cal_start = today - timedelta(days=ROLLING_LOOKBACK_DAYS)
        else:
            cal_start = today
        period = DateRange(cal_start, today + timedelta(days=60))
        owners: dict[tuple[str, str], str] = {}
        with hub.pupils.visiting(self.child_ids) as children:
            scope = hashlib.sha256(json.dumps([
                hub.transport.mobile_binding,
                sorted(child.id for child in children),
                sorted(self.redact),
                self.include_contacts,
            ]).encode()).hexdigest()
            if previous.get("scope") != scope:
                previous = {}
                needs_backfill = self.backfill_start is not None
                if needs_backfill:
                    cal_start = min(
                        self.backfill_start, today - timedelta(days=ROLLING_LOOKBACK_DAYS)
                    )
                    period = DateRange(cal_start, today + timedelta(days=60))
            filters = DigestFilter([child.name for child in children], self.redact)
            attachment_cache = _load_attachment_cache(previous.get("attachment_cache"))
            ocr = OCRBudget()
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
                **previous, "version": STATE_VERSION, "scope": scope,
                "checked_at": now.isoformat(),
                "signals": sorted(signatures),
                "letter_records": dict(previous.get("letter_records", {})),
                "contacts_changes": list(previous.get("contacts_changes", [])),
            }
            if full or "news" in sources:
                state["notices"], state["news_ids"] = self._news(
                    hub, news, children, filters, news_targets, attachment_cache, ocr,
                )
            if (
                full
                or "calendar" in sources
                or needs_backfill
                or previous.get("calendar_incomplete")
            ):
                events, letter_records, calendar_ids, incomplete = self._events(
                    hub, calendar, children, filters, period, today,
                    state["letter_records"], attachment_cache, ocr,
                )
                state.update(
                    events=events,
                    letter_records=letter_records,
                    calendar_ids=calendar_ids,
                    calendar_incomplete=incomplete,
                )
                if self.backfill_start is not None and not incomplete:
                    state["backfilled_from"] = self.backfill_start.isoformat()
            if self.include_contacts and (
                state.get("contacts_baseline") is None
                or elapsed(state.get("contacts_checked_at"), now, CONTACTS_REFRESH_SECONDS)
            ):
                contacts = self._contacts(hub, children, filters, now)
                if contacts is not None:
                    prev_baseline = state.get("contacts_baseline")
                    changes = diff_contacts(prev_baseline, contacts)
                    state["contacts_baseline"] = contacts
                    state["contacts_checked_at"] = now.isoformat()
                    if changes and elapsed(
                        state.get("contacts_summary_sent_at"), now, CONTACTS_REFRESH_SECONDS
                    ):
                        state["contacts_changes"] = changes
                    elif prev_baseline is None:
                        state["contacts_changes"] = []
            state["attachment_cache"] = _dump_attachment_cache(attachment_cache)
            if full:
                state["reconciled_at"] = now.isoformat()
            attention = self._attention(recent, state)
            events = [event for event in state["events"] if event["end"][:10] >= today.isoformat()]
            weekly_letters = sorted(
                (rec["entry"] for rec in state["letter_records"].values()),
                key=lambda item: (item["date"], item["title"]),
            )
            snapshot = {
                "published_at": now.isoformat(), "checked_at": now.isoformat(), "status": "current",
                "events": events, "notices": state["notices"], "attention": attention,
            }
            if weekly_letters:
                snapshot["weekly_letters"] = weekly_letters
            if state.get("contacts_baseline") is not None:
                snapshot["contacts"] = state["contacts_baseline"]
            if state.get("contacts_changes"):
                snapshot["contacts_changes"] = state["contacts_changes"]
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
    def _news(
        hub, news, children, filters, targets, attachment_cache, ocr,
    ) -> tuple[list[dict], dict[str, list[str]]]:
        available: dict[str, list[str]] = {}
        grouped = {}
        for child in children:
            hub.pupils.select(child.id)
            items = news.read_selected(child.id)
            available[child.id] = []
            for item in items:
                available[child.id].append(item.id)
                grouped.setdefault(item.id, (child.id, item))

        reader = AttachmentReader(
            hub.transport, cache=attachment_cache, ocr=ocr, allow_pdf=True,
        )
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
        hub, calendar, children, filters, period, today,
        previous_letters, attachment_cache, ocr,
    ) -> tuple[list[dict], dict[str, dict], dict[str, list[str]], bool]:
        entries: dict[str, tuple[str, CalendarEntry]] = {}
        available: dict[str, list[str]] = {}
        incomplete = False
        for child in children:
            hub.pupils.select(child.id)
            try:
                items = calendar.read_window_selected(child.id, period)
            except HubReadRedirected as error:
                if not error.redirected_within_hub:
                    raise
                # The authenticated homepage confirms this pupil's session still works.
                # A session failure here propagates to Hub's usual renewal and retry.
                home = hub.transport.get_page("/")
                if not hub.pupils.same_name(child.name, hub.pupils.selected_name(home)):
                    raise
                if _home_lacks_calendarv2(home):
                    available[child.id] = []
                else:
                    incomplete = True
                continue
            available[child.id] = [item.id for item in items]
            for item in items:
                entries.setdefault(item.id, (child.id, item))

        letter_entries: list[tuple[str, CalendarEntry]] = []
        regular_entries: list[tuple[str, CalendarEntry]] = []
        for child_id, item in sorted(
            entries.values(), key=lambda pair: (pair[1].starts_at, pair[1].id)
        ):
            if is_weekly_letter(item.title):
                letter_entries.append((child_id, item))
            elif item.ends_at.date() >= today:
                regular_entries.append((child_id, item))
        regular_entries = regular_entries[:MAX_EVENTS]

        reader = AttachmentReader(
            hub.transport,
            cache=attachment_cache,
            ocr=ocr,
            allow_pdf=True,
            max_attachments=CALENDAR_MAX_ATTACHMENTS,
            max_total_text_chars=CALENDAR_MAX_TEXT_CHARS,
        )
        for child_id, item in [*letter_entries, *regular_entries]:
            if not item.has_attachments:
                continue
            hub.pupils.select(child_id)
            try:
                item.attachments = calendar.read_attachments(item.id)
            except HubReadRedirected as error:
                if not error.redirected_within_hub:
                    raise
                home = hub.transport.get_page("/")
                if not hub.pupils.same_name(
                    next(c.name for c in children if c.id == child_id),
                    hub.pupils.selected_name(home),
                ):
                    raise
                incomplete = True
                continue
            except (UnexpectedInfoMentorResponse, httpx.HTTPError):
                incomplete = True
                continue
            if item.attachments:
                reader.enrich([item], module_type="Calendar")
                if any(
                    att.status in {"fetch_failed", "limit_reached"}
                    for att in item.attachments
                ):
                    incomplete = True

        letter_records: dict[str, dict] = {
            eid: dict(rec) for eid, rec in previous_letters.items()
        }
        for _, item in letter_entries:
            filtered = filters.weekly_letter(item, change="current")
            fp = _letter_fingerprint(filtered, item.attachments)
            existing = letter_records.get(item.id)
            if existing is None:
                delivered_fp = None
                revisions = 0
            else:
                delivered_fp = existing.get("delivered_fingerprint")
                revisions = int(existing.get("revisions", 0))
                if existing.get("fingerprint") != fp:
                    revisions += 1
            if delivered_fp is None:
                change = "new"
            elif delivered_fp != fp:
                change = "revised"
            else:
                change = "current"
            letter_records[item.id] = {
                "fingerprint": fp,
                "delivered_fingerprint": delivered_fp,
                "revisions": revisions,
                "entry": {**filtered, "change": change},
            }

        if len(letter_records) > MAX_WEEKLY_LETTERS:
            ordered_ids = sorted(
                letter_records,
                key=lambda eid: (letter_records[eid]["entry"]["date"], eid),
            )[-MAX_WEEKLY_LETTERS:]
            letter_records = {eid: letter_records[eid] for eid in ordered_ids}

        visible_ids = {item.id for _, item in regular_entries} | {
            item.id for _, item in letter_entries
        }
        return (
            [filters.event(item) for _, item in regular_entries],
            letter_records,
            {
                child_id: [item_id for item_id in ids if item_id in visible_ids]
                for child_id, ids in available.items()
            },
            incomplete,
        )

    @staticmethod
    def _contacts(hub, children, filters, now: datetime) -> dict | None:
        contacts_api = Contacts(hub)
        directories = []
        for child in children:
            hub.pupils.select(child.id)
            try:
                directories.append(contacts_api.read_selected())
            except HubReadRedirected as error:
                if not error.redirected_within_hub:
                    raise
                home = hub.transport.get_page("/")
                if not hub.pupils.same_name(child.name, hub.pupils.selected_name(home)):
                    raise
                continue
            except (UnexpectedInfoMentorResponse, httpx.HTTPError):
                continue
        if not directories:
            return None
        return filters.contacts(directories, updated_at=now.isoformat())

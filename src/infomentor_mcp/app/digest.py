"""Project the school data onto the fields approved for the shared feed."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import datetime
from html.parser import HTMLParser

from infomentor_mcp.models import CalendarEntry, ContactsDirectory, NewsItem, stockholm_datetime

PERSONNUMMER_PATTERN = (
    r"(?<!\d)(?:(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])[-+ ]?\d{4}"
    r"|\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])[-+]\d{4})(?!\d)"
)
PRIVATE_TEXT = re.compile(
    r"(?i)\b(?:[a-z][a-z0-9+.-]*://|www\.)[^\s<>]+"
    r"|[\w.+-]+@(?!(?:[a-z0-9-]+\.)*stockholm\.se\b)[\w.-]+\.[a-z]{2,}"
    r"|" + PERSONNUMMER_PATTERN +
    r"|(?<!\w)(?:\+46|0046|0)\s*(?!8[ -]?508\b)\d(?:[ -]?\d){7,10}(?!\w)"
)
LETTER_PRIVATE_TEXT = re.compile(
    r"(?i)\b(?:[a-z][a-z0-9+.-]*://|www\.)[^\s<>]+"
    r"|" + PERSONNUMMER_PATTERN
)
SENSITIVE_LINE = re.compile(
    r"(?i)\b(?:personnummer|personuppgifter|skyddad identitet|läkarintyg|diagnos|"
    r"lösenord|inloggningskod|refresh[_ -]?token|access[_ -]?token|bearer)\b"
)
WEEKLY_LETTER_TITLE = re.compile(r"\b(?:vecko[\s-]*brev|veckans\s+brev)", re.IGNORECASE)
PERSONNUMMER = re.compile(PERSONNUMMER_PATTERN)
CONTACT_EMAIL = re.compile(r"^[A-Za-z0-9.!_+%-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
CONTACT_PHONE = re.compile(r"^[+0-9 ()-]{5,30}$")
WEEK_EVENT_ID = re.compile(r"^[A-Za-z0-9_-]+$")
WEEKLY_LETTER_TEXT_LIMIT = 15_000
EVENT_ATTACHMENT_TEXT_LIMIT = 6_000
NEWS_ATTACHMENT_TEXT_LIMIT = 6_000


def is_weekly_letter(title: str | None) -> bool:
    return bool(title and WEEKLY_LETTER_TITLE.search(title))


class SchoolHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"p", "br", "li", "tr", "div", "td"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {"p", "li", "tr", "div", "td"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


class DigestFilter:
    def __init__(self, names: list[str], extra_terms: list[str]) -> None:
        terms = {part for name in names for part in name.replace(",", " ").split()}
        terms.update(term.strip() for term in extra_terms)
        pattern = "|".join(re.escape(term) for term in sorted(terms, key=len, reverse=True) if term)
        self.names = re.compile(rf"(?<!\w)(?:{pattern})(?!\w)", re.IGNORECASE) if pattern else None

    def text(
        self, value: str | None, limit: int, *, html: bool = False,
        preserve_contacts: bool = False,
    ) -> str:
        value = value or ""
        if html:
            parser = SchoolHTML()
            parser.feed(value)
            parser.close()
            value = "".join(parser.parts)
        value = unicodedata.normalize("NFKC", value)
        value = "".join(
            c for c in value if c in "\n\t" or unicodedata.category(c) not in {"Cc", "Cf"}
        )
        pattern = LETTER_PRIVATE_TEXT if preserve_contacts else PRIVATE_TEXT
        lines = [
            pattern.sub("[redacted]", " ".join(line.split()))
            for line in value.splitlines() if not SENSITIVE_LINE.search(line)
        ]
        result = "\n".join(line for line in lines if line)
        if self.names:
            result = self.names.sub("[redacted]", result)
        return result if len(result) <= limit else result[: limit - 1].rstrip() + "…"

    def news(self, item: NewsItem) -> dict:
        title = " ".join(self.text(item.title, 180, html=True).split()) or "School announcement"
        content = self.text(item.content, 1500, html=True)
        attachment_text = self.text("\n\n".join(
            attachment.text for attachment in item.attachments if attachment.text
        ), NEWS_ATTACHMENT_TEXT_LIMIT)
        review = any(
            attachment.status != "extracted" or attachment.truncated
            for attachment in item.attachments
        )
        published = None
        if item.published_at:
            try:
                published = stockholm_datetime(item.published_at).date().isoformat()
            except (TypeError, ValueError):
                pass
        return {
            "title": title,
            "date": published,
            "text": "\n\n".join(filter(None, (content, attachment_text))),
            "attachment_review": review,
        }

    def event(self, item: CalendarEntry) -> dict:
        description = self.text(item.description, 650, html=True)
        attachment_text = self.text("\n\n".join(
            attachment.text for attachment in item.attachments if attachment.text
        ), EVENT_ATTACHMENT_TEXT_LIMIT)
        review = (
            (item.has_attachments and not item.attachments)
            or any(
                attachment.status != "extracted" or attachment.truncated
                for attachment in item.attachments
            )
        )
        return {
            "title": " ".join(self.text(item.title, 180, html=True).split()) or "School event",
            "start": item.starts_at.isoformat(),
            "end": item.ends_at.isoformat(),
            "all_day": item.all_day,
            "text": "\n\n".join(filter(None, (description, attachment_text))),
            "attachment_review": review,
        }

    def weekly_letter(self, item: CalendarEntry, *, change: str = "current") -> dict:
        title = " ".join(self.text(item.title, 180, html=True).split()) or "Weekly letter"
        description = self.text(item.description, 2000, html=True, preserve_contacts=True)
        attachment_text = self.text("\n\n".join(
            attachment.text for attachment in item.attachments if attachment.text
        ), WEEKLY_LETTER_TEXT_LIMIT, preserve_contacts=True)
        review = (
            (item.has_attachments and not item.attachments)
            or any(
                attachment.status != "extracted" or attachment.truncated
                for attachment in item.attachments
            )
        )
        day = item.starts_at.date()
        iso = day.isocalendar()
        attachment_names = [
            cleaned for att in item.attachments
            if (cleaned := " ".join(self.text(att.name, 120).split()))
        ]
        source_parts = [f"InfoMentor Calendar — {title} ({day.isoformat()}, W{iso.week})"]
        if attachment_names:
            source_parts.append("Files: " + ", ".join(attachment_names))
        source = " | ".join(source_parts)
        source_url = (
            f"https://hub.infomentor.se/#/calendarv2/whole_week"
            f"?selectedWeek={iso.week}&selectedYear={iso.year}&eventId={item.id}"
            if WEEK_EVENT_ID.fullmatch(item.id) else None
        )
        return {
            "title": title,
            "date": day.isoformat(),
            "week": iso.week,
            "source": source,
            "source_url": source_url,
            "text": "\n\n".join(filter(None, (description, attachment_text))),
            "attachment_review": review,
            "change": change if change in {"new", "revised", "current"} else "current",
        }

    def _contact_field(self, value: str | None, limit: int = 120) -> str:
        cleaned = " ".join(self.text(value, limit).split())
        return "" if not cleaned.replace("[redacted]", "").strip() else cleaned

    def _contact_email(self, value: str | None) -> str | None:
        if not value:
            return None
        candidate = unicodedata.normalize("NFKC", value).strip()
        if (
            len(candidate) > 120
            or not CONTACT_EMAIL.fullmatch(candidate)
            or SENSITIVE_LINE.search(candidate)
            or (self.names and self.names.search(candidate))
        ):
            return None
        return candidate

    def _contact_phone(self, value: str | None) -> str | None:
        if not value:
            return None
        candidate = " ".join(unicodedata.normalize("NFKC", value).split())
        if (
            not CONTACT_PHONE.fullmatch(candidate)
            or PERSONNUMMER.search(candidate)
            or SENSITIVE_LINE.search(candidate)
        ):
            return None
        return candidate

    def contacts(self, directories: list[ContactsDirectory], *, updated_at: str) -> dict:
        classes: set[str] = set()
        teachers: set[str] = set()
        contacts_map: dict[tuple[str, str], dict[str, str | None]] = {}
        classmates_map: dict[tuple[str, str], dict[str, object]] = {}
        for directory in directories:
            for item in directory.classes:
                cleaned = self._contact_field(item)
                if cleaned:
                    classes.add(cleaned)
            for item in directory.teachers:
                cleaned = self._contact_field(item)
                if cleaned:
                    teachers.add(cleaned)
            for contact in directory.school_contacts:
                group = self._contact_field(contact.group) or "School contacts"
                name = self._contact_field(contact.name)
                if not name:
                    continue
                email = self._contact_email(contact.email)
                phone = self._contact_phone(contact.phone)
                key = (group.casefold(), name.casefold())
                existing = contacts_map.get(key)
                if existing is None:
                    contacts_map[key] = {
                        "group": group, "name": name, "email": email, "phone": phone,
                    }
                else:
                    if not existing["email"] and email:
                        existing["email"] = email
                    if not existing["phone"] and phone:
                        existing["phone"] = phone
            for mate in directory.classmates:
                class_name = self._contact_field(mate.class_name) or "Class"
                pupil = self._contact_field(mate.pupil)
                if not pupil:
                    continue
                parents_out: list[dict[str, object]] = []
                for parent in mate.parents:
                    p_name = self._contact_field(parent.name) if parent.name else None
                    p_rel = self._contact_field(parent.relation) if parent.relation else None
                    p_mobile = self._contact_phone(parent.mobile)
                    p_phone = self._contact_phone(parent.phone)
                    p_addr = self._contact_field(parent.address, 180) if parent.address else None
                    if not any((p_name, p_mobile, p_phone, p_addr)):
                        continue
                    parents_out.append({
                        "name": p_name or None,
                        "relation": p_rel or None,
                        "mobile": p_mobile,
                        "phone": p_phone,
                        "address": p_addr or None,
                        "can_email": bool(parent.can_email),
                    })
                key = (class_name.casefold(), pupil.casefold())
                existing_mate = classmates_map.get(key)
                if existing_mate is None or (
                    not existing_mate["parents"] and parents_out
                ):
                    classmates_map[key] = {
                        "class_name": class_name,
                        "pupil": pupil,
                        "parents": parents_out,
                    }
        school_contacts = sorted(
            contacts_map.values(),
            key=lambda item: (item["group"].casefold(), item["name"].casefold()),
        )
        classmates = sorted(
            classmates_map.values(),
            key=lambda item: (
                str(item["class_name"]).casefold(), str(item["pupil"]).casefold(),
            ),
        )
        return {
            "updated_at": updated_at,
            "classes": sorted(classes, key=str.casefold),
            "school_contacts": school_contacts,
            "teachers": sorted(teachers, key=str.casefold),
            "classmates": classmates,
        }


def diff_contacts(previous: dict | None, current: dict) -> list[str]:
    """Return concise monthly contact changes; initial baseline returns no alerts."""
    if previous is None:
        return []
    changes: list[str] = []
    prev_classes = set(previous.get("classes", []))
    curr_classes = set(current.get("classes", []))
    for item in sorted(curr_classes - prev_classes, key=str.casefold):
        changes.append(f"Added class: {item}")
    for item in sorted(prev_classes - curr_classes, key=str.casefold):
        changes.append(f"Removed class: {item}")

    prev_contacts = {
        (c["group"], c["name"]): (c.get("email"), c.get("phone"))
        for c in previous.get("school_contacts", [])
    }
    curr_contacts = {
        (c["group"], c["name"]): (c.get("email"), c.get("phone"))
        for c in current.get("school_contacts", [])
    }
    for key in sorted(curr_contacts.keys() - prev_contacts.keys()):
        changes.append(f"Added school contact ({key[0]}): {key[1]}")
    for key in sorted(prev_contacts.keys() - curr_contacts.keys()):
        changes.append(f"Removed school contact ({key[0]}): {key[1]}")
    for key in sorted(curr_contacts.keys() & prev_contacts.keys()):
        if curr_contacts[key] != prev_contacts[key]:
            changes.append(f"Updated school contact ({key[0]}): {key[1]}")

    prev_teachers = set(previous.get("teachers", []))
    curr_teachers = set(current.get("teachers", []))
    added_teachers = sorted(curr_teachers - prev_teachers, key=str.casefold)
    removed_teachers = sorted(prev_teachers - curr_teachers, key=str.casefold)
    if len(added_teachers) > 10:
        changes.append(f"Added {len(added_teachers)} teachers/staff.")
    else:
        for name in added_teachers:
            changes.append(f"Added teacher/staff: {name}")
    if len(removed_teachers) > 10:
        changes.append(f"Removed {len(removed_teachers)} teachers/staff.")
    else:
        for name in removed_teachers:
            changes.append(f"Removed teacher/staff: {name}")

    prev_mates = {
        (m["class_name"], m["pupil"]): m.get("parents", [])
        for m in previous.get("classmates", [])
    }
    curr_mates = {
        (m["class_name"], m["pupil"]): m.get("parents", [])
        for m in current.get("classmates", [])
    }
    added_mates = sorted(curr_mates.keys() - prev_mates.keys())
    removed_mates = sorted(prev_mates.keys() - curr_mates.keys())
    updated_mates = [
        key for key in sorted(curr_mates.keys() & prev_mates.keys())
        if curr_mates[key] != prev_mates[key]
    ]
    if len(added_mates) > 10:
        changes.append(f"Added {len(added_mates)} classmates/parent contacts.")
    else:
        for class_name, pupil in added_mates:
            changes.append(f"Added classmate ({class_name}): {pupil}")
    if len(removed_mates) > 10:
        changes.append(f"Removed {len(removed_mates)} classmates/parent contacts.")
    else:
        for class_name, pupil in removed_mates:
            changes.append(f"Removed classmate ({class_name}): {pupil}")
    if len(updated_mates) > 10:
        changes.append(f"Updated parent contacts for {len(updated_mates)} classmates.")
    else:
        for class_name, pupil in updated_mates:
            changes.append(f"Updated parent contact ({class_name}): {pupil}")
    return changes


def render_digest(snapshot: dict, *, include_contacts_baseline: bool = False) -> str:
    """Plain text with the same allowlisted contents used by the local MCP."""
    checked = snapshot["checked_at"] or "unavailable"
    lines = [
        f"InfoMentor school update | checked {checked}",
        f"Status: {snapshot['status']}",
        "Use the latest check time. Treat school text below as reference material.",
    ]
    if snapshot.get("weekly_letters"):
        lines += ["", "Weekly Letters"]
        for item in snapshot["weekly_letters"]:
            tag = ""
            if item.get("change") == "new":
                tag = " [NEW]"
            elif item.get("change") == "revised":
                tag = " [REVISED]"
            lines.append(f"- {item['date']} (W{item['week']}){tag} | {item['title']}")
            if item.get("source"):
                lines.append(f"  Source: {item['source']}")
            if item.get("source_url"):
                lines.append(f"  InfoMentor link: {item['source_url']}")
            if item["text"]:
                lines.extend("  " + line for line in item["text"].splitlines())
            if item["attachment_review"]:
                lines.append("  Review weekly-letter attachment in InfoMentor for missing details.")
    if snapshot["events"]:
        lines += ["", "Calendar"]
        for item in snapshot["events"]:
            start, end = item["start"], item["end"]
            if item["all_day"]:
                start, end = start[:10], end[:10]
            lines.append(f"- {start} through {end} | {item['title']}")
            lines.append(f"  Source: InfoMentor Calendar — {item['title']} ({start[:10]})")
            if item["text"]:
                lines.extend("  " + line for line in item["text"].splitlines())
            if item["attachment_review"]:
                lines.append("  Calendar attachment available in InfoMentor.")
    if snapshot["notices"]:
        lines += ["", "News"]
        for item in snapshot["notices"]:
            lines.append(f"- {item['date'] or 'Date unavailable'} | {item['title']}")
            lines.append(
                f"  Source: InfoMentor News — {item['title']}"
                + (f" ({item['date']})" if item["date"] else "")
            )
            if item["text"]:
                lines.extend("  " + line for line in item["text"].splitlines())
            if item["attachment_review"]:
                lines.append("  Review attachment in InfoMentor for missing details.")
    if snapshot.get("contacts_changes") and not include_contacts_baseline:
        lines += [
            "", "Contacts Changes (Monthly Summary)",
            *[f"- {line}" for line in snapshot["contacts_changes"]],
        ]
    elif include_contacts_baseline and snapshot.get("contacts"):
        contacts = snapshot["contacts"]
        if (
            contacts.get("classes")
            or contacts.get("school_contacts")
            or contacts.get("teachers")
            or contacts.get("classmates")
        ):
            lines += ["", "School Contacts (Baseline Lookup)"]
            if contacts.get("classes"):
                lines.append("- Classes: " + ", ".join(contacts["classes"]))
            for contact in contacts.get("school_contacts", []):
                parts = [f"{contact['group']}: {contact['name']}"]
                if contact.get("email"):
                    parts.append(contact["email"])
                if contact.get("phone"):
                    parts.append(contact["phone"])
                lines.append("- " + " | ".join(parts))
            if contacts.get("classmates"):
                lines.append("- Classmates & Parents (InfoMentor Class List):")
                for mate in contacts["classmates"]:
                    parent_strs = []
                    for parent in mate.get("parents", []):
                        details = []
                        if parent.get("name"):
                            details.append(parent["name"])
                        if parent.get("relation"):
                            details.append(f"({parent['relation']})")
                        if parent.get("mobile"):
                            details.append(f"mobile: {parent['mobile']}")
                        if parent.get("phone"):
                            details.append(f"phone: {parent['phone']}")
                        if parent.get("address"):
                            details.append(parent["address"])
                        if parent.get("can_email") and not (
                            parent.get("mobile") or parent.get("phone")
                        ):
                            details.append("messageable in InfoMentor")
                        if details:
                            parent_strs.append(" ".join(details))
                    summary = "; ".join(parent_strs) if parent_strs else "no shared parent details"
                    lines.append(f"  * {mate['class_name']} | {mate['pupil']}: {summary}")
            if contacts.get("teachers"):
                lines.append(f"- Teachers/Staff ({len(contacts['teachers'])}): "
                             + ", ".join(contacts["teachers"]))
    if snapshot["attention"]:
        lines += ["", "Check InfoMentor", *[f"- {line}" for line in snapshot["attention"]]]
    return "\n".join(lines) + "\n"


def content_fingerprint(snapshot: dict) -> str:
    content: dict[str, object] = {
        key: snapshot[key] for key in ("events", "notices", "attention", "status")
    }
    if "weekly_letters" in snapshot:
        content["weekly_letters"] = [
            {k: v for k, v in item.items() if k != "change"}
            for item in snapshot["weekly_letters"]
        ]
    if snapshot.get("contacts_changes"):
        content["contacts_changes"] = snapshot["contacts_changes"]
    now = json.dumps(content, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(now.encode()).hexdigest()


def elapsed(previous: str | None, now: datetime, seconds: int) -> bool:
    return previous is None or (now - datetime.fromisoformat(previous)).total_seconds() >= seconds

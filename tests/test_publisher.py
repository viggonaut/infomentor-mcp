import base64
import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock
from zipfile import ZipFile

import httpx
import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from infomentor_mcp.app.cli import Cli
from infomentor_mcp.app.digest import render_digest
from infomentor_mcp.app.muse_mail import MuseMail
from infomentor_mcp.app.publisher import SchoolPublisher, notification_target
from infomentor_mcp.app.snapshot import read_snapshot
from infomentor_mcp.errors import AuthenticationExpiredError, UnsafeRedirectError
from infomentor_mcp.features.attachments import AttachmentReader
from infomentor_mcp.features.calendar import Calendar
from infomentor_mcp.features.contacts import Contacts
from infomentor_mcp.features.image_text import image_text
from infomentor_mcp.features.news import News
from infomentor_mcp.features.notifications import Notifications
from infomentor_mcp.hub.read_scope import check_read_request
from infomentor_mcp.hub.transport import HubTransport
from infomentor_mcp.models import STOCKHOLM, Attachment
from infomentor_mcp.storage.credentials import MobileCredentials, MobileCredentialStore
from infomentor_mcp.storage.session import AuthSession

DOWNLOAD = "/Resources/Resource/Download/123"


@pytest.fixture
def raster():
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AARQAFAAH/"
        "iZk9AAAAAElFTkSuQmCC"
    )


@pytest.fixture
def embedded_docx(raster):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", """
            <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
              xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
              xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
              <w:body><w:p><w:r><w:t>Field trip checklist</w:t></w:r></w:p>
              <w:drawing><a:blip r:embed="photo"/></w:drawing></w:body></w:document>
        """)
        archive.writestr("word/_rels/document.xml.rels", """
            <Relationships><Relationship Id="photo" Target="media/flyer.png"/></Relationships>
        """)
        archive.writestr("word/media/flyer.png", raster)
    return buffer.getvalue()


def row(id_, child, url, *, state="New"):
    return {
        "id": id_, "url": url, "state": state, "pupilIM2Id": child,
        "pupilSourceId": child, "currentlySelectedPupil": True,
    }


def snapshot_file(tmp_path, store):
    store.save(AuthSession(mobile_binding="synthetic-cookies"))
    MobileCredentialStore(store).save(MobileCredentials(
        access_token="synthetic-token", refresh_token="synthetic-refresh", device_id="test",
        binding="synthetic-cookies", children_fingerprint="test", verified=True,
    ))
    return tmp_path / "share" / "school.json"


@pytest.mark.parametrize("reference,expected", [
    ("/#/communication/news/7", ("news", "7")),
    ("https://hub.infomentor.se/#/calendar?eventId=42", ("calendar", "42")),
    ("/calendarv2/calendarv2/index?eventId=42", ("calendar", "42")),
    ("https://external.test/#/communication/news/7", None),
    ("//external.test/calendar?eventId=42", None),
    ("/#/communication/message/7", None),
    ("/#/calendar?eventId=42&eventId=100", None),
])
def test_notification_targets_are_data_not_redirects(reference, expected):
    assert notification_target(reference) == expected


def test_publisher_fetches_notified_content_only_and_filters_the_digest(
    store, fake_hub, tmp_path, embedded_docx, monkeypatch,
):
    path = snapshot_file(tmp_path, store)
    notification_rows = []
    notice = {"id": 7, "title": "Ada field trip", "publishedDate": "2026-12-01",
              "content": "<p>Bring boots. https://private.test/SECRET</p>",
              "attachments": [{
                  "title": "weekly.docx",
                  "url": DOWNLOAD + "?api=IM2&ModuleType=NewsItem&ConnectionId=7",
              }]}
    fake_hub.route(Notifications.PATH, lambda request, child: {
        "notifications": notification_rows if child == "first" else [],
    })
    fake_hub.route(News.PATH, lambda request, child: {"items": [notice]})
    fake_hub.route(Calendar.PATH, lambda request, child: [])
    fake_hub.route(Contacts.PATH, lambda request, child: {"groupConfig": []})
    fake_hub.route(DOWNLOAD, lambda request, child: httpx.Response(200, content=embedded_docx),
                   method="GET")
    monkeypatch.setattr("infomentor_mcp.app.publisher.image_text", lambda _: "Flyer says 09:00")
    mail = MagicMock(recipient="test@muse.ai")
    publish = SchoolPublisher(store, path, child_ids=["first"])
    assert publish.publish(mail)["sent"]
    feed = read_snapshot(path)
    assert feed["notices"] == [{
        "title": "[redacted] field trip", "date": "2026-12-01",
        "text": "Bring boots. [redacted]\n\nField trip checklist\nFlyer says 09:00",
        "attachment_review": False,
    }]
    assert "private.test" not in str(mail.send.call_args)
    assert not publish.publish(mail)["sent"]
    assert fake_hub.read_by(News.PATH) == ["first"]

    notice["title"] = "Field trip rescheduled"
    notification_rows.extend([
        row(1, "first", "/#/communication/news/7"),
        row(2, "first", "https://external.test/#/communication/news/999"),
    ])
    assert publish.publish(mail)["sent"]
    assert fake_hub.read_by(News.PATH) == ["first", "first"]
    assert fake_hub.read_by(Calendar.PATH) == ["first"]
    assert read_snapshot(path)["notices"][0]["title"] == "Field trip rescheduled"
    assert read_snapshot(path)["attention"] == ["1 notifications need attention in InfoMentor."]
    assert fake_hub.selected == "second"
    assert all(r.url.host == "hub.infomentor.se" for r in fake_hub.httpx_mock.get_requests())

    notification_rows[0]["state"] = "Read"
    assert not publish.publish(mail)["sent"]
    assert fake_hub.read_by(News.PATH) == ["first", "first"]


def test_calendar_notification_and_background_reconcile(store, fake_hub, tmp_path):
    path = snapshot_file(tmp_path, store)
    notifications = []
    when = datetime.now(STOCKHOLM).date().isoformat()
    title = "Study day"
    fake_hub.route(Notifications.PATH, lambda request, child: {"notifications": notifications})
    fake_hub.route(News.PATH, lambda request, child: {"items": []})
    fake_hub.route(Contacts.PATH, lambda request, child: {"groupConfig": []})
    fake_hub.route(Calendar.PATH, lambda request, child: [{
        "id": 42, "title": title, "startDateFull": f"{when}T00:00:00",
        "endDateFull": f"{when}T23:59:59", "isAllDayEvent": True,
        "text": "<p>Remember rain boots.</p>",
    }])
    publish = SchoolPublisher(store, path, child_ids=["first"])
    publish.publish()
    title = "Study day moved"
    notifications.append(row(42, "first", "/#/calendar?eventId=42"))
    publish.publish()
    assert read_snapshot(path)["events"][0]["title"] == "Study day moved"
    assert read_snapshot(path)["events"][0]["text"] == "Remember rain boots."
    assert fake_hub.read_by(News.PATH) == ["first"]

    state = json.loads(publish.state_path.read_text())
    state["reconciled_at"] = (datetime.now(STOCKHOLM) - timedelta(hours=8)).isoformat()
    publish.state_path.write_text(json.dumps(state))
    title = "School closed"
    publish.publish()
    assert read_snapshot(path)["events"][0]["title"] == "School closed"
    assert fake_hub.read_by(News.PATH) == ["first", "first"]


def test_failed_check_marks_snapshot_stale_and_suppresses_mail(store, fake_hub, tmp_path):
    path = snapshot_file(tmp_path, store)
    fake_hub.unavailable = httpx.ConnectError("secret URL")
    mail = MagicMock()
    with pytest.raises(httpx.ConnectError):
        SchoolPublisher(store, path).publish(mail)
    feed = read_snapshot(path)
    assert feed["status"] == "stale"
    assert feed["checked_at"] is None
    assert feed["events"] == feed["notices"] == []
    mail.send.assert_not_called()


def test_calendar_redirect_preserves_news_and_retries_missing_calendar(store, fake_hub, tmp_path):
    path = snapshot_file(tmp_path, store)
    unavailable = True
    redirect = "/CalendarUnavailable?private=redirect-data"
    when = datetime.now(STOCKHOLM).date().isoformat()

    def calendar_response(request, child):
        if unavailable and child == "first":
            return httpx.Response(302, headers={"Location": redirect})
        return [{
            "id": child, "title": "Calendar item", "startDateFull": f"{when}T10:00:00",
            "endDateFull": f"{when}T11:00:00", "isAllDayEvent": False,
        }]

    fake_hub.route(Notifications.PATH, lambda request, child: {"notifications": []})
    fake_hub.route(News.PATH, lambda request, child: {"items": [{"id": 7, "title": "School news"}]})
    fake_hub.route(Calendar.PATH, calendar_response)
    fake_hub.route(Contacts.PATH, lambda request, child: {"groupConfig": []})
    publisher = SchoolPublisher(store, path)
    mail = MagicMock(recipient="test@muse.ai")

    assert publisher.publish(mail)["sent"]
    digest = read_snapshot(path)
    assert len(digest["events"]) == 1
    assert digest["notices"][0]["title"] == "School news"
    assert digest["attention"] == ["Calendar coverage is incomplete. Confirm dates in InfoMentor."]
    assert not fake_hub.requests("/CalendarUnavailable")
    assert "redirect-data" not in str(mail.send.call_args)

    unavailable = False
    assert publisher.publish(mail)["sent"]
    digest = read_snapshot(path)
    assert len(digest["events"]) == 2
    assert digest["attention"] == []
    assert fake_hub.read_by(News.PATH) == ["second", "first"]
    assert fake_hub.selected == "second"


def test_publisher_recovers_a_single_expired_session(store, fake_hub, tmp_path, monkeypatch):
    path = snapshot_file(tmp_path, store)
    fake_hub.expired = True
    fake_hub.route(Notifications.PATH, lambda request, child: {"notifications": []})
    fake_hub.route(News.PATH, lambda request, child: {"items": []})
    fake_hub.route(Calendar.PATH, lambda request, child: [])
    fake_hub.route(Contacts.PATH, lambda request, child: {"groupConfig": []})

    def renew(current):
        fake_hub.expired = False
        return current

    renewal = MagicMock(side_effect=renew)
    monkeypatch.setattr("infomentor_mcp.app.publisher.Renewal.renew", renewal)
    assert SchoolPublisher(store, path, child_ids=["first"]).publish()["status"] == "current"
    renewal.assert_called_once()
    assert fake_hub.read_by(Notifications.PATH) == ["first"]


def test_revoked_grant_stops_publishing_even_with_saved_hub_cookies(store, httpx_mock, tmp_path):
    path = snapshot_file(tmp_path, store)
    tokens = MobileCredentialStore(store)
    token = tokens.load()
    token.revocation_acknowledged = True
    tokens.save(token)
    with pytest.raises(AuthenticationExpiredError):
        SchoolPublisher(store, path).publish()
    assert not httpx_mock.get_requests()
    assert read_snapshot(path)["status"] == "stale"


def test_attachment_images_use_ocr_and_partial_docx_is_explicit(raster, embedded_docx):
    attachment = Attachment(id="7", name="flyer.png")
    assert AttachmentReader.extract(attachment, raster, ocr=lambda _: "Open at 9").text == (
        "Open at 9"
    )
    doc = AttachmentReader.extract(Attachment(id="8", name="weekly.docx"), embedded_docx)
    assert doc.status == "ocr_required"
    assert doc.text == "Field trip checklist"


def test_ocr_passes_a_raster_to_the_bounded_worker(raster, monkeypatch):
    def run_ocr(command, *, input, timeout, **kwargs):
        assert command[-1] == "/usr/local/bin/tesseract"
        assert command[-2].endswith("image_text.py")
        assert timeout == 15
        assert input == raster
        return subprocess.CompletedProcess(command, 0, stdout=b"Utflykt kl. 9")

    monkeypatch.setattr("infomentor_mcp.features.image_text.shutil.which",
                        lambda _: "/usr/local/bin/tesseract")
    monkeypatch.setattr("infomentor_mcp.features.image_text.run", run_ocr)
    assert image_text(raster) == "Utflykt kl. 9"
    assert image_text(b"malformed") is None


def test_network_guard_survives_cookie_reload(httpx_mock):
    with HubTransport(request_guard=check_read_request) as scoped:
        scoped.reset(AuthSession())
        with pytest.raises(UnsafeRedirectError):
            scoped.post("/TimeRegistration/TimeRegistration/GetComments/", {})
        with pytest.raises(UnsafeRedirectError):
            scoped.post("/ClassList/classlist/sendemail", {})
        with pytest.raises(UnsafeRedirectError):
            scoped.post("/resources/upload/uploadfile", {})
        with pytest.raises(UnsafeRedirectError):
            scoped.client.get("https://external.test/")
        with pytest.raises(UnsafeRedirectError):
            scoped.client.get("https://hub.infomentor.se" + DOWNLOAD + "?other=secret")
        with pytest.raises(UnsafeRedirectError):
            scoped.client.get(
                "https://hub.infomentor.se" + DOWNLOAD
                + "?api=IM2&ModuleType=Other&ConnectionId=42"
            )
    assert not httpx_mock.get_requests()


def make_pdf(text: str) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    page = writer.pages[0]
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            })
        })
    })
    stream = DecodedStreamObject()
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream.set_data(f"BT /F1 12 Tf 10 50 Td ({escaped}) Tj ET".encode("latin-1"))
    page[NameObject("/Contents")] = stream
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_weekly_letter_backfill_pdf_extraction_revisions_and_no_false_calendar_warning(
    store, fake_hub, tmp_path,
):
    path = snapshot_file(tmp_path, store)
    today = datetime.now(STOCKHOLM).date()
    backfill_day = date(2026, 11, 27)
    recent_day = today

    original_page = fake_hub.page

    def tiled_page():
        base = original_page()
        if fake_hub.selected == "first":
            tiles = '{"codeName":"communication"},{"codeName":"classlist"}'
        else:
            tiles = (
                '{"codeName":"calendarv2"},{"codeName":"communication"},'
                '{"codeName":"classlist"}'
            )
        return base + f"<script>IMHome.home.init({{apps:[{tiles}]}});</script>"

    fake_hub.page = tiled_page

    pdf_v1 = make_pdf(
        "Veckobrev v48 Ada https://secret.test/x 19900101-1234 "
        "mentor@edu.stockholm.se 08-508 123 45 Bring skates Friday"
    )
    pdf_v2 = make_pdf("Veckobrev updated Bring helmet Monday")
    pdf_recent = make_pdf("Veckobrev current week Lucia rehearsal")
    recent_attachment_id = "902"
    recent_pdf = pdf_recent
    downloads: list[str] = []

    def calendar_entries(request, child):
        if child == "first":
            return httpx.Response(302, headers={"Location": "/Home/Index"})
        body = json.loads(request.content)
        start = date.fromisoformat(body["startDate"].replace("/", "-"))
        end = date.fromisoformat(body["endDate"].replace("/", "-"))
        rows = []
        if start <= backfill_day <= end:
            rows.append({
                "id": 501, "title": "Veckobrev v.48",
                "startDateFull": f"{backfill_day.isoformat()}T08:00:00",
                "endDateFull": f"{backfill_day.isoformat()}T09:00:00",
                "isAllDayEvent": False, "hasAttachments": True,
                "text": "<p>See attached PDF.</p>",
            })
        if start <= recent_day <= end:
            rows.append({
                "id": 502, "title": "Veckobrev denna vecka",
                "startDateFull": f"{recent_day.isoformat()}T08:00:00",
                "endDateFull": f"{recent_day.isoformat()}T09:00:00",
                "isAllDayEvent": False, "hasAttachments": True,
                "text": "",
            })
        return rows

    def calendar_attachments(request, child):
        event_id = json.loads(request.content)["id"]
        if event_id == 501:
            return [{
                "fileType": "pdf", "title": "Veckobrev_v48.pdf",
                "url": (
                    "/Resources/Resource/Download/901"
                    "?api=IM2&ModuleType=Calendar&ConnectionId=501"
                ),
            }]
        if event_id == 502:
            return [{
                "fileType": "pdf", "title": "Veckobrev_now.pdf",
                "url": (
                    f"/Resources/Resource/Download/{recent_attachment_id}"
                    "?api=IM2&ModuleType=Calendar&ConnectionId=502"
                ),
            }]
        return []

    def download(request, child):
        res_id = request.url.path.rsplit("/", 1)[1]
        downloads.append(res_id)
        if res_id == "901":
            return httpx.Response(200, content=pdf_v1)
        return httpx.Response(200, content=recent_pdf)

    fake_hub.route(Notifications.PATH, lambda request, child: {"notifications": []})
    fake_hub.route(News.PATH, lambda request, child: {"items": []})
    fake_hub.route(Calendar.PATH, calendar_entries)
    fake_hub.route(Calendar.ATTACHMENTS_PATH, calendar_attachments)
    fake_hub.route(Contacts.PATH, lambda request, child: {"groupConfig": []})
    fake_hub.route("/Resources/Resource/Download/901", download, method="GET")
    fake_hub.route("/Resources/Resource/Download/902", download, method="GET")
    fake_hub.route("/Resources/Resource/Download/903", download, method="GET")

    mail = MagicMock(recipient="reader+infomentor@gmail.com")
    publisher = SchoolPublisher(store, path, backfill_start=date(2026, 11, 1))

    # Initial backfill fetches both letters, extracts PDFs, redacts names/URLs, no false warning.
    assert publisher.publish(mail)["sent"]
    feed = read_snapshot(path)
    assert feed["attention"] == []
    assert len(feed["weekly_letters"]) == 2
    assert feed["weekly_letters"][0]["date"] == "2026-11-27"
    assert feed["weekly_letters"][0]["week"] == 48
    assert "Veckobrev_v48.pdf" in feed["weekly_letters"][0]["source"]
    assert feed["weekly_letters"][0]["source_url"] == (
        "https://hub.infomentor.se/#/calendarv2/whole_week"
        "?selectedWeek=48&selectedYear=2026&eventId=501"
    )
    assert "Bring skates Friday" in feed["weekly_letters"][0]["text"]
    assert "mentor@edu.stockholm.se" in feed["weekly_letters"][0]["text"]
    assert "08-508 123 45" in feed["weekly_letters"][0]["text"]
    assert "Ada" not in feed["weekly_letters"][0]["text"]
    assert "secret.test" not in feed["weekly_letters"][0]["text"]
    assert "19900101-1234" not in feed["weekly_letters"][0]["text"]
    assert feed["weekly_letters"][0]["attachment_review"] is False
    assert feed["events"] == []
    assert downloads == ["901", "902"]
    initial_digest = render_digest(mail.send.call_args.args[0])
    assert "[NEW]" in initial_digest and "Bring skates Friday" in initial_digest

    # Unchanged run is deduplicated and does not re-download cached settled PDFs.
    state = json.loads(publisher.state_path.read_text())
    state["reconciled_at"] = (datetime.now(STOCKHOLM) - timedelta(hours=8)).isoformat()
    publisher.state_path.write_text(json.dumps(state))
    assert not publisher.publish(mail)["sent"]
    assert downloads == ["901", "902"]

    # Teacher replaces the PDF on the recent weekly letter -> revised, only it is mailed.
    recent_attachment_id = "903"
    recent_pdf = pdf_v2
    state = json.loads(publisher.state_path.read_text())
    state["reconciled_at"] = (datetime.now(STOCKHOLM) - timedelta(hours=8)).isoformat()
    publisher.state_path.write_text(json.dumps(state))
    assert publisher.publish(mail)["sent"]
    assert downloads == ["901", "902", "903"]
    sent_snapshot = mail.send.call_args.args[0]
    assert len(sent_snapshot["weekly_letters"]) == 1
    assert sent_snapshot["weekly_letters"][0]["change"] == "revised"
    assert "Bring helmet Monday" in sent_snapshot["weekly_letters"][0]["text"]
    # Full local snapshot still retains both letters.
    assert len(read_snapshot(path)["weekly_letters"]) == 2


def test_transient_calendar_attachment_failure_retries_on_next_run(store, fake_hub, tmp_path):
    path = snapshot_file(tmp_path, store)
    today = datetime.now(STOCKHOLM).date()
    pdf_ok = make_pdf("Retry succeeded text")
    fail_once = True

    def download(request, child):
        nonlocal fail_once
        if fail_once:
            fail_once = False
            return httpx.Response(503)
        return httpx.Response(200, content=pdf_ok)

    fake_hub.route(Notifications.PATH, lambda request, child: {"notifications": []})
    fake_hub.route(News.PATH, lambda request, child: {"items": []})
    fake_hub.route(Contacts.PATH, lambda request, child: {"groupConfig": []})
    fake_hub.route(Calendar.PATH, lambda request, child: [{
        "id": 700, "title": "Veckobrev v.51",
        "startDateFull": f"{today.isoformat()}T08:00:00",
        "endDateFull": f"{today.isoformat()}T09:00:00",
        "isAllDayEvent": False, "hasAttachments": True,
    }])
    fake_hub.route(Calendar.ATTACHMENTS_PATH, lambda request, child: [{
        "fileType": "pdf", "title": "v51.pdf",
        "url": "/Resources/Resource/Download/999?api=IM2&ModuleType=Calendar&ConnectionId=700",
    }])
    fake_hub.route("/Resources/Resource/Download/999", download, method="GET")

    mail = MagicMock(recipient="reader+infomentor@gmail.com")
    publisher = SchoolPublisher(store, path, child_ids=["first"])
    assert publisher.publish(mail)["sent"]
    feed1 = read_snapshot(path)
    assert feed1["weekly_letters"][0]["attachment_review"] is True
    assert "Calendar coverage is incomplete." in feed1["attention"][0]

    # Next run retries automatically because calendar_incomplete was True.
    assert publisher.publish(mail)["sent"]
    feed2 = read_snapshot(path)
    assert feed2["weekly_letters"][0]["attachment_review"] is False
    assert "Retry succeeded text" in feed2["weekly_letters"][0]["text"]
    assert feed2["attention"] == []


def test_contacts_monthly_baseline_privacy_and_changed_only_summary(store, fake_hub, tmp_path):
    path = snapshot_file(tmp_path, store)
    groups = [
        {
            "id": -1, "title": "Personal", "isStaffGroup": False,
            "items": [
                {"id": 1, "name": "Anna Lärare", "email": "", "phone": ""},
                {"id": 2, "name": "Erik Mentor", "email": "", "phone": ""},
            ],
        },
        {
            "id": 10, "title": "Skolkontakter", "isStaffGroup": True,
            "items": [
                {
                    "id": 3, "name": "Expeditionen",
                    "email": "skola@edu.stockholm.se", "phone": "08-508 123 45",
                },
                {
                    "id": 4, "name": "Ada One",
                    "email": "ada.private@example.com", "phone": "19900101-1234",
                },
            ],
        },
        {
            "id": 20, "title": "Klass 3B", "isStaffGroup": False,
            "items": [
                {"id": 5, "name": "Synthetic Classmate", "establishmentId": None},
                {"id": 6, "name": "Ada One", "establishmentId": None},
            ],
        },
    ]
    pupil_parents = {
        5: [
            {
                "name": "Karin Förälder", "relation": "", "phone": "",
                "mobile": "0701234567", "address": "",
                "canViewName": True, "canViewMobile": False, "canEmail": True,
            },
            {
                "name": "", "relation": "", "phone": "", "mobile": "", "address": "",
                "canViewName": False, "canEmail": False,
            },
        ],
        6: [
            {
                "name": "Self Parent", "relation": "", "phone": "",
                "mobile": "070-999 99 99", "address": "",
                "canViewName": True, "canViewMobile": True, "canEmail": True,
            },
        ],
    }
    fake_hub.route(Notifications.PATH, lambda request, child: {"notifications": []})
    fake_hub.route(News.PATH, lambda request, child: {"items": []})
    fake_hub.route(Calendar.PATH, lambda request, child: [])
    fake_hub.route(Contacts.PATH, lambda request, child: {"groupConfig": groups})
    fake_hub.route(
        Contacts.PUPIL_PATH,
        lambda request, child: {
            "details": {}, "parents": pupil_parents.get(json.loads(request.content)["id"], []),
        },
    )

    mail = MagicMock(recipient="reader+infomentor@gmail.com")
    publisher = SchoolPublisher(store, path, child_ids=["first"])

    # Initial run establishes baseline without change alerts, includes shared classmate parents,
    # and redacts our own child's name and personnummer.
    assert publisher.publish(mail)["sent"]
    feed = read_snapshot(path)
    assert feed["contacts"]["classes"] == ["Klass 3B"]
    assert feed["contacts"]["teachers"] == ["Anna Lärare", "Erik Mentor"]
    assert feed["contacts"]["school_contacts"] == [{
        "group": "Skolkontakter", "name": "Expeditionen",
        "email": "skola@edu.stockholm.se", "phone": "08-508 123 45",
    }]
    assert feed["contacts"]["classmates"] == [{
        "class_name": "Klass 3B",
        "pupil": "Synthetic Classmate",
        "parents": [{
            "name": "Karin Förälder", "relation": None,
            "mobile": "0701234567", "phone": None, "address": None, "can_email": True,
        }],
    }]
    assert "contacts_changes" not in feed
    assert "Ada One" not in json.dumps(feed)
    assert "19900101" not in json.dumps(feed)
    assert mail.send.call_args.kwargs["include_contacts_baseline"] is True
    baseline_text = render_digest(mail.send.call_args.args[0], include_contacts_baseline=True)
    assert "Synthetic Classmate: Karin Förälder mobile: 0701234567" in baseline_text
    assert len(fake_hub.read_by(Contacts.PATH)) == 1

    # Reconciling within 30 days does not re-fetch contacts.
    state = json.loads(publisher.state_path.read_text())
    state["reconciled_at"] = (datetime.now(STOCKHOLM) - timedelta(hours=8)).isoformat()
    publisher.state_path.write_text(json.dumps(state))
    assert not publisher.publish(mail)["sent"]
    assert len(fake_hub.read_by(Contacts.PATH)) == 1

    # Monthly refresh (31 days later) with NO changes sends no email.
    state = json.loads(publisher.state_path.read_text())
    state["contacts_checked_at"] = (datetime.now(STOCKHOLM) - timedelta(days=31)).isoformat()
    publisher.state_path.write_text(json.dumps(state))
    assert not publisher.publish(mail)["sent"]
    assert len(fake_hub.read_by(Contacts.PATH)) == 2

    # Monthly refresh (31 days later) with a change sends ONE monthly contacts summary.
    groups[1]["items"].append({
        "id": 9, "name": "Rektor", "email": "rektor@edu.stockholm.se", "phone": "",
    })
    state = json.loads(publisher.state_path.read_text())
    state["contacts_checked_at"] = (datetime.now(STOCKHOLM) - timedelta(days=31)).isoformat()
    publisher.state_path.write_text(json.dumps(state))
    assert publisher.publish(mail)["sent"]
    sent_snapshot = mail.send.call_args.args[0]
    assert sent_snapshot["contacts_changes"] == ["Added school contact (Skolkontakter): Rektor"]
    assert mail.send.call_args.kwargs["include_contacts_baseline"] is False

    # A second change in the same month does not emit a second monthly contacts summary.
    groups[0]["items"].append({"id": 11, "name": "Ny Lärare", "email": "", "phone": ""})
    state = json.loads(publisher.state_path.read_text())
    state["contacts_checked_at"] = (datetime.now(STOCKHOLM) - timedelta(days=31)).isoformat()
    publisher.state_path.write_text(json.dumps(state))
    assert not publisher.publish(mail)["sent"]


@pytest.mark.parametrize("recipient", ["my-agent@muse.ai", "reader+infomentor@gmail.com"])
def test_digest_delivery_uses_one_address_and_only_plain_text(monkeypatch, tmp_path, recipient):
    config = tmp_path / "mail.toml"
    config.write_text('host="mail.example"\nsender="sender@example.com"\n'
                      f'recipient="{recipient}"\nusername="sender"\n')
    mail = MuseMail.from_file(config)
    monkeypatch.setattr("infomentor_mcp.app.muse_mail.keyring.get_password", lambda *_: "secret")
    smtp = MagicMock()
    monkeypatch.setattr("infomentor_mcp.app.muse_mail.smtplib.SMTP_SSL", smtp)
    mail.send({
        "checked_at": "2026-12-16T13:00:00+01:00", "status": "current",
        "events": [], "notices": [], "attention": [],
    }, "test")
    client = smtp.return_value
    client.login.assert_called_once_with("sender", "secret")
    sent = client.send_message.call_args
    assert sent.kwargs["to_addrs"] == [recipient]
    assert sent.args[0].get_content_type() == "text/plain"
    assert "secret" not in sent.args[0].as_string()


@pytest.mark.parametrize("recipient", [
    "reader@gmail.com", "reader+other@gmail.com", "reader+infomentor@example.com",
    "reader+infomentor@gmail.com.example.com", "one@muse.ai,two@muse.ai",
])
def test_digest_mail_rejects_unscoped_or_multiple_recipients(tmp_path, recipient):
    config = tmp_path / "mail.toml"
    config.write_text('host="mail.example"\nsender="sender@example.com"\n'
                      f'recipient="{recipient}"\nusername="sender"\n')
    with pytest.raises(ValueError, match="Invalid digest mail"):
        MuseMail.from_file(config)


def test_muse_starttls_failure_stops_before_password_or_data(monkeypatch):
    mail = MuseMail("mail.example", "sender@example.com", "agent@muse.ai", "sender", 587, True)
    monkeypatch.setattr("infomentor_mcp.app.muse_mail.keyring.get_password", lambda *_: "secret")
    connection = MagicMock()
    connection.starttls.side_effect = OSError("TLS negotiation failed")
    monkeypatch.setattr("infomentor_mcp.app.muse_mail.smtplib.SMTP", lambda *a, **k: connection)
    with pytest.raises(OSError):
        mail.send({"checked_at": "2026-12-16T13:00:00+01:00", "status": "current",
                   "events": [], "notices": [], "attention": []}, "test")
    connection.login.assert_not_called()
    connection.send_message.assert_not_called()


def test_manual_revoke_clears_the_web_session(store, monkeypatch):
    store.save(AuthSession(mobile_binding="previous"))
    called = MagicMock()
    monkeypatch.setattr("infomentor_mcp.app.cli.MobileAuthorization.revoke", called)
    assert Cli(store).run(["auth", "mobile-revoke", "--confirm"]) == 0
    called.assert_called_once()
    assert store.load() is None


def test_actual_offline_cli_exposes_only_the_snapshot_tool(tmp_path):
    if sys.platform != "darwin":
        pytest.skip("This launcher integration test uses sandbox-exec.")
    feed_path = tmp_path / "school.json"
    now = datetime.now(STOCKHOLM).isoformat()
    feed_path.write_text(json.dumps({
        "published_at": now, "checked_at": now, "status": "current",
        "events": [], "notices": [], "attention": [],
    }))
    requests = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "read_school_feed"}},
        {"id": 4, "method": "tools/call", "params": {"name": "auth_start"}},
    ]
    process = subprocess.run(
        [sys.executable, "-m", "infomentor_mcp", "serve", "--snapshot", str(feed_path)],
        input="\n".join(json.dumps({"jsonrpc": "2.0", **request}) for request in requests),
        text=True, capture_output=True, check=True, timeout=15, cwd=Path.cwd(),
    )
    handshake, listing, read, rejected = map(json.loads, process.stdout.splitlines())
    assert handshake["result"]["capabilities"] == {"tools": {}}
    assert [tool["name"] for tool in listing["result"]["tools"]] == ["read_school_feed"]
    assert json.loads(read["result"]["content"][0]["text"])["status"] == "current"
    assert rejected["error"]["code"] == -32602

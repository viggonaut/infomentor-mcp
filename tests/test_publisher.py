import base64
import json
import subprocess
import sys
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock
from zipfile import ZipFile

import httpx
import pytest

from infomentor_mcp.app.cli import Cli
from infomentor_mcp.app.muse_mail import MuseMail
from infomentor_mcp.app.publisher import SchoolPublisher, notification_target
from infomentor_mcp.app.snapshot import read_snapshot
from infomentor_mcp.errors import AuthenticationExpiredError, UnsafeRedirectError
from infomentor_mcp.features.attachments import AttachmentReader
from infomentor_mcp.features.calendar import Calendar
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
            scoped.client.get("https://external.test/")
        with pytest.raises(UnsafeRedirectError):
            scoped.client.get("https://hub.infomentor.se" + DOWNLOAD + "?other=secret")
    assert not httpx_mock.get_requests()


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

"""One-way, TLS-protected delivery to Muse Mail or a tagged Gmail inbox."""

import re
import smtplib
import ssl
import tomllib
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path

import keyring

from infomentor_mcp.app.digest import render_digest

EMAIL = re.compile(r"[A-Za-z0-9.!_+%-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
GMAIL_DIGEST = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)*\+infomentor@gmail\.com", re.I)
HOST = re.compile(r"[A-Za-z0-9.-]+")
KEYRING_SERVICE = "infomentor-muse-smtp"


@dataclass(frozen=True)
class MuseMail:
    host: str
    sender: str
    recipient: str
    username: str
    port: int = 465
    starttls: bool = False

    @classmethod
    def from_file(cls, path: Path) -> "MuseMail":
        with path.open("rb") as stream:
            mail = cls(**tomllib.load(stream))
        if (
            not HOST.fullmatch(mail.host)
            or not EMAIL.fullmatch(mail.sender)
            or not EMAIL.fullmatch(mail.recipient)
            or (
                mail.recipient.rsplit("@", 1)[-1].lower() != "muse.ai"
                and not GMAIL_DIGEST.fullmatch(mail.recipient)
            )
            or not isinstance(mail.username, str)
            or not mail.username.strip()
            or type(mail.port) is not int
            or not 1 <= mail.port <= 65535
            or type(mail.starttls) is not bool
        ):
            raise ValueError("Invalid digest mail configuration.")
        return mail

    def send(
        self, snapshot: dict, fingerprint: str, *, include_contacts_baseline: bool = False,
    ) -> None:
        password = keyring.get_password(KEYRING_SERVICE, f"{self.host}/{self.username}")
        if not password:
            raise ValueError("The digest SMTP password is missing from the OS keyring.")
        email = EmailMessage()
        email["From"] = self.sender
        email["To"] = self.recipient
        email["Subject"] = "InfoMentor school update"
        day = snapshot["checked_at"][:10]
        sender_domain = self.sender.rsplit("@", 1)[1]
        email["Message-ID"] = f"<infomentor-{day}-{fingerprint[:20]}@{sender_domain}>"
        email.set_content(
            render_digest(snapshot, include_contacts_baseline=include_contacts_baseline)
        )
        context = ssl.create_default_context()
        connection = (
            smtplib.SMTP(self.host, self.port, timeout=20)
            if self.starttls
            else smtplib.SMTP_SSL(self.host, self.port, timeout=20, context=context)
        )
        with connection:
            if self.starttls:
                connection.starttls(context=context)
            connection.login(self.username, password)
            connection.send_message(email, from_addr=self.sender, to_addrs=[self.recipient])

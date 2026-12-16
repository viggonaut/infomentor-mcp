# InfoMentor school feed

A fork of [wicol/infomentor-mcp](https://github.com/wicol/infomentor-mcp) for Stockholm guardian accounts. A local publisher reads InfoMentor and writes a filtered snapshot. An offline MCP tool reads that snapshot. The publisher can also deliver the same filtered content as plain text to Muse Mail or a tagged Gmail address.

## What the publisher reads

- It polls notifications without marking them read. News and calendar references trigger a refresh through the corresponding Hub list endpoint. Unknown references remain in InfoMentor and appear as a count in the digest.
- It reconciles both lists every six hours to pick up changes without notifications. The snapshot contains up to 20 news posts and 120 events in the next 61 Stockholm calendar dates. The digest shows when the publisher last checked InfoMentor.
- If a calendar request redirects within Hub while the pupil's session still works, the digest flags incomplete calendar coverage and retries on the next check.
- It extracts paragraphs and tables from DOCX and runs local OCR on supported images, including images embedded in DOCX. OCR needs Tesseract with Swedish and English language data. Unsupported, unreadable, or truncated attachments are flagged for review in InfoMentor.
- It exports titles, dates, limited event and news excerpts, and generic attention flags. It drops raw Hub payloads, notification details and destination links, child IDs, and original attachments. Obvious links, linked children's name components, emails, phone numbers, and Swedish identity numbers are redacted. Review the first snapshot and use an extra redaction file for names or terms specific to your family. Text filters can miss personal information.

## Setup

Install Python 3.12+ and [uv](https://docs.astral.sh/uv/). Install [Tesseract](https://tesseract-ocr.github.io/tessdoc/Installation.html) separately and check that `tesseract --list-langs` includes `swe` and `eng`. If Tesseract is unavailable, the publisher can still share ordinary text and flag images for review.

Run the publisher in a dedicated local OS account or on a machine outside your agents' shell and browser access. Keep the publisher's keyring and state private. Place the published snapshot outside the Git checkout and outside that private state directory. To share the file with a second local OS account, make a dedicated output directory accessible to a group containing both accounts and use `--group-readable`. The output is otherwise owner-only.

```sh
uv sync --locked
.venv/bin/infomentor-mcp auth login
.venv/bin/infomentor-mcp publish --snapshot /absolute/output/school.json
```

Approval happens in BankID. The publisher pairs for automatic mobile renewal and obtains a fresh Hub session when needed. The upstream project measured about 10 minutes for the mobile access token. The refresh credential's maximum lifetime remains unknown. If InfoMentor rejects it, the publisher reports that a new BankID sign-in is needed. Details are in the [upstream authentication notes](docs/mobile-auth.md).

Use repeated `--child-id ID` flags to filter to specific linked children, or omit them for all linked children. `--redact-file /absolute/private/redact.txt` takes one extra term per line. Open the published snapshot locally to review what will be shared.

## Offline MCP

Connect a local stdio MCP client using this command and arguments:

```text
/absolute/checkout/.venv/bin/infomentor-mcp serve --snapshot /absolute/output/school.json
```

The launcher requires macOS `sandbox-exec` or Linux `bwrap`. It applies a no-network policy and runs the snapshot reader in a clean environment. The sole tool, `read_school_feed`, accepts no parameters. It reports the last check time and marks a snapshot stale when that check is over six hours old. Agent access to the snapshot is independent of permission to run shell or browser tools. Keep InfoMentor credentials outside those tools' reach.

## Email delivery

- **Gmail.** Use `yourname+infomentor@gmail.com` for the Gmail account already connected to Muse. Create a Gmail filter matching the tagged recipient, the configured sender, and the subject `InfoMentor school update`. Select **Skip the Inbox (Archive it)** and **Apply the label**. Give Muse the label to query. The filter organizes messages within the mailbox. Muse's Gmail connector permissions apply at the account level. [Gmail aliases and filters](https://support.google.com/mail/answer/22370#zippy=%2Cfilter-using-your-gmail-alias)
- **Muse Mail.** If the feature is available on your account, ask Muse to provision its `@muse.ai` address and verify your sender address. [Meta's Muse Mail guide](https://www.meta.com/help/superintelligence/1149305437517250/)

Use an SMTP account you control. Save the settings in a private TOML file outside the repository:

```toml
host = "smtp.example.com"
port = 465
sender = "you@example.com"
username = "you@example.com"
recipient = "your-agent@muse.ai"
```

The default is TLS on connect. For an SMTP provider that uses STARTTLS, set `starttls = true` and use the provider's submission port, typically `587`. Authentication and delivery require successful TLS negotiation.

Store the SMTP password or app password in the publisher account's OS keyring. The command prompts for it locally:

```sh
.venv/bin/keyring set infomentor-muse-smtp 'smtp.example.com/you@example.com'
.venv/bin/infomentor-mcp publish --snapshot /absolute/output/school.json \
  --mail-config /absolute/private/muse-mail.toml
```

The mailer targets the single configured address and sends the filtered snapshot as plain text. After reviewing the first result, schedule the same `publish` command with your OS scheduler. An hourly poll is a starting point. Use absolute paths and make Tesseract available in the scheduler's `PATH`. Delivery happens when the visible content changes or after a day without a delivery. A failed InfoMentor check writes a stale marker locally and skips delivery. Muse can use the check time in its latest digest to flag outdated information. A failed SMTP attempt can be retried on the next run.

## Revoke access

```sh
.venv/bin/infomentor-mcp auth mobile-revoke --confirm
```

This command clears the local Hub session, asks InfoMentor to revoke the mobile refresh credential, verifies rejection, and then removes the local token. A failed or inconclusive revocation retains the mobile credential so the operator can retry. Previously published digests have separate lifetimes and must be removed separately.

## Maintenance

```sh
uv run --locked ruff check .
uv run --locked pytest
```

Tests use synthetic data. Keep the [upstream](https://github.com/wicol/infomentor-mcp) changes under review for provider protocol fixes. This project is unofficial and retains the upstream [MIT license](LICENSE).

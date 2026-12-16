# Security

## Reporting a vulnerability

Report security issues privately through GitHub's **Report a vulnerability**
feature on the repository's Security tab. Do not open a public issue for
anything involving credentials, session handling, or authentication bypasses.

Please include the affected version, the command or tool used, and a sanitized
description of the behaviour. Never include:

- BankID autostart links or QR payloads
- cookies, session files, access or refresh tokens
- school records, names, or other personal data
- raw HTTP bodies or URLs containing query strings

## Credential handling

- Sessions are stored in the OS keyring when available, otherwise in a `0600`
  file below `$XDG_STATE_HOME`.
- Mobile credentials use a separate keyring entry or a separate `0600` file.
- Tokens and cookies are redacted from CLI output, logs, and MCP responses.
- The web-QR viewer serves only QR frames and status; it does not expose school
  data, cookies, or tokens.
- Non-loopback QR binding requires an explicit public origin and is unencrypted
  HTTP. Only use it on a trusted network, and never expose it to the internet.

## Change tracking storage

Opt-in sync stores school snapshots, attachment text/hashes and change history
in a private `0600` SQLite database beside the session fallback file. No cookies
or tokens are stored there. History is pruned on sync after 90 days; currently
observed snapshots remain. Logout does not erase this data: use
`infomentor-mcp changes reset --confirm` explicitly. Protect JSON command output
and any scheduler logs as school records. The database is bound to a hashed
mobile authorization binding; a fresh login requires resetting tracking state.

## Read receipts

The publisher reads the notification list, recognizes selected destination IDs,
and refreshes the news or calendar list as appropriate. Its school-data client
checks the HTTPS origin, HTTP method and endpoint before each request. Pupil
selection requests are needed to read the correct child's data. They are
serialized and the original selection is restored.

## Snapshot and Muse delivery

Run the publisher and its credentials in an account inaccessible to the agent.
The MCP launch command applies an offline OS policy and reads a single configured
snapshot path. The configured Muse Mail or tagged Gmail address receives the
projected text via authenticated SMTP over TLS. Images, original documents,
attachment links, and raw Hub responses stay on the publisher side. Review
record excerpts before enabling regular delivery.
The automated redaction cannot guarantee removal of all personal information.

## Scope

In scope: local credential storage, redaction, session locking, the temporary
QR web server, and MCP tool authorization boundaries.

Out of scope: the InfoMentor services themselves, BankID, and issues that
require a compromised local account or physical access to an unlocked machine.

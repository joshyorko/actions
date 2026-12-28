# Actions Inbound Email

A read-only Python SDK for RCC robots. It delivers opaque references through
local SQLite Work Items. The robot owns the content and its business rules.

## Install and try it offline

This source preview targets Python 3.10 or later and `actions-work-items>=0.6.1,<0.7`.
The SDK uses the standard library for mail, TLS and HTTP. No broker, public
endpoint, Docker service or open chat client is required. Run the robot on a
host that stays up, with its normal supervisor and a persistent local directory.

From the Actions root, use the [pinned developer gateway](../CONTRIBUTING.md#rcc-developer-setup).

```sh
rcc run -r developer/toolkit.yaml --dev --space inbound-mail -t Doctor
rcc run -r developer/toolkit.yaml --dev --space inbound-mail -t Bootstrap
rcc run -r developer/toolkit.yaml --dev --space inbound-mail -t ToolkitTest
cd inbound-email
poetry run python examples/offline.py
poetry run pytest -q tests
poetry run ruff check src tests examples
poetry run mypy
poetry build
```

Use Poetry from the prepared toolchain. The [example](examples/offline.py)
feeds synthetic Gmail responses, commits a local effect, and restarts before
acknowledging. It requires no credentials. To install in another Python
environment, use the built wheel from this checkout. No registry release is
assumed.

## Connect an account

Use one stable, non-sensitive alias per account. Never repoint an alias to a
different account. Read credentials through the robot's secret store at call
time. For Actions, pass a callable that reads `OAuth2Secret.access_token` or
`Secret.value`. Keep refresh tokens and OAuth consent in the credential manager.
An optional `refresh` callback must return a replacement token and update the
source used by subsequent requests. The transport tries it once on HTTP 401.

```python
from actions.inbound_email import Gmail, Graph, Imap, OAuth, connect

def gmail_box(secret, refresh, trusted_receiver):
    http = OAuth("gmail", lambda: secret.access_token, refresh=refresh)
    return connect("jobs", Gmail(http), folder="INBOX", authenticate=trusted_receiver)

def graph_box(secret):
    return connect("office", Graph(OAuth("graph", lambda: secret.access_token)), folder="inbox")

def imap_box(secret):
    source = Imap("imap.example.test", username="operator", password=lambda: secret.value)
    return connect("archive", source)
```

- **Gmail** uses [`gmail.readonly`](https://developers.google.com/workspace/gmail/api/auth/scopes)
  on the signed-in user's mailbox. Choose the label ID. Snapshot paging starts
  after capturing the history baseline. Subsequent calls drain additions and
  continue from the saved history ID. [Stale history](https://developers.google.com/workspace/gmail/api/guides/sync)
  starts a new bounded snapshot. Polling is sufficient.
- **IMAP** uses certificate-checked TLS on port 993, read-only selection and
  non-marking partial fetches. Prefer a mailbox-specific read-only grant. Supply
  either a password callback or `access_token=` for XOAUTH2. The server must
  supply UIDVALIDITY and UIDNEXT. UIDVALIDITY changes start a new identity
  epoch. [IDLE](https://docs.python.org/3/library/imaplib.html#imaplib.IMAP4.idle)
  needs Python 3.14+ and server support. Older clients poll. Call `source.close()`
  on shutdown.
- **Microsoft Graph** uses delegated [`Mail.Read`](https://learn.microsoft.com/en-us/graph/permissions-reference#mailread)
  for the signed-in user, including MIME content. Use a folder ID or well-known
  folder name. Keep [delta links](https://learn.microsoft.com/en-us/graph/delta-query-messages)
  private. The adapter follows validated Graph links and requests immutable IDs.
  No send, write or tenant-wide permission is needed.

Transport authentication proves access to the mailbox. It does **not** authenticate
the author of each message. The default is `Message.authenticated == False`.
Only set `authenticate=` to an owner-controlled verifier that binds the exact
provider message to a verified, aligned sender. Missing proof must return false.
Do not trust a From address, a display name, or a message-supplied
[Authentication-Results header](https://www.rfc-editor.org/rfc/rfc8601.html#section-7)
on its own. Mail text, links and attachments are untrusted data. Never execute
or render them as instructions, log them, or copy them into prompts or reports.

## Run and acknowledge

```python
from threading import Event

def run(box, destination, stop: Event):
    def consume(event, resolve):
        key = event["delivery_id"]
        message = resolve(key)
        # The destination commits its unique key and business change together.
        destination.apply_once(key, message)

    for status in box.watch(stop, interval=60, limit=20):
        box.deliver(consume, limit=20)
```

`sync(limit=20)` processes one provider page, up to 50 messages per call.
Use `result.more` to drain pages and `result.backpressured` to prioritize delivery.
The default private backlog is 100 messages. `watch` yields status after each
sync. Set the event to cancel between bounded calls. A push subscriber may set
a separate `wake=Event()`. For [Gmail push](https://developers.google.com/workspace/gmail/api/guides/push),
grant Gmail publish access to the configured Pub/Sub topic and pass its
`projects/.../topics/...` name as `topic=`. Use an authenticated pull subscriber
or an existing verified webhook. Notifications only wake the poller. They never
advance the cursor. The watch renews daily or halfway to expiry if sooner,
and polling continues after a failed renewal.

The Work Item payload contains only `kind="inbound_email.v1"` and a stable
64-hex `delivery_id`. The private resolver returns a sender, recipients,
UTC timestamp, provider and RFC thread references, subject, up to 65,536 plain
text characters, and metadata for up to 32 attachments. Raw MIME is bounded
to 4 MiB per message. To retrieve a specific part before acknowledgment use
`box.attachment(key, info.part, max_bytes=262144)`. This returns bytes and
never writes a file. Treat `info.filename` as a suggested basename and use a
new destination file with exclusive creation. HTML is never rendered.

`deliver` acknowledges a normal callback return. Raise on a failed commit.
For manual operation, iterate `box.pending()`, use `box.resolve(key)` and call
`box.ack(key)` **after** the destination commits. Delivery is at least once.
An exit after a business commit can repeat the callback. Uniqueness belongs
in the destination transaction. A repeated acknowledgment is safe.

## Recovery

Keep the owner-only scope directory under `$XDG_DATA_HOME/actions-inbound-email`
(default `~/.local/share/actions-inbound-email`) or supply `directory=`. Each
provider, account and folder gets a separate scope. Its `private.sqlite` holds
private cursors and unacknowledged MIME, including attachment bytes. This is
local plaintext storage. Use protected storage, keep it outside logs and
artifacts, and quiesce workers before backing up or restoring the scope as
one unit. Acknowledgment clears the raw row, without guaranteeing secure
erasure of old database pages or backups.

The dedicated `work-items.sqlite` uses the [Work Items recovery ledger](../work-items/docs/recovery.md).
Keep Runtime's ordinary queues separate. The spool stages the page before
submission. A restart reuses the immutable operation key and outbox before
committing the next cursor. An interrupted local ingest claim can briefly
return `busy` until lease expiry. Reopen with the same alias and directory.

| Signal from `status()` or `sync()` | Operator response |
|---|---|
| Growing pending count or lag | Drain ready deliveries. Lag is the age in seconds of the oldest pending local delivery. Check last success and the provider's availability separately. |
| `unauthorized` or `forbidden` | Restore the correct account grant in the secret manager. Do not erase progress. |
| `disconnected` or `rate_limited` | Respect `retry_at`. Automatic retries back off to five minutes and honor server delays up to one day. |
| Watch error | Check the topic and grant. Polling still catches up from the saved cursor. |
| Quarantine | Read `box.quarantined()` for IDs and categories. Malformed and oversized messages retain only a safe failure reference. Review the original in the mailbox. |
| `consumer_failed` | After three failed attempts by default, delivery stops for that key. Reconcile destination state, then use `box.retry(key)` for one further attempt or `box.ack(key)` for a verified result. |

## Native consumer handoff

Build the SDK wheel and use the [Job Hunt Tracker native instructions](https://github.com/joshyorko/job-hunt-tracker/blob/main/docs/native-local-robots.md#inbound-email-consumer-handoff)
in the paired checkout. The native callback owns posting identity, evidence,
interventions and campaign rules. The SDK imports no Job Hunt Tracker code.
The paired smoke uses a local wheel, synthetic OAuth and Gmail, and real
SQLite stores. It does not qualify live provider credentials or delivery.

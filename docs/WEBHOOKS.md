# Webhook-Triggered Cleanup

Dumpsterr normally runs on a schedule (`CRON_SCHEDULE`). With webhooks enabled it also
runs an HTTP endpoint that Radarr, Sonarr, Autopulse or your own scripts can call, so the
obsolete versions left behind by imports, upgrades and deletions are cleaned up within
seconds instead of waiting for the next scheduled run.

A webhook never empties the trash directly. It queues a request; Dumpsterr waits until
Plex shows the change, then runs the **same validation pipeline as a scheduled run** for
that library: directory checks, file counts and thresholds, the scan check, and replacement
protection if enabled. Scheduled and webhook-triggered runs share a lock, so they never overlap.

## How Dumpsterr decides when to run

Plex has no reliable "scan finished" signal: a partial scan (what Radarr, Sonarr and
Autopulse trigger) does not update the library's `scannedAt`, and is usually too quick to
observe as `refreshing`. Dumpsterr therefore checks the result instead, using the library's
trash listing:

| Event | Waits until |
|---|---|
| Upgrade or replacement (new file, old file deleted) | Plex lists the old file as trashed |
| Upgrade keeping the same file name | Configured delay and debounce only |
| Import of a movie/episode that Plex had fully trashed | Plex attaches the new file to the existing entry |
| File deleted | Plex lists the file as trashed |
| Movie or series deleted (with files) | Plex lists files in that folder as trashed |
| Rename, Autopulse batch, manual request | Configured delay and debounce only |
| Any event while Plex is scanning the library | The scan ends |

Events for the same library are coalesced with `debounce_seconds`. The debounce is capped at
the fast retry window. Use `delay_seconds` to give your scanner and Plex a minimum amount of
time after the latest webhook. The delay and debounce overlap. For example, a 10-second delay
and a 5-second debounce normally give a 10-second wait. The HTTP response is sent when the
event is queued.

Until Plex reflects every queued event, Dumpsterr re-checks every `fast_retry_interval_seconds`
during the first `fast_retry_window_seconds`, then every `retry_interval_seconds`. When a
delay is configured, these windows start when the latest event's delay ends. With the default
delay of zero, they start at the first event. If Plex still hasn't reflected the changes after
`retry_window_seconds`, Dumpsterr runs the pipeline once and leaves anything else to scheduled
runs. A deferred run, for example while Plex is scanning, is retried on the same schedule. A
failed safety check is handled by the next scheduled run.

These checks only decide **when** to run. Safety always comes from the validation pipeline.

## Configuration

```yaml
webhook:
  enabled: true
  host: 0.0.0.0                     # interface to listen on
  port: 8080
  delay_seconds: 0                   # minimum wait after the latest webhook for each library
  debounce_seconds: 5
  fast_retry_interval_seconds: 5
  fast_retry_window_seconds: 120
  retry_interval_seconds: 60
  retry_window_seconds: 900
  path_mappings:                    # only if Radarr/Sonarr see files under other paths than Plex
    - from: /movies                 # path prefix as Radarr/Sonarr report it
      to: /data/media/movies        # the same folder as Plex sees it
    - from: /tv
      to: /data/media/tv
```

Set the shared secret in the `WEBHOOK_TOKEN` environment variable (required when the webhook
is enabled). Use a long random value, for example `openssl rand -hex 24`.

```yaml
# docker-compose.yml
services:
  dumpsterr:
    environment:
      - WEBHOOK_TOKEN=${WEBHOOK_TOKEN}
    # Only needed if callers are not on the same Docker network:
    # ports:
    #   - "8080:8080"
```

Every webhook-triggered run reloads `config.yml`, so changes to libraries, thresholds or
`dry_run` apply to webhook runs right away, just like scheduled runs. If the file no longer
loads, webhook runs are skipped (never run with the old settings). Settings of the webhook
server itself (the `webhook` section and `WEBHOOK_TOKEN`) are read at startup: restart the
container after changing them.

### Path mappings

Dumpsterr matches the file paths in each event against the root folders of your Plex
libraries (as Plex reports them) to find the affected library, and compares them with the
file paths in Plex's trash. If Radarr/Sonarr mount your media at a different path than Plex,
add a mapping. The first mapping whose `from` prefix matches is used. If no configured
library matches, the event is dropped and the log says
`no configured Plex library contains ...; check webhook.path_mappings`.

## Endpoints and authentication

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST` or `PUT /api/v1/trigger` | Required | Queue cleanup |
| `GET /api/v1/health` | None | Liveness check |

The token can be sent in any of these ways:

- `Authorization: Bearer <token>`
- `X-Api-Key: <token>`
- HTTP Basic authentication with the token as the password (any username)
- `?token=<token>` (or `?apikey=`) in the URL, for senders that cannot set headers

Responses: `202` queued, `200` for connection tests and events that need no cleanup,
`400` malformed payload or unknown library, `401` bad credentials, `411`/`413` missing or
oversized body (limit 1 MiB).

Payloads are treated as untrusted: only file paths, external IDs and library names are read,
and they are only compared against Plex's state. A payload cannot change settings, skip
checks, or make Dumpsterr touch the filesystem.

## Radarr and Sonarr

In Radarr/Sonarr go to **Settings → Connect → + → Webhook**:

- **URL**: `http://dumpsterr:8080/api/v1/trigger` (the container name on a shared Docker network)
- **Method**: POST
- **Username**: anything (e.g. `radarr`); **Password**: your `WEBHOOK_TOKEN`
  (or, on versions with a *Headers* field, add `X-Api-Key` = your token instead)
- **Notification triggers**: On File Import, On File Upgrade, On Rename,
  On Movie/Series Delete, On Movie/Episode File Delete, On Movie/Episode File Delete For Upgrade.
  (A delete *for upgrade* is only used to find the library; the upgrade's import event lists the
  replaced files.)
  For Sonarr also On Import Complete.

Use **Test**: Dumpsterr acknowledges the test without running anything.

Keep notifying your Plex scanner (Plex Connect, Autopulse, etc.) as before. Dumpsterr does
not scan; it waits for the scan you already have to show up in Plex.

## Autopulse

Autopulse can notify Dumpsterr after it has sent files to Plex. Its JSON webhook cannot set
headers, so put the token in the URL:

```yaml
# autopulse config
webhooks:
  dumpsterr:
    type: json
    url: "http://dumpsterr:8080/api/v1/trigger?token=YOUR_WEBHOOK_TOKEN"
```

Autopulse's `processed` event means the scan was *requested*, not finished, so Dumpsterr treats
it as a trigger for the libraries containing those files and still waits for Plex. Arr webhooks
carry more information and are preferred; you don't need both.

If Autopulse waits 5 seconds before asking Plex to scan, try `webhook.delay_seconds: 10` to
give it time to request the scan and let Plex pick up the new file.

Do **not** enable Autopulse's own Plex `empty_trash` option alongside Dumpsterr: it empties the
whole library's trash after every scan without any of Dumpsterr's safety checks.

## Manual requests

```bash
# All configured libraries
curl -X POST -H "X-Api-Key: $WEBHOOK_TOKEN" http://localhost:8080/api/v1/trigger
# One library
curl -X POST -H "X-Api-Key: $WEBHOOK_TOKEN" -H "Content-Type: application/json" \
     -d '{"library": "Movies"}' http://localhost:8080/api/v1/trigger
# Several libraries
curl -X POST -H "X-Api-Key: $WEBHOOK_TOKEN" -H "Content-Type: application/json" \
     -d '{"libraries": ["Movies", "TV Shows"]}' http://localhost:8080/api/v1/trigger
```

## How it runs in the container

Before anything runs, the entrypoint checks the configuration and environment (including
`WEBHOOK_TOKEN` and the `webhook` settings) and stops the container with a clear error if they
are invalid. With `webhook.enabled: true` it then runs Dumpsterr once at startup and starts the
cron scheduler **and** the webhook server. If either process stops, the container exits so
Docker's restart policy can restart it. Without the webhook, startup is unchanged.

With the webhook enabled, prefer Docker's logging driver over `LOG_FILE`: the webhook server and
the scheduled runs are separate processes, and both rotating the same log file can lose lines.

## Security

- The endpoint is meant for a private Docker network or LAN. Do not expose it to the internet.
- The server is built on Python's standard library `http.server`; it enforces authentication,
  a body size limit and timeouts, but it is not a hardened public web server. For example, a
  client that sends a request extremely slowly keeps a connection open until it finishes.
- The token is never logged. Request lines are not logged at all, so a `?token=` URL does not
  leak into Dumpsterr's logs (it is still stored in the sender's configuration).

## Limitations

- Webhooks make cleanup faster, not more selective. Plex empties trash for a whole library at
  once, so cleanup also removes anything else in that library's trash. An entry whose only
  file was deleted (for example while a replacement is still being searched for) is removed
  from Plex along with its date added and library-specific metadata, exactly as a scheduled
  run would. Enable [replacement protection](REPLACEMENT_PROTECTION.md) to keep such entries.
- Pending webhook requests are kept in memory. After a restart the startup run processes
  all libraries, and scheduled runs cover anything left.
- A library that is deferred because it is waiting on something that cannot change soon (for
  example replacement protection waiting for a download) is not re-run every few seconds; the
  next webhook or scheduled run checks it again.
- Detecting the library relies on path mappings and on Plex's library root folders.

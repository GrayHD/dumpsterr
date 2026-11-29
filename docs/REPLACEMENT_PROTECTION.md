# Replacement Protection (Radarr/Sonarr)

When Radarr or Sonarr deletes a file and a replacement is still on its way (an upgrade,
a failed health check, a manual "delete and re-download"), Plex marks the entry as trashed
once it scans the folder. If the trash is emptied before the replacement arrives, Plex
deletes the whole library entry; when the new file is imported it becomes a *new* entry,
with a new "date added" (it shows up in Recently Added again) and without the old entry's
library-specific metadata.

Replacement protection asks your Radarr/Sonarr instances before each library's trash is
emptied, and defers that library while any entry in its trash is still expected to come back.

## How it decides

Plex's emptyTrash only removes a whole entry when **every** version of it is trashed. An
entry that still has an available version (for example, an upgrade Plex already attached)
only loses its stale versions, which is always safe and needs no Arr lookup.

For every fully trashed movie or episode, the mapped Radarr/Sonarr instances are asked:

| Radarr/Sonarr says | Result |
|---|---|
| Has a file that Plex has not attached yet (imported, not scanned yet) | Protect |
| Monitored and missing (searching, queued, downloading, awaiting import, failed import) | Protect |
| Unmonitored and missing (you don't want it back) | Allow |
| Not in any mapped instance (removed from Radarr/Sonarr, or never managed) | `unmanaged_media` policy (default: allow) |
| Plex has no usable ID for it, or the match is ambiguous | Protect |
| Any API error, timeout or incomplete response | Defer the whole library |

If anything is protected, that library is **deferred** (not failed): its trash is left
alone and the reason is logged, for example:

```
[Movies] Protecting "Tears of Steel" (2012) (Plex ID 10): monitored in radarr and awaiting a replacement
Replacement protection is deferring trash emptying for library "Movies": 1 entry awaiting replacement: ...
```

Other libraries are processed normally. Once the replacement is imported and Plex attaches
it to the existing entry, the next run (a scheduled run, or a webhook; see below) empties the
trash and only the stale version is removed; the entry keeps its date added.

Sonarr uses the series and episode monitoring flags to decide whether to look for a missing
episode. An individually monitored episode stays protected even when its season is unmonitored.

### Matching

Matching uses stable IDs from Plex, never titles:

- **Movies**: TMDB ID (Radarr's own key), otherwise IMDb ID.
- **Shows**: TVDB ID (Sonarr's own key). If Plex has no TVDB ID (Plex is phasing out
  TheTVDB), the show's TMDB or IMDb ID is matched against the series list in Sonarr.
- **Episodes**:
  1. TVDB episode ID.
  2. TMDB episode ID, as soon as Sonarr reports TMDB IDs for episodes (Plex already provides
     them), so matching keeps working when Sonarr moves to TMDB.
  3. Backup when neither is available (for example if Plex drops TheTVDB entirely): the
     season/episode number together with the air date.
     - Number and air date agree: a confident match. A one-day difference is allowed when
       the exact air date does not identify another episode.
     - The number doesn't exist in Sonarr (the show is numbered differently) but the air date
       matches exactly one episode: a confident match.
     - Number and air date point at different episodes: no match, the entry is protected.
     - Only the number matches (no usable air date): the match may be a different episode
       under another ordering, so it can protect an entry but never releases one in a
       monitored series.

"Not found" only counts as *unmanaged* when it is reliable: the lookup used the app's own key
(TMDB for Radarr, TVDB for Sonarr), or every movie/series in that instance has the ID that was
searched for. If any mapped instance can't confirm, the entry is protected, even if another
instance found it. Old Plex agents' episode IDs (`com.plexapp.agents.thetvdb://<show>/<season>/<episode>`)
contain the show's ID, not the episode's, so they are not used as episode IDs.

### Final check

Right before emptying, Dumpsterr reads the library's trash and scan state again. If anything
changed since it was validated (a new deletion was scanned, or a scan started), the library is
deferred instead. This narrows, but cannot fully close, the window between checking and
emptying: Plex, Radarr and Sonarr are independent services and Plex has no conditional
"empty trash only if unchanged" call.

## Configuration

```yaml
libraries:
  - name: Movies
    path: /media/movies/
    arr: [radarr, radarr-4k]        # instances that manage this library
  - name: TV Shows
    path: /media/tv/
    arr: [sonarr]
  - name: Home Videos               # no "arr": protection off, original behavior
    path: /media/home/

arr:
  unmanaged_media: allow            # allow | protect
  max_protection_hours: null        # optional, see below
  timeout_seconds: 10               # per API request
  instances:
    - name: radarr
      type: radarr
      url: http://radarr:7878
      api_key_env: RADARR_API_KEY   # name of the environment variable holding the key
    - name: radarr-4k
      type: radarr
      url: http://radarr4k:7878
      api_key_env: RADARR_4K_API_KEY
    - name: sonarr
      type: sonarr
      url: http://sonarr:8989
      api_key_env: SONARR_API_KEY
```

```yaml
# docker-compose.yml
environment:
  - RADARR_API_KEY=${RADARR_API_KEY}
  - RADARR_4K_API_KEY=${RADARR_4K_API_KEY}
  - SONARR_API_KEY=${SONARR_API_KEY}
```

- Protection is **off unless a library lists `arr` instances**; existing configurations
  behave exactly as before.
- Map every instance that can put files in a library. Several instances for one library
  (e.g. 1080p and 4K Radarr writing into the same Plex library) are combined: if any of
  them expects a replacement, the entry is protected.
- Movie libraries must use Radarr instances and TV libraries Sonarr instances.
- API keys are read from the environment variables you name (find them in Radarr/Sonarr under
  Settings → General). If one is missing, the container stops at startup with an explicit
  message (and a scheduled run would fail that library).
- Only read-only GET requests are made.

### `unmanaged_media`

What to do with a fully trashed entry that none of the library's instances manages, for
example a movie you removed from Radarr, or media you added to Plex by hand:

- `allow` (default): clean it up as usual.
- `protect`: keep it, and defer the library, until you empty the trash yourself.

### `max_protection_hours`

By default an entry is protected for as long as Radarr/Sonarr expect a replacement. Because
Plex empties trash per library, one entry that never gets a replacement (for example a movie
Radarr keeps searching for) blocks cleanup of that whole library. Setting
`max_protection_hours` stops protecting an entry once Plex trashed it that many hours ago
(Plex records the time on the entry), unless Radarr/Sonarr report it in the download queue.
The limit never overrides API failures or ambiguous matches.

## Using it with webhooks

Protection works with scheduled runs on its own. Together with
[webhook-triggered cleanup](WEBHOOKS.md) you get the best of both: when the replacement is
imported, the import webhook makes Dumpsterr wait until Plex attaches the new file to the
existing entry, then empty the trash within seconds.

While an entry waits for a download, webhook-triggered runs don't keep re-checking the library
every few seconds: the next webhook (the import) or scheduled run checks again. When Radarr/Sonarr
already have the new file and only Plex has to pick it up, the webhook keeps re-checking until it
does.

Typical replacement, step by step:

1. Radarr deletes the old file; the delete webhook reaches Dumpsterr and your scanner tells Plex.
2. Plex trashes the entry. Dumpsterr checks, Radarr says "monitored, no file": deferred.
3. Radarr imports the replacement; the import webhook reaches Dumpsterr.
4. Dumpsterr waits until Plex attaches the new file to the entry, then protection sees the
   entry has an available version again, and the trash is emptied. Only the stale file
   reference is removed.

## Performance

- Only entries in Plex's trash are looked at, never the whole library.
- Entries that keep an available version need no Arr lookups.
- Lookups are cached per run: one request per trashed movie, one series and one episode list
  per affected show. Above 20 fully trashed entries (for example after a mount outage made
  Plex trash a whole library) the full movie or series list is fetched once instead.

## Limitations

- Plex empties trash per library, so one protected entry blocks cleanup of other stale
  references in the same library until it resolves. Other libraries are unaffected.
- If Plex creates a *new* entry for the replacement instead of attaching it to the existing
  one, the old entry stays protected while Radarr/Sonarr report a file for it. Fix the match
  in Plex (or use `max_protection_hours`).
- If a multi-part movie loses one part, Plex drops that part during the scan; it never goes
  to the trash, so protection cannot keep it.
- If you enable "Unmonitor deleted movies/episodes" in Radarr/Sonarr, files that vanish outside
  the app become unmonitored and are then treated as intentionally removed.

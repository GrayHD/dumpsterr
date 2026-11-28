"""Parse incoming webhook payloads into cleanup events.

Supported senders:
- Radarr and Sonarr native "Webhook" connections
- Autopulse "json" webhooks
- Generic requests: ``{}`` (all libraries), ``{"library": "Movies"}`` or
  ``{"libraries": ["Movies", "TV Shows"]}``

Payloads are untrusted. Only file paths, external IDs and library names are
read from them; paths are used to find libraries and to check Plex state, never
to touch the filesystem.
"""
import time
from dataclasses import dataclass, field
from typing import Any, Optional

MAX_PATHS = 1000
MAX_PATH_LENGTH = 4096
MAX_LIBRARIES = 100

# Arr events that never change which files exist on disk
IGNORED_ARR_EVENTS = {
    'Grab', 'Health', 'HealthRestored', 'ApplicationUpdate', 'MovieAdded',
    'SeriesAdd', 'ManualInteractionRequired',
}


class PayloadError(ValueError):
    """The payload is malformed or not a supported webhook format."""


@dataclass
class WebhookEvent:
    """A request to clean up one or more libraries, with what Plex should eventually show.

    Attributes:
        source: ``radarr``, ``sonarr``, ``autopulse`` or ``generic``.
        event_type: The sender's event name (e.g. ``Download``).
        libraries: Library names given explicitly (generic requests only).
        removed_paths: Files that were deleted or replaced; Plex should list them as trashed.
        removed_folders: Folders that were deleted; Plex should list trashed files under them.
        added_paths: Files that were imported.
        hint_paths: Paths only used to find the library.
        guids: External IDs (``tmdb://603``, ``imdb://tt0133093``, ``tvdb://12345``) of
            the imported movie or episodes, used to find them in the Plex trash.
        media_folders: Movie or series folder of an import, used to find it in the Plex
            trash when Plex has none of the external IDs (e.g. no TVDB IDs).
        episodes: ``(season, episode)`` numbers of imported episodes, used with
            ``media_folders`` for the same purpose.
        ignored_reason: Set when the event needs no cleanup.
        is_test: The sender's connection test.
        received_at: Wall-clock receipt time.
    """
    source: str
    event_type: str
    libraries: list = field(default_factory=list)
    removed_paths: list = field(default_factory=list)
    removed_folders: list = field(default_factory=list)
    added_paths: list = field(default_factory=list)
    hint_paths: list = field(default_factory=list)
    guids: list = field(default_factory=list)
    media_folders: list = field(default_factory=list)
    episodes: list = field(default_factory=list)
    ignored_reason: Optional[str] = None
    is_test: bool = False
    received_at: float = field(default_factory=time.time)

    @property
    def all_paths(self) -> list:
        """Every path in the event, used to find the affected libraries."""
        return self.removed_paths + self.removed_folders + self.added_paths + self.media_folders + self.hint_paths

    def describe(self) -> str:
        """Short human-readable summary for logs."""
        parts = []
        for label, items in (('imported', self.added_paths), ('removed', self.removed_paths),
                             ('removed folders', self.removed_folders)):
            if items:
                parts.append(f'{len(items)} {label}')
        detail = f' ({", ".join(parts)})' if parts else ''
        return f'{self.source} {self.event_type}{detail}'


def _get(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else None


def _path(value: Any) -> Optional[str]:
    if value is None or value == '':
        return None
    if not isinstance(value, str) or len(value) > MAX_PATH_LENGTH or '\x00' in value:
        raise PayloadError('File paths must be strings shorter than 4096 characters')
    return value


def _paths(values: list) -> list:
    paths = [p for p in (_path(v) for v in values) if p]
    if len(paths) > MAX_PATHS:
        raise PayloadError(f'Too many file paths (maximum {MAX_PATHS})')
    return list(dict.fromkeys(paths))  # de-duplicate, keep order


def _list(value: Any, name: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise PayloadError(f'"{name}" must be a list')
    return value


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _set_deleted(event: WebhookEvent, body: dict, path: Optional[str]) -> None:
    """Record a deleted file, unless it was deleted as part of an upgrade.

    Radarr/Sonarr also send the upgrade's Download event, which lists the replaced
    files and knows whether the new file kept the same name (then Plex never trashes
    anything). The delete-for-upgrade event is only used to find the library.
    """
    reason = _get(body, 'deleteReason')
    if isinstance(reason, str) and reason.lower() == 'upgrade':
        event.hint_paths = _paths([path])
    else:
        event.removed_paths = _paths([path])


def _file_path(file_obj: Any) -> Optional[str]:
    return _path(_get(file_obj, 'path'))


def _parse_radarr(body: dict, event_type: str) -> WebhookEvent:
    movie = _get(body, 'movie')
    event = WebhookEvent('radarr', event_type)
    tmdb_id, imdb_id = _get(movie, 'tmdbId'), _get(movie, 'imdbId')
    if _positive_int(tmdb_id):
        event.guids.append(f'tmdb://{tmdb_id}')
    if isinstance(imdb_id, str) and imdb_id.startswith('tt'):
        event.guids.append(f'imdb://{imdb_id}')
    if event_type == 'Download':
        event.media_folders = _paths([_get(movie, 'folderPath')])
        event.added_paths = _paths([_file_path(_get(body, 'movieFile'))])
        event.removed_paths = _paths([_file_path(f) for f in _list(_get(body, 'deletedFiles'), 'deletedFiles')])
    elif event_type == 'MovieFileDelete':
        _set_deleted(event, body, _file_path(_get(body, 'movieFile')))
    elif event_type == 'MovieDelete':
        if not _get(body, 'deletedFiles'):
            event.ignored_reason = 'movie removed from Radarr without deleting files'
        event.removed_folders = _paths([_get(movie, 'folderPath')])
    elif event_type == 'Rename':
        files = _list(_get(body, 'renamedMovieFiles'), 'renamedMovieFiles')
        event.hint_paths = _paths([_file_path(f) for f in files] + [_get(movie, 'folderPath')])
    else:
        event.ignored_reason = f'Radarr event "{event_type}" does not change media files'
    return event


def _parse_sonarr(body: dict, event_type: str) -> WebhookEvent:
    series = _get(body, 'series')
    event = WebhookEvent('sonarr', event_type)
    for episode in _list(_get(body, 'episodes'), 'episodes'):
        tvdb_id, tmdb_id = _get(episode, 'tvdbId'), _get(episode, 'tmdbId')
        if _positive_int(tvdb_id):
            event.guids.append(f'tvdb://{tvdb_id}')
        if _positive_int(tmdb_id):  # not sent by Sonarr yet; used as soon as it is
            event.guids.append(f'tmdb://{tmdb_id}')
        season, number = _get(episode, 'seasonNumber'), _get(episode, 'episodeNumber')
        if _positive_int(number) and (_positive_int(season) or (season == 0 and not isinstance(season, bool))):
            event.episodes.append((season, number))
    if event_type == 'Download':
        event.media_folders = _paths([_get(series, 'path')])
        # Per-file imports send "episodeFile"; the "import complete" variant sends "episodeFiles"
        files = [_get(body, 'episodeFile')] + _list(_get(body, 'episodeFiles'), 'episodeFiles')
        event.added_paths = _paths([_file_path(f) for f in files])
        event.removed_paths = _paths([_file_path(f) for f in _list(_get(body, 'deletedFiles'), 'deletedFiles')])
    elif event_type == 'EpisodeFileDelete':
        _set_deleted(event, body, _file_path(_get(body, 'episodeFile')))
    elif event_type == 'SeriesDelete':
        if not _get(body, 'deletedFiles'):
            event.ignored_reason = 'series removed from Sonarr without deleting files'
        event.removed_folders = _paths([_get(series, 'path')])
    elif event_type == 'Rename':
        files = _list(_get(body, 'renamedEpisodeFiles'), 'renamedEpisodeFiles')
        event.hint_paths = _paths([_file_path(f) for f in files] + [_get(series, 'path')])
    else:
        event.ignored_reason = f'Sonarr event "{event_type}" does not change media files'
    return event


def _parse_autopulse(body: dict) -> WebhookEvent:
    event = WebhookEvent('autopulse', 'processed')
    files = []
    for entry in _list(body['events'], 'events'):
        if _get(entry, 'event') == 'processed':
            files.extend(_list(_get(entry, 'files'), 'files'))
    event.hint_paths = _paths(files)
    if not event.hint_paths:
        event.ignored_reason = 'no processed files in Autopulse batch'
    return event


def _parse_generic(body: dict) -> WebhookEvent:
    unknown = set(body) - {'library', 'libraries'}
    if unknown:
        raise PayloadError(f'Unrecognized payload fields: {", ".join(sorted(unknown)[:5])}')
    names = _list(body.get('libraries'), 'libraries')
    if 'libraries' in body and not names:
        raise PayloadError('"libraries" must not be empty; send {} to target every library')
    if 'library' in body:
        names = [body['library']] + names
    if len(names) > MAX_LIBRARIES or not all(isinstance(n, str) and 0 < len(n) <= 256 for n in names):
        raise PayloadError('Library names must be non-empty strings')
    return WebhookEvent('generic', 'manual', libraries=list(dict.fromkeys(names)))


def parse_payload(body: Any) -> WebhookEvent:
    """Turn a decoded JSON webhook body into a WebhookEvent.

    Raises:
        PayloadError: If the body is not a supported, well-formed payload.
    """
    if not isinstance(body, dict):
        raise PayloadError('Payload must be a JSON object')
    event_type = body.get('eventType')
    if event_type is not None:
        if not isinstance(event_type, str):
            raise PayloadError('"eventType" must be a string')
        if 'movie' in body:
            source = 'radarr'
        elif 'series' in body:
            source = 'sonarr'
        else:
            raise PayloadError(f'Unsupported "{event_type}" event: expected a Radarr or Sonarr payload')
        if event_type == 'Test':
            return WebhookEvent(source, 'Test', is_test=True)
        if event_type in IGNORED_ARR_EVENTS:
            return WebhookEvent(source, event_type, ignored_reason=f'"{event_type}" events do not change media files')
        return _parse_radarr(body, event_type) if source == 'radarr' else _parse_sonarr(body, event_type)
    if 'events' in body:
        return _parse_autopulse(body)
    return _parse_generic(body)

"""Replacement protection: keep Plex entries that Radarr/Sonarr are going to replace.

Emptying the Plex trash only removes a library entry (with its date added and
library-specific metadata) when *every* version of it is trashed; Plex marks
that with ``deletedAt`` on the item itself. An entry that still has an
available version only loses its stale versions, which is always fine.

For every fully trashed movie or episode, the Radarr/Sonarr instances mapped to
the library are asked whether a replacement is expected:

| Arr state                                   | Result                      |
|---------------------------------------------|-----------------------------|
| Has a file that Plex has not attached yet   | protect                     |
| Monitored and missing (incl. downloading)   | protect                     |
| Unmonitored and missing                     | allow                       |
| Not in any mapped instance                  | ``unmanaged_media`` policy  |
| No usable ID in Plex / ambiguous match      | protect                     |
| API error, timeout or incomplete data       | defer the whole library     |

Any protected entry defers trash emptying for the whole library (Plex empties
trash per library), while other libraries continue normally. Only read-only
API calls are made, and only for trashed entries, never for the whole library.
"""
import logging
import os
import time
from dataclasses import dataclass
from typing import Callable, NamedTuple, Optional

import requests

from arr_client import ArrClient, ArrError
from plex_client import is_fully_trashed

logger = logging.getLogger(__name__)

ARR_FOR_SECTION_TYPE = {'movie': 'radarr', 'show': 'sonarr'}
UNMANAGED_POLICIES = ('allow', 'protect')


class ProtectionConfigError(ValueError):
    """Replacement protection is configured in a way that cannot work."""


class ProtectionCheck(NamedTuple):
    """Outcome of a protection check.

    Attributes:
        safe: True if emptying the trash would not remove an entry awaiting replacement.
        reason: Why it is not safe (None when safe).
        fingerprint: Snapshot of the trashed media, used to detect changes before emptying.
    """
    safe: bool
    reason: Optional[str] = None
    fingerprint: Optional[frozenset] = None


@dataclass
class ProtectionSettings:
    """The ``arr`` section of the configuration (without instances)."""
    unmanaged_media: str = 'allow'
    max_protection_hours: Optional[float] = None
    timeout_seconds: float = 10


def trash_fingerprint(items: list) -> frozenset:
    """Identify exactly which media (and entries) are trashed."""
    return frozenset(
        [(item.get('ratingKey'), media.get('id')) for item in items
         for media in item.get('Media', []) if 'deletedAt' in media]
        + [('entry', item.get('ratingKey')) for item in items if 'deletedAt' in item]
    )


def external_ids(item: Optional[dict]) -> dict:
    """Map ``tmdb``/``imdb``/``tvdb`` to IDs from a Plex item's Guid tags (and legacy agent guids)."""
    ids = {}
    if not item:
        return ids
    for guid in [g.get('id', '') for g in item.get('Guid', [])] + [item.get('guid') or '']:
        scheme, _, value = guid.partition('://')
        scheme = {'com.plexapp.agents.imdb': 'imdb', 'com.plexapp.agents.themoviedb': 'tmdb',
                  'com.plexapp.agents.thetvdb': 'tvdb'}.get(scheme, scheme)
        value = value.split('?')[0].split('/')[0]  # legacy guids: thetvdb://121361/1/2?lang=en
        if scheme in ('tmdb', 'imdb', 'tvdb') and value:
            ids.setdefault(scheme, value)
    return ids


class _Cache(dict):
    """Per-check memo so each Arr/Plex lookup happens at most once per run."""

    def get_or(self, key, fetch: Callable):
        if key not in self:
            self[key] = fetch()
        return self[key]


class LibraryProtection:
    """Replacement protection for one Plex library."""

    def __init__(self, library_name: str, clients: list, settings: ProtectionSettings,
                 clock: Callable[[], float] = time.time):
        self.library_name = library_name
        self.clients = clients
        self.settings = settings
        self.clock = clock

    @classmethod
    def for_library(cls, config_data: dict, library: dict) -> Optional['LibraryProtection']:
        """Build protection for a configured library, or None if it lists no Arr instances.

        Raises:
            ProtectionConfigError: If an instance is unknown or its API key variable is unset.
        """
        names = library.get('arr') or []
        if not names:
            return None
        arr_config = config_data.get('arr') or {}
        settings = ProtectionSettings(
            unmanaged_media=arr_config.get('unmanaged_media', 'allow'),
            max_protection_hours=arr_config.get('max_protection_hours'),
            timeout_seconds=arr_config.get('timeout_seconds', 10),
        )
        instances = {instance['name']: instance for instance in arr_config.get('instances', [])}
        clients = []
        for name in names:
            instance = instances.get(name)
            if instance is None:
                raise ProtectionConfigError(f'Library "{library["name"]}" uses unknown Arr instance "{name}"')
            api_key = os.getenv(instance['api_key_env'])
            if not api_key:
                raise ProtectionConfigError(
                    f'Environment variable {instance["api_key_env"]} (API key for Arr instance "{name}") is not set')
            clients.append(ArrClient(name, instance['type'], instance['url'], api_key,
                                     timeout=settings.timeout_seconds))
        return cls(library['name'], clients, settings)

    # -- public API -----------------------------------------------------------

    def check(self, plex) -> ProtectionCheck:
        """Decide whether emptying the library's trash would remove an entry awaiting replacement.

        Raises:
            ProtectionConfigError: If the library type does not match the configured instances.
        """
        try:
            section = plex.get_library_section_details().get(self.library_name)
            if section is None:
                return ProtectionCheck(False, 'library not found in Plex')
            kind = ARR_FOR_SECTION_TYPE.get(section.get('type'))
            if kind is None:
                raise ProtectionConfigError(
                    f'Replacement protection supports movie and TV libraries, not "{section.get("type")}"')
            wrong = [c.name for c in self.clients if c.kind != kind]
            if wrong:
                raise ProtectionConfigError(
                    f'Library "{self.library_name}" is a {section.get("type")} library but uses '
                    f'{", ".join(wrong)}; use {kind} instances')
            items = plex.get_trashed_items(section['key'], section['type'])
            cache = _Cache()
            protected = []
            for item in items:
                if not is_fully_trashed(item):
                    continue  # only stale versions are removed; the entry stays
                if kind == 'radarr':
                    reason = self._movie_reason(item, cache)
                else:
                    reason = self._episode_reason(plex, item, cache)
                label = _label(item)
                if reason:
                    logger.info(f'[{self.library_name}] Protecting {label}: {reason}')
                    protected.append((label, reason))
                else:
                    logger.debug(f'[{self.library_name}] Not protecting {label}')
        except ProtectionConfigError:
            raise
        except (ArrError, requests.exceptions.RequestException, ValueError) as e:
            return ProtectionCheck(False, f'replacement status could not be verified ({e})')
        if protected:
            label, reason = protected[0]
            more = f' and {len(protected) - 1} more' if len(protected) > 1 else ''
            noun = 'entry' if len(protected) == 1 else 'entries'
            return ProtectionCheck(False, f'{len(protected)} {noun} awaiting replacement: {label} ({reason}){more}')
        return ProtectionCheck(True, fingerprint=trash_fingerprint(items))

    def unchanged(self, plex, fingerprint: frozenset) -> bool:
        """Final check right before emptying: Plex is idle and the trash is exactly what was validated."""
        try:
            section = plex.get_library_section_details().get(self.library_name)
            if section is None or section.get('refreshing'):
                return False
            return trash_fingerprint(plex.get_trashed_items(section['key'], section['type'])) == fingerprint
        except (requests.exceptions.RequestException, ValueError):
            return False

    # -- decisions --------------------------------------------------------------

    def _unmanaged(self, app: str) -> Optional[str]:
        if self.settings.unmanaged_media == 'protect':
            return f'not managed by any configured {app} instance (unmanaged_media: protect)'
        return None

    def _expired(self, item: dict) -> bool:
        hours = self.settings.max_protection_hours
        deleted_at = item.get('deletedAt')
        if hours is None or not isinstance(deleted_at, (int, float)):
            return False
        return (self.clock() - deleted_at) / 3600 >= hours

    def _decide(self, client, has_file: bool, monitored: bool, item: dict, in_queue: Callable[[], bool]) -> Optional[str]:
        if has_file:
            reason = f'{client.name} has a file that Plex has not attached yet'
        elif monitored:
            reason = f'monitored in {client.name} and awaiting a replacement'
        else:
            return None  # unmonitored and missing: nothing will replace it
        if self._expired(item):
            if in_queue():
                return f'{reason}, download in progress'
            logger.warning(f'[{self.library_name}] No longer protecting {_label(item)}: trashed for more than '
                           f'{self.settings.max_protection_hours} hours ({reason})')
            return None
        return reason

    def _movie_reason(self, item: dict, cache: _Cache) -> Optional[str]:
        ids = external_ids(item)
        tmdb, imdb = ids.get('tmdb'), ids.get('imdb')
        if not tmdb and not imdb:
            return 'no TMDB or IMDb ID in Plex to match it with Radarr'
        if tmdb and not tmdb.isdigit():
            return f'unusable TMDB ID "{tmdb}" in Plex'
        matches = []
        for client in self.clients:
            if tmdb:
                movies = cache.get_or(('movie', client.name, tmdb), lambda: client.get_movies_by_tmdb(int(tmdb)))
            else:
                movies = [m for m in cache.get_or(('all', client.name), client.get_all_movies)
                          if m.get('imdbId') == imdb]
            if len(movies) > 1:
                return f'matches {len(movies)} movies in {client.name}'
            matches += [(client, movie) for movie in movies]
        if not matches:
            return self._unmanaged('Radarr')
        for client, movie in matches:
            has_file = bool(movie.get('hasFile')) or (movie.get('movieFileId') or 0) > 0
            reason = self._decide(client, has_file, bool(movie.get('monitored')), item,
                                  lambda: bool(client.get_movie_queue(movie['id'])))
            if reason:
                return reason
        return None

    def _episode_reason(self, plex, item: dict, cache: _Cache) -> Optional[str]:
        show_key = item.get('grandparentRatingKey')
        show = cache.get_or(('show', show_key), lambda: plex.get_metadata(show_key)) if show_key else None
        series_tvdb = external_ids(show).get('tvdb')
        if not series_tvdb or not series_tvdb.isdigit():
            return 'no TVDB ID for the show in Plex to match it with Sonarr'
        episode_tvdb = external_ids(item).get('tvdb')
        season, number = item.get('parentIndex'), item.get('index')
        matches = []
        for client in self.clients:
            series_list = cache.get_or(('series', client.name, series_tvdb),
                                       lambda: client.get_series_by_tvdb(int(series_tvdb)))
            if len(series_list) > 1:
                return f'show matches {len(series_list)} series in {client.name}'
            for series in series_list:
                episodes = cache.get_or(('episodes', client.name, series['id']),
                                        lambda: client.get_episodes(series['id']))
                if episode_tvdb:
                    found = [e for e in episodes if str(e.get('tvdbId')) == episode_tvdb]
                else:  # no episode ID in Plex: fall back to season/episode numbers
                    found = [e for e in episodes
                             if e.get('seasonNumber') == season and e.get('episodeNumber') == number]
                if len(found) != 1:
                    return f'cannot match it to exactly one episode in {client.name} (found {len(found)})'
                matches.append((client, series, found[0]))
        if not matches:
            return self._unmanaged('Sonarr')
        for client, series, episode in matches:
            season_monitored = next((s.get('monitored', True) for s in series.get('seasons', [])
                                     if s.get('seasonNumber') == episode.get('seasonNumber')), True)
            monitored = bool(series.get('monitored')) and bool(season_monitored) and bool(episode.get('monitored'))
            has_file = bool(episode.get('hasFile')) or (episode.get('episodeFileId') or 0) > 0
            reason = self._decide(client, has_file, monitored, item,
                                  lambda: bool(client.get_episode_queue([episode['id']])))
            if reason:
                return reason
        return None


def _label(item: dict) -> str:
    if item.get('type') == 'episode' or item.get('grandparentTitle'):
        season, number = item.get('parentIndex'), item.get('index')
        code = f'S{season:02d}E{number:02d}' if isinstance(season, int) and isinstance(number, int) else ''
        return f'"{item.get("grandparentTitle")}" {code}'.strip()
    year = f' ({item.get("year")})' if item.get('year') else ''
    return f'"{item.get("title")}"{year}'

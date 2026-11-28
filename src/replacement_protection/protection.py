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

Matching uses stable IDs, never titles. Movies: TMDB ID (Radarr's own key),
else IMDb ID. Shows: TVDB ID (Sonarr's own key), else TMDB or IMDb ID, because
Plex is phasing out TheTVDB. Episodes: TVDB episode ID, else air date, else
season/episode numbers; a number-only match can protect an entry but cannot
release one in a monitored series. A "not found" only counts as unmanaged when
it is reliable (looked up by the app's own key, or every item in the instance
has the ID that was searched for); otherwise the entry is protected.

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
# Above this many fully trashed entries (e.g. after a mount outage made Plex trash a whole
# library), fetch each instance's full movie/series list once instead of one lookup per entry.
BULK_LOOKUP_THRESHOLD = 20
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

    def __init__(self, bulk: bool = False):
        super().__init__()
        self.bulk = bulk  # look entries up in full lists instead of one request each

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
            cache = _Cache(bulk=sum(1 for item in items if is_fully_trashed(item)) > BULK_LOOKUP_THRESHOLD)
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
        uncertain = False
        for client in self.clients:
            if tmdb and cache.bulk:
                all_movies = cache.get_or(('all', client.name), client.get_all_movies)
                movies = [m for m in all_movies if str(m.get('tmdbId')) == tmdb]
            elif tmdb:
                # TMDB is Radarr's own key, so an empty result reliably means "not in this instance"
                movies = cache.get_or(('movie', client.name, tmdb), lambda: client.get_movies_by_tmdb(int(tmdb)))
            else:
                all_movies = cache.get_or(('all', client.name), client.get_all_movies)
                movies = [m for m in all_movies if m.get('imdbId') == imdb]
                # Only trust "not found" if every movie in the instance has an IMDb ID
                uncertain |= not movies and not all(m.get('imdbId') for m in all_movies)
            if len(movies) > 1:
                return f'matches {len(movies)} movies in {client.name}'
            matches += [(client, movie) for movie in movies]
        if not matches:
            if uncertain:
                return 'no TMDB ID in Plex, and not every Radarr movie has an IMDb ID to confirm it is unmanaged'
            return self._unmanaged('Radarr')
        for client, movie in matches:
            has_file = bool(movie.get('hasFile')) or (movie.get('movieFileId') or 0) > 0
            reason = self._decide(client, has_file, bool(movie.get('monitored')), item,
                                  lambda: bool(client.get_movie_queue(movie['id'])))
            if reason:
                return reason
        return None

    def _find_series(self, client, show_ids: dict, cache: _Cache) -> tuple[list, bool]:
        """Find a Plex show in one Sonarr instance.

        Returns:
            The matching series, and whether an empty result reliably means the show is
            not in this instance.
        """
        tvdb = show_ids.get('tvdb')
        if tvdb and tvdb.isdigit() and cache.bulk:
            all_series = cache.get_or(('all_series', client.name), client.get_all_series)
            return [s for s in all_series if str(s.get('tvdbId')) == tvdb], True
        if tvdb and tvdb.isdigit():
            # TVDB is Sonarr's own key: an empty result is reliable
            return cache.get_or(('series', client.name, tvdb), lambda: client.get_series_by_tvdb(int(tvdb))), True
        # Plex has no TVDB ID (Plex is phasing TheTVDB out): match TMDB/IMDb IDs against all series
        all_series = cache.get_or(('all_series', client.name), client.get_all_series)
        tmdb, imdb = show_ids.get('tmdb'), show_ids.get('imdb')
        found = [s for s in all_series
                 if (tmdb and str(s.get('tmdbId')) == tmdb) or (imdb and s.get('imdbId') == imdb)]
        # "Not found" is only reliable if every series has the ID we searched with
        reliable = bool(tmdb and all(s.get('tmdbId') for s in all_series)) or \
            bool(imdb and all(s.get('imdbId') for s in all_series))
        return found, reliable

    @staticmethod
    def _find_episode(episodes: list, item: dict) -> tuple[list, bool]:
        """Find a Plex episode among a series' Sonarr episodes.

        Tries the episode's TVDB ID, then its air date, then season/episode numbers.

        Returns:
            The matching episodes, and whether the match is only by number (weak: Plex and
            Sonarr can use different episode orderings).
        """
        tvdb = external_ids(item).get('tvdb')
        if tvdb:
            return [e for e in episodes if str(e.get('tvdbId')) == tvdb], False
        season, number = item.get('parentIndex'), item.get('index')
        by_number = [e for e in episodes if e.get('seasonNumber') == season and e.get('episodeNumber') == number]
        air_date = item.get('originallyAvailableAt')
        if air_date:
            by_date = [e for e in episodes if e.get('airDate') == air_date]
            if len(by_date) > 1:  # e.g. two episodes aired on the same day
                by_date = [e for e in by_date if e in by_number]
            if by_date:
                return by_date, False
        return by_number, True

    def _episode_reason(self, plex, item: dict, cache: _Cache) -> Optional[str]:
        show_key = item.get('grandparentRatingKey')
        show = cache.get_or(('show', show_key), lambda: plex.get_metadata(show_key)) if show_key else None
        show_ids = external_ids(show)
        if not show_ids:
            return 'no TVDB, TMDB or IMDb ID for the show in Plex to match it with Sonarr'
        matches = []
        uncertain = False
        for client in self.clients:
            series_list, reliable = self._find_series(client, show_ids, cache)
            if len(series_list) > 1:
                return f'show matches {len(series_list)} series in {client.name}'
            uncertain |= not series_list and not reliable
            for series in series_list:
                episodes = cache.get_or(('episodes', client.name, series['id']),
                                        lambda: client.get_episodes(series['id']))
                found, weak = self._find_episode(episodes, item)
                if len(found) != 1:
                    return f'cannot match it to exactly one episode in {client.name} (found {len(found)})'
                matches.append((client, series, found[0], weak))
        if not matches:
            if uncertain:
                return 'show has no TVDB ID in Plex and could not be confirmed as unmanaged in Sonarr'
            return self._unmanaged('Sonarr')
        for client, series, episode, weak in matches:
            season_monitored = next((s.get('monitored', True) for s in series.get('seasons', [])
                                     if s.get('seasonNumber') == episode.get('seasonNumber')), True)
            series_monitored = bool(series.get('monitored')) and bool(season_monitored)
            monitored = series_monitored and bool(episode.get('monitored'))
            has_file = bool(episode.get('hasFile')) or (episode.get('episodeFileId') or 0) > 0
            if weak and series_monitored and not (monitored or has_file):
                # A number-only match may be a different episode; don't release a monitored
                # series' entry on episode-level details we cannot confirm.
                return (f'matched in {client.name} only by season/episode number, so it cannot be '
                        f'confirmed as unmonitored')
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

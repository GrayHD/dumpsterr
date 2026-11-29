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
Plex is phasing out TheTVDB. Episodes: TVDB episode ID, else TMDB episode ID
(once Sonarr reports them), else season/episode number confirmed by air date
(see ``_find_episode``); a number-only match can protect an entry but cannot
release one in a monitored series. A "not found" only counts as unmanaged when
it is reliable (looked up by the app's own key, or every item in the instance
has the ID that was searched for); if any instance is unsure, the entry is
protected.

Any protected entry defers trash emptying for the whole library (Plex empties
trash per library), while other libraries continue normally. Only read-only
API calls are made, and only for trashed entries, never for the whole library.
"""
import logging
import os
import time
from dataclasses import dataclass
from datetime import date
from typing import Callable, NamedTuple, Optional

import requests

from arr_client import ArrClient, ArrError
from plex_client import is_fully_trashed

logger = logging.getLogger(__name__)

ARR_FOR_SECTION_TYPE = {'movie': 'radarr', 'show': 'sonarr'}
# Above this many fully trashed entries (e.g. after a mount outage made Plex trash a whole
# library), fetch each instance's full movie/series list once instead of one lookup per entry.
BULK_LOOKUP_THRESHOLD = 20
NOT_ATTACHED = 'has a file that Plex has not attached yet'
AIR_DATE_TOLERANCE_DAYS = 1  # TMDB and TVDB often list air dates a day apart
UNMANAGED_POLICIES = ('allow', 'protect')


class ProtectionConfigError(ValueError):
    """Replacement protection is configured in a way that cannot work."""


class ProtectionCheck(NamedTuple):
    """Outcome of a protection check.

    Attributes:
        safe: True if emptying the trash would not remove an entry awaiting replacement.
        reason: Why it is not safe (None when safe).
        fingerprint: Snapshot of the trashed media, used to detect changes before emptying.
        retry: Whether re-checking soon can help (an API error, or a replacement that is
            already imported and only waits for Plex). False while entries wait for a download.
    """
    safe: bool
    reason: Optional[str] = None
    fingerprint: Optional[frozenset] = None
    retry: bool = True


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
        value = value.split('?')[0]  # legacy agent guids end in ?lang=en
        if '/' in value:
            # Legacy episode guids look like thetvdb://<show id>/<season>/<episode>: the number
            # is the show's ID, not the episode's, so it must not be used as the item's ID.
            continue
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
            imminent = any(NOT_ATTACHED in reason for _, reason in protected)
            return ProtectionCheck(False, f'{len(protected)} {noun} awaiting replacement: {label} ({reason}){more}',
                                   retry=imminent)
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
            reason = f'{client.name} {NOT_ATTACHED}'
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
                movies = [m for m in movies if str(m.get('tmdbId')) == tmdb]  # don't trust the filter blindly
            else:
                all_movies = cache.get_or(('all', client.name), client.get_all_movies)
                movies = [m for m in all_movies if m.get('imdbId') == imdb]
                # Only trust "not found" if every movie in the instance has an IMDb ID
                uncertain |= not movies and not all(m.get('imdbId') for m in all_movies)
            if len(movies) > 1:
                return f'matches {len(movies)} movies in {client.name}'
            matches += [(client, movie) for movie in movies]
        if uncertain:
            # Some instance might still have it (with no IMDb ID to find it by): never let
            # another instance's answer release the entry.
            return 'no TMDB ID in Plex, and not every Radarr movie has an IMDb ID to confirm whether it is managed'
        if not matches:
            return self._unmanaged('Radarr')
        for client, movie in matches:
            monitored = _require_monitored(client, movie, 'movie')
            has_file = bool(movie.get('hasFile')) or (movie.get('movieFileId') or 0) > 0
            reason = self._decide(client, has_file, monitored, item,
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
            found = cache.get_or(('series', client.name, tvdb), lambda: client.get_series_by_tvdb(int(tvdb)))
            return [s for s in found if str(s.get('tvdbId')) == tvdb], True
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

        1. The episode's TVDB ID (Sonarr's own key).
        2. Its TMDB ID, once Sonarr reports TMDB IDs for episodes (Plex already has them).
        3. Backup when neither is available, e.g. if Plex stops providing TVDB IDs:
           season/episode number together with the air date.
           - number and air date (within a day) agree: confident match
           - the number does not exist in Sonarr but the air date matches exactly one
             episode (the show is numbered differently): confident match
           - number and air date point at different episodes: no match (protect)
           - only the number matches: weak match

        Returns:
            The matching episodes (exactly one for a usable match), and whether the match is
            weak: it may protect an entry but cannot release one in a monitored series.
        """
        ids = external_ids(item)
        if ids.get('tvdb'):
            return [e for e in episodes if str(e.get('tvdbId')) == ids['tvdb']], False
        if ids.get('tmdb') and any(e.get('tmdbId') for e in episodes):
            by_tmdb = [e for e in episodes if str(e.get('tmdbId')) == ids['tmdb']]
            if len(by_tmdb) == 1:
                return by_tmdb, False
        season, number = item.get('parentIndex'), item.get('index')
        by_number = [e for e in episodes if e.get('seasonNumber') == season and e.get('episodeNumber') == number]
        air_date = item.get('originallyAvailableAt')
        by_date = [e for e in episodes if air_date and e.get('airDate') == air_date]
        if len(by_number) == 1:
            if by_date and by_number[0] not in by_date:
                return by_number + by_date, False  # number and date disagree: ambiguous
            if _days_apart(by_number[0].get('airDate'), air_date) <= AIR_DATE_TOLERANCE_DAYS:
                return by_number, False
            return by_number, True
        if not by_number and len(by_date) == 1:
            return by_date, False
        return by_number or by_date, True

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
        if uncertain:
            return 'show has no TVDB ID in Plex and could not be confirmed as managed or unmanaged in every Sonarr instance'
        if not matches:
            return self._unmanaged('Sonarr')
        for client, series, episode, weak in matches:
            series_monitored = _require_monitored(client, series, 'series')
            episode_monitored = _require_monitored(client, episode, 'episode')
            monitored = series_monitored and episode_monitored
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


def _require_monitored(client: ArrClient, record: dict, resource: str) -> bool:
    monitored = record.get('monitored')
    if not isinstance(monitored, bool):
        raise ArrError(f'{client.name}: {resource} has missing or invalid monitored status')
    return monitored


def _days_apart(first: Optional[str], second: Optional[str]) -> float:
    """Days between two YYYY-MM-DD dates, or infinity if either is missing or invalid."""
    try:
        return abs((date.fromisoformat(first[:10]) - date.fromisoformat(second[:10])).days)
    except (TypeError, ValueError):
        return float('inf')


def config_problems(config_data: dict) -> list[str]:
    """API key variables that are missing for Arr instances used by a library."""
    instances = {i['name']: i for i in (config_data.get('arr') or {}).get('instances', [])}
    used = {name for library in config_data.get('libraries', []) for name in library.get('arr', [])}
    return [f'environment variable {instances[name]["api_key_env"]} (API key for Arr instance "{name}") is not set'
            for name in sorted(used) if name in instances and not os.getenv(instances[name]['api_key_env'])]


def _label(item: dict) -> str:
    if item.get('type') == 'episode' or item.get('grandparentTitle'):
        season, number = item.get('parentIndex'), item.get('index')
        code = f'S{season:02d}E{number:02d}' if isinstance(season, int) and isinstance(number, int) else ''
        label = f'"{item.get("grandparentTitle")}" {code}'.strip()
    else:
        year = f' ({item.get("year")})' if item.get('year') else ''
        label = f'"{item.get("title")}"{year}'
        if edition := item.get('editionTitle'):
            label += f' [{edition}]'
    if rating_key := item.get('ratingKey'):
        label += f' (Plex ID {rating_key})'
    return label

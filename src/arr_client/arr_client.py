"""Read-only Radarr/Sonarr API client used by replacement protection.

Only GET requests are made. The API key is sent in the X-Api-Key header, never
in URLs, so it does not appear in error messages or logs.
"""
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ARR_TYPES = ('radarr', 'sonarr')


class ArrError(Exception):
    """A Radarr/Sonarr request failed or returned something unusable."""


class ArrClient:
    def __init__(self, name, kind, base_url, api_key, timeout=10, max_retries=2):
        """Initialize the client.

        Args:
            name: Instance name from the configuration (used in messages).
            kind: ``radarr`` or ``sonarr``.
            base_url: Base URL, e.g. ``http://radarr:7878``.
            api_key: API key (Settings > General in Radarr/Sonarr).
            timeout: Request timeout in seconds.
            max_retries: Retries for connection errors and 5xx responses.

        Raises:
            ValueError: If an argument is missing or invalid.
        """
        if kind not in ARR_TYPES:
            raise ValueError(f'Arr instance "{name}" has unknown type "{kind}"')
        if not base_url:
            raise ValueError(f'Arr instance "{name}" needs a url')
        if not api_key:
            raise ValueError(f'Arr instance "{name}" has no API key')
        self.name = name
        self.kind = kind
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        self.headers = {'X-Api-Key': api_key, 'Accept': 'application/json'}
        retry_strategy = Retry(
            total=max_retries,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"]
        )
        self.session = requests.Session()
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

    def _get(self, path, params=None):
        url = f'{self.base_url}/api/v3/{path}'
        try:
            response = self.session.get(url, headers=self.headers, params=params, timeout=self.timeout)
            response.raise_for_status()
            data = response.json()
        except requests.exceptions.HTTPError as e:
            raise ArrError(f'{self.name}: GET /api/v3/{path} returned HTTP {e.response.status_code}') from e
        except requests.exceptions.RequestException as e:
            raise ArrError(f'{self.name}: GET /api/v3/{path} failed ({type(e).__name__})') from e
        except ValueError as e:
            raise ArrError(f'{self.name}: GET /api/v3/{path} did not return JSON') from e
        if not isinstance(data, list):
            raise ArrError(f'{self.name}: GET /api/v3/{path} returned an unexpected response')
        return data

    # Radarr

    def get_movies_by_tmdb(self, tmdb_id):
        """Movies in this Radarr instance with the given TMDB ID (normally 0 or 1)."""
        return self._get('movie', {'tmdbId': tmdb_id})

    def get_all_movies(self):
        """Every movie in this Radarr instance (only used when Plex has no TMDB ID)."""
        return self._get('movie')

    def get_movie_queue(self, movie_id):
        """Download queue entries for one Radarr movie."""
        return self._get('queue/details', {'movieId': movie_id})

    # Sonarr

    def get_series_by_tvdb(self, tvdb_id):
        """Series in this Sonarr instance with the given TVDB ID (normally 0 or 1)."""
        return self._get('series', {'tvdbId': tvdb_id})

    def get_all_series(self):
        """Every series in this Sonarr instance (only used when Plex has no TVDB ID)."""
        return self._get('series')

    def get_episodes(self, series_id):
        """Every episode of one Sonarr series."""
        return self._get('episode', {'seriesId': series_id})

    def get_episode_queue(self, episode_ids):
        """Download queue entries for the given Sonarr episodes."""
        return self._get('queue/details', {'episodeIds': list(episode_ids)})

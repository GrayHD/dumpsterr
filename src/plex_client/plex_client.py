import json
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Plex metadata type to list for trashed items, by library section type.
# Trash is tracked on playable items (movies and episodes), never on shows or seasons.
TRASH_ITEM_TYPES = {'movie': 1, 'show': 4}
TRASH_PAGE_SIZE = 200
# emptyTrash is synchronous and can take a while on large libraries
EMPTY_TRASH_TIMEOUT = 120


def is_fully_trashed(item):
    """True if every version of a Plex item is trashed.

    Plex marks this with ``deletedAt`` on the item itself. It is exactly the case
    in which emptying the trash removes the whole library entry rather than just
    its stale versions.
    """
    media = item.get('Media', [])
    return 'deletedAt' in item or bool(media) and all('deletedAt' in m for m in media)


class PlexClient:
    def __init__(self, base_url, token, timeout=10, max_retries=3):
        """Initialize PlexClient with base URL and authentication token.
        
        Args:
            base_url: The base URL of the Plex server.
            token: The authentication token for Plex API.
            timeout: Request timeout in seconds (default: 10).
            max_retries: Maximum number of retry attempts for failed requests (default: 3).
            
        Raises:
            ValueError: If base_url or token is None or empty.
        """
        if not base_url:
            raise ValueError("base_url must be provided and non-empty")
        if not token:
            raise ValueError("token must be provided and non-empty")
            
        self.base_url = base_url
        self.token = token
        self.timeout = timeout
        self.headers = {
            'X-Plex-Token': self.token,
            'Accept': 'application/json'
        }
        
        # Configure retry strategy for transient failures
        retry_strategy = Retry(
            total=max_retries,
            backoff_factor=1,  # Wait 1s, 2s, 4s between retries
            status_forcelist=[429, 500, 502, 503, 504],  # Retry on these HTTP status codes
            # Only GET is retried. emptyTrash (PUT) is destructive: retrying it after a timeout
            # could remove items Plex trashed after Dumpsterr validated the library.
            allowed_methods=["GET"]
        )
        
        # Create session with retry adapter
        self.session = requests.Session()
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

    def _get_section_directories(self):
        """Fetch the raw library section list (``Directory`` entries) from Plex.

        Raises:
            requests.exceptions.RequestException: If the HTTP request fails.
        """
        url = f"{self.base_url}/library/sections"
        response = self.session.get(url, headers=self.headers, timeout=self.timeout)
        response.raise_for_status()
        return response.json().get('MediaContainer', {}).get('Directory', [])

    def get_library_sections(self):
        """Get all library sections from Plex server.

        Returns:
            dict: Dictionary mapping section titles to their keys.

        Raises:
            requests.exceptions.RequestException: If the HTTP request fails.
        """
        try:
            return {section['title']: section['key'] for section in self._get_section_directories()}
        except requests.exceptions.RequestException as e:
            raise requests.exceptions.RequestException(
                f"Failed to retrieve library sections: {e}"
            ) from e

    def get_library_section_details(self):
        """Get key, type, scan state and root folders for every library section.

        Returns:
            dict: Mapping of section titles to dictionaries with ``key``, ``type``
            (e.g. ``movie`` or ``show``), ``refreshing`` and ``locations`` (the
            library root folders as Plex sees them).

        Raises:
            requests.exceptions.RequestException: If the HTTP request fails.
        """
        try:
            return {
                section['title']: {
                    'key': section['key'],
                    'type': section.get('type'),
                    'refreshing': section.get('refreshing'),
                    'locations': [loc['path'] for loc in section.get('Location', []) if loc.get('path')],
                }
                for section in self._get_section_directories()
            }
        except requests.exceptions.RequestException as e:
            raise requests.exceptions.RequestException(
                f"Failed to retrieve library section details: {e}"
            ) from e

    def is_library_section_refreshing(self, section_key):
        """Check if a specific library section is currently refreshing.

        Args:
            section_key: The key identifier for the library section.

        Returns:
            bool: True if the section is refreshing, False otherwise.

        Raises:
            requests.exceptions.RequestException: If the HTTP request fails.
        """
        try:
            directories = self._get_section_directories()
            directory = next((d for d in directories if d['key'] == section_key), None)
            if directory is None:
                raise ValueError(f"Library section with key {section_key} not found")
            return directory.get('refreshing', None)
        except requests.exceptions.RequestException as e:
            raise requests.exceptions.RequestException(
                f"Failed to check if library section {section_key} is refreshing: {e}"
            ) from e


    def get_library_size(self, section_key):
        """Get the size of a specific library section.
        
        Args:
            section_key: The key identifier for the library section.
            
        Returns:
            int: Number of items in the library section.

        Raises:
            requests.exceptions.RequestException: If the HTTP request fails.
        """
        url = f"{self.base_url}/library/sections/{section_key}/all"
        # Request an empty page: Plex still reports the full count in totalSize, so the
        # whole library listing is not downloaded. Plex also warns that listings without
        # X-Plex-Container-Size will be rejected in a future release.
        params = {'X-Plex-Container-Start': 0, 'X-Plex-Container-Size': 0}
        try:
            response = self.session.get(url, headers=self.headers, params=params, timeout=self.timeout)
            response.raise_for_status()
            container = response.json().get('MediaContainer', {})
            return container.get('totalSize', container.get('size', 0))
        except requests.exceptions.RequestException as e:
            raise requests.exceptions.RequestException(
                f"Failed to retrieve library size for section {section_key}: {e}"
            ) from e

    def get_trashed_items(self, section_key, section_type, page_size=TRASH_PAGE_SIZE):
        """List the movies or episodes of a section that have media in the Plex trash.

        Each item includes its ``Media``/``Part`` elements and external ``Guid`` tags.
        A trashed media version carries ``deletedAt``; the item itself carries
        ``deletedAt`` only when all of its versions are trashed, i.e. when emptying
        the trash would remove the whole library entry.

        Args:
            section_key: The key identifier for the library section.
            section_type: The section type reported by Plex (``movie`` or ``show``).
            page_size: Number of items requested per page.

        Returns:
            list[dict]: Raw Plex metadata items.

        Raises:
            ValueError: If the section type has no trash support, or Plex returned an
                incomplete listing (callers must not treat that as an empty trash).
            requests.exceptions.RequestException: If the HTTP request fails.
        """
        item_type = TRASH_ITEM_TYPES.get(section_type)
        if item_type is None:
            raise ValueError(f"Trash listing is not supported for '{section_type}' libraries")
        url = f"{self.base_url}/library/sections/{section_key}/all"
        items = []
        total = None
        try:
            while True:
                params = {
                    'type': item_type,
                    'trash': 1,
                    'includeGuids': 1,
                    'X-Plex-Container-Start': len(items),
                    'X-Plex-Container-Size': page_size,
                }
                response = self.session.get(url, headers=self.headers, params=params, timeout=self.timeout)
                response.raise_for_status()
                container = response.json().get('MediaContainer', {})
                if 'totalSize' not in container:
                    raise ValueError(f"Plex did not report totalSize for the trash listing of section {section_key}")
                if total is not None and int(container['totalSize']) != total:
                    raise ValueError(f"Plex trash for section {section_key} changed while it was being listed")
                total = int(container['totalSize'])
                page = container.get('Metadata', [])
                items.extend(page)
                if not page or len(items) >= total:
                    break
        except requests.exceptions.RequestException as e:
            raise requests.exceptions.RequestException(
                f"Failed to list trashed items for section {section_key}: {e}"
            ) from e
        if len(items) != total:
            raise ValueError(
                f"Incomplete trash listing for section {section_key}: got {len(items)} of {total} items"
            )
        return items

    def get_metadata(self, rating_key):
        """Get one library item (e.g. the show of a trashed episode) with its external Guid tags.

        Args:
            rating_key: The item's ratingKey.

        Returns:
            dict: The metadata item, or None if Plex returned no item.

        Raises:
            requests.exceptions.RequestException: If the HTTP request fails.
        """
        url = f"{self.base_url}/library/metadata/{rating_key}"
        try:
            response = self.session.get(url, headers=self.headers, params={'includeGuids': 1}, timeout=self.timeout)
            response.raise_for_status()
            items = response.json().get('MediaContainer', {}).get('Metadata', [])
            return items[0] if items else None
        except requests.exceptions.RequestException as e:
            raise requests.exceptions.RequestException(
                f"Failed to retrieve metadata for item {rating_key}: {e}"
            ) from e

    def empty_section_trash(self, section_key):
        """Empty the trash for a specific library section.
        
        Args:
            section_key: The key identifier for the library section.
            
        Returns:
            bool: True if successful, False otherwise.
            
        Raises:
            requests.exceptions.RequestException: If the HTTP request fails.
        """
        url = f"{self.base_url}/library/sections/{section_key}/emptyTrash"
        try:
            response = self.session.put(url, headers=self.headers, timeout=max(self.timeout, EMPTY_TRASH_TIMEOUT))
            response.raise_for_status()
            return response.status_code == 200
        except requests.exceptions.RequestException as e:
            raise requests.exceptions.RequestException(
                f"Failed to empty trash for section {section_key}: {e}"
            ) from e
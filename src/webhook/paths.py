"""Translate webhook file paths to Plex paths and find the library they belong to.

Radarr, Sonarr and Plex often run in different containers that see the same
files under different paths. ``path_mappings`` rewrite a path prefix as the
sender sees it (``from``) into the prefix Plex sees (``to``).
"""
from typing import Optional


def normalize(path: str) -> str:
    """Use forward slashes and drop trailing separators so paths compare reliably."""
    return path.replace('\\', '/').rstrip('/') or '/'


def is_under(path: str, root: str) -> bool:
    """True if ``path`` is ``root`` or inside it (whole path components only)."""
    path, root = normalize(path), normalize(root)
    return path == root or path.startswith(root.rstrip('/') + '/')


def map_path(path: str, mappings: list[dict]) -> str:
    """Rewrite ``path`` using the first mapping whose ``from`` prefix contains it."""
    for mapping in mappings:
        if is_under(path, mapping['from']):
            source = normalize(mapping['from']).rstrip('/')  # '' when mapping the root '/'
            target = normalize(mapping['to']).rstrip('/')
            return (target + normalize(path)[len(source):]) or '/'
    return normalize(path)


def find_library(plex_path: str, sections: dict[str, dict]) -> Optional[str]:
    """Return the library whose Plex root folder contains ``plex_path``.

    Args:
        plex_path: A path as Plex sees it (already mapped).
        sections: Output of ``PlexClient.get_library_section_details()``.

    Returns:
        The library title, preferring the deepest matching root folder, or None.
    """
    best, best_len = None, -1
    for title, details in sections.items():
        for location in details.get('locations', []):
            if is_under(plex_path, location) and len(normalize(location)) > best_len:
                best, best_len = title, len(normalize(location))
    return best

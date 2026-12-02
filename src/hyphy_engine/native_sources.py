"""Provider metadata recognized from exact native catalog locators.

VirtualDJ owns its provider sessions, catalog navigation, and media loading.
The adapter exposes only safe metadata; it never supplies provider credentials.
"""
from dataclasses import dataclass
import re
from urllib.parse import parse_qs, urlsplit

from hyphy_engine.catalog import locator_digest, recording_digest, recording_id


@dataclass(frozen=True)
class NativeSource:
    id: str
    prefix: str
    cover_host: str
    cover_path: str

    def cover(self, value):
        if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 or ord(c) > 126 for c in value):
            return None
        try:
            url = urlsplit(value)
            if (url.scheme != 'https' or not re.fullmatch(self.cover_host, url.hostname or '')
                    or url.username or url.password or url.port not in (None, 443)
                    or url.query or url.fragment or not re.fullmatch(self.cover_path, url.path)
                    or any(part in ('.', '..') for part in url.path.split('/'))):
                return None
        except ValueError:
            return None
        return value


BEATPORT = NativeSource('beatport', 'bp', r'(?:geo-media|media)\.beatport\.com',
                        r'/image_size/\d{1,4}x\d{1,4}/[a-fA-F0-9-]+\.(?:jpg|jpeg|png|webp)')
APPLE_MUSIC = NativeSource('apple-music', 'ap', r'is[1-9][0-9]?-ssl\.mzstatic\.com',
                           r'/image/thumb/[A-Za-z0-9._/-]+/[0-9]{1,4}x[0-9]{1,4}[A-Za-z0-9_-]*\.(?:jpg|jpeg|png|webp)')
SOURCES = {source.prefix: source for source in (BEATPORT, APPLE_MUSIC)}


def catalog_reference(locator):
    match = re.fullmatch(r'netsearch://([a-z]{2})([1-9][0-9]{0,17})', locator or '')
    if match and match[1] in SOURCES:
        return SOURCES[match[1]], match[2]
    return None, None


def exact_native_catalog_reference(recording_id, reference):
    """Corroborate cached provider metadata against the opaque native recording."""
    if not isinstance(reference, dict):
        return None
    provider, track_id = reference.get('provider'), reference.get('track_id')
    source = next((item for item in SOURCES.values() if item.id == provider), None)
    if source and isinstance(track_id, str):
        locator = f'netsearch://{source.prefix}{track_id}'
        if (catalog_reference(locator) == (source, track_id)
                and recording_digest(recording_id, namespace='virtualdj') == locator_digest(locator)):
            return source.id, track_id
    return None


def native_recording_id(reference):
    """Map a supported exact provider edition to its opaque native ID."""
    if not isinstance(reference,tuple) or len(reference)!=2:
        return None
    provider, track_id = reference
    source = next((item for item in SOURCES.values() if item.id==provider),None)
    if source and isinstance(track_id,str):
        locator = f'netsearch://{source.prefix}{track_id}'
        if catalog_reference(locator) == (source,track_id):
            return recording_id('virtualdj',locator_digest(locator))
    return None


def linked_apple_recording(public_reference, source_url):
    """Accept Apple track IDs only from direct links that corroborate the public result."""
    if (not isinstance(public_reference, (tuple, list)) or len(public_reference) != 2
            or public_reference[0] != 'itunes-store' or not isinstance(source_url, str)):
        return None
    track_id = public_reference[1]
    if not isinstance(track_id, str) or not re.fullmatch(r'[1-9][0-9]{0,17}', track_id):
        return None
    try:
        url = urlsplit(source_url)
    except ValueError:
        return None
    if url.scheme != 'https' or url.netloc != 'music.apple.com':
        return None
    if re.fullmatch(r'/[a-z]{2}/album/[^/]+/[1-9][0-9]{0,17}', url.path):
        if parse_qs(url.query).get('i') == [track_id]:
            return 'apple-music', track_id
    if re.fullmatch(r'/[a-z]{2}/song/(?:[^/]+/)?' + track_id, url.path):
        return 'apple-music', track_id
    return None

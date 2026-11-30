"""Bound off-worker artist-name lookup for one explicit voice opening."""

from concurrent.futures import Future
from threading import Thread

from hyphy_engine.catalog import recording_digest
from hyphy_engine.dj_discovery import credit, normalized
from hyphy_engine.playback_requests import named_recording


LOOKUP_SECONDS = 2.4
CORRECTED_SEARCH_SECONDS = 5.5


def literal_match(track, query):
    title, artist = named_recording(query)
    titles = normalized(track.get('title'))
    artists = credit(track.get('artist'))
    if title and artist:
        return normalized(title)==titles and normalized(artist) in artists
    wanted = normalized(query)
    return wanted==titles or wanted in artists


def verified_native_match(track, artist, source, folder, namespace):
    identity = track.get('engine') or {}
    provider = (track.get('catalog') or {}).get('provider')
    exact = recording_digest(track['id'],namespace=namespace)
    if (not exact or identity.get('selection_id')!=exact or identity.get('folder_id')!=folder
            or not isinstance(provider,str) or not normalized(provider) or normalized(provider)==normalized(source)):
        return False
    return artist is None or normalized(artist) in credit(track.get('artist'))


class OpeningArtistLookup:
    def __init__(self, resolver, clock):
        self.resolver = resolver
        self.clock = clock
        self.future = None
        self.token = None
        self.deadline = 0

    def start(self, token, artist):
        if not self.resolver or self.future is not None and not self.future.done():
            return False
        self.token, self.future = token, Future()
        self.deadline = self.clock() + LOOKUP_SECONDS
        future = self.future

        def work():
            try:
                candidate = self.resolver(artist)
            except Exception:
                candidate = None  # No fallback from a provider error.
            future.set_result((self.clock(),candidate))

        Thread(target=work,name='hyphy-engine-opening-artist',daemon=True).start()
        return True

    def result(self, token, original):
        if token!=self.token or self.future is None:
            return False,None
        if not self.future.done():
            return self.clock()<self.deadline,None
        completed, candidate = self.future.result()
        name = getattr(candidate,'name',None)
        source = getattr(candidate,'source',None)
        basis = getattr(candidate,'basis',None)
        identity = getattr(candidate,'artist_id',None)
        if (completed>self.deadline or not isinstance(name,str) or not 2<=len(name)<=120 or ';' in name or not name.isprintable()
                or normalized(name)==normalized(original) or not (isinstance(source,str) and normalized(source))
                or not isinstance(identity,str) or not identity
                or basis not in ('source-alias','repeated-letter','recording-backed-repeat')):
            return False,None
        leads=getattr(candidate,'recording_leads',())
        if basis=='recording-backed-repeat' and (not isinstance(leads,tuple) or not 2<=len(leads)<=24):
            return False,None
        return False,{'artist':name,'source':source,'basis':basis,
                      **({'leads':leads} if basis=='recording-backed-repeat' else {})}

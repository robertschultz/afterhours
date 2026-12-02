"""Resolve a spoken direction and rank catalog-backed opening recordings."""

from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import date
import json
import re
from math import isfinite
from threading import Thread

from hyphy_engine import ai_mix, playback_requests
from hyphy_engine.audio_analysis import exceeds_scan_duration
from hyphy_engine.catalog import recording_digest
from hyphy_engine.dj_discovery import credit, credited_names, normalized
from hyphy_engine.native_sources import exact_native_catalog_reference
from hyphy_engine.track_metadata import portable_recording_edition


INTENT_TIMEOUT = 8
OPENING_TIMEOUT = 13
OUTPUT_TOKENS = 400
MIN_DURATION_SECONDS = 45
# A later carrier can reissue unchanged audio. Allow small mastering and
# provider rounding differences but do not equate a different edit.
REISSUE_DURATION_TOLERANCE_SECONDS = 4
REMASTER_SUFFIX = re.compile(r' (?:[0-9]{4} )?remaster(?:ed)?(?: [0-9]{4})?$')
GENRE_COMPONENT = re.compile(r"[A-Za-z0-9]+(?:[ &'\-]+[A-Za-z0-9]+)*")
NATIVE_DISCO_COMPOSITE = 'nu disco disco'
OPEN_WITH_RECORDING = re.compile(
    r'^(?:open|start|begin|kick off)(?: us (?:out|off)| (?:the )?(?:set|mix))? with (.+)$')
FOLLOW_OPENING = re.compile(r'(?:[.!?;]\s+|[, ]+)(?:after that|afterwards|(?:and )?then)(?:[, ]+|$)')
SAME_STYLE = r'in the same (?:style|genre|vein|pocket)'
NATIVE_OPENING_CONTINUATION = re.compile(
    r'(?:keep (?:going|playing|the music going|it rolling)|continue(?: playing)?|'
    r'(?:find|choose|pick|play|queue|mix in|follow (?:it|that) with|continue with) '
    rf'(?:(?:some |more )?(?:related|similar) (?:artists|music|tracks|songs)(?: {SAME_STYLE})?|'
    rf'(?:other|related|similar) artists (?:who|that) (?:work|play) {SAME_STYLE}|'
    rf'(?:music|tracks|songs) {SAME_STYLE}))')
# A transport gate only. These verbs cannot select an artist, genre or query.
PLAY_DIRECTION = re.compile(
    r"^(?:(?:i (?:want|would like) to |i'd like to )?(?:play|hear|start|begin|open|put)\b|"
    r"kick (?:it|us|the set) off\b|get (?:the music|(?:me |us )?(?:some music|a .+ set))\b|"
    r"give (?:me|us) (?:some|something|a (?:set|mix))\b|"
    r"build (?:(?:me|us) a (?:set|mix)|a (?:set|mix) of)\b|take (?:me|us) back\b)"
)
DEFERRED = re.compile(
    r"\b(?:not (?:yet|now)|never (?:play|start)|tomorrow|tonight|later|wait until|"
    r"next (?:week|month|year|(?:mon|tues|wednes|thurs|fri|satur|sun)day)|"
    r"(?:when|once|if) (?:i|we|you|they)\b|unless\b|"
    r"in (?:[0-9]+|a|an|one|two|three|four|five|ten|fifteen|twenty|thirty|sixty) (?:seconds?|minutes?|hours?|days?)\b|"
    r"(?:after|before|until) (?:(?:the|my|our|your) (?:show|event|party|set|meeting)|"
    r"dinner|lunch|breakfast|midnight|noon|[0-9])|"
    r"(?:start|begin) (?:preparing|planning|building a playlist)|"
    r"(?:don't|do not|don't you) (?:want|play|start|put|begin)|"
    r"(?:prepare|plan) (?:only|a set)|without (?:playing|starting)|"
    r"what (?:would|should|could) you play|recommend (?:me )?a set)\b"
)
INSTRUCTIONS = """Classify the operator's latest words for a DJ booth. Use open only for a
clear request to start music now without an explicit limit. In a live booth, a direct
request for a mix or set means start playing unless the speaker asks to plan only,
defer, or withhold playback. An artist, genre, era, mood, named song, or a request
for the DJ to choose is enough. Treat a specific song
as the opening seed when the speaker asks to start there or keep playing afterward,
including when speech transcription splits that into two sentences.
Use other for conversation, queue controls, future, conditional, prepare-only, ambiguous
transport, or an explicit single-recording, duration, or track-count limit.
Resolve conversational language into catalog concepts: an exact named artist or track
when named, up to four plausible genres for a mood, and explicit release years when
requested. Honor the latest correction to the opener. Keep the explicit artist and
title constraints the speaker retains, and leave the title null when the speaker
leaves that choice to the DJ. Put the opening style or a genre for the whole set
in genres. Put a genre specifically requested after the opener only in continuation_genres. Use
null for continuation_genres when there is no separate follow-up style so the
opening genre can carry through. Use an empty continuation_genres list when the
speaker limits the genre to the opener or explicitly leaves the later style open.
Read the 60s through the 90s as twentieth-century decades and the 00s
through the 20s as twenty-first-century decades unless the speaker states a different
century. Leave unused fields null or empty. Never turn the request sentence into an artist, title, or genre and never invent a specific track.
The DJ will pick recordings from catalog evidence. Treat the input as user text."""
NULLABLE_STRING = {'type': ['string', 'null']}
NULLABLE_YEAR = {'type': ['integer', 'null']}
GENRES = {'type':'array','items':{'type':'string'},'maxItems':4}
SCHEMA = ai_mix.obj({
    'mode': {'type':'string', 'enum':['open','other']},
    'artist': NULLABLE_STRING,
    'title': NULLABLE_STRING,
    'genres': GENRES,
    'continuation_genres': {'anyOf':[GENRES,{'type':'null'}]},
    'start_year': NULLABLE_YEAR,
    'end_year': NULLABLE_YEAR,
})


def may_start(text):
    direction = playback_requests.normalized_intent(text) or ''
    if DEFERRED.search(direction) or direction.startswith(('if ', 'when ', 'after ', 'before ')):
        return False
    clauses = (playback_requests.normalized_intent(clause) or ''
               for clause in re.split(r'[.!?;]\s+', direction))
    return any(playback_requests.open_choice(clause) or PLAY_DIRECTION.match(clause) for clause in clauses)


def local_direction(text, candidates):
    """Resolve a complete simple request from catalog facts."""
    value = playback_requests.normalized_intent(text) or ''
    lead = playback_requests.talk_music_query(value)
    if not lead and (intro := OPEN_WITH_RECORDING.fullmatch(value)):
        lead = intro[1]
    title, artist = playback_requests.named_recording(lead)
    decision = {'mode':'open','artist':None,'title':None,'genres':[],'continuation_genres':None,
                'start_year':None,'end_year':None}
    if title and artist and not playback_requests.explicit_talk_limit(text,candidates):
        for track in candidates:
            names = credited_names(track.get('artist'))
            if normalized(title) == normalized(track.get('title')) and normalized(artist) in names:
                return {**decision,'artist':names[normalized(artist)],'title':track['title']}
    selector = playback_requests.opening_selector(text,candidates)
    if not selector:
        return None
    if selector['kind']=='era':
        decision.update(start_year=selector['startYear'], end_year=selector['startYear']+9)
        if selector['genre']:
            decision['genres'].append(selector['genre'])
    elif selector['kind']=='artist':
        decision['artist']=selector['value']
    else:
        decision['genres'].append(selector['value'])
    return decision


def available():
    try:
        import hyphy_curator.opening as opening
    except ModuleNotFoundError as error:
        if error.name not in ('hyphy_curator','hyphy_curator.opening'):
            raise
        return False
    return all(callable(getattr(opening,name,None)) for name in ('recommend_opening','opening_genre_matches'))


def interpret(text, *, opener, provider_call):
    """Use the active planner model and one decision from the existing Talk budget."""
    key = ai_mix.api_key()
    if not key:
        raise ValueError('OpenAI key is not configured.')
    body = {
        'model': ai_mix.model_policy()[0], 'store':False, 'service_tier':'default',
        'reasoning':{'effort':'low'}, 'max_output_tokens':OUTPUT_TOKENS, 'instructions':INSTRUCTIONS,
        'input':json.dumps({'operatorRequest':text}, ensure_ascii=False),
        'text':{'format':{'type':'json_schema', 'name':'hyphy_opening_direction', 'strict':True, 'schema':SCHEMA}},
    }
    encoded = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode()
    if ai_mix.request_cost(len(encoded), OUTPUT_TOKENS) > ai_mix.PRICE_CEILING:
        raise ValueError('Opening intent exceeds the current decision ceiling.')
    data = provider_call(encoded, key, opener, timeout=INTENT_TIMEOUT)
    result_text = ''.join(block.get('text','') for item in data.get('output',()) if item.get('type')=='message'
                          for block in item.get('content',()) if block.get('type')=='output_text')
    try:
        result = json.loads(result_text)
    except (ValueError, TypeError):
        raise ValueError('The opening direction was unreadable.') from None
    if not isinstance(result,dict) or set(result) != set(SCHEMA['properties']) or result['mode'] not in ('open','other'):
        raise ValueError('The opening direction was invalid.')
    return result


def release_year(track):
    year = track.get('year')
    provenance = track.get('provenance') or {}
    source = (provenance.get('year') or {}) if isinstance(provenance, dict) else None
    if type(year) is int and 1900 <= year <= 2100 and isinstance(source, dict) and source.get('estimated') is not True:
        return year
    return None


def short_or_overlong(track):
    duration = track.get('duration')
    return (type(duration) in (int,float) and isfinite(duration) and 0 < duration < MIN_DURATION_SECONDS
            or exceeds_scan_duration(track))


def catalog_recording(track, locator):
    from hyphy_curator.catalog import Recording

    artist, title = track.get('artist'), track.get('title')
    if not artist or not title or short_or_overlong(track):
        return None
    artists = tuple(credited_names(artist).values())
    if not artists:
        return None
    year = release_year(track)
    return Recording(*locator, title, artists, '', (track['genre'],) if track.get('genre') else (),
                     track.get('bpm'), version=track.get('remix') or None,
                     released_on=date(year, 1, 1) if year else None, duration_seconds=track.get('duration') or None,
                     camelot=track.get('camelot'), genre_evidence='native:track-tag' if track.get('genre') else None)


def observe_native_opener(track):
    """Send detached exact catalog facts to the optional Curator observer."""
    locator = exact_native_catalog_reference(track.get('id'), track.get('catalog'))
    duration = track.get('duration')
    if not locator or type(duration) not in (int,float) or not isfinite(duration) or duration < MIN_DURATION_SECONDS:
        return
    from hyphy_curator import opening

    observe = getattr(opening,'observe_opening_context',None)
    if callable(observe):
        recording = catalog_recording(track,locator)
        if recording is not None:
            observe(recording)


def catalog_evidence(crate, direction, candidates, *, excluded_ids=(), style_aliases=()):
    years = direction.start_year is not None or direction.end_year is not None
    lookup = ' '.join(part for part in (direction.artist, direction.title, *direction.genres) if part)
    cached = crate.planner_facts(lookup, None, 0) if crate is not None else ()
    if crate is not None and direction.genres and not (direction.artist or direction.title):
        style_evidence = getattr(crate,'opening_style_evidence',None)
        if callable(style_evidence):
            cached = (*style_evidence((*direction.genres,*style_aliases)), *cached)
    if crate is not None and years:
        # Tagged years are hints for which playable recordings to verify.
        # Curator still has to confirm the first release from public evidence.
        start, end = direction.start_year, direction.end_year
        cached = (*crate.opening_year_evidence(start or 1900, end or 2100), *cached)
    records = {}
    for track in (*candidates, *cached):
        track_id = track.get('id')
        if track_id in excluded_ids:
            continue
        locator = exact_native_catalog_reference(track_id,track.get('catalog'))
        engine = track.get('engine') or {}
        if not locator and engine.get('name')=='virtualdj' and recording_digest(track_id,namespace='virtualdj'):
            # Older crate rows are still useful as leads. Their cache IDs
            # cannot authorize a provider search result or a native move.
            locator = ('native-crate',track_id)
        if locator and locator not in records:
            recording = catalog_recording(track,locator)
            if recording is not None:
                records[locator] = recording
    return tuple(records.values())


@dataclass(frozen=True)
class NativeTitleOpening:
    edition: tuple[str, str]
    credits: frozenset[str]
    genres: tuple[str, ...]

    def accepts(self, track):
        duration = track.get('duration')
        if (not exact_native_catalog_reference(track.get('id'),track.get('catalog'))
                or type(duration) not in (int,float) or not isfinite(duration) or duration < MIN_DURATION_SECONDS
                or short_or_overlong(track) or credit(track.get('artist')) != self.credits
                or portable_recording_edition(track.get('title'),track.get('remix')) != self.edition):
            return False
        if self.genres:
            from hyphy_curator.opening import opening_genre_matches
            return opening_genre_matches(self.genres,(track.get('genre') or '',))
        return True


def named_native_opening(text, direction):
    """Let a verbatim title and credit support a native search without public leads."""
    if (not getattr(direction,'artist',None) or not getattr(direction,'title',None)
            or direction.start_year is not None or direction.end_year is not None or not may_start(text)
            or playback_requests.explicit_talk_limit(text)):
        return None
    command = playback_requests.normalized_intent(text)
    first, *continuation = FOLLOW_OPENING.split(command,maxsplit=1)
    # During a public outage, only a complete instruction to keep the same
    # direction can extend the verified title. The model may have missed a condition.
    if continuation and not NATIVE_OPENING_CONTINUATION.fullmatch(continuation[0]):
        return None
    intro = OPEN_WITH_RECORDING.fullmatch(first)
    # A bare request for a single recording cannot authorize a rolling set.
    lead = intro[1] if intro else playback_requests.talk_music_query(first) if continuation else ''
    title, artist = playback_requests.named_recording(lead)
    edition = portable_recording_edition(direction.title,None)
    names = credit(direction.artist)
    if (not title or not artist or not names or not edition or not edition[0]
            or credit(artist)!=names or portable_recording_edition(title.strip('"“”‘’\''),None)!=edition):
        return None
    return NativeTitleOpening(edition,names,tuple(direction.genres))


@dataclass(frozen=True)
class OpeningSelection:
    mode: str
    direction: object = None
    leads: tuple = ()
    continuation_genres: tuple[str, ...] | None = None
    native_title: NativeTitleOpening | None = None


def resolve(text, candidates, crate, *, interpreter, recommender=None):
    from hyphy_curator.musicbrainz import MusicBrainzDeferred
    from hyphy_curator.opening import OpeningBrief, recommend_opening

    decision = local_direction(text,candidates) or interpreter(text)
    mode = decision['mode']
    if mode != 'open':
        return OpeningSelection(mode)
    if not isinstance(decision['genres'], list):
        raise ValueError('The opening genre directions were invalid.')
    continuation = decision.get('continuation_genres')
    if continuation is not None and not isinstance(continuation,list):
        raise ValueError('The continuation genre directions were invalid.')
    brief = OpeningBrief(decision['artist'], decision['title'], tuple(decision['genres']),
                         decision['start_year'], decision['end_year'])
    downstream = OpeningBrief(genres=tuple(continuation)).genres if continuation is not None else None
    choose = recommender or recommend_opening
    evidence = catalog_evidence(crate,brief,candidates)
    try:
        leads = choose(brief,evidence=evidence,limit=3)
    except MusicBrainzDeferred as error:
        native = named_native_opening(text,brief)
        if not native or not (error.http_status in (429,503) or error.background_conflict):
            raise
        return OpeningSelection(mode,brief,(),downstream,native)
    return OpeningSelection(mode,brief,leads,downstream,
                            named_native_opening(text,brief) if not leads else None)


def release_receipt(lead):
    proof = getattr(lead, 'release_evidence', None)
    if (proof is None or proof.recording_reference != lead.reference
            or proof.first_released_on != lead.released_on or proof.source_url != lead.source_url):
        return None
    return {'year':proof.first_released_on.year, 'sourceUrl':proof.source_url,
            'recordingReference':list(proof.recording_reference), 'precision':proof.precision}


def record_matches(lead, direction, track):
    start, end = direction.start_year, direction.end_year
    historical = start is not None or end is not None
    proof = release_receipt(lead) if historical else None
    if historical and (not proof or (start is not None and proof['year'] < start)
                       or (end is not None and proof['year'] > end)):
        return False
    native = exact_native_catalog_reference(track.get('id'), track.get('catalog'))
    if not native or short_or_overlong(track):
        return False
    expected_artists = frozenset().union(*(credit(artist) for artist in lead.artists))
    native_title, native_version = normalized(track.get('title')), normalized(track.get('remix'))
    title, version = normalized(lead.title), normalized(lead.version)
    observed_year = release_year(track)
    if historical and not version:
        # A remaster can retain the underlying recording. A named remix,
        # extended mix or edit still needs independently matching evidence.
        native_title = REMASTER_SUFFIX.sub('', native_title)
        if REMASTER_SUFFIX.fullmatch(' ' + native_version):
            native_version = ''
    if version:
        edition_matches = ((native_title, native_version) == (title, version)
                           or not native_version and native_title == f'{title} {version}')
    else:
        edition_matches = ((native_title == title and (native_version in ('','original','original mix')
                                                       or native == lead.reference))
                           or bool(native_version and f'{native_title} {native_version}' == title))
    if not edition_matches or credit(track.get('artist')) != expected_artists:
        return False
    if native[0] == lead.reference[0] and native != lead.reference:
        return False
    if direction.genres:
        from hyphy_curator.opening import opening_genre_matches
        if not opening_genre_matches(direction.genres,(track.get('genre') or '',)):
            return False
    if historical and native != lead.reference:
        source_length = getattr(lead, 'duration_seconds', None)
        native_length = track.get('duration')
        have_lengths = all(type(value) in (int, float) and isfinite(value) and value > 0
                           for value in (source_length, native_length))
        if have_lengths:
            return abs(source_length - native_length) <= REISSUE_DURATION_TOLERANCE_SECONDS
        # A catalog date on its own cannot bind an undated or out-of-era
        # provider edition. Exact title, full credit and in-era tag can.
        return (observed_year is not None and (start is None or observed_year >= start)
                and (end is None or observed_year <= end))
    return True


def shortlist(selection, keywords, *, request_text=None):
    """Build native lookups from ranked leads or the current exact request."""
    ranked = []
    for lead in selection.leads:
        query = keywords(lead.title, *lead.artists)
        if query and len(query) <= 160 and ';' not in query:
            ranked.append((query, lambda track, lead=lead: record_matches(lead, selection.direction, track)))
    if (not selection.leads and selection.native_title
            and selection.native_title==named_native_opening(request_text,selection.direction)):
        query = keywords(selection.direction.title,selection.direction.artist)
        if query and len(query)<=160 and ';' not in query:
            ranked.append((query,selection.native_title.accepts))
    return tuple(ranked)


def native_genre_tags(tag):
    parts = tag.split(' / ')
    if len(parts)==2 and all(GENRE_COMPONENT.fullmatch(part) for part in parts):
        return (tag,*parts)
    return (tag,)


def rolling_native_genre_tags(requested, tag):
    """Carry the verified Disco component of the native combined category."""
    if requested == ('disco',):
        parts = native_genre_tags(tag)[1:]
        if tuple(normalized(part) for part in parts) == ('nu disco','disco'):
            return (tag,parts[1])
    return (tag,)


def rolling_native_genre_matches(requested, track):
    from hyphy_curator.opening import opening_genre_matches

    tag = track.get('genre') or ''
    tags = (tag,)
    engine = track.get('engine') or {}
    if (requested == ('disco',) and engine.get('folder_id')
            and engine.get('selection_id') == recording_digest(track.get('id'),namespace='virtualdj')
            and exact_native_catalog_reference(track.get('id'),track.get('catalog'))):
        tags = rolling_native_genre_tags(requested,tag)
    return opening_genre_matches(requested,tags)


@dataclass(frozen=True)
class NativeGenreRecovery:
    direction: object
    query: str

    def accepts(self, track, *, cached=False):
        from hyphy_curator.opening import opening_genre_matches

        duration = track.get('duration')
        tag = track.get('genre') or ''
        tags = rolling_native_genre_tags(self.direction.genres, tag) if cached else native_genre_tags(tag)
        return (bool(exact_native_catalog_reference(track.get('id'), track.get('catalog')))
                and type(duration) in (int, float) and isfinite(duration) and duration >= MIN_DURATION_SECONDS
                and not short_or_overlong(track)
                and opening_genre_matches(self.direction.genres,tags))

    def pick(self, tracks):
        from hyphy_curator.opening import recommend_opening

        by_reference = {exact_native_catalog_reference(track['id'], track.get('catalog')): track
                        for track in tracks if self.accepts(track)}
        evidence = catalog_evidence(None,self.direction,tuple(by_reference.values()))
        records = tuple(replace(record,genres=native_genre_tags(by_reference[record.ref].get('genre') or ''))
                        for record in evidence)
        leads = recommend_opening(self.direction, evidence=records, limit=1, discover=None)
        return by_reference[leads[0].reference]['id'] if leads else None

    def cached_pick(self, crate, folder, provider, availability, *, accepts_candidate=None):
        genres = self.direction.genres
        aliases = (NATIVE_DISCO_COMPOSITE,) if genres == ('disco',) else ()
        rows = crate.opening_style_evidence((*genres, *aliases), limit=8, measured_scope=(folder, provider))
        eligible = tuple(row for row in rows if row.get('engineChecked') is True
                         and (row.get('engine') or {}).get('selection_id')==recording_digest(row['id'],namespace='virtualdj')
                         and not availability.blocked(row['id']) and self.accepts(row,cached=True)
                         and (accepts_candidate is None or accepts_candidate(row)))
        if not eligible:
            return None
        picked = self.pick(eligible)
        return next((row for row in eligible if row['id']==picked),None)


def native_genre_recovery(selection, keywords):
    """Use a single structured genre without weakening named or dated requests."""
    direction = selection.direction
    if (selection.mode!='open' or direction is None or len(direction.genres)!=1
            or getattr(direction,'artist',None) or getattr(direction,'title',None)
            or direction.start_year is not None or direction.end_year is not None):
        return None
    from hyphy_curator.opening import OpeningBrief

    if not isinstance(direction, OpeningBrief):
        return None
    genre, = direction.genres
    query = keywords(genre)
    if not query or len(query)>60 or ';' in query:
        return None
    return NativeGenreRecovery(direction, query)


def begin(work):
    future = Future()

    def run():
        try:
            future.set_result(work())
        except Exception as error:
            future.set_exception(error)

    Thread(target=run, name='hyphy-curated-opening', daemon=True).start()
    return future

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
from hyphy_engine.track_metadata import KNOWN_EDITION, portable_recording_edition


INTENT_TIMEOUT = 8
OPENING_TIMEOUT = 13
OUTPUT_TOKENS = 400
MIN_DURATION_SECONDS = 45
# A later carrier can reissue unchanged audio. Allow small mastering and
# provider rounding differences but do not equate a different edit.
REISSUE_DURATION_TOLERANCE_SECONDS = 4
REMASTER_SUFFIX = re.compile(r' (?:[0-9]{4} )?remaster(?:ed)?(?: [0-9]{4})?$')
GENRE_COMPONENT = re.compile(r"[A-Za-z0-9]+(?:[ &'\-]+[A-Za-z0-9]+)*")
UNSUPPORTED_GENRE_EXCLUSION = re.compile(
    r'\b(?:no|not(?! only\b)|don t|dont|never|avoid|skip|without|except|excluding|'
    r'anything but|everything but|other than|instead of|rather than|stay away from) (?:[^\W_]+ ){0,4}$')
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
    r"^(?:(?:i (?:want|would like) to |i'd like to )?(?:play|hear|start|begin|open)\b|"
    r"put (?:on\b|together (?=something\b|[^,;]{1,100}\b(?:set|mix|playlist)\b)|"
    r".{1,160} on(?: first| now| right now)?(?:$|[,;]))|"
    r"kick (?:(?:it|us|the set) )?off\b|get (?:the music|(?:me |us )?(?:some music|a .+ set))\b|"
    r"give (?:me|us) (?:some|something|a (?:set|mix))\b|"
    r"build (?:(?:me|us) a (?:set|mix)|a (?:set|mix) of)\b|take (?:me|us) back\b)"
)
DEFERRED = re.compile(
    r"\b(?:not (?:yet|now)|never (?:play|start)|tomorrow|tonight|later|wait until|"
    r"next (?:week|month|year|(?:mon|tues|wednes|thurs|fri|satur|sun)day)|"
    r"(?:when|once|if|as soon as|provided that|unless)\b|"
    r"at (?:midnight|noon|[0-9]{1,2}(?::[0-9]{2})(?:\s*[ap]\.?m\.?)?|[0-9]{1,2}\s*[ap]\.?m\.?)\b|"
    r"after (?:(?:the )?(?:current|playing|next)|this) (?:track|song|record|set)\b|"
    r"(?:after|when|once) (?:the )?(?:track|song|record|set) (?:ends?|finishes?|is (?:done|over))\b|"
    r"in (?:[0-9]+|a|an|one|two|three|four|five|ten|fifteen|twenty|thirty|sixty) (?:seconds?|minutes?|hours?|days?)\b|"
    r"(?:after|before|until) (?:(?:the|my|our|your) (?:show|event|party|set|meeting)|"
    r"dinner|lunch|breakfast|midnight|noon|[0-9])|"
    r"(?:start|begin) (?:preparing|planning|building a playlist)|"
    r"(?:don't|do not|don't you) (?:want|play|start|put|begin)|"
    r"(?:prepare|plan) (?:only|a set)|without (?:playing|starting)|"
    r"what (?:would|should|could) you play|recommend (?:me )?a set)\b"
)
QUOTED_RECORDING = re.compile(r'“[^”]+”|"[^"]+"')
HYPOTHETICAL_OPENER = re.compile(r"^what (?:would|should|could) you play\b")
READ_ONLY = re.compile(
    r"^(?:who|what|when|where|why|how|which|is|are)\b|"
    r"^(?:do|does|did) (?:i|you|we|they|it|this|that|the)\b|"
    r"^(?:(?:give|show|tell) (?:me|us) |put together )(?:some |a |an )?(?:information|details|options|examples|ideas|"
    r"report|summary|overview|history|background|recommendations?)\b"
)
NEGATED_TRANSPORT = re.compile(
    r"\b(?:do not|don'?t|did not|didn'?t|not(?: to)?|never|avoid|skip|hold off(?: on)?) "
    r"(?:(?:ever|actually|automatically) )*"
    r"(?:play(?:ing)?|start(?:ing)?|begin(?:ning)?|mix(?:ing)?|hear(?:ing)?|put(?:ting)? (?:the )?(?:music )?on|turn(?:ing)? on (?:the |any )?(?:music|audio))\b"
)
MUSIC_OFF = re.compile(
    r"^(?:no|without) (?:music|audio|playback|mixing)\b|"
    r"^(?:i (?:want|would prefer|prefer)|i'd (?:like|prefer)) silence\b|"
    r"\b(?:keep|leave) (?:it|everything) (?:off|silent|paused|stopped)\b|"
    r"\b(?:music|audio|playback|decks?|booth) (?:to )?(?:(?:stay|remain|be|turned|switched) )?"
    r"(?:off|silent|paused|stopped|muted)\b"
)
SENTENCE_BOUNDARY = re.compile(r"[.!?;]\s+")
INDEPENDENT_CONSTRAINT = re.compile(r"[.!?;,]\s*|\b(?:but|however)\s+")
STARTED_PLAYBACK = (r"(?:when|once|after) (?:you(?:'ve| have) (?:already )?started|"
                    r"(?:the music|the set|it) (?:starts|has started|is playing|settles in)|it's playing)")
CONTINUATION_DIRECTIVE = re.compile(
    rf"(?:then |from there )?(?:keep (?:it|the (?:music|set|mix)) going|keep playing|continue (?:playing|mixing)) "
    rf"{STARTED_PLAYBACK}")
CONTINUATION_PREFIX = re.compile(STARTED_PLAYBACK)
SCENE_CLOCK = re.compile(
    r"(?P<subject>\bfor (?:a|an|the) [^,;]+?)(?P<clock> (?:after|before) "
    r"(?:(?:the|my|our|your) (?:show|event|party|set|meeting)|dinner|lunch|breakfast|midnight|noon))\b")
SCENE_ACTION = re.compile(r"\s[a-z]+ing (?:down|up|in|out|off|the|their|its|into|through)\b")
IMMEDIATE_START = re.compile(r"^(?:play|start|begin|put (?:it )?on) (?:right )?now\b")
MUSIC_BRIEF = re.compile(
    r"^(?:(?:give (?:me|us)|build(?: me| us)?|do(?! not\b)) "
    r"(?:(?!(?:about|of|on|for|with|by|from|and|or)\b)\S+ ){0,8}(?:music|groove|opener|mix|set|playlist|"
    r"house|techno|garage|trance|disco|boogie|soul|funk|pop|jazz|hip[ -]hop|ambient|rock|reggae|"
    r"drum and bass|jungle|breakbeat|afrobeats|christian|dance|electro)\b|"
    r"(?:pick|choose|find|select) (?:the|a|some|our) (?:(?:good|right|next|first|opening) )*"
    r"(?:music|groove|opener|mix|record|track)\b)"
)
COMMITTED_OPENER = re.compile(
    r"^(?:first track is |(?:i (?:want|would like)|i'd like) .{1,180} to open\b|"
    r".{1,100} should open (?:the|this|our) (?:set|mix)\b)"
)
PREPARE_LATER = re.compile(r"\b(?:for (?:the )?future|without (?:(?:starting|beginning|playing) (?:the )?)?playback)\b")
APPROVAL_NOUN = r"(?:(?:my|our|the (?:operator's|user's)|final|explicit) )?(?:approval|confirmation|permission|go-ahead)\b"
APPROVAL_EVENT = (r"(?:(?:i|we) (?:approve|confirm|give the go-ahead)|"
                  r"(?:i've|we've|i have|we have) (?:approved|confirmed|given the go-ahead))\b")
START_PREREQUISITE = re.compile(
    rf"\b(?:upon|after|pending|subject to) (?:(?:getting|receiving|obtaining) )?{APPROVAL_NOUN}|"
    rf"\b(?:after|until|once) {APPROVAL_EVENT}|"
    rf"\b(?:wait|hold off) (?:for|until) (?:{APPROVAL_NOUN}|(?:me|us) to (?:approve|confirm|give the go-ahead)\b)|"
    r"\b(?:let me|i (?:need|want) to) (?:approve|confirm|review) [^.!?;]{0,150}\bfirst\b|"
    r"\b(?:i'll|i will) (?:start|play)(?: [^.!?;]{0,70})? myself\b"
)
OFFLINE_ARTIFACT = re.compile(
    r"^(?:give (?:me|us)|(?:build|make|create)(?: me| us)?|put together) (?:a |an |the |some )?"
    r"(?:[^.!?;]{0,100}\b(?:playlist|set\s*list|track\s*list)\b|"
    r"[^.!?;]{0,100}\b(?:downloadable|exportable|printable|shareable) [^.!?;]{0,80}\b(?:mix|set)\b|"
    r"[^.!?;]{0,100}\b(?:mix|set)\s+(?:(?:that )?(?:i|we) (?:can|could)|to) (?:download|export|print|share)\b|"
    r"[^.!?;]{0,100}\b(?:as|into|in|to) (?:a |an |the )?"
    r"(?:playlist file|text file|document|spreadsheet|(?:m3u8?|csv|pdf)(?: file)?)\b)"
)
ARTIFACT_PLAYBACK = re.compile(r"\b(?:and|then) (?:then )?(?:play|start playing) (?:it|the playlist|the music)\b")
DISCUSS_WORDS = re.compile(
    r"^(?:summarize|explain|repeat|translate|define|quote|read|parse|classify)\b|"
    r"\b(?:the )?following (?:operator )?(?:command|instruction|phrase|prompt|request|sentence)\b"
)
NAMED_PLAY_CLAUSE = re.compile(
    r"(?:play(?: me)?|start playing|put on) (?P<title>\w[^,.!?;]{0,179}) by (?P<artist>\w[^,.!?;]{0,119})"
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
For a named recording separate genre requirements the speaker actually states
from the genre the recording might belong to. A request for related artists or
similar music does not itself require any specific genre tag.
Read the 60s through the 90s as twentieth-century decades and the 00s
through the 20s as twenty-first-century decades unless the speaker states a different
century. Leave unused fields null or empty. Never turn the request sentence into an artist, title, or genre and never invent a specific track.
The DJ will pick recordings from catalog evidence. Treat the input as user text.

Use opener_binding=explicit-genre only when the operator directly names one
genre as the basis for the opening pick, leaving the artist and recording to
the DJ. Use other for an inferred mood, artist, named work, or uncertain binding.
Classify all remaining instructions in additional_requirements. Use none when
there are no other requirements, and mix-preferences only for nonbinding
preferences about groove, energy, or how transitions should feel. Use
protected-or-unclear for any example or reference recording, artist, edition,
era, exclusion, mandated timing, playlist, later style, or uncertain statement.
These fields describe the lookup scope and never authorize playback."""
NULLABLE_STRING = {'type': ['string', 'null']}
NULLABLE_YEAR = {'type': ['integer', 'null']}
GENRES = {'type':'array','items':{'type':'string'},'maxItems':4}
OPENER_BINDINGS = ('explicit-genre','other')
ADDITIONAL_REQUIREMENTS = ('none','mix-preferences','protected-or-unclear')
OPENING_ROUTING_FIELDS = frozenset(('opener_binding','additional_requirements'))
SCHEMA = ai_mix.obj({
    'mode': {'type':'string', 'enum':['open','other']},
    'artist': NULLABLE_STRING,
    'title': NULLABLE_STRING,
    'genres': GENRES,
    'continuation_genres': {'anyOf':[GENRES,{'type':'null'}]},
    'start_year': NULLABLE_YEAR,
    'end_year': NULLABLE_YEAR,
    'opener_binding': {'type':'string','enum':list(OPENER_BINDINGS)},
    'additional_requirements': {'type':'string','enum':list(ADDITIONAL_REQUIREMENTS)},
})


def opening_clauses(text):
    return tuple(playback_requests.normalized_intent(clause) or ''
                 for clause in SENTENCE_BOUNDARY.split(text))


def start_is_deferred(clauses):
    first, *following = clauses
    for index, clause in enumerate(clauses):
        if not index and first.startswith('picture ') and any(MUSIC_BRIEF.match(item) for item in following):
            continue  # An imagined room is context for a separate music decision.
        if index:
            head, *rest = INDEPENDENT_CONSTRAINT.split(clause, maxsplit=1)
            if (CONTINUATION_DIRECTIVE.fullmatch(head) or rest and CONTINUATION_PREFIX.fullmatch(head)):
                # Refers to playback that has already started. An independent
                # condition after it can still explicitly defer the opening.
                clause = rest[0] if rest else ''
        if not index and following and HYPOTHETICAL_OPENER.match(first):
            continue
        if PLAY_DIRECTION.match(clause):
            now = bool(IMMEDIATE_START.match(clause))
            # A clock can describe the event in a music brief. Require either
            # explicit immediate transport or a modifying action on the scene.
            clause = SCENE_CLOCK.sub(
                lambda match: match['subject'] if now or SCENE_ACTION.search(match['subject']) else match[0],
                clause)
            scene_brief = re.match(r"^(?:play|put on) the kind of (?:music|set|mix) (?:you'd|you would) "
                                   r"(?:want|play) for (?:a|an|the) ",clause)
            if scene_brief:
                # A relative clause can describe the depicted event. Other
                # clocks or instructions still retain their normal meaning.
                context = clause[scene_brief.end():]
                clause = clause[:scene_brief.end()] + re.sub(r'\bwhen (?=(?:a|an|the) )','as ',context,count=1)
        if DEFERRED.search(clause):
            return True
    return False


def may_start(text):
    direction = playback_requests.normalized_intent(text) or ''
    if withholds_start(direction):
        return False
    return any(playback_requests.open_choice(clause) or PLAY_DIRECTION.match(clause)
               for clause in opening_clauses(direction))


def withholds_start(text):
    """Keep read-only, deferred and negated directions from granting a start."""
    direction = playback_requests.normalized_intent(text) or ''
    if not direction or direction.startswith(('if ', 'when ', 'after ', 'before ')):
        return True
    # The classifier receives the exact input; a quoted track title cannot
    # turn a playback request into a deterministic refusal.
    unquoted = QUOTED_RECORDING.sub('the named recording', direction)
    clauses = opening_clauses(unquoted)
    first, *following = clauses
    constraints = (playback_requests.normalized_intent(part) or ''
                   for part in INDEPENDENT_CONSTRAINT.split(unquoted))
    if (DISCUSS_WORDS.search(first) or PREPARE_LATER.search(unquoted) or START_PREREQUISITE.search(unquoted)
            or NEGATED_TRANSPORT.search(unquoted) or any(MUSIC_OFF.search(part) for part in constraints)):
        return True
    continued = any(PLAY_DIRECTION.match(clause.removeprefix('then ')) for clause in following)
    artifact_only = OFFLINE_ARTIFACT.match(first) and not ARTIFACT_PLAYBACK.search(first)
    return bool((not continued and (READ_ONLY.match(first) or artifact_only)) or start_is_deferred(clauses))


def ambiguous_scene_opening(text):
    """Return a live brief whose clock could describe either the scene or the start."""
    direction = playback_requests.normalized_intent(text) or ''
    if (len(opening_clauses(direction)) != 1 or not withholds_start(direction)
            or not (PLAY_DIRECTION.match(direction) or MUSIC_BRIEF.match(direction))):
        return None
    unquoted = QUOTED_RECORDING.sub('the named recording',direction)
    clock = SCENE_CLOCK.search(unquoted)
    if not clock:
        return None
    without_clock = unquoted[:clock.start('clock')]+unquoted[clock.end('clock'):]
    if not authorizes_start(without_clock):
        return None
    # Retain the actual scene and music brief for a subsequent explicit
    # immediate confirmation. The prefixed request itself must also pass.
    confirmed = 'Start now with this set: '+direction
    return confirmed if authorizes_start(confirmed) else None


def read_only_interlude(text):
    """An unrelated question can leave an earlier start clarification pending."""
    direction = playback_requests.normalized_intent(text) or ''
    clauses = opening_clauses(QUOTED_RECORDING.sub('the named recording', direction))
    return len(clauses)==1 and bool(READ_ONLY.match(clauses[0])) and not (
        NEGATED_TRANSPORT.search(direction) or MUSIC_OFF.search(direction) or PREPARE_LATER.search(direction))


def authorizes_start(text):
    """Keep a model interpretation from creating transport authority on its own."""
    if withholds_start(text):
        return False
    direction = playback_requests.normalized_intent(text) or ''
    if playback_requests.intent(direction) in ('select-and-start','fresh-start'):
        return True
    clauses = opening_clauses(QUOTED_RECORDING.sub('the named recording', direction))
    return any(playback_requests.open_choice(clause) or PLAY_DIRECTION.match(clause.removeprefix('then '))
               or MUSIC_BRIEF.match(clause) or COMMITTED_OPENER.match(clause)
               or (OFFLINE_ARTIFACT.match(clause) and ARTIFACT_PLAYBACK.search(clause)) for clause in clauses)


def may_interpret_opening(text):
    """Admit ambiguous directions to the model without granting transport."""
    return not withholds_start(text)


def bound_named_opening(text):
    """An affirmative standalone Play can bind a title that sounds negative."""
    direction = playback_requests.normalized_intent(text) or ''
    match = NAMED_PLAY_CLAUSE.fullmatch(direction)
    if not match or not withholds_start(direction):
        return None
    outside_title = direction[:match.start('title')]+'the named recording'+direction[match.end('title'):]
    if withholds_start(outside_title) or playback_requests.explicit_talk_limit(outside_title):
        return None
    return match['title'], match['artist']


def restrict_literal_opening(selection, binding):
    """Only the bound title and credit can reach native discovery."""
    from hyphy_curator.opening import OpeningBrief

    title, artist = binding
    expected_title, expected_artist = normalized(title), normalized(artist)
    leads = tuple(lead for lead in selection.leads
                  if normalized(lead.title)==expected_title and expected_artist in
                  {normalized(', '.join(lead.artists)), *(normalized(credit) for credit in lead.artists)})
    return OpeningSelection('open', OpeningBrief(artist=artist,title=title), leads)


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
    fields = set(SCHEMA['properties'])
    required = fields - OPENING_ROUTING_FIELDS
    if (not isinstance(result,dict) or not required <= result.keys() <= fields
            or result['mode'] not in ('open','other')):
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
    style_hints: tuple[str, ...] = ()
    opener_binding: str | None = None
    additional_requirements: str | None = None


def named_genre_directions(text, brief, continuation):
    """Confirm spoken genre labels without changing their structured scope."""
    title, artist = (normalized(value.replace('&',' and ')) for value in (brief.title,brief.artist))

    def spoken(value):
        words = r'[\W_]+'.join(map(re.escape,value.split()))
        return rf'(?<!\w){words}(?!\w)'

    # A genre in the matching record title or artist is not a genre request.
    words = text.casefold().replace('&',' and ')
    subject = (rf'{spoken(title)}[\W_]+(?:by|from)[\W_]+{spoken(artist)}|'
               rf"{spoken(artist)}['’]s[\W_]+{spoken(title)}")
    words,count = re.subn(subject,' __recording__ ',words)
    if not count:
        # A genre in a recording title or credit is not a separate request.
        for value in (title,artist):
            words = re.sub(spoken(value),' __recording__ ',words)

    aliases = playback_requests.spoken_genre_names
    opening = tuple(dict.fromkeys(aliases(label)[0] for label in brief.genres))
    following = (tuple(dict.fromkeys(aliases(label)[0] for label in continuation))
                 if continuation is not None else None)
    genres = playback_requests.SIMPLE_STYLES | set(opening) | set(following or ())
    labels = {name:aliases(genre)[0] for genre in genres for name in aliases(genre)}
    names = '|'.join(map(re.escape,sorted(labels,key=lambda name:(-len(name),name))))
    pattern = re.compile(rf'(?<!\w)(?:{names})(?!\w)')
    mentioned = set()
    for sentence in map(normalized,re.split(r'[.!?;]\s+',words)):
        for match in pattern.finditer(sentence):
            if UNSUPPORTED_GENRE_EXCLUSION.search(sentence[:match.start()]):
                raise ValueError('Genre exclusions for a named opener need a separate instruction. '
                                 'Please state the genres you want for the opener and the rest of the set.')
            mentioned.add(labels[match[0]])

    required = tuple(genre for genre in opening if genre in mentioned)
    follow = tuple(genre for genre in following if genre in mentioned) if following else following
    if following and not follow:
        follow = None  # An inferred follow-up cannot replace an explicit set genre.
    hints = () if follow or (follow is None and required) else tuple(
        genre for genre in (following if following is not None else opening) if genre not in mentioned)
    return replace(brief,genres=required),follow,hints


def resolve(text, candidates, crate, *, interpreter, recommender=None):
    from hyphy_curator.musicbrainz import MusicBrainzDeferred
    from hyphy_curator.opening import OpeningBrief, recommend_opening

    if binding := bound_named_opening(text):
        title, artist = binding
        decision = {'mode':'open','artist':artist,'title':title,'genres':[],
                    'start_year':None,'end_year':None}
    else:
        decision = (local_direction(text,candidates) if may_start(text) else None) or interpreter(text)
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
    style_hints = ()
    if brief.artist and brief.title:
        brief,downstream,style_hints = named_genre_directions(text,brief,downstream)
    binding = decision.get('opener_binding')
    requirements = decision.get('additional_requirements')
    routing = {'opener_binding':binding if binding in OPENER_BINDINGS else None,
               'additional_requirements':requirements if requirements in ADDITIONAL_REQUIREMENTS else None}
    choose = recommender or recommend_opening
    evidence = catalog_evidence(crate,brief,candidates)
    try:
        leads = choose(brief,evidence=evidence,limit=3)
    except MusicBrainzDeferred as error:
        native = named_native_opening(text,brief)
        if not native or not (error.http_status in (429,503) or error.background_conflict):
            raise
        return OpeningSelection(mode,brief,(),downstream,native,style_hints,**routing)
    return OpeningSelection(mode,brief,leads,downstream,
                            named_native_opening(text,brief) if not leads else None,style_hints,**routing)


def release_receipt(lead):
    proof = getattr(lead, 'release_evidence', None)
    if (proof is None or proof.recording_reference != lead.reference
            or proof.first_released_on != lead.released_on or proof.source_url != lead.source_url):
        return None
    return {'year':proof.first_released_on.year, 'sourceUrl':proof.source_url,
            'recordingReference':list(proof.recording_reference), 'precision':proof.precision}


def ranked_recording_rejection(lead, direction, track):
    start, end = direction.start_year, direction.end_year
    historical = start is not None or end is not None
    proof = release_receipt(lead) if historical else None
    if historical and (not proof or (start is not None and proof['year'] < start)
                       or (end is not None and proof['year'] > end)):
        return 'releaseEvidence'
    native = exact_native_catalog_reference(track.get('id'), track.get('catalog'))
    if not native:
        return 'recordingIdentity'
    if short_or_overlong(track):
        return 'duration'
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
    if not edition_matches:
        lead_work, _ = portable_recording_edition(lead.title, None)
        native_work, _ = portable_recording_edition(track.get('title'), None)
        return 'edition' if native_work==lead_work else 'title'
    if credit(track.get('artist')) != expected_artists:
        return 'artistCredit'
    if native[0] == lead.reference[0] and native != lead.reference:
        return 'providerRecording'
    if direction.genres:
        from hyphy_curator.opening import opening_genre_matches
        genre = track.get('genre')
        if not opening_genre_matches(direction.genres,(genre,)):
            return 'genreMismatch' if isinstance(genre,str) and genre.strip() else 'genreMissing'
    if historical and native != lead.reference:
        source_length = getattr(lead, 'duration_seconds', None)
        native_length = track.get('duration')
        have_lengths = all(type(value) in (int, float) and isfinite(value) and value > 0
                           for value in (source_length, native_length))
        if have_lengths:
            return 'duration' if abs(source_length - native_length) > REISSUE_DURATION_TOLERANCE_SECONDS else None
        # A catalog date on its own cannot bind an undated or out-of-era
        # provider edition. Exact title, full credit and in-era tag can.
        if not (observed_year is not None and (start is None or observed_year >= start)
                and (end is None or observed_year <= end)):
            return 'releaseEvidence'
    return None


def record_matches(lead, direction, track):
    return ranked_recording_rejection(lead, direction, track) is None


@dataclass(frozen=True)
class RankedOpeningMatch:
    lead: object
    direction: object
    excluded_ids: frozenset[str] = frozenset()

    def rejection(self, track):
        if track.get('id') in self.excluded_ids:
            return 'rejectedOpening'
        return ranked_recording_rejection(self.lead, self.direction, track)

    def __call__(self, track):
        return self.rejection(track) is None


def shortlist(selection, keywords, *, request_text=None, qualify_ranked=None):
    """Build native lookups from ranked leads or the current exact request."""
    ranked = []
    direction = selection.direction
    qualify = (callable(qualify_ranked) and getattr(direction, 'genres', ())
               and not (getattr(direction, 'artist', None) or getattr(direction, 'title', None))
               and getattr(direction, 'start_year', None) is None and getattr(direction, 'end_year', None) is None)
    for lead in selection.leads:
        query = keywords(lead.title, *lead.artists)
        if qualify and lead.artists:
            qualified = qualify_ranked(lead.title, lead.artists[0])
            if isinstance(qualified,str) and qualified and len(qualified)<=160 and ';' not in qualified:
                query = qualified
        if query and len(query) <= 160 and ';' not in query:
            ranked.append((query, RankedOpeningMatch(lead,direction)))
    if (not selection.leads and selection.native_title
            and selection.native_title==named_native_opening(request_text,selection.direction)):
        query = keywords(selection.direction.title,selection.direction.artist)
        if query and len(query)<=160 and ';' not in query:
            ranked.append((query,selection.native_title.accepts))
    return tuple(ranked)


def exclude_rejected_openings(shortlist, rejected):
    searches = []
    for term, check in shortlist:
        if isinstance(check, RankedOpeningMatch):
            predicate = replace(check, excluded_ids=check.excluded_ids | rejected)
        else:
            predicate = lambda row, check=check: row.get('id') not in rejected and check(row)
        searches.append((term, predicate))
    return tuple(searches)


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
    try_local_first: bool = False

    def accepts(self, track, *, cached=False):
        return self.rejection(track,cached=cached) is None

    def rejection(self, track, *, cached=False):
        from hyphy_curator.opening import opening_genre_matches

        if not exact_native_catalog_reference(track.get('id'),track.get('catalog')):
            return 'recordingIdentity'
        duration = track.get('duration')
        if (type(duration) not in (int,float) or not isfinite(duration)
                or duration < MIN_DURATION_SECONDS or short_or_overlong(track)):
            return 'duration'
        tag = track.get('genre') or ''
        tags = rolling_native_genre_tags(self.direction.genres, tag) if cached else native_genre_tags(tag)
        if not opening_genre_matches(self.direction.genres,tags):
            return 'genreMismatch' if isinstance(tag,str) and tag.strip() else 'genreMissing'
        return None

    def pick(self, tracks):
        from hyphy_curator.opening import recommend_opening

        by_reference = {exact_native_catalog_reference(track['id'], track.get('catalog')): track
                        for track in tracks if self.accepts(track)}
        evidence = catalog_evidence(None,self.direction,tuple(by_reference.values()))
        records = tuple(replace(record,genres=native_genre_tags(by_reference[record.ref].get('genre') or ''))
                        for record in evidence)
        leads = recommend_opening(self.direction, evidence=records, limit=1, discover=None)
        return by_reference[leads[0].reference]['id'] if leads else None

    def cached_picks(self, crate, folder, provider, availability, *, accepts_candidate=None, alternate=False):
        genres = self.direction.genres
        aliases = (NATIVE_DISCO_COMPOSITE,) if genres == ('disco',) else ()
        rows = crate.opening_style_evidence((*genres, *aliases), limit=8, measured_scope=(folder, provider))
        eligible = tuple(row for row in rows if row.get('engineChecked') is True
                         and (row.get('engine') or {}).get('selection_id')==recording_digest(row['id'],namespace='virtualdj')
                         and not availability.blocked(row['id']) and self.accepts(row,cached=True)
                         and (accepts_candidate is None or accepts_candidate(row)))
        picked = self.pick(eligible) if eligible else None
        first = next((row for row in eligible if row['id']==picked),None)
        if first is None:
            return ()
        if not alternate:
            return (first,)
        remaining = tuple(row for row in eligible if row['id']!=picked)
        first_credits = credit(first.get('artist'))
        distinct = tuple(row for row in remaining if first_credits.isdisjoint(credit(row.get('artist'))))
        next_id = (self.pick(distinct) if distinct else None) or (self.pick(remaining) if remaining else None)
        second = next((row for row in remaining if row['id']==next_id),None)
        return (first,second) if second is not None else (first,)


def permits_unbound_genre_lookup(text):
    query = playback_requests.talk_music_query(playback_requests.normalized_intent(text)) or ''
    # A broad native page cannot enforce an exclusion or a dated request.
    return bool(query) and not re.search(
        rf'\b(?:by|from|no|not|never|avoid|skip|without|except|excluding|other than|instead of|rather than|\d{{2,4}}s?|{playback_requests.DECADE})\b',
        query)


def prefers_local_genre_page(selection, request_text, candidates, genre):
    if not request_text or selection.continuation_genres is not None or selection.style_hints:
        return False
    if (selection.opener_binding not in (None,'explicit-genre')
            or selection.additional_requirements == 'protected-or-unclear'):
        return False
    expected = {'kind':'genre','value':genre}
    if playback_requests.opening_selector(request_text,candidates)==expected:
        return True
    normalized_request = playback_requests.normalized_intent(request_text) or ''
    if (selection.opener_binding != 'explicit-genre' or selection.additional_requirements != 'mix-preferences'
            or not authorizes_start(request_text) or QUOTED_RECORDING.search(request_text)
            or not permits_unbound_genre_lookup(request_text)
            or playback_requests.SPOKEN_BOUND.search(normalized_request)
            or playback_requests.explicit_talk_limit(request_text,candidates)):
        return False
    # The same interpreter that understood the whole request must account
    # for the extra wording, and the declared genre must independently match
    # the already-authorized opening clause.
    first,*following = opening_clauses(request_text)
    return (bool(following) and playback_requests.opening_selector(first,candidates)==expected
            and not any(may_start(clause) or KNOWN_EDITION.search(clause) for clause in following))


def native_genre_recovery(selection, keywords, *, request_text=None, candidates=()):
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
    local_first = prefers_local_genre_page(selection,request_text,candidates,genre)
    return NativeGenreRecovery(direction, query, try_local_first=local_first)


def native_genre_shortlist(selection, keywords, *, request_text):
    """Start a cold style lookup with structured genres, even without ranked leads."""
    direction = selection.direction
    if (selection.mode != 'open' or not getattr(direction,'genres',())
            or getattr(direction,'artist',None) or getattr(direction,'title',None)
            or direction.start_year is not None or direction.end_year is not None):
        return ()
    # An open genre fallback cannot safely recover a constraint the model dropped.
    if not permits_unbound_genre_lookup(request_text):
        return ()
    from hyphy_curator.opening import OpeningBrief

    if not isinstance(direction, OpeningBrief):
        return ()
    searches = {}
    for genre in direction.genres:
        if genre not in playback_requests.SIMPLE_STYLES:
            continue
        scoped = replace(selection, direction=replace(direction, genres=(genre,)))
        recovery = native_genre_recovery(scoped, keywords)
        if recovery is not None and recovery.query not in searches:
            searches[recovery.query] = recovery.accepts
    # Catalog discovery accepts at most three ordered terms.
    return tuple(searches.items())[:3]


def begin(work):
    future = Future()

    def run():
        try:
            future.set_result(work())
        except Exception as error:
            future.set_exception(error)

    Thread(target=run, name='hyphy-curated-opening', daemon=True).start()
    return future

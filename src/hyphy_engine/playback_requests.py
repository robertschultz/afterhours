"""Explicit operator playback intent; model prose never grants transport."""
import re
from difflib import SequenceMatcher

from hyphy_engine.catalog import recording_digest
from hyphy_engine.dj_discovery import HOUSE_STYLES, credit, normalized
from hyphy_engine.genre_trajectory import MAX_ENTRIES, genre_label


NAMED_PLAY = re.compile(r'^(?:play|start playing|start (?:a |the )?(?:new )?(?:dj )?(?:session|set|mix) (?:based on|inspired by|with|of|around|featuring))\s+(\S.*)$')
OPEN_CHOICE = re.compile(
    r'(?:surprise me|you (?:pick|choose)(?: the music| what to play)?|'
    r'(?:pick|choose) something(?: else| different)?(?: for me)?|'
    r'(?:play(?: me)?|put on|start playing) (?:something (?:else|different|new)|anything|whatever)'
    r'(?: you (?:like|recommend|think fits))?)'
)


class FreshSetBlocked(ValueError):
    """Native state could not safely permit a new set."""
# Detect only clear limits this automatic Talk entry point cannot enforce.
SMALL_NUMBERS = (
    'zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine',
    'ten', 'eleven', 'twelve', 'thirteen', 'fourteen', 'fifteen', 'sixteen', 'seventeen', 'eighteen', 'nineteen',
)
TENS = ('twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety')
NUMBER_VALUES = {**{name: value for value, name in enumerate(SMALL_NUMBERS)},
                 **{name: 10 * value for value, name in enumerate(TENS, 2)}}
UNITS = '|'.join(SMALL_NUMBERS[1:10])
WORD_NUMBER = (
    rf"{'|'.join(SMALL_NUMBERS)}|(?:{'|'.join(TENS)})(?:[- ](?:{UNITS}))?"
)
COUNT_NUMBER = rf"(?:{WORD_NUMBER}|\d+)"
DURATION = rf"(?:(?:half )?an?|{COUNT_NUMBER}) (?:seconds?|minutes?|hours?)(?: and a half)?"
TRACK_KIND = r"(?:songs?|tracks?|recordings?|picks?)"
TRACK_COUNT = (
    rf"{COUNT_NUMBER} "
    r"(?:more )?(?:(?!(?:seconds?|minutes?|hours?|per)\b)[\w'-]+ ){0,3}"
    rf"{TRACK_KIND}(?![\w -]*\bevery\b)"
)
SPOKEN_BOUND = re.compile(
    r"\b(?:and then stop|then stop|"
    r"(?:keep it to|stick to|only play|play only)(?! (?:songs?|tracks?|recordings?) (?:first )?released\b)|"
    r"only$|exclusively$|"
    r"(?:play|start) (?:the |this |whole |full )?album|the (?:whole|entire) album|album$|"
    r"from start to finish|front to back|until (?:noon|midnight|\d)|"
    rf"{TRACK_COUNT}|"
    rf"(?:for |don't exceed |no more than |capped at ){DURATION}(?!\s+(?:per|each)\b)|"
    rf"{COUNT_NUMBER}[- ]{TRACK_KIND}[- ](?:set|mix|session|queue)|"
    r"\d+[- ](?:seconds?|minutes?|hours?) (?:set|mix))\b"
)
BARE_DURATION = re.compile(rf"(?:play(?: me)?|start playing|put on) (?:for )?{DURATION}")
TALK_LIMIT_COMMAND = re.compile(
    r"^(?:(?:i (?:only )?want|i'd like) to )?(?:(?:only|just) )?"
    r"(?:play|start|put|hear|keep|stick|open|begin|kick off)\b"
)
OPENING_COUNT = re.compile(
    rf"\b(?:(?:opening|first|initial)|(?:open|start|begin|kick off)(?: the set)? with) "
    rf"(?:{COUNT_NUMBER}(?: [\w'-]+){{0,6}} {TRACK_KIND}\b|{COUNT_NUMBER}(?=[,.;!?]|$))"
)
PLAY_PREFACE = re.compile(
    rf"(?:play(?: me)?(?: (?:a set|the set|{DURATION}|a (?:{WORD_NUMBER})-(?:minute|hour) set))?|"
    r"start (?:a|the) set)[,.;] "
)
PHASE_LINK = re.compile(r"[,.;]? (?:and )?(?:then|after that,?|(?P<followed_by>followed by)) ")
GENRE_WORDS = r"[\w&'-]+(?: [\w&'-]+)*?"
OPEN_WITH = r"(?:open|start|begin|kick off)(?: the set)? with"
DECLARED_COUNT = rf"(?P<count>{COUNT_NUMBER})"
FIRST_COUNT = rf"(?:the )?(?:opening|first|initial) {DECLARED_COUNT} {TRACK_KIND}"
OPENING_GENRES = (
    re.compile(rf"{OPEN_WITH} {DECLARED_COUNT} (?P<genres>{GENRE_WORDS}) {TRACK_KIND}"),
    re.compile(rf"{OPEN_WITH} {DECLARED_COUNT} {TRACK_KIND} split between (?P<genres>{GENRE_WORDS})"),
    re.compile(rf"split {FIRST_COUNT} between (?P<genres>{GENRE_WORDS})(?: when available)?"),
    re.compile(rf"use {FIRST_COUNT} for (?P<genres>{GENRE_WORDS})"),
    re.compile(rf"for {FIRST_COUNT},? (?:choose|pick|play) (?P<genres>{GENRE_WORDS})"),
)
OPENING_RATIO = re.compile(
    rf"for {FIRST_COUNT},? (?:choose|pick|play) (?:about |roughly )?"
    rf"(?P<left_count>{COUNT_NUMBER}) (?P<left>{GENRE_WORDS}) {TRACK_KIND} for every "
    rf"(?P<right_count>{COUNT_NUMBER}) (?P<right>{GENRE_WORDS}) {TRACK_KIND}"
)
MOVE_INTO = r"(?:bridge|blend|move|shift|transition|segue|ease|head|switch|take (?:me|us))"
DESTINATION = re.compile(
    rf"(?:{MOVE_INTO}(?: gradually| slowly)? (?:into|to|towards?)|"
    rf"continue with|follow (?:it|that) up with|play) (?P<target>{GENRE_WORDS})"
)
BRIDGE = re.compile(
    rf"(?:bridge through|blend through|use|play|add) {DECLARED_COUNT} (?P<genres>{GENRE_WORDS}) {TRACK_KIND} "
    rf"(?:to {MOVE_INTO} |before (?:moving|transitioning|blending|shifting) )?"
    rf"(?:into|to|towards?) (?P<target>{GENRE_WORDS})"
)
# Only known genre names may qualify a counted opening for the scope exception.
# Imported labels remain searchable but cannot extend this vocabulary.
OPENING_STYLES = frozenset((
    *HOUSE_STYLES, 'soulful house', 'disco house', 'funky house', 'french house', 'afro house', 'progressive house',
    'acid house', 'disco', 'boogie', 'brazilian boogie', 'funk', 'soul', 'jazz', 'gospel', 'r and b', 'hip hop',
    'pop', 'rock', 'reggae', 'techno', 'trance', 'garage', 'uk garage', 'drum and bass', 'breakbeat', 'broken beat',
    'no wave', 'ambient', 'downtempo',
))
SIMPLE_STYLES = OPENING_STYLES | {'dance', 'electronic', 'electronica'}
SPOKEN_GENRE_NAMES = (
    ('drum and bass','drum n bass','d and b','dnb'),
    ('r and b','rhythm and blues','rnb'),
    ('uk garage','u k garage','ukg','u k g'),
    ('french house','french touch'),
)
DECADE_WORDS = {
    'thirties': 1930, 'forties': 1940, 'fifties': 1950, 'sixties': 1960,
    'seventies': 1970, 'eighties': 1980, 'nineties': 1990, 'noughties': 2000,
}
DECADE = rf"(?P<decade>(?:(?:19|20)[0-9]0|'?[0-9]0)'?s|(?:nineteen )?(?:{'|'.join(DECADE_WORDS)}))"
ERA_FIRST = re.compile(rf"(?:some |a )?(?:the )?{DECADE}(?: (?P<kind>.+))?")
ERA_LAST = re.compile(rf"(?:some |a )?(?P<kind>.+) from (?:the )?{DECADE}")


def supported_count(number):
    if number.isdecimal():
        return len(number) <= len(str(MAX_ENTRIES)) and 1 <= int(number) <= MAX_ENTRIES
    tens, _, units = number.replace('-', ' ').partition(' ')
    return 1 <= NUMBER_VALUES.get(tens, 0) + NUMBER_VALUES.get(units, 0) <= MAX_ENTRIES


def spoken_genre_names(genre):
    """Equivalent spoken labels for the same catalog genre."""
    return next((names for names in SPOKEN_GENRE_NAMES if genre in names),(genre,))


def genre_group(words):
    if genre_label(words) in OPENING_STYLES:
        return True
    return any(genre_label(words[:link.start()]) in OPENING_STYLES
               and genre_label(words[link.end():]) in OPENING_STYLES
               for link in re.finditer(r' (?:and|or) ', words))


def opening_track_phase(value, catalog):
    """Exempt only a complete affirmative opening-and-continuation instruction."""
    if not TALK_LIMIT_COMMAND.match(value):
        return False
    preface = PLAY_PREFACE.match(value)
    body = value[preface.end():] if preface else value
    link = PHASE_LINK.search(body)
    if not link:
        return False
    opening, following = body[:link.start()], body[link.end():]
    ratio = OPENING_RATIO.fullmatch(opening)
    if ratio:
        styles = {genre_label(ratio[side]) for side in ('left', 'right')}
        if (len(styles) != 2 or not styles <= OPENING_STYLES
                or not all(supported_count(ratio[key]) for key in ('count', 'left_count', 'right_count'))):
            return False
    elif not any((match := pattern.fullmatch(opening)) and supported_count(match['count'])
                 and genre_group(match['genres'])
                 for pattern in OPENING_GENRES):
        return False
    if link['followed_by']:
        target = genre_label(following) if re.fullmatch(GENRE_WORDS, following) else ''
    elif bridge := BRIDGE.fullmatch(following):
        if not supported_count(bridge['count']) or not genre_group(bridge['genres']):
            return False
        target = genre_label(bridge['target'])
    else:
        direct = DESTINATION.fullmatch(following)
        target = genre_label(direct['target']) if direct else ''
    return target in OPENING_STYLES and not any(genre_label(row.get('title')) == target for row in catalog)


def explicit_talk_limit(text,catalog=(),*,clarification=False):
    value=normalized_intent(text) or ''
    if not value or talk_scope(text,catalog):
        return False
    if clarification and re.fullmatch(r'(?:just |only )?(?:a few|a couple|[1-9]|one|two|three|four)',value):
        return True
    return bool(TALK_LIMIT_COMMAND.match(value) and (
        BARE_DURATION.fullmatch(value) or OPENING_COUNT.search(value)
        or SPOKEN_BOUND.search(value) or value.startswith('i only want ')))


def named_query(text, catalog=()):
    """Use the named portion of an explicit play request for a catalog lookup."""
    if intent(text) != 'select-and-start' or open_choice(text) or requested_decade(text, catalog):return None
    query=talk_music_query(normalized_intent(text))
    if any(talk_track_matches(text,row) for row in catalog):
        return query if 2<=len(query)<=120 and ';' not in query else None
    query=re.sub(r'^(?:(?:some )?music (?:by|from)|something (?:by|from)|a track (?:by|from)|some)\s+', '', query).strip()
    return query if 2<=len(query)<=120 and ';' not in query else None


def open_choice(text):
    """Identify a request that gives the DJ a choice without naming catalog music."""
    value = normalized_intent(text) or ''
    return bool(OPEN_CHOICE.fullmatch(re.sub(r',? (?:right )?now$', '', value)))


def unspecified_music_query(text):
    return (open_choice(text) or normalized(text) in
            {'something','something else','something different','something new','anything','whatever'})


def idle_decks(snapshot):
    return (not snapshot.get('active')
            and not any(deck.get('playing') for deck in (snapshot.get('telemetry') or {}).get('decks', [])))


def terminal_queue_context(snapshot):
    """Identify the ended queue that a new semantic request may replace."""
    if (snapshot.get('phase') not in ('stopped', 'completed') or snapshot.get('resumeBlocked')
            or not idle_decks(snapshot)):
        return None
    control = snapshot.get('copilot') or {}
    setlist = snapshot.get('setlist') or {}
    telemetry = snapshot.get('telemetry') or {}
    decks = telemetry.get('decks') or ()
    paused_recordings = (tuple((row.get('deck'), row.get('loaded'), row.get('id')) for row in decks)
                         if decks else None)
    return (snapshot['id'], snapshot['phase'], snapshot.get('startedAt'), snapshot.get('endedAt'),
            snapshot.get('index'), (snapshot.get('executionPlan') or {}).get('id'),
            control.get('mode', 'leading'), control.get('selectionEpoch', 0),
            tuple(row['id'] for row in snapshot.get('order', ())),
            tuple(setlist.get('lockedIds', ())), setlist.get('allowReorder'),
            tuple(sorted((setlist.get('sourceById') or {}).items())), paused_recordings)


def manual_playing_scope(snapshot):
    """Capture a single manual program deck for a request-scoped replacement."""
    telemetry = snapshot.get('telemetry') or {}
    decks = telemetry.get('decks') or ()
    if any(deck.get('playing') not in (True, False) for deck in decks):
        return None
    playing = [deck for deck in decks if deck.get('playing') is True]
    if len(playing) != 1:
        return None
    current = playing[0]
    deck, identifier = current.get('deck'), current.get('id')
    fader = telemetry.get('crossfader')
    if (deck not in (1, 2) or not recording_digest(identifier)
            or type(fader) not in (int, float) or not 0 <= fader <= 1):
        return None
    return {'deck': deck, 'id': identifier, 'crossfader': fader}


def native_start_block(snapshot):
    """Describe the same cleanup guard that prevents a fresh native start."""
    if solo_opening_held(snapshot):
        return 'Opening verification is unresolved. Pause any playing decks in VirtualDJ, then use Stop to verify before starting a new set.'
    if snapshot.get('resumeBlocked') is not True or not idle_decks(snapshot):
        return None
    cleanup = snapshot.get('cleanupPending')
    if isinstance(cleanup, dict) and cleanup.get('successorPitchScratch') is True:
        return 'Stop explicitly with all physical decks paused to verify the retained pitch guard before restarting.'
    rows = cleanup.get('analysis') if isinstance(cleanup, dict) else None
    changed = {row['deck'] for row in rows if isinstance(row, dict) and type(row.get('deck')) is int
               and row['deck'] in (3,4)
               and row.get('identityChanged') is True} if isinstance(rows, list) else set()
    if changed == {3,4}:
        return 'The recordings on spare decks C and D changed. Check those decks in VirtualDJ before restarting.'
    if changed:
        deck = 'C' if 3 in changed else 'D'
        return f'The recording on spare deck {deck} changed. Check that deck in VirtualDJ before restarting.'
    if isinstance(rows,list) and any(isinstance(row,dict) and row.get('loadPending') is True for row in rows):
        return 'A spare deck has an unconfirmed load. Stop explicitly and check VirtualDJ before restarting.'
    return 'Native automation cleanup is unconfirmed. Stop playback and verify cleanup before restarting.'


def solo_opening_held(snapshot):
    cleanup = snapshot.get('cleanupPending')
    return isinstance(cleanup,dict) and cleanup.get('soloOpening') is True


def solo_play_unverified(snapshot):
    startup = snapshot.get('startup') or {}
    return (startup.get('status')=='starting' and startup.get('deck')==1
            and startup.get('playDispatchedAt') is not None)


def named_recording(query):
    if not isinstance(query,str):return None,None
    title, separator, artist = query.rpartition(' by ')
    return (title, artist) if separator and title and artist else (None, None)


def talk_music_query(value):
    play=re.fullmatch(r'(?:play(?: me)?|start playing|put on) (.+)|put (.+) on',value or '')
    return re.sub(r'(?:,? now|,? right now)$','',play[1] or play[2]) if play else ''


def era_selector(query):
    query = query.replace('‘', "'")
    match = ERA_FIRST.fullmatch(query) or ERA_LAST.fullmatch(query)
    if not match:
        return None
    kind = re.sub(r'(?:^| )(?:set|mix)$', '', match['kind'] or '')
    kind = re.sub(r'(?:^| )(?:music|songs|tracks)$', '', kind)
    style = genre_label(kind)
    if kind and (not re.fullmatch(GENRE_WORDS, kind) or style not in SIMPLE_STYLES):
        return None
    decade = match['decade'].replace("'", '')
    if decade[0].isdigit():
        year = int(decade[:-1])
        if year < 100:
            year += 2000 if year <= 20 else 1900
    else:
        year = DECADE_WORDS[decade.removeprefix('nineteen ')]
        if decade.startswith('nineteen ') and year >= 2000:
            return None
    return {'kind':'era', 'startYear':year, 'genre':style or None}


def requested_decade(text, catalog=()):
    """Return an explicit release decade unless the words name a known recording or artist."""
    query = talk_music_query(normalized_intent(text))
    selector = era_selector(query)
    if not selector:
        return None
    wanted = normalized(query)
    if any(wanted == normalized(row.get('title')) or exact_artist_credit(wanted, row) for row in catalog):
        return None
    return selector['startYear']


def exact_artist_credit(artist, track):
    names = track.get('artist')
    return bool(artist) and (artist == normalized(names) or artist in credit(names))


def requested_genre_label(query):
    genre = re.sub(r'^(?:some|a|an|the) ', '', query)
    genre = re.sub(r' (?:for me|for us)$', '', genre)
    genre = re.sub(r' (?:set|mix)$', '', genre)
    genre = re.sub(r' (?:music|tracks|songs)$', '', genre)
    style = genre_label(genre)
    return style if re.fullmatch(GENRE_WORDS, genre) and style in SIMPLE_STYLES else None


def opening_selector(text, catalog=()):
    """Classify a simple opening only when its genre, era, or exact artist can be checked."""
    value = normalized_intent(text) or ''
    if intent(text) != 'select-and-start' or SPOKEN_BOUND.search(value) or OPENING_COUNT.search(value):
        return None
    query = talk_music_query(value)
    if not query or any(char in query for char in ';!?"“”«»'):
        return None
    if any(talk_track_matches(text, row) for row in catalog):
        return None
    if requested_decade(text, catalog):
        return era_selector(query)
    clean = normalized(query)
    artist = re.sub(r'^(?:(?:some music|something|music) (?:by|from) |some )', '', clean)
    if named_recording(query)[0] and artist == clean:
        return None
    exact_artist = any(exact_artist_credit(artist, row) for row in catalog)
    style = requested_genre_label(query)
    if exact_artist and not style:
        return {'kind':'artist', 'value':artist}
    if style and not exact_artist:
        return {'kind':'genre', 'value':style}
    return None


def matches_opening_selector(track, selector):
    """Match supplied native catalog metadata; the caller owns its recording proof."""
    if selector['kind'] == 'artist':
        return exact_artist_credit(selector['value'], track)
    style = genre_label(track.get('genre'))
    if selector['kind'] == 'genre':
        return selector['value'] == style
    if selector['kind'] == 'era':
        year = track.get('year')
        provenance = track.get('provenance') or {}
        source = (provenance.get('year') or {}) if isinstance(provenance, dict) else None
        start = selector['startYear']
        if selector.get('genres'):
            from hyphy_curator.opening import opening_genre_matches
            if not opening_genre_matches(tuple(selector['genres']),(track.get('genre') or '',)):
                return False
        return (type(year) is int and start <= year <= selector.get('endYear',start+9) and isinstance(source, dict)
                and source.get('estimated') is not True
                and (not selector['genre'] or style == selector['genre']))
    return False


def talk_track_matches(text, track):
    query=talk_music_query(normalized_intent(text))
    title,artist=named_recording(query)
    return (bool(query) and normalized(title or query)==normalized(track.get('title'))
            and (not artist or normalized(artist) in credit(track.get('artist'))))


def talk_scope(text,catalog=(),*,selected=()):
    """Use exact titles, artists and genres to distinguish a set from a recording."""
    value=normalized_intent(text) or ''
    named=NAMED_PLAY.fullmatch(value)
    query=talk_music_query(value) or (named[1] if named else '')
    clean=normalized(query)
    if not clean:
        return 'ongoing' if open_choice(text) or opening_track_phase(value,catalog) else None
    titles={normalized(track.get('title')) for track in catalog}
    topics={name for track in catalog for name in
            {normalized(track.get('artist')),normalized(track.get('genre')),*credit(track.get('artist'))}}
    if clean in titles & topics:
        return None
    if clean in titles or (' by ' in query and any(talk_track_matches(text,row) for row in catalog)):
        return 'finite'
    if requested_decade(text, catalog):
        return 'ongoing'
    if open_choice(text):
        return 'ongoing'
    if OPENING_COUNT.search(value):
        return 'ongoing' if opening_track_phase(value,catalog) else None
    broad=re.sub(r'^(?:some music by |something (?:by|from) |music (?:by|from) |some )','',clean)
    if clean in topics or (broad and broad in topics and broad not in titles):
        return 'ongoing'
    if re.search(r'[-–—…]$',query):
        artist=truncated_artist(clean,{name for track in catalog for name in credit(track.get('artist'))})
        if artist:
            selected_titles={normalized(track.get('title')) for track in selected if artist in credit(track.get('artist'))}
            if len(selected_titles-{''})>=2:
                return 'ongoing'
    return 'ongoing' if opening_track_phase(value,catalog) else None


def truncated_artist(query, artist_names):
    words=query.split()
    if len(words)<2 or len(words[-1])<3:
        return None
    prefix=' '.join(words[:-1])
    matches=[]
    for name in artist_names:
        parts=name.split()
        if (len(parts)==len(words) and parts[-1].startswith(words[-1])
                and SequenceMatcher(None,prefix,' '.join(parts[:-1])).ratio()>=.85):
            matches.append(name)
    return matches[0] if len(matches)==1 else None


def ready_opening(snapshot):
    """Go may start only the exact applied opening that has never run.

    This selects the existing start path; its native readback, cue validation
    and cleanup checks still own permission to execute audio.
    """
    order=[t.get('id') for t in snapshot.get('order',[])]
    plan=snapshot.get('executionPlan') or {}
    return (snapshot.get('phase')=='ready' and snapshot.get('active') is False
            and snapshot.get('index')==-1 and snapshot.get('startedAt') is None
            and snapshot.get('endedAt') is None and not snapshot.get('resumeBlocked')
            and not snapshot.get('queuedUpdate')
            and (snapshot.get('copilot') or {}).get('mode') in ('leading','mix')
            and len(order)>=2 and all(order) and len(set(order))==len(order)
            and plan.get('applied') is True and bool(plan.get('id'))
            and plan.get('orderIds')==order)


def queue_intent(value):
    """Match a complete existing-queue instruction, never a named-music prefix.

    Continuation is distinct because a held/manual set must use the guarded
    handback path rather than loading its opening track again.
    """
    value=re.sub(r'^(?:(?:just|go ahead and) )+', '', value)
    queue=r'(?:the |our )?(?:(?:current|retained|ready|loaded|existing|prepared|selected|saved) )?queue'
    if re.fullmatch(r'(?:start(?: playing)?|play) '+queue+r'(?: now)?',value):return 'start'
    if (value in ('keep going','keep the music going','continue playing')
            or re.fullmatch(r'(?:continue|resume)(?: playing)? '+queue+r'(?: now)?',value)
            or re.fullmatch(r'keep '+queue+r' going',value)
            or re.fullmatch(r'keep playing '+queue,value)):
        return 'continue'
    return None


def normalized_intent(text):
    if not isinstance(text, str):return None
    value=' '.join(text.casefold().replace('’',"'").split()).strip(' .!?')
    value=re.sub(r'^(?:hey[, ]+)?dot[, ]+', '', value)
    value=re.sub(r'^(?:hey|actually|alright)(?:,\s*|\s+(?=can |could |would |will |please |play |start |put |begin ))', '', value)
    value=re.sub(r'^(?:ok(?:ay)?[, ]+|yes[, ]+)', '', value)
    value=re.sub(r'^(?:can|could|would|will) (?:you|we) (?:please )?', '', value)
    value=re.sub(r'^please |[, ]+please$', '', value).strip()
    value=re.sub(r"^let'?s (?:go ahead and )?", '', value)
    # A conversational lead-in does not turn a plain transport command into
    # paid discovery. Keep the complete remainder: named music, timing and
    # negation still pass through the checks below.
    value=re.sub(r'^go (?:ahead and )?', '', value)
    return value


def fresh_voice_request(text, snapshot):
    command=normalized_intent(text)
    if not command or queue_intent(command) or open_choice(text):return False
    if opening_track_phase(command,snapshot.get('candidates',[])):return False
    meaning=intent(text)
    if meaning not in ('start','select-and-start','fresh-start'):return False
    if meaning=='select-and-start' and not (
            named_query(text) or requested_decade(text) or requested_genre_label(talk_music_query(command))):
        return False
    return idle_decks(snapshot)


def intent(text):
    value=normalized_intent(text)
    if not value:return None
    if value in {'status','what is playing',"what's playing",'what are you playing',
                 'are you playing','is music playing','are you ready','what are you doing',
                 "what's happening",'what is happening','why are you still analyzing',
                 "why aren't you playing",'why are you not playing','how is it going',
                 'are you starting','when will the music start'}:return 'status'
    stop_value=re.sub(r',? (?:right now|now)$', '', value)
    if stop_value in {'stop', 'stop playing', 'stop the music', 'stop music', 'stop the set',
                 'pause the music', 'pause music', 'cancel playback', 'cancel start',
                 'pause', 'pause it', 'pause playback', 'pause the set', 'pause the track', 'pause this',
                 'stop it', 'stop the track', 'stop playback', 'stop this', 'hold the music'}:return 'stop'
    if (re.search(r"\b(?:not|never|later|tomorrow|tonight|after|when|until|unless|before|once|if|don't|dont)\b",value)
            or re.search(r'\bnext (?:week|month|year|(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b',value)
            or re.search(r'\bin (?:\d+|a|an|one|two|three|four|five|ten|fifteen|twenty|thirty|sixty) (?:seconds?|minutes?|hours?|days?)\b',value)):
        return None
    existing=queue_intent(value)
    if existing:return existing
    if re.fullmatch(r'(?:start|play|begin) (?:(?:a )?(?:new|fresh|different)|another) (?:queue|set)(?: now)?',value):
        return 'fresh-start'
    if value in {'play', 'play music', 'play the music', 'play now', 'play it', 'play the set',
                 'play the queue', 'start', 'start playing', 'start playing music', 'start music',
                 'start the music', 'start the set', 'start set', 'start the queue', 'start djing',
                 'start playing now', 'start it', 'start it now', 'go ahead and start',
                 "let's start playing", 'lets start playing',"let's play music",'lets play music',
                 'play some music','start some music','start playing some music','play something',
                 'put some music on','put the music on','get the music going',
                 'start a session','start the session','start a dj session','start a set',
                 'start djing now','just play','just play music','just start playing'}:return 'start'
    # A request naming music must first pass normal discovery/selection. Never
    # start the old queue just because the sentence begins with "play".
    if NAMED_PLAY.fullmatch(value) or requested_decade(text) or requested_genre_label(talk_music_query(value)):
        return 'select-and-start'
    return None

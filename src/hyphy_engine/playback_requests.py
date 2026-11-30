"""Explicit operator playback intent; model prose never grants transport."""
import re
from difflib import SequenceMatcher

from hyphy_engine.dj_discovery import HOUSE_STYLES, credit, normalized
from hyphy_engine.genre_redirect import style
from hyphy_engine.genre_trajectory import MAX_ENTRIES, genre_label


NAMED_PLAY = re.compile(r'^(?:play|start playing|start (?:a |the )?(?:new )?(?:dj )?(?:session|set|mix) (?:based on|inspired by|with|of|around|featuring))\s+(\S.*)$')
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
    r"\b(?:and then stop|then stop|keep it to|stick to|only play|play only|only$|exclusively$|"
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
    rf"\b(?:(?:opening|first|initial)|(?:open|start|begin|kick off)(?: the set)? with) {COUNT_NUMBER}\b"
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
# Catalog genres cover niche styles. These exact common styles also work with an empty crate.
OPENING_STYLES = frozenset((
    *HOUSE_STYLES, 'soulful house', 'disco house', 'funky house', 'afro house', 'progressive house', 'acid house',
    'disco', 'boogie', 'funk', 'soul', 'jazz', 'gospel', 'r and b', 'hip hop', 'pop', 'rock', 'reggae',
    'techno', 'trance', 'garage', 'uk garage', 'drum and bass', 'breakbeat', 'ambient', 'downtempo',
))
GENRE_INSTRUCTION = re.compile(
    r"\b(?:if|unless|until|when|upon|provided|condition|not|never|without|must|don t|tomorrow|tonight|later)\b|"
    r"\b(?:after|before) (?:i|you|we|they)\b|"
    r"\b(?:after|before|on|at) (?:(?:my|your|our|the|an?|actual|next) )*"
    r"(?:cue|signal|mark|command|approval|permission|request|go ahead)\b|"
    r"^(?:stop|pause|wait|continue|start|play|begin|end)\b|"
    r"\b(?:stop|pause|continue|start|play|end) (?:the |this )?(?:set|music|playback|queue)\b|"
    r"\bno (?:music|playback|more)\b"
)


def supported_count(number):
    if number.isdecimal():
        return len(number) <= len(str(MAX_ENTRIES)) and 1 <= int(number) <= MAX_ENTRIES
    tens, _, units = number.replace('-', ' ').partition(' ')
    return 1 <= NUMBER_VALUES.get(tens, 0) + NUMBER_VALUES.get(units, 0) <= MAX_ENTRIES


def genre_group(words, known):
    if genre_label(words) in known:
        return True
    return any(genre_label(words[:link.start()]) in known and genre_label(words[link.end():]) in known
               for link in re.finditer(r' (?:and|or) ', words))


def catalog_genre_label(value):
    """Catalog metadata can identify a style but cannot supply an instruction."""
    label = genre_label(value)
    return '' if GENRE_INSTRUCTION.search(label) else label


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
    known = OPENING_STYLES | {label for row in catalog if (label := catalog_genre_label(row.get('genre'))) and style(label)}
    ratio = OPENING_RATIO.fullmatch(opening)
    if ratio:
        styles = {genre_label(ratio[side]) for side in ('left', 'right')}
        if (len(styles) != 2 or not styles <= known
                or not all(supported_count(ratio[key]) for key in ('count', 'left_count', 'right_count'))):
            return False
    elif not any((match := pattern.fullmatch(opening)) and supported_count(match['count'])
                 and genre_group(match['genres'], known)
                 for pattern in OPENING_GENRES):
        return False
    if link['followed_by']:
        target = genre_label(following) if re.fullmatch(GENRE_WORDS, following) else ''
    elif bridge := BRIDGE.fullmatch(following):
        if not supported_count(bridge['count']) or not genre_group(bridge['genres'], known):
            return False
        target = genre_label(bridge['target'])
    else:
        direct = DESTINATION.fullmatch(following)
        target = genre_label(direct['target']) if direct else ''
    return target in known and not any(genre_label(row.get('title')) == target for row in catalog)


def explicit_talk_limit(text,catalog=(),*,clarification=False):
    value=normalized_intent(text) or ''
    if not value or talk_scope(text,catalog):
        return False
    if clarification and re.fullmatch(r'(?:just |only )?(?:a few|a couple|[1-9]|one|two|three|four)',value):
        return True
    return bool(TALK_LIMIT_COMMAND.match(value) and (
        BARE_DURATION.fullmatch(value) or OPENING_COUNT.search(value)
        or SPOKEN_BOUND.search(value) or value.startswith('i only want ')))


def named_query(text):
    """Use the named portion of an explicit play request for a catalog lookup."""
    if intent(text) != 'select-and-start':return None
    match=re.fullmatch(r'(?:play|start playing)\s+(\S.*)',normalized_intent(text))
    if not match:return None
    query=re.sub(r'^(?:some|something (?:by|from)|a track (?:by|from))\s+', '', match[1])
    query=re.sub(r'(?:,? now|,? right now)$', '', query).strip()
    return query if 2<=len(query)<=120 and ';' not in query else None


def named_recording(query):
    if not isinstance(query,str):return None,None
    title, separator, artist = query.rpartition(' by ')
    return (title, artist) if separator and title and artist else (None, None)


def talk_music_query(value):
    play=re.fullmatch(r'(?:play(?: me)?|start playing|put on) (.+)|put (.+) on',value or '')
    return re.sub(r'(?:,? now|,? right now)$','',play[1] or play[2]) if play else ''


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
        return 'ongoing' if opening_track_phase(value,catalog) else None
    titles={normalized(track.get('title')) for track in catalog}
    topics={name for track in catalog for name in {normalized(track.get('artist')),*credit(track.get('artist'))}}
    topics.update(normalized(track['genre']) for track in catalog if catalog_genre_label(track.get('genre')))
    if clean in titles & topics:
        return None
    if clean in titles or (' by ' in query and any(talk_track_matches(text,row) for row in catalog)):
        return 'finite'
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
    value=re.sub(r'^(?:hey )?dot[, ]+', '', value)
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
    if not command or queue_intent(command):return False
    if opening_track_phase(command,snapshot.get('candidates',[])):return False
    meaning=intent(text)
    if meaning not in ('start','select-and-start','fresh-start'):return False
    if meaning=='select-and-start' and not named_query(text):return False
    return (not snapshot.get('active') and
            not any(deck.get('playing') for deck in (snapshot.get('telemetry') or {}).get('decks', [])))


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
            or re.search(r'\bin (?:\d+|a|an|one|two|three|four|five|ten|fifteen|twenty|thirty|sixty) (?:seconds?|minutes?|hours?|days?)\b',value)):
        return None
    existing=queue_intent(value)
    if existing:return existing
    if re.fullmatch(r'(?:start|play) (?:a )?(?:new|fresh) (?:queue|set)(?: now)?',value):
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
    if NAMED_PLAY.fullmatch(value):return 'select-and-start'
    return None

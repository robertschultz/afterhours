"""A bounded set direction that advances on confirmed recording starts."""

from math import isfinite

from hyphy_engine import ai_mix, genre_redirect
from hyphy_engine.dj_discovery import credit, normalized


MAX_PHASES = 4
MAX_GENRES = 4
MAX_ENTRIES = 32
MAX_MIX_WEIGHT = 32
PHASE = ai_mix.obj({
    'genres': {'type':'array', 'minItems':1, 'maxItems':MAX_GENRES, 'items':{'type':'string'}},
    'minEntries': {'type':'integer', 'minimum':0, 'maximum':MAX_ENTRIES},
    'basis': {'type':'string', 'enum':['requested','inferred']},
    'mixWeights': {'anyOf':[{'type':'null'}, {'type':'array', 'minItems':2, 'maxItems':MAX_GENRES,
                   'items':{'type':'integer','minimum':1,'maximum':MAX_MIX_WEIGHT}}]},
})
SCHEMA = {'anyOf':[{'type':'null'}, ai_mix.obj({
    'requestId': {'type':'string'},
    'phases': {'type':'array','minItems':2,'maxItems':MAX_PHASES,'items':PHASE},
})]}
INSTRUCTIONS = '''
Use genreTrajectory only for an approved current request for an ordered multi-genre set.
An opener and destination are requested; any inferred bridge must be musically relevant.
Keep distinct recording-level styles such as soulful house distinct from house.
Group simultaneous opening styles together. minEntries is the lower bound on confirmed
entries in a phase, zero only in the final phase. Use short flexible stages unless the
operator gives a supported entry count. A distinct inferred bridge needs at least two.
Use mixWeights only for an explicitly requested split, in the exact order of genres.
For an even split use all ones. For explicit proportions use positive relative weights.
Use null for unspecified proportions, alternatives joined by "or", and inferred phases.
Weights guide choices within the phase when a compatible recording is available.
Use null for a single style, a preference, a question, a hypothetical or future set.
Use the offered request ID. The engine observes progression and evaluates unavailable
destination supply, so do not claim a phase started or promise a duration.
'''


def genre_label(value):
    return normalized(value.replace('&',' and ')) if isinstance(value,str) else ''


def validate(value):
    if value is None:
        return None
    if (not isinstance(value,dict) or set(value)!={'requestId','phases'}
            or not isinstance(value['requestId'],str) or not 1<=len(value['requestId'])<=100
            or not isinstance(value['phases'],list) or not 2<=len(value['phases'])<=MAX_PHASES):
        raise ValueError('The genre trajectory needs an approved request and two to four ordered phases.')
    result = []
    for index, item in enumerate(value['phases']):
        last = index==len(value['phases'])-1
        if (not isinstance(item,dict) or set(item)-{'genres','minEntries','basis','mixWeights'}
                or not {'genres','minEntries','basis'} <= item.keys()
                or item['basis'] not in ('requested','inferred')
                or (not index or last) and item['basis']!='requested'
                or type(item['minEntries']) is not int
                or not (item['minEntries']==0 if last else
                        (2 if item['basis']=='inferred' else 1)<=item['minEntries']<=MAX_ENTRIES)
                or not isinstance(item['genres'],list) or not 1<=len(item['genres'])<=MAX_GENRES):
            raise ValueError('A genre phase needs exact styles and a supported entry count.')
        genres = tuple(genre_label(genre) for genre in item['genres'])
        if (any(not genre_redirect.style(genre) or not isinstance(value,str) or len(value)>48 or ';' in value
                for genre,value in zip(genres,item['genres']))
                or len(set(genres))!=len(genres) or (result and set(genres)&set(result[-1]['genres']))):
            raise ValueError('Adjacent genre phases must use distinct exact style labels.')
        weights = item.get('mixWeights')
        phase = {'genres':list(genres),'minEntries':item['minEntries'],'basis':item['basis']}
        if weights is not None:
            if (item['basis']!='requested' or not isinstance(weights,list)
                    or not len(weights)==len(genres)>=2
                    or any(type(weight) is not int or not 1<=weight<=MAX_MIX_WEIGHT for weight in weights)):
                raise ValueError('Genre mix weights need one supported positive weight per requested style.')
            phase['mixWeights'] = list(weights)
        result.append(phase)
    return {'requestId':value['requestId'],'phases':result}


def begin(brief):
    return {**validate(brief),'phaseIndex':0,'confirmedEntries':0,'lastIndex':-1,
            'phaseCredits':[], 'phaseStarts':[], 'startedAt':None}


def target_index(runtime):
    index = runtime['phaseIndex']
    phase = runtime['phases'][index]
    bridge_verified = phase['basis']!='inferred' or len(runtime['phaseCredits'])>=2
    if index+1<len(runtime['phases']) and runtime['confirmedEntries']>=phase['minEntries'] and bridge_verified:
        return index+1
    return index


def observe(runtime, started_at, index, recording):
    """Consume a single exact, confirmed entry. A prepared draft is not input."""
    if (runtime is None or runtime.get('supersededBy') or started_at is None or index!=runtime['lastIndex']+1
            or runtime['startedAt'] not in (None,started_at)):
        return runtime
    current = runtime['phaseIndex']
    desired = target_index(runtime)
    genre = genre_label(recording.get('genre'))
    previous = runtime['phases'][current]
    target = runtime['phases'][desired]
    result = {**runtime,'startedAt':started_at,'lastIndex':index}
    if desired!=current and genre in target['genres']:
        result.update(phaseIndex=desired,confirmedEntries=0,phaseCredits=[])
        result.pop('phaseGenreCounts',None)
        current = desired
    elif genre not in previous['genres']:
        return result
    if runtime['phases'][current].get('mixWeights'):
        counts = result.get('phaseGenreCounts',{})
        result['phaseGenreCounts'] = {**counts,genre:counts.get(genre,0)+1}
    if len(result['phaseStarts'])<=result['phaseIndex']:
        result['phaseStarts'] = [*result['phaseStarts'],
            {'index':index,'phaseIndex':result['phaseIndex'],'trackId':recording['id'],'genre':genre}]
    result['confirmedEntries'] += 1
    names = credit(recording.get('artist'))
    if names and len(result['phaseCredits'])<2 and all(names.isdisjoint(group) for group in result['phaseCredits']):
        result['phaseCredits'] = [*result['phaseCredits'],sorted(names)]
    return result


def refill_target(state):
    runtime = state.get('genreTrajectory')
    if (not runtime or runtime.get('supersededBy') or runtime['startedAt'] is None
            or runtime['startedAt']!=state.get('startedAt')):
        return None
    current = runtime['phaseIndex']
    desired = target_index(runtime)
    fallback = current if desired!=current else max(0,current-1)
    return {'requestId':runtime['requestId'], 'phaseIndex':desired,
            'startedAt':runtime['startedAt'], 'canDiscover':state.get('genreTrajectoryDiscover',True),
            'genres':tuple(runtime['phases'][desired]['genres']),
            'fallbackGenres':tuple(runtime['phases'][fallback]['genres']) if fallback!=desired else ()}


def verified_cue(track,cue):
    return (cue.get('trackId')==track['id'] and bool(cue.get('id'))
            and cue.get('replayVerified') is True
            and all(type(value) in (int,float) and isfinite(value)
                    for value in (cue.get('entryBeat'),cue.get('exitBeat'))))


def preferred_member(state, target):
    """Find the largest remaining share using confirmed starts and the verified queue."""
    if not target:
        return None
    runtime = state['genreTrajectory']
    index = target['phaseIndex']
    phase = runtime['phases'][index]
    weights = phase.get('mixWeights')
    if not weights or runtime['lastIndex']!=state['index']:
        return None
    counts = dict(runtime.get('phaseGenreCounts',{})) if index==runtime['phaseIndex'] else {}
    start = runtime['lastIndex']+1
    cues = (state.get('executionPlan') or {}).get('selections') or ()
    for track, cue in zip(state['order'][start:],cues[start:]):
        # Only the exact prepared prefix can be credited in advance.
        if not verified_cue(track,cue):
            break
        label = genre_label(track.get('genre'))
        if label in phase['genres']:
            counts[label] = counts.get(label,0)+1
    next_total = 1 + sum(counts.values())
    total_weight = sum(weights)
    return max(zip(phase['genres'],weights),key=lambda item: (
               next_total*item[1]-total_weight*counts.get(item[0],0)))[0]


def refill_scope(target):
    return (target['requestId'],target['startedAt'],target['phaseIndex']) if target else None


def draft_context(state, folder, *, index=None, cue_count=None):
    """Bind the exact cue window while allowing unrelated prepared tail growth."""
    if not folder:
        return None
    owner = genre_redirect.context(state,index=index,folder=folder,allow_mixing=True,allow_solo=True)
    if not owner:
        return None
    index = owner['index']
    count = min(3,len(state['order'])-index) if cue_count is None else cue_count
    tracks = state['order'][index:index+count]
    cues = (state['executionPlan'].get('selections') or ())[index:index+count]
    if (len(cues)!=count or len(tracks)!=count
            or any(not verified_cue(track,cue) for track,cue in zip(tracks,cues))):
        return None
    return {**owner,'direction':state.get('agentDirection'),
            'cues':tuple((cue['trackId'],cue['id'],cue['entryBeat'],cue['exitBeat']) for cue in cues)}


def draft_authorized(stamp, state, folder):
    expected = stamp['context']
    advance = state['index'] - expected['index']
    return (0 <= advance < len(expected['trackIds'])
            and tuple(stamp['phase']) == refill_scope(refill_target(state))
            and draft_context(state,folder,index=expected['index'],cue_count=len(expected['cues']))==expected)

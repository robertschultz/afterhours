"""Grade a long fixture on its exact case contract without upgrading native evidence."""
from collections import Counter
import hashlib
import json
from math import isfinite
import re

CORPUS_SCHEMA = 'hyphy-native-eval.v1'
REPORT_SCHEMA = 'hyphy-fixture-endurance-comparison.v1'
TIMING = 'timing.activePlaybackSeconds'
HANDOFFS = 'queue.verifiedHandoffs'
ADDITIONS = 'queue.newCommittedTracks'
CLOCK_SOURCE = 'engine.fixture playing-deck clock; native audio unverified'
LINK_SOURCE = 'engine with synthetic deck and decoder fixtures'
TRACK_SOURCE = 'authored catalog fixture'
TERMINAL_COVERAGE = 'fixture-coverage-reached'
MEASURED_STOPS = frozenset(('fixture-engine-settled', 'synthetic-safety-limit', 'hold-resume-check-failed'))
RECORDING_ID = re.compile(r'fixture:[0-9a-f]{64}')
# The runner rounds each independent clock observation to four decimals.
ROUNDING = 0.0002
ROW_STATUSES = frozenset(('pass', 'partial', 'fail', 'runner-error'))
LANE_FIELDS = ('schema', 'runnerDigest', 'curatorCommit', 'curatorPin', 'workerBudgetSeconds')


def finite(value):
    return type(value) is int or type(value) is float and isfinite(value)


def minimum(case, metric, default=0):
    return max((item['expected'] for item in case['acceptance']
                if item['metric']==metric and item['operator']=='gte'), default=default)


def grade_fixture_endurance(case, row):
    """Return the endurance grade for a long fixture, or None for other cases."""
    fixture = case.get('fixture') or {}
    active_floor = max(fixture.get('minimumActiveSeconds',0), minimum(case,TIMING))
    if case['scenario']!='long-run' and not active_floor:
        return None
    required = {'activeSeconds':active_floor, 'linkedHandoffs':minimum(case,HANDOFFS) or 3,
                'newCommittedTracks':minimum(case,ADDITIONS)}
    result = {'status':'unverified','scope':'synthetic playback transport',
              'required':required,'observed':{},
              'approval':{'nativePlayback':'unverified','audioContinuity':'unverified','aiMixQuality':'unverified'}}

    evidence = row.get('evidence') or {}
    transport = evidence.get('transport') or {}
    finish = transport.get('fixtureFinishReason')
    result['finishReason'] = finish
    if row.get('status')=='runner-error' or finish=='fixture-wall-deadline':
        return {**result,'status':'runner-error','reasons':['fixture execution did not complete']}
    if transport.get('mode')!='semantic-deck-fixture':
        return {**result,'reasons':['missing fixture transport evidence']}
    lane = evidence.get('lane') or {}
    if (lane.get('requiredPlaybackSeconds'),lane.get('handoffHorizon'),lane.get('requiredNewCommittedTracks')) != (
            active_floor,required['linkedHandoffs'],required['newCommittedTracks']):
        return {**result,'reasons':['archived requirements disagree with the original case']}
    if finish not in (TERMINAL_COVERAGE,*MEASURED_STOPS):
        return {**result,'reasons':['unrecognized or missing terminal fixture outcome']}

    starts, transitions = row.get('tracks'),row.get('transitions')
    count = transport.get('startCount')
    elapsed = transport.get('syntheticElapsedSeconds')
    if not (isinstance(starts,list) and isinstance(transitions,list)
            and starts==evidence.get('tracks') and transitions==evidence.get('transitions')
            and type(count) is int and count==len(starts) and finite(elapsed) and elapsed>=0):
        return {**result,'reasons':['inconsistent start, transition or elapsed-clock ledger']}
    ids = [track.get('id') if isinstance(track,dict) and track.get('source')==TRACK_SOURCE else None
           for track in starts]
    if any(not isinstance(value,str) or not RECORDING_ID.fullmatch(value) for value in ids):
        return {**result,'reasons':['recordings do not bind exact authored fixture starts']}
    first = transport.get('firstDispatch')
    if count:
        if not (isinstance(first,dict) and first.get('recordingId')==ids[0]
                and first.get('kind') in ('start','start_synced')
                and finite(first.get('at')) and 0<=first['at']<=elapsed):
            return {**result,'reasons':['first playback dispatch is unbound']}
    elif first is not None or transitions:
        return {**result,'reasons':['contradictory evidence for an unstarted fixture']}
    observations = row.get('observations') or {}
    active = observations.get(TIMING)
    if count:
        if not (isinstance(active,dict) and active.get('source')==CLOCK_SOURCE and finite(active.get('value'))
                and 0<=active['value']<=elapsed-first['at']+ROUNDING):
            return {**result,'reasons':['missing or inconsistent active playback clock']}
        seconds = active['value']
        timing_checks = [check for check in row.get('assertions',()) if check.get('metric')==TIMING]
        if timing_checks and any(check.get('observed')!=seconds for check in timing_checks):
            return {**result,'reasons':['active playback observations disagree']}
    elif active is not None:
        return {**result,'reasons':['active playback observation contradicts the unstarted fixture']}
    else:
        seconds = 0.0

    pairs = list(zip(ids,ids[1:]))
    linked = sum(isinstance(edge,dict) and edge.get('verified') is True
                 and edge.get('evidenceSource')==LINK_SOURCE
                 and (edge.get('from'),edge.get('to'))==pair
                 for edge,pair in zip(transitions,pairs))
    observed_handoffs = observations.get(HANDOFFS)
    confirmed = sum(isinstance(edge,dict) and edge.get('verified') is True for edge in transitions)
    if count and (not isinstance(observed_handoffs,dict)
                  or observed_handoffs.get('source')!='engine.fixture-deck-readback'
                  or type(observed_handoffs.get('value')) is not int
                  or observed_handoffs['value']!=confirmed):
        return {**result,'reasons':['handoff observations disagree with the transition ledger']}
    queue = observations.get(ADDITIONS)
    additions = queue.get('value') if isinstance(queue,dict) and queue.get('source')=='engine.queue' else None
    if count and (type(additions) is not int or additions<0):
        return {**result,'reasons':['committed queue evidence is missing or invalid']}
    if not count:
        additions = 0
    result['observed'] = {'activeSeconds':seconds,'linkedHandoffs':linked,
                          'recordingsStarted':count,'newCommittedTracks':additions}

    failures = []
    if seconds<active_floor:
        failures.append('active playback ended below the duration floor')
    if linked<required['linkedHandoffs']:
        failures.append('too few ordered confirmed handoffs')
    if len(transitions)!=len(pairs) or linked!=len(pairs) or len(ids)!=len(set(ids)):
        failures.append('played occurrences do not form one exact confirmed transition chain')
    if additions<required['newCommittedTracks']:
        failures.append('too few committed queue additions')
    if finish!=TERMINAL_COVERAGE or transport.get('setupHorizonReached') is not True:
        failures.append('fixture stopped before the original coverage conditions were confirmed')
    elif (transport.get('phase')!='stopped'
          or not isinstance(transport.get('lastDeckStates'),list)
          or len(transport['lastDeckStates']) not in (2,4)
          or not all(deck is False for deck in transport['lastDeckStates'])):
        failures.append('fixture did not settle to a confirmed paused terminal state')
    return {**result,'status':'fail' if failures else 'pass','reasons':failures}


def case_digest(case, row):
    """Reproduce the archived runner's case identity from the original contract."""
    values = (CORPUS_SCHEMA, row['runnerDigest'], row['engineRef'], row['curatorPin'],
              row['curatorCommit'], row['lane'], row['workerBudgetSeconds'], case)
    data = json.dumps(values, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def contract_lanes(cases):
    """Index each unique case and its declared cold or replay lanes."""
    lanes = {}
    case_ids = set()
    for case in cases:
        identifier = case['id']
        lane = case['lane']
        if not isinstance(identifier,str) or not identifier or identifier in case_ids:
            raise ValueError('The case contract needs unique non-empty case IDs.')
        if lane not in ('cold','replay','paired'):
            raise ValueError(f'Unsupported lane for {identifier}.')
        case_ids.add(identifier)
        for expected in ('cold','replay') if lane=='paired' else (lane,):
            lanes[identifier,expected] = case
    if not lanes:
        raise ValueError('The case contract is empty.')
    return lanes


def hash_field(row, field, length):
    value = row.get(field)
    return isinstance(value,str) and len(value)==length and re.fullmatch(r'[a-f0-9]+',value)


def grade_corpus(lanes, rows):
    """Validate fixture identity and retain only the fields used by the comparison."""
    grades = {}
    identity = None
    for row in rows:
        if row.get('schema')!=CORPUS_SCHEMA:
            raise ValueError('Expected an archived fixture-corpus row.')
        key = (row['caseId'],row['lane'])
        if key not in lanes or key in grades:
            raise ValueError(f'Duplicate or unexpected fixture lane {key}.')
        status = row.get('status')
        if (status not in ROW_STATUSES or not isinstance(row.get('curatorPin'),dict)
                or not finite(row.get('workerBudgetSeconds')) or row['workerBudgetSeconds']<=0
                or not all(hash_field(row, field, length) for field,length in (
                    ('engineRef',40),('engineSourceDigest',64),('curatorCommit',40),('runnerDigest',64)))):
            raise ValueError(f'Missing or invalid source identity for {key}.')
        if row.get('fixtureDigest')!=case_digest(lanes[key],row):
            raise ValueError(f'Archived case contract differs for {key}.')
        source = (row['engineRef'],row['engineSourceDigest'])
        if identity is not None and source!=identity:
            raise ValueError(f'Multiple Engine sources inside one fixture corpus at {key}.')
        identity = source

        grade = grade_fixture_endurance(lanes[key],row)
        grades[key] = {
            'run':tuple(row[field] for field in LANE_FIELDS),
            'engineRef':source[0], 'engineSourceDigest':source[1], 'originalStatus':status,
            'fixtureEndurance':grade,
        }
    if not grades:
        raise ValueError('The fixture corpus is empty.')
    return grades


def summarize(grades):
    long_lanes = []
    statuses = Counter()
    fixture_statuses = Counter()
    for (case,lane), row in sorted(grades.items()):
        grade = row['fixtureEndurance']
        statuses[row['originalStatus']] += 1
        if grade:
            fixture_statuses[grade['status']] += 1
            long_lanes.append({'caseId':case,'lane':lane,**grade})
    return {
        'engineRef':next(iter(grades.values()))['engineRef'],
        'engineSourceDigest':next(iter(grades.values()))['engineSourceDigest'],
        'originalRowStatuses':dict(statuses),'enduranceStatuses':dict(fixture_statuses),
        'enduranceLanes':long_lanes,
    }


def compare_fixture_corpora(cases, baseline, candidate):
    """Compare matched lanes from the supplied immutable fixture contract."""
    lanes = contract_lanes(cases)
    before, after = grade_corpus(lanes,baseline),grade_corpus(lanes,candidate)
    if before.keys()!=after.keys():
        raise ValueError('The compared corpora need the same fixture lanes.')
    changes = []
    for case,lane in sorted(before):
        old, new = before[case,lane],after[case,lane]
        if old['run']!=new['run']:
            raise ValueError(f'Runner, Curator or wall budget differs for {(case,lane)}.')
        a,b = old['fixtureEndurance'],new['fixtureEndurance']
        if a and b and a['status']!=b['status']:
            changes.append({'caseId':case,'lane':lane,'before':a['status'],'after':b['status']})
    return {
        'schema':REPORT_SCHEMA,
        'scope':'synthetic fixture endurance',
        'coverage':{'contractLanes':len(lanes),'comparedLanes':len(before),
                    'missingLanes':[{'caseId':case,'lane':lane} for case,lane in sorted(lanes.keys()-before.keys())]},
        'baseline':summarize(before),'candidate':summarize(after),
        'changedEnduranceStatuses':changes,
    }

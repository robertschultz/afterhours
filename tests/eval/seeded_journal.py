"""Private, configuration-bound receipts for resumable seeded evaluations."""
from contextlib import contextmanager
import fcntl
from hashlib import sha256
from importlib import metadata, util
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


REQUIRED_CHECKS = frozenset(('guardedOpener','linkedOccurrences','commandsHaveAdvancingReadback',
                             'decoysWereOffered','genreAndEraDecoysRejected','openerEditionNotReplayed',
                             'uniqueWorks','handoffHorizon','adjacentArtistRotation','uniqueRecordings',
                             'genreContinued','pausedAtStop','cadenceWithinTwoSeconds',
                             'semanticMixerSignalOutsideFault'))


def digest(value):
    encoded = json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False)
    return sha256(encoded.encode()).hexdigest()


def revision(package, package_dir):
    """Record both the checkout revision and active Python source content."""
    package_dir = Path(package_dir).resolve()
    try:
        version = metadata.version(package.replace('_','-'))
    except metadata.PackageNotFoundError:
        version = None
    resolved = ''
    try:
        git = ['git','-C',str(package_dir)]
        tracked = subprocess.run([*git,'ls-files','--error-unmatch','__init__.py'], capture_output=True,check=False)
        if not tracked.returncode:
            resolved = subprocess.run([*git,'rev-parse','HEAD'],text=True,capture_output=True,check=False).stdout.strip()
    except OSError:
        pass
    if not re.fullmatch(r'[a-f0-9]{40,64}', resolved):
        try:
            direct = metadata.distribution(package.replace('_','-')).read_text('direct_url.json')
            resolved = (json.loads(direct or '{}').get('vcs_info') or {}).get('commit_id', '')
        except (metadata.PackageNotFoundError, ValueError, OSError):
            resolved = ''
    files = {str(file.relative_to(package_dir)):sha256(file.read_bytes()).hexdigest()
             for file in package_dir.rglob('*.py')}
    if not files:
        raise ValueError(f'Cannot identify the active {package} sources.')
    return {'commit':resolved if isinstance(resolved,str) and re.fullmatch(r'[a-f0-9]{40,64}',resolved) else None,
            'version':version,'sourceSHA256':digest(files)}


def run_manifest(root, fixture_bytes, cases, options):
    from hyphy_engine.paths import setting
    from seeded_work import policy as work_policy

    curator = util.find_spec('hyphy_curator')
    if curator is None or not curator.origin:
        raise ValueError('Hyphy Curator must be installed to identify this evaluation run.')
    evidence = [root/'scripts/eval-seeded-sets.py', root/'scripts/test_isolation.py',
                *sorted((root/'tests/eval').glob('*.py'))]
    audio_mode = getattr(options,'audio_mode','semantic')
    pcm_policy = {}
    if audio_mode == 'synthesized-pcm':
        try:
            from hyphy_engine.fixture_pcm import (RATE,SILENCE_DBFS,MAX_SILENCE_MS,LEVEL_HOLE_DB,MAX_LEVEL_HOLE_MS)
            pcm_policy = {'numpy':metadata.version('numpy'),'sampleRate':RATE,
                          'gatePolicy':{'silenceBelowDbfs':SILENCE_DBFS,'silenceAtMs':MAX_SILENCE_MS,
                                        'rmsDropDb':LEVEL_HOLE_DB,'rmsDropAtMs':MAX_LEVEL_HOLE_MS}}
        except (ImportError,metadata.PackageNotFoundError) as exc:
            raise ValueError('Synthesized PCM evaluations need their optional audio dependencies.') from exc
    return {
        'schema':1,
        'fixturesSHA256':sha256(fixture_bytes).hexdigest(),
        'selection':[{'id':case['id'],'sha256':digest(case)} for case in cases],
        'engine':revision('hyphy_engine',root/'src/hyphy_engine'),
        'curator':revision('hyphy_curator',Path(curator.origin).parent),
        'runnerSHA256':digest({str(path.relative_to(root)):sha256(path.read_bytes()).hexdigest()
                              for path in evidence}),
        'python':list(sys.version_info[:3]),
        'audioMode':audio_mode,
        **({'workClock':work_policy()} if getattr(options,'scheduled_fixture_work',False) else {}),
        **({'pcmPolicy':pcm_policy} if pcm_policy else {}),
        'handoffs':options.handoffs,
        'entrySecondsOverride':options.entry_seconds,
        'forceTimedOpening':options.timed_opening,
        'dropAfter':options.drop_after,
        'timeoutSeconds':options.timeout,
        'fourDeck':setting('FOUR_DECK') == '1',
    }


def open_private(path, flags):
    fd = os.open(path,flags | os.O_NOFOLLOW,0o600)
    try:
        details = os.fstat(fd)
        if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid()
                or details.st_mode & 0o077):
            raise ValueError(f'Use an owner-only regular file for {path.name}.')
        return os.fdopen(fd,'r+b' if flags & os.O_RDWR else 'rb')
    except BaseException:
        os.close(fd)
        raise


def write_durable(file, contents):
    file.write(contents)
    file.flush()
    os.fsync(file.fileno())


def fixture_seconds(value):
    return type(value) in (int,float) and 0 <= value <= sys.float_info.max


def retains_opening_brief(prompt, resolved):
    from hyphy_engine.playback_requests import normalized_intent

    original = normalized_intent(prompt)
    actual = normalized_intent(resolved) if isinstance(resolved,str) else None
    return bool(original and actual and original in actual)


def advancing_pairs(starts):
    if not isinstance(starts,list) or any(
            not isinstance(row,dict) or not isinstance(row.get('recordingId'),str) or not row['recordingId']
            or type(row.get('deck')) is not int or row['deck'] not in (1,2,3,4)
            or not all(fixture_seconds(row.get(key)) for key in ('commandAt','firstAdvancingReadAt'))
            or row['firstAdvancingReadAt'] < row['commandAt'] for row in starts):
        raise ValueError('The synthesized PCM receipt has invalid advancing deck evidence.')
    return {(before['recordingId'],incoming['recordingId']):(index,before,incoming)
            for index,(before,incoming) in enumerate(zip(starts,starts[1:]))}


def pcm_metrics(row, policy):
    start, end = row.get('blendStartAt'), row.get('blendEndAt')
    frames, clipped = row.get('blendSampleFrames'), row.get('clippedSampleFrames')
    silence, drop = row.get('longestSilenceMs'), row.get('longestRmsDropMs')
    rate = policy['sampleRate']
    if (not fixture_seconds(start) or not fixture_seconds(end) or not 0 < end-start <= 120
            or any(type(count) is not int or count < 0 for count in (frames,clipped,silence,drop))
            or not 0 <= clipped <= frames or not 0 < frames <= rate*120+3):
        raise ValueError('The synthesized PCM handoff has invalid sample or blend metrics.')
    # Sample boundaries use the unrounded clock, while linked receipts publish
    # both endpoints rounded to four decimal places.
    if abs(frames-(end-start)*rate) > 3 or max(silence,drop) > frames*1000/rate+1:
        raise ValueError('The synthesized PCM sample count or dropout does not match its blend duration.')
    gates = policy['gatePolicy']
    return {'noSilence':silence < gates['silenceAtMs'], 'noClipping':clipped==0, 'noRmsHole':drop < gates['rmsDropAtMs']}


class Journal:
    def __init__(self, file, manifest, cases):
        self.file, self.manifest, self.cases = file, manifest, cases
        self.run_id = digest(manifest)

    def validate(self, result, index):
        case = self.cases[index]
        if not isinstance(result,dict) or result.get('case') != case['id']:
            raise ValueError('The receipt identifies a different case.')
        if result.get('status') == 'runner-error':
            if isinstance(result.get('message'),str) and result['message'].strip():
                return
            raise ValueError('A runner error must include its failure reason.')
        expected = {'request':case['prompt'], 'source':case.get('source','voice'),
                    'entrySeconds':case.get('entrySeconds',30), 'timedOpening':case.get('timedOpening',False),
                    'targetHandoffs':self.manifest['handoffs']}
        if 'fixtureCadence' in case or 'entryCadence' in result:
            expected['entryCadence'] = case.get('fixtureCadence') or [expected['entrySeconds']]
        for name,default in (('fixtureProfile',None),('fixtureCadenceCoverage',False)):
            if name in case or name in result:
                expected[name] = case.get(name,default)
        if any(type(result.get(key)) is not type(value) or result[key] != value for key,value in expected.items()):
            raise ValueError('The receipt does not match the selected case settings.')
        if result.get('fixtureWorkClock') != self.manifest.get('workClock'):
            raise ValueError('The receipt does not match the fixture work clock.')
        checks = result.get('checks')
        required = set(REQUIRED_CHECKS)
        if expected['timedOpening']:
            required.add('declaredTimingPolicy')
        if case['opener'].get('startYear'):
            required.add('eraContinued')
        if self.manifest['dropAfter'] is not None:
            required.add('recoveredExactSuccessor')
        if 'openingTimingAnswer' in case:
            required.add('openingTimingConfirmed')
            timing = result.get('openingTiming')
            if (not isinstance(timing,dict) or type(timing.get('heldBeforeAnswer')) is not bool
                    or type(timing.get('confirmed')) is not bool
                    or type(timing.get('resolverCallsBeforeAnswer')) is not int
                    or type(timing.get('resolverCalls')) is not int
                    or not 0 <= timing['resolverCallsBeforeAnswer'] <= timing['resolverCalls']
                    or timing.get('answer') not in (None,case['openingTimingAnswer'])
                    or timing['confirmed'] and (not timing['heldBeforeAnswer']
                        or not isinstance(timing.get('question'),str) or not timing['question'].strip()
                        or timing.get('answer') != case['openingTimingAnswer']
                        or timing['resolverCallsBeforeAnswer'] != 0 or timing['resolverCalls'] != 1
                        or not retains_opening_brief(case['prompt'],timing.get('resolvedBrief')))
                    or not isinstance(checks,dict) or checks.get('openingTimingConfirmed') is not timing['confirmed']):
                raise ValueError('The receipt has inconsistent opening timing confirmation evidence.')
        handoffs = result.get('verifiedHandoffs')
        score = result.get('score')
        if (not isinstance(checks,dict) or not required <= checks.keys()
                or any(type(value) is not bool for value in checks.values())
                or type(handoffs) is not int or handoffs < 0
                or type(score) not in (int,float) or not math.isfinite(score) or not 0 <= score <= 10
                or type(checks.get('handoffHorizon')) is not bool
                or checks['handoffHorizon'] != (handoffs >= expected['targetHandoffs'])):
            raise ValueError('The receipt has inconsistent verdict or handoff evidence.')
        passed = all(checks.values())
        if self.manifest['audioMode'] == 'synthesized-pcm':
            passed = self.pcm_passed(result,case,expected,passed) and passed
        elif 'synthesizedPcm' in result or 'semanticStatus' in result:
            raise ValueError('A semantic run cannot reuse an audio receipt.')
        if result.get('status') != ('pass' if passed else 'fail'):
            raise ValueError('The receipt has an inconsistent verdict.')

    def pcm_passed(self, result, case, expected, semantic_passed):
        pcm = result.get('synthesizedPcm')
        policy = self.manifest['pcmPolicy']
        if (result.get('semanticStatus') != ('pass' if semantic_passed else 'fail') or not isinstance(pcm,dict)
                or pcm.get('targetHandoffs') != expected['targetHandoffs']
                or pcm.get('requestedEntrySeconds') != expected['entrySeconds']
                or pcm.get('requestedEntryCadence') != (case.get('fixtureCadence') or [expected['entrySeconds']])
                or pcm.get('sampleRate') != policy['sampleRate'] or pcm.get('gatePolicy') != policy['gatePolicy']
                or pcm.get('caseSeedSha256') != digest({'case':case,'handoffs':expected['targetHandoffs'],
                                                      'dropAfter':self.manifest['dropAfter']})
                or not isinstance(pcm.get('runId'),str) or not pcm['runId']
                or not isinstance(pcm.get('handoffs'),list)):
            raise ValueError('The synthesized PCM receipt does not match the run configuration.')
        if len(pcm['handoffs']) != result['verifiedHandoffs']:
            raise ValueError('The synthesized PCM receipt omits or adds reported handoffs.')
        pairs = advancing_pairs(result.get('advancingDeckReceipts'))
        measured = passed = 0
        previous = -1
        for row in pcm['handoffs']:
            if not isinstance(row,dict) or not all(isinstance(row.get(key),str) and row[key] for key in ('from','to')):
                raise ValueError('A synthesized PCM handoff lacks its exact recording pair.')
            if row.get('status') == 'unmeasured' and isinstance(row.get('reason'),str) and row['reason']:
                continue
            pair = row['from'],row['to']
            occurrence = pairs.get(pair)
            if occurrence is None or pair[0] == pair[1]:
                raise ValueError('The synthesized PCM handoff has no matching adjacent advancing recordings.')
            index, before, incoming = occurrence
            entry = round(incoming['firstAdvancingReadAt']-before['firstAdvancingReadAt'],4)
            if (index <= previous or {before['deck'],incoming['deck']} != {1,2}
                    or type(row.get('fromDeck')) is not int or row['fromDeck'] != before['deck']
                    or type(row.get('toDeck')) is not int or row['toDeck'] != incoming['deck']
                    or not fixture_seconds(row.get('incomingPlayAt')) or row['incomingPlayAt'] != incoming['commandAt']
                    or row.get('blendStartAt') != incoming['commandAt']
                    or not fixture_seconds(row.get('entrySeconds')) or row['entrySeconds'] != entry or entry <= 0):
                raise ValueError('The synthesized PCM handoff contradicts its advancing recordings, decks or clocks.')
            previous = index
            gates = row.get('gates')
            proof = row.get('pcmSha256')
            if (not isinstance(gates,dict) or set(gates) != {'noSilence','noClipping','noRmsHole'}
                    or any(type(value) is not bool for value in gates.values())
                    or gates != pcm_metrics(row,policy)
                    or not isinstance(proof,str) or not re.fullmatch(r'[a-f0-9]{64}',proof)
                    or row.get('status') != ('pass' if all(gates.values()) else 'fail')):
                raise ValueError('A synthesized PCM handoff lacks verified gate evidence.')
            measured += 1
            passed += int(all(gates.values()))
        success = passed == max(expected['targetHandoffs'],len(pcm['handoffs']))
        if (pcm.get('measuredHandoffs') != measured or pcm.get('passedHandoffs') != passed
                or pcm.get('status') != ('pass' if success else 'fail')):
            raise ValueError('The synthesized PCM verdict does not match its handoff evidence.')
        return success

    def provenance(self,index,result):
        return {'run':self.run_id,'slot':index,'caseSHA256':self.manifest['selection'][index]['sha256'],
                'resultSHA256':digest(result)}

    def append(self,index,result):
        self.validate(result,index)
        row = {**result,'journal':self.provenance(index,result)}
        write_durable(self.file,(json.dumps(row,allow_nan=False)+'\n').encode())

    def load(self):
        results = {}
        self.file.seek(0)
        offset = 0
        for number, raw in enumerate(self.file,1):
            try:
                row = json.loads(raw)
            except (ValueError,UnicodeDecodeError) as exc:
                if raw.endswith(b'\n'):
                    raise ValueError(f'Invalid completed JSONL line {number}.') from exc
                self.file.truncate(offset)
                self.file.flush()
                os.fsync(self.file.fileno())
                print(f'Discarded an interrupted JSONL write at line {number}.',file=sys.stderr)
                break
            stamp = row.pop('journal',None) if isinstance(row,dict) else None
            index = stamp.get('slot') if isinstance(stamp,dict) else None
            if (type(index) is not int or not 0 <= index < len(self.cases) or index in results
                    or stamp != self.provenance(index,row)):
                raise ValueError(f'Invalid, duplicate or foreign receipt on JSONL line {number}.')
            self.validate(row,index)
            results[index] = row
            offset += len(raw)
            if not raw.endswith(b'\n'):
                self.file.seek(0,os.SEEK_END)
                write_durable(self.file,b'\n')
                break
        self.file.seek(0,os.SEEK_END)
        return results


@contextmanager
def open_journal(path, manifest, cases, *, resume):
    sidecar = path.with_name(path.name+'.run.json')
    try:
        file = open_private(path,os.O_RDWR | os.O_CREAT | os.O_EXCL)
        created = True
    except FileExistsError:
        if not resume:
            raise ValueError('The JSONL file already exists. Use --resume or choose a new file.')
        file = open_private(path,os.O_RDWR)
        created = False
    with file:
        try:
            fcntl.flock(file,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('An evaluation already owns this JSONL file.') from exc
        if created:
            with open_private(sidecar,os.O_RDWR | os.O_CREAT | os.O_EXCL) as descriptor:
                write_durable(descriptor,(json.dumps(manifest,indent=2,allow_nan=False)+'\n').encode())
        else:
            try:
                with open_private(sidecar,os.O_RDONLY) as descriptor:
                    saved = json.load(descriptor)
            except (OSError,ValueError) as exc:
                raise ValueError('Resume needs the original valid JSONL run manifest.') from exc
            if digest(saved) != digest(manifest):
                raise ValueError('The JSONL run manifest differs. Use its original revisions, cases and settings.')
        journal = Journal(file,manifest,cases)
        yield journal, journal.load() if not created else {}

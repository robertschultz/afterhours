"""Seeded set journal unit tests with finite fixture files only."""
from contextlib import redirect_stdout
from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tests/eval'))
from seeded_journal import Journal, REQUIRED_CHECKS, digest, open_journal, run_manifest


class SeededJournalTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)/'cases.jsonl'
        self.cases = [
            {'id':'artist-a','prompt':'First artist','opener':{}},
            {'id':'title-b','prompt':'Second track','opener':{},'source':'typed','entrySeconds':60},
        ]
        self.manifest = {'selection':[{'id':case['id'],'sha256':digest(case)} for case in self.cases],
                         'handoffs':15,'audioMode':'semantic','engine':{'commit':'a'*40},
                         'curator':{'commit':'b'*40},'dropAfter':None}

    def result(self,index,passed=True):
        case = self.cases[index]
        return {'case':case['id'],'request':case['prompt'],'entrySeconds':case.get('entrySeconds',30),
                'source':case.get('source','voice'),'timedOpening':False,'targetHandoffs':15,
                'verifiedHandoffs':15 if passed else 10,'score':10 if passed else 9,
                'status':'pass' if passed else 'fail',
                'checks':{**dict.fromkeys(REQUIRED_CHECKS,True),'handoffHorizon':passed}}

    def test_append_in_completion_order_and_keep_failed_cases(self):
        with open_journal(self.path,self.manifest,self.cases,resume=False) as (journal,seen):
            self.assertFalse(seen)
            journal.append(1,self.result(1,False))
        with open_journal(self.path,self.manifest,self.cases,resume=True) as (journal,seen):
            self.assertEqual(seen,{1:self.result(1,False)})
            journal.append(0,self.result(0))
        with open_journal(self.path,self.manifest,self.cases,resume=True) as (_,seen):
            self.assertEqual(seen,{0:self.result(0),1:self.result(1,False)})
        self.assertEqual([row['case'] for row in map(json.loads,self.path.read_text().splitlines())],
                         ['title-b','artist-a'])
        self.assertEqual(self.path.stat().st_mode & 0o777,0o600)
        self.assertEqual(self.path.with_suffix('.jsonl.run.json').stat().st_mode & 0o777,0o600)

    def test_partial_write_is_removed_without_discarding_earlier_error_receipt(self):
        failure = {'case':'artist-a','status':'runner-error','message':'native fixture deadline'}
        with open_journal(self.path,self.manifest,self.cases,resume=False) as (journal,_):
            journal.append(0,failure)
        with self.path.open('ab') as file:
            file.write(b'{"case":"title-b",')
        with open_journal(self.path,self.manifest,self.cases,resume=True) as (journal,seen):
            self.assertEqual(seen,{0:failure})
            journal.append(1,self.result(1))
        self.assertEqual(len(self.path.read_text().splitlines()),2)

    def test_refuses_other_configuration_and_receipts(self):
        with open_journal(self.path,self.manifest,self.cases,resume=False) as (journal,_):
            journal.append(0,self.result(0))
        for change in ({'handoffs':30},{'audioMode':'synthesized-pcm'},{'engine':{'commit':'c'*40}}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError,'manifest differs'):
                with open_journal(self.path,{**self.manifest,**change},self.cases,resume=True):
                    pass
        original = self.path.read_text()
        self.path.write_text(original+original)
        with self.assertRaisesRegex(ValueError,'duplicate'):
            with open_journal(self.path,self.manifest,self.cases,resume=True):
                pass
        row = json.loads(original)
        row['verifiedHandoffs']=1
        self.path.write_text(json.dumps(row)+'\n')
        with self.assertRaisesRegex(ValueError,'foreign receipt'):
            with open_journal(self.path,self.manifest,self.cases,resume=True):
                pass

    def test_rejects_missing_manifest_or_concurrent_writer(self):
        self.path.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError,'original valid JSONL run manifest'):
            with open_journal(self.path,self.manifest,self.cases,resume=True):
                pass
        self.path.unlink()
        with open_journal(self.path,self.manifest,self.cases,resume=False):
            with self.assertRaisesRegex(ValueError,'already owns'):
                with open_journal(self.path,self.manifest,self.cases,resume=True):
                    pass

    def test_confirmed_opening_binds_the_actual_answer_and_pre_answer_hold(self):
        self.cases[0]['openingTimingAnswer'] = 'Play it now.'
        journal = Journal(None,self.manifest,self.cases)
        result = self.result(0)
        result['checks']['openingTimingConfirmed'] = True
        timing = {'question':'Play this now or plan for later?', 'heldBeforeAnswer':True,
                  'answer':'Play it now.', 'confirmed':True, 'resolverCallsBeforeAnswer':0,
                  'resolverCalls':1, 'resolvedBrief':'Start now with this set: first artist'}
        journal.validate({**result,'openingTiming':timing},0)
        for detail in ({'question':None}, {'heldBeforeAnswer':False}, {'answer':'Not now.'}, {'confirmed':False},
                       {'resolverCallsBeforeAnswer':1}, {'resolverCalls':2}, {'resolvedBrief':'Play it now.'}):
            with self.subTest(detail=detail), self.assertRaisesRegex(ValueError,'opening timing confirmation'):
                journal.validate({**result,'openingTiming':{**timing,**detail}},0)

    def test_manifest_binds_raw_cases_timing_and_audio_mode(self):
        options = SimpleNamespace(handoffs=15,entry_seconds=30,timed_opening=False,
                                  drop_after=None,timeout=90,audio_mode='semantic')
        pcm = SimpleNamespace(RATE=12000,SILENCE_DBFS=-65,MAX_SILENCE_MS=100,
                              LEVEL_HOLE_DB=16,MAX_LEVEL_HOLE_MS=250)
        with (patch('seeded_journal.revision',return_value={'commit':'a'*40}),
              patch('seeded_journal.util.find_spec',return_value=SimpleNamespace(origin=__file__)),
              patch('seeded_journal.metadata.version',return_value='2.4.0'),
              patch.dict(sys.modules,{'hyphy_engine.fixture_pcm':pcm})):
            baseline = run_manifest(ROOT,b'[]',self.cases,options)
            self.assertNotEqual(digest(baseline),digest(run_manifest(ROOT,b' []',self.cases,options)))
            options.audio_mode='synthesized-pcm'
            self.assertNotEqual(digest(baseline),digest(run_manifest(ROOT,b'[]',self.cases,options)))
            options.audio_mode='semantic'
            options.entry_seconds=60
            self.assertNotEqual(digest(baseline),digest(run_manifest(ROOT,b'[]',self.cases,options)))
            options.entry_seconds=30
            options.scheduled_fixture_work=True
            scheduled = run_manifest(ROOT,b'[]',self.cases,options)
            self.assertNotEqual(digest(baseline),digest(scheduled))
            with self.assertRaisesRegex(ValueError,'fixture work clock'):
                Journal(None,scheduled,self.cases).validate(self.result(0),0)
            Journal(None,scheduled,self.cases).validate({**self.result(0),'fixtureWorkClock':scheduled['workClock']},0)

    def pcm_result(self):
        self.cases[0].update(fixtureCadence=[30,60],timedOpening=True)
        self.manifest['selection'][0]['sha256'] = digest(self.cases[0])
        policy = {'silenceBelowDbfs':-65,'silenceAtMs':100,'rmsDropDb':16,'rmsDropAtMs':250}
        manifest = {**self.manifest,'audioMode':'synthesized-pcm','handoffs':2,
                    'pcmPolicy':{'sampleRate':12000,'gatePolicy':policy}}
        starts = [{'recordingId':recording,'deck':deck,'commandAt':at,'firstAdvancingReadAt':at+.12}
                  for recording,deck,at in (('a',1,0),('b',2,30),('c',1,90))]
        handoffs = [{'from':before['recordingId'],'to':incoming['recordingId'],
                     'fromDeck':before['deck'],'toDeck':incoming['deck'],
                     'incomingPlayAt':incoming['commandAt'],'blendStartAt':incoming['commandAt'],
                     'blendEndAt':incoming['commandAt']+8,'blendSampleFrames':96_000,
                     'entrySeconds':incoming['commandAt']-before['commandAt'],
                     'clippedSampleFrames':0,'longestSilenceMs':0,'longestRmsDropMs':0,
                     'pcmSha256':'a'*64,'gates':{'noSilence':True,'noClipping':True,'noRmsHole':True},
                     'status':'pass'} for before,incoming in zip(starts,starts[1:])]
        result = {**self.result(0),'timedOpening':True,'entryCadence':[30,60],'targetHandoffs':2,
                  'verifiedHandoffs':2,'advancingDeckReceipts':starts,'semanticStatus':'pass'}
        result['checks']['declaredTimingPolicy'] = True
        result['synthesizedPcm'] = {'runId':'isolated-set','sampleRate':12000,'gatePolicy':policy,
                                    'caseSeedSha256':digest({'case':self.cases[0],'handoffs':2,'dropAfter':None}),
                                    'requestedEntrySeconds':30,'requestedEntryCadence':[30,60],
                                    'targetHandoffs':2,'measuredHandoffs':2,'passedHandoffs':2,
                                    'status':'pass','handoffs':handoffs}
        return manifest,result

    def test_pcm_failure_is_independent_of_passing_semantic_checks(self):
        manifest, pcm_failed = self.pcm_result()
        pcm_failed['status'] = 'fail'
        pcm = pcm_failed['synthesizedPcm']
        pcm.update(measuredHandoffs=0,passedHandoffs=0,status='fail')
        pcm['handoffs'] = [{'from':row['from'],'to':row['to'],'status':'unmeasured','reason':'Missing blend coverage'}
                           for row in pcm['handoffs']]
        with open_journal(self.path,manifest,self.cases,resume=False) as (journal,_):
            without_pcm = {name:value for name,value in pcm_failed.items() if name!='synthesizedPcm'}
            with self.assertRaisesRegex(ValueError,'PCM receipt'):
                journal.append(0,without_pcm)
            with self.assertRaisesRegex(ValueError,'inconsistent verdict'):
                journal.append(0,{**pcm_failed,'status':'pass'})
            journal.append(0,pcm_failed)
        with open_journal(self.path,manifest,self.cases,resume=True) as (_,seen):
            self.assertEqual(seen,{0:pcm_failed})

    def test_pcm_receipts_require_consistent_cadence_and_exact_advancing_pairs(self):
        manifest, valid = self.pcm_result()
        journal = Journal(None,manifest,self.cases)
        for scenario in ('cadence','duplicate','reordered','wrong deck','wrong start','wrong interval','wrong count'):
            with self.subTest(scenario=scenario):
                result = deepcopy(valid)
                pcm = result['synthesizedPcm']
                rows = pcm['handoffs']
                if scenario=='cadence':
                    pcm['requestedEntryCadence'] = [60,30]
                elif scenario=='duplicate':
                    rows[1] = rows[0]
                elif scenario=='reordered':
                    rows.reverse()
                elif scenario=='wrong deck':
                    rows[0]['toDeck'] = 1
                elif scenario=='wrong start':
                    rows[0]['incomingPlayAt'] = 31
                elif scenario=='wrong interval':
                    rows[0]['entrySeconds'] = 28
                else:
                    rows.pop()
                    pcm.update(measuredHandoffs=1,passedHandoffs=1,status='fail')
                    result['status'] = 'fail'
                with self.assertRaisesRegex(ValueError,'synthesized PCM'):
                    journal.validate(result,0)
        journal.validate(valid,0)

    def test_pcm_receipts_require_finite_samples_and_metrics_that_support_gates(self):
        manifest, valid = self.pcm_result()
        journal = Journal(None,manifest,self.cases)
        valid['synthesizedPcm']['handoffs'][0].update(longestSilenceMs=80,longestRmsDropMs=240)
        journal.validate(valid,0)
        for change in ({'blendStartAt':float('nan')},{'blendEndAt':30},{'blendSampleFrames':0},
                       {'blendSampleFrames':1},{'clippedSampleFrames':1},{'longestSilenceMs':100},
                       {'longestRmsDropMs':250},{'longestRmsDropMs':-5}):
            with self.subTest(change=change):
                result = deepcopy(valid)
                result['synthesizedPcm']['handoffs'][0].update(change)
                with self.assertRaisesRegex(ValueError,'synthesized PCM'):
                    journal.validate(result,0)
        row = valid['synthesizedPcm']['handoffs'][0]
        row.update(clippedSampleFrames=1,status='fail')
        row['gates']['noClipping'] = False
        valid['synthesizedPcm'].update(passedHandoffs=1,status='fail')
        valid['status'] = 'fail'
        journal.validate(valid,0)
        row['longestSilenceMs'] = 8_100
        row['gates']['noSilence'] = False
        with self.assertRaisesRegex(ValueError,'does not match its blend duration'):
            journal.validate(valid,0)

    def test_validates_mixed_cadence_and_synthetic_coverage_directly(self):
        self.cases[0].update(fixtureCadence=[30,60],fixtureProfile=77,fixtureCadenceCoverage=True)
        self.manifest['selection'][0]['sha256'] = digest(self.cases[0])
        valid = {**self.result(0),'entryCadence':[30,60],'fixtureProfile':77,'fixtureCadenceCoverage':True}
        with open_journal(self.path,self.manifest,self.cases,resume=False) as (journal,_):
            for changed in ({'entryCadence':[60,30]},{'fixtureCadenceCoverage':False},{'fixtureProfile':78}):
                with self.subTest(changed=changed), self.assertRaisesRegex(ValueError,'case settings'):
                    journal.append(0,{**valid,**changed})
            journal.append(0,valid)

    def test_supervisor_persists_fast_receipt_then_resumes_without_rerunning_failures(self):
        spec = spec_from_file_location('seeded_eval_fixture',ROOT/'scripts/eval-seeded-sets.py')
        runner = module_from_spec(spec)
        path = sys.path[:]
        try:
            sys.path.insert(0,str(ROOT/'scripts'))
            spec.loader.exec_module(runner)
            fixtures = self.path.with_name('fixtures.json')
            fixtures.write_text(json.dumps(self.cases))
            arguments = ['eval-seeded-sets.py','--all','--handoffs','15','--workers','2',
                         '--fixtures',str(fixtures),'--jsonl',str(self.path)]
            fast_receipt = Event()
            append = Journal.append

            def confirmed_write(journal,index,result):
                append(journal,index,result)
                if index == 1:
                    fast_receipt.set()

            def worker(command, **options):
                case = command[command.index('--case')+1]
                snapshot = Path(command[command.index('--fixtures')+1])
                self.assertNotEqual(snapshot,fixtures)
                self.assertEqual(json.loads(snapshot.read_text()),self.cases)
                if case == 'artist-a':
                    self.assertTrue(fast_receipt.wait(timeout=3))
                    passes = True
                else:
                    passes = False
                index = 0 if passes else 1
                return SimpleNamespace(returncode=0,stdout=json.dumps(self.result(index,passes)))

            first, resumed = StringIO(), StringIO()
            with patch('seeded_journal.run_manifest',return_value=self.manifest):
                with (patch.object(sys,'argv',arguments),patch.object(runner.subprocess,'run',side_effect=worker),
                      patch.object(Journal,'append',new=confirmed_write),redirect_stdout(first)):
                    self.assertEqual(runner.main(),1)
                with (patch.object(sys,'argv',arguments+['--resume']),
                      patch.object(runner.subprocess,'run',side_effect=AssertionError('Completed case reran')),
                      redirect_stdout(resumed)):
                    self.assertEqual(runner.main(),1)
            self.assertEqual(first.getvalue(),resumed.getvalue())
            self.assertEqual([row['case'] for row in map(json.loads,self.path.read_text().splitlines())],
                             ['title-b','artist-a'])
        finally:
            sys.path[:] = path

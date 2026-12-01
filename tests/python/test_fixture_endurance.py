import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from hyphy_engine.fixture_endurance import (
    ADDITIONS, CLOCK_SOURCE, CORPUS_SCHEMA, HANDOFFS, LINK_SOURCE, TIMING, TRACK_SOURCE,
    case_digest, compare_fixture_corpora, grade_fixture_endurance,
)


CASE = {'id':'fixture','scenario':'long-run','lane':'cold','fixture':{'minimumActiveSeconds':7200},'acceptance':[
    {'metric':TIMING,'operator':'gte','expected':7000,'source':'native.decks'},
    {'metric':HANDOFFS,'operator':'gte','expected':2,'source':'native.handoffs'},
    {'metric':ADDITIONS,'operator':'gte','expected':2,'source':'engine.queue'},
]}


def proof():
    ids = ['fixture:'+key*64 for key in 'abc']
    tracks = [{'id':i,'source':TRACK_SOURCE} for i in ids]
    transitions = [{'from':a,'to':b,'verified':True,'evidenceSource':LINK_SOURCE} for a,b in zip(ids,ids[1:])]
    transport = {'mode':'semantic-deck-fixture','fixtureFinishReason':'fixture-coverage-reached',
                 'startCount':3,'firstDispatch':{'at':0.5,'recordingId':ids[0],'kind':'start'},
                 'syntheticElapsedSeconds':7200.5,'lastDeckStates':[False,False],'phase':'stopped',
                 'setupHorizonReached':True}
    return {'status':'partial','tracks':tracks,'transitions':transitions,
            'observations':{TIMING:{'value':7200,'source':CLOCK_SOURCE},ADDITIONS:{'value':2,'source':'engine.queue'},
                            HANDOFFS:{'value':2,'source':'engine.fixture-deck-readback'}},
            'assertions':[{'metric':TIMING,'observed':7200,'source':'native.decks','status':'unverified'},
                          {'metric':'audio.masterGapCount','source':'audio.master','status':'unverified'},
                          {'metric':'judge.mixQuality','source':'judge.mix','status':'unverified'}],
            'evidence':{'transport':transport,'tracks':copy.deepcopy(tracks),'transitions':copy.deepcopy(transitions),
                        'lane':{'requiredPlaybackSeconds':7200,'handoffHorizon':2,'requiredNewCommittedTracks':2}}}


def replace_edges(row, edges):
    row['transitions'] = edges
    row['evidence']['transitions'] = copy.deepcopy(edges)
    row['observations'][HANDOFFS]['value'] = sum(edge.get('verified') is True for edge in edges)


class EnduranceTests(unittest.TestCase):
    def test_complete_linked_coverage_never_upgrades_native_acceptance(self):
        row = proof()
        grade = grade_fixture_endurance(CASE,row)
        self.assertEqual(grade['status'],'pass')
        self.assertEqual(grade['observed']['linkedHandoffs'],2)
        self.assertEqual(set(grade['approval'].values()),{'unverified'})
        self.assertEqual(row['status'],'partial')
        self.assertTrue(all(check['status']=='unverified' for check in row['assertions']))

    def test_measured_clock_not_wall_or_meter_claim_drives_duration(self):
        row = proof()
        row['observations'][TIMING]['value'] = row['assertions'][0]['observed'] = 1610.4
        row['evidence']['transport']['fixtureFinishReason'] = 'fixture-engine-settled'
        row['evidence']['transport']['setupHorizonReached'] = False
        outcome = grade_fixture_endurance(CASE,row)
        self.assertEqual(outcome['status'],'fail')
        self.assertIn('duration floor',outcome['reasons'][0])
        self.assertEqual(outcome['observed']['activeSeconds'],1610.4)
        self.assertEqual(outcome['required']['activeSeconds'],7200)
        row['observations'][TIMING]['source'] = 'synthetic elapsed time'
        self.assertEqual(grade_fixture_endurance(CASE,row)['status'],'unverified')

    def test_reason_and_terminal_owner_must_attest_completed_coverage(self):
        for finish in ('fixture-engine-settled','synthetic-safety-limit','hold-resume-check-failed'):
            with self.subTest(finish=finish):
                row = proof()
                row['evidence']['transport']['fixtureFinishReason'] = finish
                self.assertEqual(grade_fixture_endurance(CASE,row)['status'],'fail')
        for changes in ({'setupHorizonReached':False},{'lastDeckStates':[False,True]},{'phase':'takeover'}):
            with self.subTest(changes=changes):
                row = proof()
                row['evidence']['transport'].update(changes)
                self.assertEqual(grade_fixture_endurance(CASE,row)['status'],'fail')
        row = proof()
        row['evidence']['transport']['fixtureFinishReason'] = 'fixture-wall-deadline'
        self.assertEqual(grade_fixture_endurance(CASE,row)['status'],'runner-error')
        self.assertEqual(grade_fixture_endurance(CASE,{'status':'runner-error'})['status'],'runner-error')

    def test_handoff_count_cannot_satisfy_swapped_or_wrong_occurrences(self):
        row = proof()
        a,b = row['transitions']
        variants = ([b,a],[a,a],[a,{**b,'to':'fixture:'+'d'*64}],
                    [a,{**b,'verified':False}],[a,b,{**b,'verified':True}],
                    [a,{**b,'evidenceSource':'native provider'}])
        for edges in variants:
            with self.subTest(edges=edges):
                replace_edges(row,edges)
                verdict = grade_fixture_endurance(CASE,row)
                self.assertEqual(verdict['status'],'fail')
                self.assertIn('played occurrences', ' '.join(verdict['reasons']))

    def test_a_started_recording_without_exact_confirmed_link_is_not_coverage(self):
        row = proof()
        recording = {'id':'fixture:'+'d'*64,'source':TRACK_SOURCE}
        row['tracks'].append(recording)
        row['evidence']['tracks'].append(recording)
        row['evidence']['transport']['startCount'] += 1
        grade = grade_fixture_endurance(CASE,row)
        self.assertEqual(grade['status'],'fail')
        self.assertEqual(grade['observed']['linkedHandoffs'],2)

    def test_mismatch_between_archive_copies_or_scalar_sources_is_unverified(self):
        for change in ('conflicting-clock','impossible-clock','wrong-first','wrong-start-count',
                       'conflicting-edges','mismatched-handoff-count','mismatched-contract'):
            with self.subTest(change=change):
                row = proof()
                timer = row['evidence']['transport']
                if change=='conflicting-clock': row['assertions'][0]['observed'] = 7199
                if change=='impossible-clock': row['observations'][TIMING]['value'] = 7600
                if change=='wrong-first': timer['firstDispatch']['recordingId'] = 'unrelated'
                if change=='wrong-start-count': timer['startCount'] = 4
                if change=='conflicting-edges': row['evidence']['transitions'][0]['to'] = 'wrong'
                if change=='mismatched-handoff-count': row['observations'][HANDOFFS]['value'] = 500
                if change=='mismatched-contract': row['evidence']['lane']['requiredPlaybackSeconds'] -= 400
                self.assertEqual(grade_fixture_endurance(CASE,row)['status'],'unverified')

    def test_zero_starts_fails_without_inventing_clock_evidence(self):
        row = proof()
        row.update(tracks=[],transitions=[],observations={},assertions=[])
        row['evidence'].update(tracks=[],transitions=[])
        row['evidence']['transport'].update(startCount=0,firstDispatch=None,phase='idle',
            syntheticElapsedSeconds=0,fixtureFinishReason='fixture-engine-settled',setupHorizonReached=False)
        grade = grade_fixture_endurance(CASE,row)
        self.assertEqual(grade['status'],'fail')
        self.assertEqual(grade['observed']['activeSeconds'],0.0)
        self.assertEqual(grade['observed']['linkedHandoffs'],0)

    def test_nonendurance_cases_do_not_inherit_endurance_requirements(self):
        quick = {**CASE,'scenario':'cold-idle','fixture':{},'acceptance':[]}
        self.assertIsNone(grade_fixture_endurance(quick,proof()))


def archive_row(case=CASE, *, engine='a', lane='cold', budget=435, proof_data=None):
    row = {**(proof() if proof_data is None else proof_data), 'schema':CORPUS_SCHEMA,
           'runnerDigest':'b'*64,'caseId':case['id'],'lane':lane,'engineRef':engine*40,
           'engineSourceDigest':engine*64,'curatorPin':{},'curatorCommit':'c'*40,
           'workerBudgetSeconds':budget}
    row['fixtureDigest'] = case_digest(case,row)
    return row


class CorpusComparisonTests(unittest.TestCase):
    def test_match_preserves_original_status_and_reports_a_measured_regression(self):
        old = archive_row()
        cut_short = proof()
        cut_short['observations'][TIMING]['value'] = cut_short['assertions'][0]['observed'] = 1610.4
        cut_short['evidence']['transport'].update(fixtureFinishReason='fixture-engine-settled',
                                                setupHorizonReached=False)
        new = archive_row(engine='d',proof_data=cut_short)
        comparison = compare_fixture_corpora([CASE],[old],[new])
        self.assertEqual(comparison['baseline']['enduranceStatuses'],{'pass':1})
        self.assertEqual(comparison['candidate']['enduranceStatuses'],{'fail':1})
        self.assertEqual(comparison['candidate']['originalRowStatuses'],{'partial':1})
        self.assertEqual(comparison['changedEnduranceStatuses'],[
            {'caseId':CASE['id'],'lane':'cold','before':'pass','after':'fail'},
        ])
        self.assertNotIn(old['tracks'][0]['id'],json.dumps(comparison))
        self.assertEqual(set(comparison['candidate']['enduranceLanes'][0]['approval'].values()),{'unverified'})

    def test_mismatched_contract_or_lane_and_worker_budget_are_rejected(self):
        old = archive_row()
        with self.assertRaisesRegex(ValueError,'Archived case contract differs'):
            compare_fixture_corpora([{**CASE,'fixture':{'minimumActiveSeconds':6000}}],[old],[old])
        with self.assertRaisesRegex(ValueError,'Duplicate or unexpected'):
            compare_fixture_corpora([CASE],[old,old],[old])
        with self.assertRaisesRegex(ValueError,'unique non-empty case IDs'):
            compare_fixture_corpora([CASE,CASE],[old],[old])
        with self.assertRaisesRegex(ValueError,'Missing or invalid source'):
            compare_fixture_corpora([CASE],[{**old,'engineSourceDigest':'approximate'}],[old])
        with self.assertRaisesRegex(ValueError,'wall budget differs'):
            compare_fixture_corpora([CASE],[old],[archive_row(engine='d',budget=315)])

    def test_intentional_subset_reports_uncompared_lanes(self):
        paired = {**CASE,'lane':'paired'}
        old, new = archive_row(paired),archive_row(paired,engine='d')
        result = compare_fixture_corpora([paired],[old],[new])
        self.assertEqual(result['coverage'],{'contractLanes':2,'comparedLanes':1,
                         'missingLanes':[{'caseId':CASE['id'],'lane':'replay'}]})
        replay = archive_row(paired,engine='d',lane='replay')
        with self.assertRaisesRegex(ValueError,'same fixture lanes'):
            compare_fixture_corpora([paired],[old],[replay])
        with self.assertRaisesRegex(ValueError,'Multiple Engine sources'):
            compare_fixture_corpora([paired],[old,replay],[new,replay])

    def test_standalone_command_reports_hashes_and_measured_regression_exit_status(self):
        script = Path(__file__).resolve().parents[2]/'scripts/regrade-fixture-corpus.py'
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cases, before, after = root/'cases.json',root/'before.jsonl',root/'after.jsonl'
            cases.write_text(json.dumps({'cases':[CASE]}))
            before.write_text(json.dumps(archive_row())+'\n')
            after.write_text(json.dumps(archive_row(engine='d'))+'\n')
            command = [sys.executable,'-B',str(script),str(cases),str(before),str(after)]
            passed = subprocess.run(command,capture_output=True,text=True)
            self.assertEqual(passed.returncode,0,passed.stderr)
            self.assertEqual(json.loads(passed.stdout)['inputSHA256']['baseline'],
                             hashlib.sha256(before.read_bytes()).hexdigest())
            cut_short = proof()
            cut_short['observations'][TIMING]['value'] = cut_short['assertions'][0]['observed'] = 7199
            after.write_text(json.dumps(archive_row(engine='d',proof_data=cut_short))+'\n')
            failed = subprocess.run(command,capture_output=True,text=True)
            self.assertEqual(failed.returncode,1,failed.stderr)
            self.assertEqual(json.loads(failed.stdout)['candidate']['enduranceStatuses'],{'fail':1})
            after.write_text(json.dumps({**archive_row(engine='d'),'fixtureDigest':'wrong'})+'\n')
            invalid = subprocess.run(command,capture_output=True,text=True)
            self.assertEqual(invalid.returncode,2,invalid.stderr)
            self.assertIn('Archived case contract differs',invalid.stderr)
            oversized = archive_row(engine='d')
            oversized['evidence']['transport']['syntheticElapsedSeconds'] = 10 ** 310
            after.write_text(json.dumps(oversized)+'\n')
            invalid = subprocess.run(command,capture_output=True,text=True)
            self.assertEqual(invalid.returncode,2,invalid.stderr)
            self.assertNotIn('Traceback',invalid.stderr)


if __name__=='__main__':
    unittest.main()

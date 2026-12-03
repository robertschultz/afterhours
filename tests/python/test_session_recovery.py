"""Durable queue recovery with native transport and provider calls forbidden."""
import copy,json,stat,tempfile,threading,unittest
import sys
from pathlib import Path
from unittest.mock import patch
from hyphy_engine.catalog_browser import CatalogBrowser, context
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.library_actions import library_action
from hyphy_engine.session_recovery import AUDIT_HISTORY_ROWS, MAX_BYTES, VERSION, SessionRecovery, recovery_state, restore_explicit_set
from hyphy_engine.vdj_catalog import identity
from hyphy_engine.vdj_session import DJSession


def session():
    s=DJSession(threading.Lock(),client_factory=lambda *a,**k:(_ for _ in ()).throw(AssertionError('No transport')))
    tracks=[{'id':'virtualdj:'+identity(str(i)),'title':str(i),'artist':'Fixture','bpm':125,
             'engine':{'selection_id':identity(str(i)),'folder_id':identity('origin-'+str(i))}} for i in range(4)]
    s.restore({'candidates':tracks,'order':tracks,'catalogFolder':{'id':identity('current')}})
    return s


class RecoveryTests(unittest.TestCase):
    def test_no_automatic_queue_recovery_still_restores_native_opening_hold(self):
        from hyphy_engine import server

        class BeforeHTTP(Exception):
            pass

        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            recovery=SessionRecovery(root/'native-set.json')
            recovery.arm_solo_opening()
            recovery.path.write_text('This automatic queue file must not be read.')
            target=DJSession(threading.Lock(),
                             client_factory=lambda *a,**k:self.fail('Startup must not touch native playback.'))
            self.addCleanup(target.crate.close)
            with (patch.object(sys,'argv',['engine','--no-recovery']),patch.object(server,'RUNTIME',root),
                  patch.object(server,'DJ_SESSION',target),
                  patch.object(server.DJ_AGENT,'restore_settings',side_effect=BeforeHTTP),
                  patch.object(SessionRecovery,'restore',side_effect=AssertionError('Automatic recovery is disabled.'))):
                with self.assertRaises(BeforeHTTP):
                    server.main()
            self.assertTrue(target.state['cleanupPending']['soloOpening'])
            self.assertIsNone(target.state['startup'])
            self.assertIsNotNone(target.solo_opening_recovery)

    def test_solo_projection_cannot_reappear_through_the_saved_queue(self):
        with tempfile.TemporaryDirectory() as directory:
            source=session()
            self.addCleanup(source.crate.close)
            source.update(resumeBlocked=True,cleanupPending={'soloOpening':True,'unknown':True})
            recovery=SessionRecovery(Path(directory)/'native-set.json')
            recovery.save(source)
            row=json.loads(recovery.path.read_bytes())
            self.assertTrue(row['session']['cleanupPending']['soloOpening'])
            target=DJSession(threading.Lock(),
                             client_factory=lambda *a,**k:self.fail('Restore must not touch native playback.'))
            self.addCleanup(target.crate.close)
            self.assertTrue(recovery.restore(target)['restored'])
            self.assertTrue(target.state['resumeBlocked'])
            self.assertEqual(target.state['cleanupPending'],{'ramps':[],'unknown':True})

    def single_opening(self):
        source = session()
        self.addCleanup(source.crate.close)
        track = source.state['order'][0]
        source.update(candidates=[track], order=[track], index=0, phase='stopped',
                      setlist={'allowReorder': False, 'lockedIds': [track['id']], 'sourceById': {track['id']: 'planner'}},
                      analysis={'cueVersion': 'old'}, aiReview={'appliedToPlayback': True}, resumeBlocked=True,
                      cleanupPending={'unknown': True}, telemetry={'decks': [{'playing': True}]})
        source.availability.record(track['id'], 'native-stream-rejected', 'Previous provider stream failure.')
        return source, track

    def assert_catalog_only_opening(self, state, track):
        self.assertEqual(state['recoveryRemainder'], [{key: track[key] for key in ('id', 'title', 'artist')}])
        self.assertEqual([row['id'] for row in state['candidates']], [track['id']])
        self.assertEqual(state['setlist'], {'allowReorder': False, 'lockedIds': [], 'sourceById': {}})
        self.assertEqual(state['order'], [])
        self.assertEqual(state['index'], -1)
        self.assertFalse(state['active'])
        self.assertTrue(state['resumeBlocked'])
        self.assertIsNone(state['telemetry'])
        self.assertIsNone(state['analysis'])
        self.assertIsNone(state['aiReview'])
        self.assertIsNone(state['executionPlan'])

    def test_single_record_checkpoint_remains_catalog_only_across_two_restarts(self):
        source, track = self.single_opening()
        with tempfile.TemporaryDirectory() as directory:
            store = SessionRecovery(Path(directory) / 'queue.json')
            for current in range(2):
                target = session()
                self.addCleanup(target.crate.close)
                # Automatic checkpoint start takes exactly this path.
                store.save(source)
                receipt = store.restore(target)
                self.assertTrue(receipt['restored'], current)
                self.assertEqual(receipt['status'], 'catalog-only')
                self.assertEqual(receipt['remainingInCatalog'], 1)
                self.assertFalse(receipt['autoplay'])
                self.assert_catalog_only_opening(target.snapshot(), track)
                self.assertEqual(target.availability.snapshot(), source.availability.snapshot())
                source = target

    def test_explicit_single_record_snapshot_or_archive_restores_without_transport(self):
        source, track = self.single_opening()
        saved = recovery_state(source)
        # An archive includes the selected record; the catalog is authoritative for its metadata.
        saved['order'][0]['title'] = 'Stale display name'
        for restore in (saved, {'final': saved}):
            with self.subTest(wrapped='final' in restore):
                target = session()
                self.addCleanup(target.crate.close)
                self.assert_catalog_only_opening(restore_explicit_set(target, restore), track)
                self.assertEqual(target.availability.snapshot(), source.availability.snapshot())

    def test_explicit_single_record_missing_from_catalog_leaves_session_unchanged(self):
        source, _ = self.single_opening()
        saved = recovery_state(source)
        saved['order'][0]['id'] = 'virtualdj:' + identity('different')
        target = session()
        self.addCleanup(target.crate.close)
        before = target.snapshot()
        with self.assertRaisesRegex(ValueError, 'missing from the catalog'):
            restore_explicit_set(target, saved)
        self.assertEqual(target.snapshot(), before)

    def test_explicit_restore_keeps_exact_order_when_saved_cues_are_stale(self):
        source, target = session(), session()
        self.addCleanup(source.crate.close)
        self.addCleanup(target.crate.close)
        source.update(order=list(reversed(source.state['order'])), analysis={'cueVersion':'old'})
        saved = source.snapshot()

        result = restore_explicit_set(target, {'final':saved})

        self.assertEqual(result['order'], saved['order'])
        self.assertEqual(result['phase'], 'stopped')
        self.assertIsNone(result['analysis'])
        self.assertIsNone(result['executionPlan'])
        self.assertIn('analysis needs refreshing', result['message'])
        self.assertEqual(saved['analysis'], {'cueVersion':'old'})

    def test_explicit_paused_long_snapshot_restores_exact_tail_and_played_history(self):
        source = self.long_session(index=8, size=13, extras=43, rolling=True)
        self.addCleanup(source.crate.close)
        original = source.state['order']
        prior = {key: source.state['candidates'][-1][key] for key in ('id','title','artist')}
        source.update(active=False, phase='stopped', telemetry=None, recoveryHistory=[prior], mixStyle='phrase',
                      analysis={'cueVersion':'old'}, aiReview={'appliedToPlayback':True},
                      setlist={'allowReorder':False, 'lockedIds':[original[1]['id'],original[9]['id']],
                               'sourceById':{track['id']:'operator' for track in original}},
                      tempoTargets=[{'trackId':original[i]['id'], 'bpm':125} for i in (2,9)])
        saved = source.snapshot()
        self.assertEqual(len(saved['candidates']),56)
        for payload in (saved, {'final':saved}):
            with self.subTest(wrapped='final' in payload):
                target = session()
                self.addCleanup(target.crate.close)
                result = restore_explicit_set(target,payload)
                self.assertEqual(result['order'],original[8:])
                self.assertEqual([row['id'] for row in result['recoveryHistory']],
                                 [prior['id']] + [track['id'] for track in original[:8]])
                self.assertEqual(result['setlist']['lockedIds'],[original[9]['id']])
                self.assertEqual(set(result['setlist']['sourceById']),{track['id'] for track in original[8:]})
                self.assertEqual(result['tempoTargets'],[{'trackId':original[9]['id'],'bpm':125}])
                self.assertEqual(len(result['candidates']),48)
                self.assertFalse({track['id'] for track in original[:8]} &
                                 {track['id'] for track in result['candidates']})
                self.assertEqual(result['index'],-1)
                self.assertEqual(result['phase'],'stopped')
                self.assertFalse(result['active'])
                for field in ('analysis','aiReview','executionPlan','telemetry'):
                    self.assertIsNone(result[field])
                self.assertIn('remaining 5 records',result['message'])
        self.assertEqual(saved['setlist']['lockedIds'],[original[1]['id'],original[9]['id']])

    def test_explicit_paused_long_snapshot_rejects_ambiguous_or_invalid_boundary(self):
        source = self.long_session(index=5, size=15)
        target = session()
        self.addCleanup(source.crate.close)
        self.addCleanup(target.crate.close)
        source.update(active=False, phase='stopped', telemetry=None)
        valid = source.snapshot()
        before = target.snapshot()
        for change in ({'index':None}, {'index':True}, {'index':-1}, {'index':0}, {'index':2}, {'index':15},
                       {'active':None}, {'active':True}, {'phase':None}, {'phase':'playing'}):
            with self.subTest(change=change):
                with self.assertRaisesRegex(ValueError,'boundary'):
                    restore_explicit_set(target,{**valid,**change})
                self.assertEqual(target.snapshot(),before)
        forged = copy.deepcopy(valid)
        forged['candidates'][0]['engine']['selection_id'] = identity('unrelated')
        with self.assertRaisesRegex(ValueError,'identity'):
            restore_explicit_set(target,forged)
        self.assertEqual(target.snapshot(),before)

    def test_explicit_completed_long_snapshot_does_not_recover_last_played_record(self):
        source = self.long_session(index=12, size=13, extras=0)
        target = session()
        self.addCleanup(source.crate.close)
        self.addCleanup(target.crate.close)
        source.update(active=False, phase='completed', telemetry=None)
        before = target.snapshot()
        with self.assertRaisesRegex(ValueError,'confirmed stopped boundary'):
            restore_explicit_set(target,source.snapshot())
        self.assertEqual(target.snapshot(),before)

    def test_explicit_paused_long_snapshot_retains_one_final_record_in_catalog(self):
        source = self.long_session(index=12, size=13, extras=0)
        target = session()
        self.addCleanup(source.crate.close)
        self.addCleanup(target.crate.close)
        source.update(active=False, phase='stopped', telemetry=None)
        # Use the same input for the raw runtime and durable-window paths.
        for saved in (source.snapshot(), recovery_state(source)):
            with self.subTest(compacted='recoveryWindow' in saved):
                result = restore_explicit_set(target,{'final':saved})
                tail = source.state['order'][-1]
                self.assertEqual(result['order'],[])
                self.assertEqual(result['recoveryRemainder'],[{key:tail[key] for key in ('id','title','artist')}])
                self.assertEqual(len(result['recoveryHistory']),12)
                self.assertIn(tail['id'],[track['id'] for track in result['candidates']])
                self.assertFalse(result['active'])
                self.assertEqual(result['index'],-1)
                self.assertIsNone(result['telemetry'])
                self.assertIsNone(result['executionPlan'])
                self.assertIn('final remaining',result['message'])

    def long_session(self, index=24, size=28, extras=4, rolling=False):
        source = session()
        tracks = [{'id':'virtualdj:'+identity('long-'+str(i)), 'title':f'House record {i}',
                   'artist':'Fixture', 'bpm':125,
                   'engine':{'selection_id':identity('long-'+str(i)), 'folder_id':identity('long-folder')}}
                  for i in range(size+extras)]
        source.update(candidates=tracks, order=tracks[:size], active=True, phase='playing', index=index,
                      telemetry={'decks':[{'playing':True}]}, executionPlan={'applied':True},
                      rollingQueue={'status':'playing'} if rolling else None)
        return source

    def legacy_window(self, source):
        state = recovery_state(source)
        order = source.state['order']
        index = source.state['index']
        state.update(order=copy.deepcopy(order), candidates=copy.deepcopy(source.state['candidates']),
                     recoveryHistory=[], recoveryWindow={
                         'heardIds':[track['id'] for track in order[:index]],
                         'remainingIds':[track['id'] for track in order[index:]],
                     })
        state.pop('recoveryHistoryTruncated')
        return state

    def test_checkpoint_keeps_provider_punctuation_out_of_native_search(self):
        source = session()
        for bucket in ('candidates', 'order'):
            source.state[bucket][0]['artist'] = 'Nat "King" Cole'
            source.state[bucket][1]['artist'] = 'AC/DC'
            source.state[bucket][2].update(artist='[]', title='Fallback title')
        with tempfile.TemporaryDirectory() as directory:
            store = SessionRecovery(Path(directory) / 'queue.json')
            store.save(source)
            target = session()
            receipt = store.restore(target)
        self.assertTrue(receipt['restored'])
        self.assertEqual(target.state['order'], source.state['order'])
        self.assertEqual([target.positions[t['id']]['query'] for t in target.state['order'][:3]],
                         ['Nat King Cole', 'AC DC', 'Fallback title'])
        self.assertFalse(target.state['active'])

    def test_long_checkpoint_restores_remaining_queue_and_auditable_history_without_authority(self):
        source=self.long_session();original=copy.deepcopy(source.state['order'])
        with tempfile.TemporaryDirectory() as directory:
            store=SessionRecovery(Path(directory)/'queue.json');store.save(source)
            stored=json.loads(store.path.read_text())['session']
            self.assertEqual(stored['order'], original[24:])
            self.assertEqual(stored['recoveryWindow']['heardCount'], 24)
            self.assertEqual(stored['recoveryWindow']['remainingIds'], [t['id'] for t in original[24:]])
            self.assertEqual([t['id'] for t in stored['recoveryHistory']], [t['id'] for t in original[:24]])
            target=session();receipt=store.restore(target);restored=target.snapshot()
            self.assertEqual(receipt['status'],'needs-analysis');self.assertEqual(receipt['playedHistoryCount'],24)
            self.assertEqual(restored['order'],original[24:])
            self.assertEqual([t['id'] for t in restored['recoveryHistory']]+[t['id'] for t in restored['order']],
                             [t['id'] for t in original])
            self.assertFalse(restored['active']);self.assertEqual(restored['phase'],'stopped')
            self.assertEqual(restored['index'],-1);self.assertIsNone(restored['telemetry']);self.assertIsNone(restored['executionPlan'])
            self.assertIsNone(restored['analysis']);self.assertIsNone(restored['aiReview'])
            from hyphy_engine.dj_agent import DJAgent
            agent=DJAgent(target);self.assertIsNone(agent.snapshot()['curation']);self.assertEqual(agent.remaining,0)
            # A subsequent checkpoint preserves the audit metadata too.
            store.save(target);again=session();store.restore(again)
            self.assertEqual(again.state['recoveryHistory'],restored['recoveryHistory'])
            self.assertEqual(again.state['order'],original[24:])

    def test_final_remaining_record_survives_in_catalog_without_replaying_history(self):
        source=self.long_session(index=27)
        with tempfile.TemporaryDirectory() as directory:
            store=SessionRecovery(Path(directory)/'queue.json');store.save(source)
            target=session();receipt=store.restore(target)
            self.assertEqual(receipt['status'],'catalog-only');self.assertEqual(target.state['order'],[])
            self.assertEqual(target.state['recoveryRemainder'][0]['id'],source.state['order'][-1]['id'])
            self.assertIn(source.state['order'][-1]['id'],[t['id'] for t in target.state['candidates']])
            self.assertFalse(target.state['active']);self.assertIn('final remaining',target.state['message'])
            store.save(target);again=session();self.assertEqual(store.restore(again)['status'],'catalog-only')
            self.assertIn('final remaining',again.state['message'])

    def test_new_pair_supersedes_final_single_recovery_notice(self):
        source=self.long_session(index=27)
        with tempfile.TemporaryDirectory() as directory:
            store=SessionRecovery(Path(directory)/'queue.json');store.save(source)
            target=session();store.restore(target)
            old_remainder=copy.deepcopy(target.state['recoveryRemainder'])
            pair=[source.state['order'][-1]['id'],source.state['candidates'][-1]['id']]
            target.plan(pair,mix_style='quick')
            self.assertEqual(target.state['recoveryRemainder'],[])
            store.save(target);restored=session();receipt=store.restore(restored)
            self.assertEqual(receipt['status'],'restored');self.assertEqual(receipt['tracks'],2)
            self.assertEqual([t['id'] for t in restored.state['order']],pair)
            self.assertNotIn('final remaining',restored.state['message'])
            self.assertEqual(restored.state['recoveryRemainder'],[])
            # Older metadata cannot override an actual selected queue either.
            stale=json.loads(store.path.read_text());stale['session']['recoveryRemainder']=old_remainder
            store.path.write_text(json.dumps(stale));again=session()
            self.assertEqual(store.restore(again)['status'],'restored')
            self.assertEqual(again.state['recoveryRemainder'],[])

    def test_forged_long_history_and_oversized_fresh_queue_are_rejected_transactionally(self):
        source=self.long_session();saved=self.legacy_window(source)
        for change in ('missing-boundary','wrong-prefix','wrong-tail','duplicate-prefix','unknown-history','fresh-invalid'):
            bad=copy.deepcopy(saved)
            if change=='missing-boundary':bad.pop('recoveryWindow')
            elif change=='wrong-prefix':bad['recoveryWindow']['heardIds'][0]=bad['order'][-1]['id']
            elif change=='wrong-tail':bad['recoveryWindow']['remainingIds'].reverse()
            elif change=='duplicate-prefix':bad['recoveryWindow']['heardIds'][1]=bad['recoveryWindow']['heardIds'][0]
            elif change=='unknown-history':
                bad['order'][0]['id']='virtualdj:'+identity('forged-history')
                bad['recoveryWindow']['heardIds'][0]=bad['order'][0]['id']
            else:bad['recoveryWindow']={'heardIds':[],'remainingIds':[t['id'] for t in bad['order']]}
            with self.subTest(change=change),tempfile.TemporaryDirectory() as directory:
                path=Path(directory)/'queue.json';path.write_text(json.dumps({'version':1,'session':bad}))
                target=session();before=target.snapshot()
                with self.assertRaises(ValueError):SessionRecovery(path).restore(target)
                self.assertEqual(target.snapshot(),before)
        source.update(active=False,phase='ready',index=-1)
        with self.assertRaisesRegex(ValueError,'history boundary'):recovery_state(source)

    def test_v1_long_checkpoint_retains_tail_and_history_at_its_original_writer_limit(self):
        for index, size in ((24, 28), (256, 259)):
            with self.subTest(index=index), tempfile.TemporaryDirectory() as directory:
                source = self.long_session(index, size)
                path = Path(directory)/'queue.json'
                saved = self.legacy_window(source)
                path.write_text(json.dumps({'version':1, 'session':saved}))
                target = session()
                restored = SessionRecovery(path).restore(target)
                self.assertEqual(restored['playedHistoryCount'], index)
                self.assertEqual(target.state['order'], source.state['order'][index:])
                self.assertEqual(target.state['phase'], 'stopped')
                self.assertFalse(restored['autoplay'])
                # A discarded legacy history row still has to pass the backend guard.
                saved['candidates'][0]['engine']['selection_id'] = identity('forged-legacy')
                path.write_text(json.dumps({'version':1, 'session':saved}))
                previous = target.snapshot()
                with self.assertRaisesRegex(ValueError, 'identity'):
                    SessionRecovery(path).restore(target)
                self.assertEqual(target.snapshot(), previous)

    def test_checkpoint_advances_on_disk_from_256_to_257(self):
        source = self.long_session(256, 259)
        order = source.state['order']
        with tempfile.TemporaryDirectory() as directory:
            store = SessionRecovery(Path(directory)/'queue.json')
            self.assertTrue(store.save(source))
            earlier = store.path.read_bytes()
            source.update(index=257)
            self.assertTrue(store.save(source))
            self.assertNotEqual(store.path.read_bytes(), earlier)
            target = session()
            receipt = store.restore(target)
            self.assertEqual(receipt['playedHistoryCount'], 257)
            self.assertEqual(target.state['order'], order[257:])
            self.assertFalse(receipt['autoplay'])

    def test_checkpoint_preserves_three_hours_of_exact_history(self):
        for index, size, seconds in ((360, 372, 30), (720, 732, 15)):
            with self.subTest(index=index), tempfile.TemporaryDirectory() as directory:
                self.assertEqual(index*seconds, 3*3600)
                source = self.long_session(index, size)
                source.update(secondsPerTrack=seconds, mixStyle='phrase')
                order = source.state['order']
                # Existing cleanup uncertainty survives, without reviving its owner.
                source.update(resumeBlocked=True, cleanupPending={'analysis':[{'deck':3, 'identityChanged':True}]})
                source.state['analysis'] = {'history': 'x' * MAX_BYTES}
                source.state['aiReview'] = {'unused': True}
                source.state['setlist'] = {'allowReorder':False,
                    'lockedIds':[order[0]['id'], order[index]['id']],
                    'sourceById':dict.fromkeys((track['id'] for track in order), 'operator')}
                source.state['tempoTargets'] = [{'trackId':order[i]['id'], 'bpm':125} for i in (0,index)]
                path = Path(directory)/'queue.json'
                store = SessionRecovery(path)
                self.assertTrue(store.save(source))
                self.assertLess(path.stat().st_size, MAX_BYTES)
                compact = json.loads(path.read_bytes())
                self.assertEqual(compact['version'], VERSION)
                self.assertIsNone(compact['session']['analysis'])
                self.assertLessEqual(len(compact['session']['candidates']), 48)
                target = session()
                result = store.restore(target)
                self.assertEqual(result['playedHistoryCount'], index)
                self.assertFalse(result['playedHistoryTruncated'])
                self.assertEqual([track['id'] for track in target.state['recoveryHistory']],
                                 [track['id'] for track in order[:index]])
                self.assertEqual(target.state['order'], order[index:])
                self.assertEqual(target.state['setlist']['lockedIds'], [order[index]['id']])
                self.assertEqual(target.state['tempoTargets'], [{'trackId':order[index]['id'], 'bpm':125}])
                self.assertEqual(set(target.state['setlist']['sourceById']),
                                 {track['id'] for track in order[index:]})
                self.assertEqual(target.state['index'], -1)
                self.assertIsNone(target.state['executionPlan'])
                self.assertTrue(target.state['resumeBlocked'])
                self.assertFalse(result['autoplay'])

    def stage_long_revision(self, replace, *, author='operator'):
        source = self.long_session(255, 260)
        order = source.state['order']
        recording_id = identity('pending-selection')
        recording = {**order[replace], 'id':'virtualdj:'+recording_id, 'title':'Pending choice',
                     'engine':{**order[replace]['engine'], 'selection_id':recording_id}}
        source.state['candidates'].append(recording)
        ids = [track['id'] for track in order]
        ids[replace] = recording['id']
        source.update(mixStyle='phrase')
        source.revise_queue(ids, source=author)
        return source, order, recording

    def test_long_checkpoint_keeps_operator_tail_before_analysis_finishes(self):
        source, order, recording = self.stage_long_revision(259)
        source.state['queuedUpdate']['status'] = 'analyzing'
        source.update(index=257)
        with tempfile.TemporaryDirectory() as directory:
            store = SessionRecovery(Path(directory)/'queue.json')
            store.save(source)
            target = session()
            receipt = store.restore(target)
            self.assertEqual(target.state['order'], order[257:259]+[recording])
            self.assertEqual(target.state['setlist']['sourceById'][recording['id']], 'operator')
            self.assertIsNone(target.state['queuedUpdate'])
            self.assertIsNone(target.state['analysis'])
            self.assertFalse(receipt['autoplay'])

    def test_checkpoint_keeps_committed_order_if_draft_fails_or_reaches_the_playing_pair(self):
        cases = (
            ('blocked', 257, 'operator'),
            ('analyzing', 257, 'operator'),
            ('ready', 258, 'operator'),
            ('needs-review', 259, 'operator'),
            ('blocked', 259, 'operator'),
            ('analyzing', 259, 'planner'),
        )
        index = 257
        for status, slot, author in cases:
            with self.subTest(status=status, slot=slot, author=author), tempfile.TemporaryDirectory() as directory:
                source, order, recording = self.stage_long_revision(slot, author=author)
                draft = source.state['queuedUpdate']
                self.assertEqual(draft['protectedIds'][-1], order[256]['id'])
                self.assertEqual(draft['source'], author)
                draft['status'] = status
                source.update(index=index, telemetry={'decks':[
                    {'playing':True, 'id':order[index]['id']},
                    {'playing':False, 'id':order[index+1]['id']},
                ]})
                store = SessionRecovery(Path(directory)/'queue.json')
                store.save(source)
                target = session()
                receipt = store.restore(target)
                self.assertEqual(target.state['order'], order[index:])
                self.assertNotIn(recording['id'], target.state['setlist']['sourceById'])
                self.assertEqual(receipt['playedHistoryCount'], index)
                self.assertFalse(receipt['autoplay'])

    def test_checkpoint_recognizes_an_operator_reordering_existing_future_tracks(self):
        source = self.long_session(255, 260)
        original = source.state['order']
        reordered = original[:258]+[original[259],original[258]]
        source.revise_queue([track['id'] for track in reordered], source='operator')
        self.assertEqual(source.state['queuedUpdate']['sourceById'], {})
        self.assertEqual(recovery_state(source)['order'], reordered[255:])
        # Even an otherwise feasible draft cannot outlive its admission.
        source.state['queuedUpdate']['protectedIds'][-1] = original[254]['id']
        self.assertEqual(recovery_state(source)['order'], original[255:])

    def test_checkpoint_keeps_operator_picks_from_catalog_and_library(self):
        for surface in ('catalog', 'library'):
            with self.subTest(surface=surface), tempfile.TemporaryDirectory() as directory:
                source = session()
                playing, cued, queued, pick = source.state['candidates']
                source.update(active=True, phase='playing', index=0, order=[playing, cued, queued],
                              executionPlan={'applied': True}, telemetry={'decks':[
                                  {'id': playing['id'], 'playing': True}, {'id': cued['id'], 'playing': False},
                              ]})
                if surface == 'catalog':
                    source.program = lambda: {'current': playing['id'], 'connected': True}
                    CatalogBrowser(lambda: 100).play_next(source, pick['id'], 'test-operator-pick',
                                                          context(source.snapshot(), playing['id']))
                    expected = [playing, cued, pick, queued]
                else:
                    library_action(source, {'action': 'queue', 'trackId': pick['id']})
                    expected = [playing, cued, queued, pick]
                store = SessionRecovery(Path(directory)/'queue.json')
                store.save(source)
                restored = session()
                self.assertFalse(store.restore(restored)['autoplay'])
                self.assertEqual(restored.state['order'], expected)
                self.assertEqual(restored.state['setlist']['sourceById'][pick['id']], 'operator')

    def test_second_interruption_after_compact_resume_keeps_the_new_heard_boundary(self):
        source = self.long_session(257, 261)
        order = source.state['order']
        with tempfile.TemporaryDirectory() as directory:
            store = SessionRecovery(Path(directory)/'queue.json')
            store.save(source)
            resumed = session()
            self.assertEqual(store.restore(resumed)['playedHistoryCount'], 257)
            self.assertEqual(resumed.state['order'], order[257:])
            resumed.update(active=True, phase='playing', index=1)
            store.save(resumed)
            restored = session()
            receipt = store.restore(restored)
            self.assertEqual(receipt['playedHistoryCount'], 258)
            self.assertFalse(receipt['autoplay'])
            self.assertEqual(restored.state['order'], order[258:])
            self.assertEqual([row['id'] for row in restored.state['recoveryHistory']],
                             [row['id'] for row in order[:258]])

    def test_operator_queue_edit_keeps_the_existing_planner_pick_provenance(self):
        source = session()
        playing, cued, planned, picked = source.state['candidates']
        source.update(active=True, phase='playing', index=0, order=[playing, cued],
                      executionPlan={'applied': True}, telemetry={'decks':[
                          {'id': playing['id'], 'playing': True}, {'id': cued['id'], 'playing': False},
                      ]})
        source.revise_queue([row['id'] for row in (playing, cued, planned)], source='planner')
        library_action(source, {'action': 'queue', 'trackId': picked['id']})
        with tempfile.TemporaryDirectory() as directory:
            store = SessionRecovery(Path(directory)/'queue.json')
            store.save(source)
            restored = session()
            self.assertFalse(store.restore(restored)['autoplay'])
            self.assertEqual(restored.state['order'], [playing, cued, planned, picked])
            self.assertEqual(restored.state['setlist']['sourceById'][planned['id']], 'planner')
            self.assertEqual(restored.state['setlist']['sourceById'][picked['id']], 'operator')

    def test_audit_budget_keeps_most_recent_identities_and_reports_omission(self):
        count = AUDIT_HISTORY_ROWS+2
        source = self.long_session(count, count+2)
        with tempfile.TemporaryDirectory() as directory:
            store = SessionRecovery(Path(directory)/'queue.json')
            self.assertTrue(store.save(source))
            target = session()
            receipt = store.restore(target)
            self.assertEqual(receipt['playedHistoryCount'], AUDIT_HISTORY_ROWS)
            self.assertTrue(receipt['playedHistoryTruncated'])
            self.assertEqual([track['id'] for track in target.state['recoveryHistory']],
                             [track['id'] for track in source.state['order'][2:count]])
            self.assertEqual(target.state['order'], source.state['order'][count:])
            self.assertTrue(store.save(target))
            again = session()
            store.restore(again)
            self.assertTrue(again.state['recoveryHistoryTruncated'])
            self.assertEqual(again.state['recoveryHistory'], target.state['recoveryHistory'])

    def test_compact_window_rejects_conflicting_boundaries_and_native_metadata(self):
        source = self.long_session()
        saved = recovery_state(source)
        for change in ('wrong-tail', 'overlapping-history', 'duplicate-history', 'forged-backend',
                       'bad-selection-id', 'missing-candidate', 'malformed-tempo', 'oversized-tail', 'archive-wrapper'):
            bad = copy.deepcopy(saved)
            if change == 'wrong-tail':
                bad['recoveryWindow']['remainingIds'].reverse()
            elif change == 'overlapping-history':
                bad['recoveryHistory'][0]['id'] = bad['order'][0]['id']
            elif change == 'duplicate-history':
                bad['recoveryHistory'][1]['id'] = bad['recoveryHistory'][0]['id']
            elif change == 'forged-backend':
                bad['recoveryHistory'][0]['id'] = 'other:'+identity('elsewhere')
            elif change == 'bad-selection-id':
                bad['candidates'][0]['engine']['selection_id'] = identity('changed')
            elif change == 'missing-candidate':
                tid = bad['order'][0]['id']
                bad['candidates'] = [track for track in bad['candidates'] if track['id'] != tid]
            elif change == 'malformed-tempo':
                bad['tempoTargets'] = [{'trackId':[], 'bpm':123}]
            elif change == 'archive-wrapper':
                replacement = session()
                bad['final'] = {'candidates':replacement.state['candidates'], 'order':replacement.state['order']}
            else:
                bad['recoveryWindow']['remainingIds'] = bad['recoveryWindow']['remainingIds'] * 4
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)/'queue.json'
                path.write_text(json.dumps({'version':VERSION, 'session':bad}))
                target = session()
                before = target.snapshot()
                with self.assertRaises(ValueError):
                    SessionRecovery(path).restore(target)
                self.assertEqual(target.snapshot(), before)

    def test_oversize_compact_save_retains_last_valid_file_and_oversize_read_fails_closed(self):
        source = self.long_session()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'queue.json'
            store = SessionRecovery(path)
            store.save(source)
            verified = path.read_bytes()
            source.state['order'][0]['title'] = 'x' * MAX_BYTES
            with self.assertRaisesRegex(ValueError, 'size limit'):
                store.save(source)
            self.assertEqual(path.read_bytes(), verified)
            path.write_bytes(b' ' * (MAX_BYTES+1))
            target = session()
            before = target.snapshot()
            with self.assertRaisesRegex(ValueError, 'bounded regular file'):
                store.restore(target)
            self.assertEqual(target.snapshot(), before)

    def test_short_prepared_checkpoint_preserves_verified_plan_identity(self):
        from test_cue_planner import fixture
        from hyphy_engine import ai_mix, cue_planner
        _,report,answer=fixture(3)
        ids={t['id']:'virtualdj:'+identity('short-prepared-'+t['id']) for t in report['tracks']}
        for track in report['tracks']:
            track['id']=ids[track['id']]
            track['engine']={'selection_id':track['id'].removeprefix('virtualdj:'),'folder_id':identity('prepared-folder')}
        for row in answer['selections']:row['trackId']=ids[row['trackId']]
        for row in answer['transitions']:row['fromId']=ids[row['fromId']];row['toId']=ids[row['toId']]
        report['fingerprint']=cue_planner.fingerprint(report['tracks']);review=ai_mix.validate_plan(answer,report,30)
        plan=cue_planner.compile_plan(review,report,report['tracks'],30)
        source=session();source.update(candidates=report['tracks'],order=report['tracks'],analysis=report,aiReview=review,
                                       executionPlan={**plan,'applied':True},mixStyle='phrase',secondsPerTrack=30)
        source.state['setlist']['lockedIds']=[];source.state['setlist']['sourceById']={}
        with tempfile.TemporaryDirectory() as directory,patch('hyphy_engine.cue_planner.verify_receipts') as verify:
            store=SessionRecovery(Path(directory)/'queue.json');store.save(source);target=session();receipt=store.restore(target)
            self.assertTrue(receipt['analysisPreserved']);verify.assert_called_once_with(report)
            rebuilt=cue_planner.compile_plan(target.state['aiReview'],target.state['analysis'],target.state['order'],30)
            self.assertEqual(rebuilt['id'],plan['id']);self.assertIsNone(target.state['executionPlan'])
            self.assertFalse(target.state['active']);self.assertFalse(target.state['aiReview']['appliedToPlayback'])

    def test_playing_set_recovers_queue_without_live_authority(self):
        s=session();s.update(active=True,phase='mixing',index=2,
            telemetry={'decks':[{'playing':True}]},startup={'status':'ready'},
            copilot={'mode':'leading','held':True,'command':{'status':'pending'}},
            executionPlan={'applied':True},mixerBaselines={'1':{'level':0}},
            transitions=[{'private':'runtime only'}])
        with tempfile.TemporaryDirectory() as directory:
            store=SessionRecovery(Path(directory)/'queue.json');self.assertTrue(store.save(s))
            self.assertFalse(store.save(s))
            self.assertEqual(stat.S_IMODE(store.path.stat().st_mode),0o600)
            value=json.loads(store.path.read_text())['session']
            for key in ('active','telemetry','startup','copilot','executionPlan','transitions','mixerBaselines','playbackRequest','allowance'):
                self.assertNotIn(key,value)
            recovered=session();result=store.restore(recovered)
            self.assertTrue(result['restored']);self.assertFalse(recovered.active)
            self.assertEqual(recovered.state['phase'],'stopped');self.assertIsNone(recovered.state['executionPlan'])
            self.assertEqual(recovered.state['order'],s.state['order'])

    def test_unprepared_tail_is_saved_with_its_full_order(self):
        s=session();order=copy.deepcopy(s.state['order'])
        s.update(order=order[:2],analysis={'stale':True},aiReview={'stale':True},
                 queuedUpdate={'tracks':order, 'status':'analyzing', 'source':'operator',
                               'protectedIds':[t['id'] for t in order[:2]],
                               'sourceById':{t['id']:'operator' for t in order}})
        saved=recovery_state(s)
        self.assertEqual(saved['order'],order);self.assertIsNone(saved['analysis']);self.assertIsNone(saved['aiReview'])
        self.assertEqual(len(saved['setlist']['sourceById']),4)

    def test_fresh_set_does_not_resurrect_the_previous_queue(self):
        s=session()
        with tempfile.TemporaryDirectory() as directory:
            store=SessionRecovery(Path(directory)/'queue.json');store.save(s)
            s.new_set();store.save(s)
            saved=json.loads(store.path.read_text())['session']
            self.assertEqual(saved['order'],[])
            self.assertEqual(saved['candidates'],s.state['candidates'])
            blank=DJSession(threading.Lock());self.assertTrue(store.restore(blank)['restored'])
            self.assertEqual(blank.state['order'],[])
            self.assertEqual(blank.state['candidates'],s.state['candidates'])
            self.assertFalse(blank.state['active'])

    def test_stale_analysis_recovers_only_the_valid_queue(self):
        s=session();saved=recovery_state(s);saved.update(analysis={'invalid':True},aiReview={'decision':'propose'})
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'queue.json';path.write_text(json.dumps({'version':1,'session':saved}))
            recovered=session();result=SessionRecovery(path).restore(recovered)
            self.assertEqual(result['status'],'needs-analysis');self.assertEqual(recovered.state['order'],s.state['order'])
            self.assertIsNone(recovered.state['analysis']);self.assertFalse(recovered.active)

    def test_invalid_identity_and_symlink_do_not_change_a_live_session(self):
        s=session();before=s.snapshot();saved=recovery_state(s);saved['candidates'][0]['engine']['selection_id']='wrong'
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'queue.json';path.write_text(json.dumps({'version':1,'session':saved}))
            with self.assertRaises(ValueError):SessionRecovery(path).restore(s)
            self.assertEqual(s.snapshot(),before)
            link=Path(directory)/'link';link.symlink_to(path)
            with self.assertRaises(ValueError):SessionRecovery(link).save(s)
            with self.assertRaises(ValueError):SessionRecovery(link).restore(s)
            self.assertEqual(json.loads(path.read_text())['session'],saved)

    def test_checkpoint_changes_only_for_recovery_metadata(self):
        s=session()
        with tempfile.TemporaryDirectory() as directory:
            store=SessionRecovery(Path(directory)/'queue.json');store.save(s)
            s.update(telemetry={'sampledAt':123},events=[{'text':'runtime'}],index=2)
            self.assertFalse(store.save(s))
            s.state['setlist']['allowReorder']=False
            self.assertTrue(store.save(s))

    def test_interrupted_write_preserves_previous_checkpoint(self):
        s=session()
        with tempfile.TemporaryDirectory() as directory:
            store=SessionRecovery(Path(directory)/'queue.json');store.save(s)
            before=store.path.read_bytes();s.state['setlist']['allowReorder']=False
            with patch('hyphy_engine.session_recovery.os.replace',side_effect=OSError('disk failure')):
                with self.assertRaises(OSError):store.save(s)
            self.assertEqual(store.path.read_bytes(),before)
            self.assertEqual(list(Path(directory).glob('*.tmp')),[])

    def test_rejected_checkpoint_is_retained_before_a_fresh_one(self):
        with tempfile.TemporaryDirectory() as directory:
            store=SessionRecovery(Path(directory)/'queue.json');store.path.write_text('{invalid')
            with self.assertRaises(ValueError):store.restore(session())
            backup=store.retain_invalid();store.save(session())
            self.assertEqual(backup.read_text(),'{invalid')
            self.assertEqual(json.loads(store.path.read_text())['version'], VERSION)

if __name__=='__main__':unittest.main()

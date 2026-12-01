"""Owned spare-deck recovery with synthetic native replies, never live audio."""
import copy
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
from contextlib import nullcontext
from unittest.mock import Mock,patch

from hyphy_engine.background_analysis import BackgroundAnalysis,cleanup_analysis_deck,merge_cleanup_pending
from hyphy_engine.preparation_pool import PreparationPool
from hyphy_engine.playback_requests import FreshSetBlocked
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.dj_agent import DJAgent
from hyphy_engine.session_recovery import SessionRecovery
from hyphy_engine.vdj_catalog import identity
from hyphy_engine.vdj_mixing import NativeHandoff,TransitionMixer
from hyphy_engine.vdj_session import DJSession
from test_background_analysis import Peer


class CleanupPeer(Peer):
    def __init__(self):
        super().__init__()
        self.values.update({k.replace('deck 3','deck 4'):v for k,v in list(self.values.items()) if k.startswith('deck 3')})
        self.values.update({'deck 4 get_deck':4,'deck 1 play':False,'deck 2 play':False})
        self.values.update({'deck 3 deck_has_error':False,'deck 4 deck_has_error':False})
        self.ignore_unload=set();self.fail_query=None;self.fail_after_restore=False;self.fail_ramp=False

    def query(self,script,kind=None):
        if self.fail_query==script:
            self.fail_query=None
            raise BridgeError('Injected cleanup read timeout')
        return super().query(script,kind)

    def send(self,script):
        self.commands.append(script)
        if 'repeat_stop ' in script:
            if self.fail_ramp:raise BridgeError('Injected ramp cancellation failure')
            return
        guard=re.match(r'deck ([34]) play \? nothing : ',script)
        if guard and self.values[f'deck {guard[1]} play']:return
        for deck in (1,2,3,4):
            if f'deck {deck} pause' in script:self.values[f'deck {deck} play']=False
            if f'deck {deck} unload' in script and deck not in self.ignore_unload:
                self.values[f'deck {deck} loaded']=False
                self.values[f'deck {deck} deck_has_error']=False
            found=re.search(rf'deck {deck} volume ([0-9.]+)%',script)
            if found:
                self.values[f'deck {deck} volume']=float(found[1])/100
                if self.fail_after_restore and float(found[1])>0:
                    self.fail_after_restore=False;self.fail_query='get_decks'
            found=re.search(rf'deck {deck} pfl (on|off)',script)
            if found:self.values[f'deck {deck} pfl']=found[1]=='on'
            found=re.search(rf'deck {deck} effect_active 1 (on|off)',script)
            if found:self.values[f'deck {deck} effect_active 1']=found[1]=='on'
            found=re.search(rf'deck {deck} effect_select 1 "([^"]+)"',script)
            if found:self.values[f'deck {deck} get_effect_name 1']=found[1]


class AnalysisCleanupTests(unittest.TestCase):
    def owned(self,deck=3,peer=None,session=None):
        p=peer or CleanupPeer();s=session or DJSession(threading.Lock())
        j=BackgroundAnalysis(s,'rev',[{'id':'test','title':'Test'}],deck=deck)
        j.acquire(p);j.loaded=identity('test');p.values[f'deck {deck} loaded']=True
        p.commands.clear()
        return s,p,j

    def latch(self,s,p,j):
        p.fail_query='get_decks'
        with self.assertRaises(BridgeError):j.close(p)
        s.remember_cleanup_failure('background',j)

    def test_fresh_start_checks_the_original_paused_spare_before_replacing_the_queue(self):
        for case in ('loaded foreign','loaded owned','load pending','playing','busy','unreadable','restored'):
            with self.subTest(case=case):
                session, peer, job = self.owned()
                self.addCleanup(session.crate.close)
                self.latch(session,peer,job)
                descriptor = session.state['cleanupPending']['analysis'][0]
                if case=='load pending':
                    descriptor['loadPending']=True
                baseline = descriptor['baseline']
                session.update(phase='stopped',order=[{'id':'previous','title':'Previous set'}])
                before = session.snapshot()
                peer.values.update({'deck 3 get_filepath':'operator' if case=='loaded foreign' else 'test',
                                    'deck 3 loaded':case in ('loaded foreign','loaded owned'),
                                    'deck 3 play':case=='playing',
                                    'deck 3 volume':baseline['volume'],'deck 3 pfl':baseline['pfl'],
                                    'deck 3 get_effect_name 1':baseline['effect'],'deck 3 effect_active 1':False})
                if case=='unreadable':
                    peer.fail_query='deck 3 play'
                peer.commands.clear()
                with patch.object(session,'connect',return_value=nullcontext(peer)) as connector:
                    if case=='restored':
                        after = session.new_set_when_clean()
                        self.assertNotEqual(after['id'],before['id'])
                        self.assertEqual(after['order'],[])
                        self.assertFalse(after['resumeBlocked'])
                        session.new_set_when_clean()  # A later clean request need not reopen native playback.
                    elif case=='busy':
                        with session.control_lock, self.assertRaisesRegex(FreshSetBlocked,'busy'):
                            session.new_set_when_clean()
                    else:
                        with self.assertRaises(FreshSetBlocked):
                            session.new_set_when_clean()
                    self.assertEqual(connector.call_count,0 if case=='busy' else 1)
                self.assertEqual(peer.commands,[])
                if case!='restored':
                    after=session.snapshot()
                    self.assertEqual(after['id'],before['id'])
                    self.assertEqual(after['order'],before['order'])
                    self.assertTrue(after['resumeBlocked'])

    def test_fresh_cleanup_does_not_release_a_loop_or_cancel_a_ramp_during_manual_play(self):
        for case in ('playing during loop read','retained ramp','inactive loop'):
            with self.subTest(case=case):
                session=DJSession(threading.Lock())
                self.addCleanup(session.crate.close)
                pending={'loops':[{'deck':1,'recording':identity('outgoing'),'beats':4,'startMs':8000.0}]}
                if case=='retained ramp':
                    pending['ramps']=['hyphy_engine_out_low']
                session.update(phase='stopped',order=[{'id':'previous','title':'Previous set'}],
                               resumeBlocked=True,cleanupPending=pending)
                before=session.snapshot()
                playing=[False]
                peer=Mock()

                def read(script,kind=None):
                    if script=='deck 1 loop' and case=='playing during loop read':
                        playing[0]=True
                        return True
                    return playing[0] if script=='deck 1 play' else False

                peer.query.side_effect=read
                with patch.object(session,'connect',return_value=nullcontext(peer)):
                    if case=='inactive loop':
                        self.assertNotEqual(session.new_set_when_clean()['id'],before['id'])
                    else:
                        with self.assertRaises(FreshSetBlocked):
                            session.new_set_when_clean()
                        self.assertEqual(session.snapshot()['id'],before['id'])
                        self.assertEqual(session.snapshot()['order'],before['order'])
                peer.send.assert_not_called()

    def test_fresh_start_cannot_apply_cleanup_from_an_older_playback_worker(self):
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        session.update(phase='stopped',order=[{'id':'previous','title':'Previous set'}])
        before = session.snapshot()
        prepare = session.prepare_fresh_set

        def changed():
            scope = prepare()
            session._transport_generation += 1
            return scope

        with patch.object(session,'prepare_fresh_set',side_effect=changed):
            with self.assertRaisesRegex(FreshSetBlocked,'queue changed'):
                session.new_set_when_clean()
        self.assertEqual(session.snapshot()['id'],before['id'])
        self.assertEqual(session.snapshot()['order'],before['order'])

    def test_named_fresh_talk_flushes_after_the_existing_cleanup_is_confirmed_once(self):
        session, peer, job = self.owned()
        self.addCleanup(session.crate.close)
        self.latch(session,peer,job)
        session.update(phase='stopped',order=[{'id':'previous','title':'Previous set'}])
        before = session.snapshot()
        baseline = session.state['cleanupPending']['analysis'][0]['baseline']
        peer.values.update({'deck 3 loaded':False,'deck 3 volume':baseline['volume'],
                            'deck 3 pfl':baseline['pfl'],'deck 3 get_effect_name 1':baseline['effect'],
                            'deck 3 effect_active 1':False})
        peer.commands.clear()
        agent = DJAgent(session,evaluator=Mock(side_effect=AssertionError('The catalog is still searching')))
        agent.enable(True,seconds=120,requests=6)

        def connect(**kwargs):
            self.assertEqual(session.state['order'],before['order'])
            return nullcontext(peer)

        with patch.object(session,'connect',side_effect=connect) as connector, \
             patch.object(session,'discover_more') as discover, patch.object(agent.opening_artist,'start'):
            first=agent.message('Play Daft Punk',source='voice',message_id='approved-new',approved=True)
            repeated=agent.message('Play Daft Punk',source='voice',message_id='approved-new',approved=True)
            connector.assert_called_once_with(timeout=.5,budget_seconds=3)
            discover.assert_called_once()
            self.assertEqual(discover.call_args.args,('daft punk',))
        self.assertEqual(peer.commands,[])
        self.assertFalse(session.state['resumeBlocked'])
        self.assertNotEqual(session.state['id'],before['id'])
        self.assertEqual(session.state['order'],[])
        receipt=first['playbackRequest']
        self.assertEqual(receipt,repeated['playbackRequest'])
        self.assertEqual((receipt['id'],receipt['sessionId'],receipt['freshQueue']),
                         ('approved-new',session.state['id'],True))

    def test_native_auto_headphone_cue_after_unload_allows_safe_restoration(self):
        for during_retry in (False, True):
            with self.subTest(during_retry=during_retry):
                s, peer, job = self.owned()
                descriptor = job.cleanup_descriptors()[0]
                native_send = peer.send
                def send(command):
                    native_send(command)
                    if command.endswith('deck 3 unload'):
                        peer.values['deck 3 pfl'] = True
                peer.send = send
                if during_retry:
                    descriptor['unloadRequested'] = True
                    peer.values['deck 3 loaded'] = False
                    peer.values['deck 3 pfl'] = True
                cleanup_analysis_deck(peer, descriptor)
                self.assertFalse(peer.values['deck 3 pfl'])
                self.assertFalse(peer.values['deck 3 loaded'])
                self.assertFalse(peer.values['deck 3 deck_has_error'])
                self.assertEqual(peer.values['deck 3 volume'], descriptor['baseline']['volume'])
                self.assertTrue(descriptor['restoreRequested'])

    def test_failed_close_keeps_ownership_until_explicit_cleanup_verifies_it(self):
        s,p,j=self.owned();self.latch(s,p,j)
        self.assertTrue(j.owned);self.assertEqual(j.cleanup_descriptors()[0]['selectionId'],identity('test'))
        with self.assertRaises(BridgeError):j.close(p)
        self.assertEqual(p.commands,[])  # Ordinary teardown cannot retry it.
        s.retry_paused_cleanup(p)
        self.assertFalse(s.state['resumeBlocked']);self.assertIsNone(s.state['cleanupPending'])
        self.assertFalse(p.values['deck 3 loaded']);self.assertEqual(p.values['deck 3 volume'],1)
        self.assertTrue(all('deck 3' in c and 'deck 1' not in c and 'deck 2' not in c for c in p.commands))

    def test_failed_owned_load_can_clear_native_headphone_cue(self):
        for error in (False, True):
            with self.subTest(error=error):
                _, peer, job = self.owned()
                job.requested_load = job.loaded
                job.loaded = None
                peer.values.update({'deck 3 loaded':False,'deck 3 pfl':True,'deck 3 deck_has_error':error})
                descriptor = job.cleanup_descriptors()[0]
                if not error:
                    with self.assertRaises(BridgeError):
                        cleanup_analysis_deck(peer,descriptor)
                    self.assertEqual(peer.commands,[])
                    continue
                cleanup_analysis_deck(peer,descriptor)
                self.assertFalse(descriptor['loadPending'])
                self.assertFalse(peer.values['deck 3 pfl'])
                self.assertFalse(peer.values['deck 3 deck_has_error'])
                self.assertEqual(peer.values['deck 3 volume'],1)
                self.assertTrue(all('deck 3' in command for command in peer.commands))
                self.assertEqual(sum(command.count('deck 3 unload') for command in peer.commands),1)

    def test_failed_owned_load_keeps_spare_when_disk_error_does_not_clear(self):
        _, peer, job = self.owned()
        job.requested_load = job.loaded
        job.loaded = None
        peer.values.update({'deck 3 loaded':False,'deck 3 deck_has_error':True})
        peer.ignore_unload.add(3)
        descriptor = job.cleanup_descriptors()[0]
        with self.assertRaisesRegex(BridgeError,'still reports a load error'):
            cleanup_analysis_deck(peer,descriptor)
        self.assertTrue(descriptor['unloadRequested'])
        self.assertEqual(peer.values['deck 3 volume'],0)

    def test_unconfirmed_unload_is_an_error_with_a_recoverable_descriptor(self):
        s,p,j=self.owned();p.ignore_unload.add(3)
        with self.assertRaisesRegex(BridgeError,'unload was not confirmed'):j.close(p)
        self.assertTrue(j.owned);self.assertTrue(j.cleanup_descriptors()[0]['unloadRequested'])
        self.assertTrue(p.values['deck 3 loaded']);self.assertEqual(p.values['deck 3 volume'],0)
        s.remember_cleanup_failure('background',j);p.ignore_unload.clear();s.retry_paused_cleanup(p)
        self.assertFalse(s.state['resumeBlocked']);self.assertFalse(p.values['deck 3 loaded'])

    def test_missing_final_ack_verifies_completed_restore_without_repeating_writes(self):
        s,p,j=self.owned();p.fail_after_restore=True
        with self.assertRaises(BridgeError):j.close(p)
        self.assertTrue(j.owned);self.assertTrue(j.cleanup_descriptors()[0]['restoreRequested'])
        self.assertFalse(p.values['deck 3 loaded']);self.assertEqual(p.values['deck 3 volume'],1)
        s.remember_cleanup_failure('background',j);p.commands.clear();s.retry_paused_cleanup(p)
        self.assertEqual(p.commands,[]);self.assertFalse(s.state['resumeBlocked'])

    def test_operator_changes_and_aliases_prevent_all_spare_deck_mutations(self):
        for change in ({'deck 3 play':True},{'deck 3 volume':.7},{'deck 3 pfl':True},
                       {'deck 3 get_filepath':'operator'},{'deck 3 get_effect_name 1':'Echo'},
                       {'deck 3 get_deck':1}):
            with self.subTest(change=change):
                s,p,j=self.owned();self.latch(s,p,j);p.values.update(change)
                with self.assertRaises(BridgeError):s.retry_paused_cleanup(p)
                self.assertEqual(p.commands,[]);self.assertTrue(s.state['resumeBlocked'])
                self.assertEqual(len(s.state['cleanupPending']['analysis']),1)

    def test_stop_retry_releases_only_restored_revoked_spares_without_writes(self):
        s, peer, first = self.owned()
        _, _, second = self.owned(4, peer, s)
        # Match the deferred load state retained when a different recording was observed.
        for job in (first, second):
            job.requested_load, job.loaded = job.loaded, None
            peer.values[f'deck {job.deck} get_filepath'] = 'operator'
            with self.assertRaisesRegex(BridgeError, 'recording changed'):
                job.close(peer)
            s.remember_cleanup_failure('background', job)
        self.assertTrue(all(row['loadPending'] and row['identityChanged']
                            for row in s.state['cleanupPending']['analysis']))

        peer.values.update({'deck 3 loaded':False,'deck 3 volume':1})
        # Even the original recording may be a new operator selection.
        peer.values['deck 4 get_filepath'] = 'test'
        with self.assertRaisesRegex(BridgeError, 'Analysis deck 4 needs operator cleanup'):
            s.retry_paused_cleanup(peer)
        self.assertEqual([row['deck'] for row in s.state['cleanupPending']['analysis']], [4])
        self.assertTrue(s.state['resumeBlocked'])
        self.assertEqual(peer.commands, [])

        peer.values.update({'deck 4 loaded':False,'deck 4 volume':1})
        s.retry_paused_cleanup(peer)
        self.assertFalse(s.state['resumeBlocked'])
        self.assertIsNone(s.state['cleanupPending'])
        self.assertEqual(peer.commands, [])

    def test_revocation_first_seen_on_stop_survives_restart(self):
        s, peer, job = self.owned()
        self.latch(s, peer, job)
        peer.values['deck 3 get_filepath'] = 'operator'
        with self.assertRaisesRegex(BridgeError, 'recording changed'):
            s.retry_paused_cleanup(peer)
        self.assertTrue(s.state['cleanupPending']['analysis'][0]['identityChanged'])
        with tempfile.TemporaryDirectory() as directory:
            store = SessionRecovery(Path(directory) / 'queue.json')
            for legacy in (False, True):
                with self.subTest(legacy=legacy):
                    if legacy:
                        s.state['cleanupPending']['analysis'][0].pop('identityChanged')
                    store.save(s)
                    recovered = DJSession(threading.Lock())
                    store.restore(recovered)
                    peer.values['deck 3 get_filepath'] = 'test'
                    with self.assertRaisesRegex(BridgeError, 'needs operator cleanup'):
                        recovered.retry_paused_cleanup(peer)
                    self.assertTrue(recovered.state['resumeBlocked'])
                    self.assertEqual(peer.commands, [])

    def test_revoked_spare_requires_a_complete_stable_readback(self):
        for change in ('loading_error', 'active_effect', 'different_effect', 'different_pfl',
                       'different_volume', 'boolean_volume', 'out_of_range_volume', 'alias',
                       'nonfinite_layout', 'fractional_layout', 'outside_load', 'timeout'):
            with self.subTest(change=change):
                s, peer, job = self.owned()
                descriptor = {**job.cleanup_descriptors()[0], 'identityChanged':True}
                peer.values.update({'deck 3 loaded':False,'deck 3 volume':1})
                differing = {'loading_error':('deck 3 deck_has_error',True),
                             'active_effect':('deck 3 effect_active 1',True),
                             'different_effect':('deck 3 get_effect_name 1','Echo'),
                             'different_pfl':('deck 3 pfl',True),
                             'different_volume':('deck 3 volume',0),
                             'boolean_volume':('deck 3 volume',True),
                             'out_of_range_volume':('deck 3 volume',1.000005),
                             'alias':('deck 3 get_deck',1),
                             'nonfinite_layout':('get_decks',float('nan')),
                             'fractional_layout':('get_decks',4.5)}
                if change in differing:
                    key, value = differing[change]
                    peer.values[key] = value
                if change == 'timeout':
                    peer.fail_query = 'deck 3 volume'
                if change == 'outside_load':
                    original_query = peer.query
                    def late_load(script, kind=None):
                        if script == 'deck 3 pfl':
                            peer.values['deck 3 loaded'] = True
                        return original_query(script, kind)
                    peer.query = late_load
                s.update(resumeBlocked=True, cleanupPending={'ramps':[],'analysis':[descriptor],'unknown':False})
                with self.assertRaises(BridgeError):
                    s.retry_paused_cleanup(peer)
                self.assertTrue(s.state['resumeBlocked'])
                self.assertEqual(peer.commands, [])

    def test_known_cleanup_never_clears_an_independent_old_unknown_latch(self):
        s,p,j=self.owned();s.update(resumeBlocked=True,cleanupPending={'ramps':[],'unknown':True})
        self.latch(s,p,j);s.retry_paused_cleanup(p)
        self.assertFalse(p.values['deck 3 loaded']);self.assertTrue(s.state['resumeBlocked'])
        self.assertEqual(s.state['cleanupPending'],{'ramps':[],'unknown':True})

    def test_effect_change_during_restoration_is_not_followed_by_unload(self):
        s,p,j=self.owned();from hyphy_engine.audio_analysis import PLUGIN
        p.values['deck 3 get_effect_name 1']=PLUGIN
        def changed(*args):p.values['deck 3 get_effect_name 1']='Operator Echo'
        with patch('hyphy_engine.background_analysis.restore_effect',side_effect=changed):
            with self.assertRaisesRegex(BridgeError,'effect cleanup'):j.close(p)
        self.assertTrue(j.owned);self.assertEqual(p.commands,[]);self.assertTrue(p.values['deck 3 loaded'])

    def test_cancelled_load_keeps_dispatched_exact_identity_without_replaying_load(self):
        s,p,j=self.owned();j.loaded=None;j.requested_load=identity('test')
        self.latch(s,p,j);s.retry_paused_cleanup(p)
        self.assertFalse(s.state['resumeBlocked'])
        self.assertFalse(any(re.search(r'\b(load|play_sync|pause)\b',c) for c in p.commands))

    def test_native_load_error_releases_the_isolated_empty_deck(self):
        s,p,j=self.owned();j.loaded=None;j.requested_load=identity('test')
        p.values.update({'deck 3 loaded':False,'deck 3 deck_has_error':True})
        s.remember_cleanup_failure('background',j)
        s.retry_paused_cleanup(p)
        self.assertFalse(s.state['resumeBlocked'])
        self.assertEqual(p.values['deck 3 volume'],1)
        self.assertFalse(any(re.search(r'\b(load|play_sync|pause)\b',c) for c in p.commands))

    def test_empty_readback_cannot_release_an_unconfirmed_stream_load(self):
        s,p,j=self.owned();j.loaded=None;j.requested_load=identity('test')
        p.values['deck 3 loaded']=False
        with self.assertRaisesRegex(BridgeError,'stream load is still unconfirmed'):j.close(p)
        self.assertTrue(j.owned);self.assertTrue(j.cleanup_descriptors()[0]['loadPending'])
        self.assertEqual(p.values['deck 3 volume'],0);self.assertEqual(p.commands,[])
        s.remember_cleanup_failure('background',j)
        with self.assertRaises(BridgeError):s.retry_paused_cleanup(p)
        self.assertTrue(s.state['resumeBlocked']);self.assertEqual(p.commands,[])
        # The original Load may finish later. Its exact identity can be cleaned
        # by a subsequent explicit Stop, without ever issuing another Load.
        p.values['deck 3 loaded']=True;s.retry_paused_cleanup(p)
        self.assertFalse(s.state['resumeBlocked']);self.assertFalse(p.values['deck 3 loaded'])
        self.assertEqual(p.values['deck 3 volume'],1)
        self.assertFalse(any(re.search(r'\b(load|play_sync|pause)\b',c) for c in p.commands))

    def test_pool_keeps_only_failed_children_and_reports_the_actual_deck(self):
        s,p,c=self.owned();_,_,d=self.owned(4,p,s)
        pool=PreparationPool(s,'rev',[]);pool.jobs=[c,d]
        c.done=True;d.done=True
        p.values['deck 4 play']=True
        with self.assertRaisesRegex(BridgeError,'Deck 4'):pool.close(p)
        self.assertFalse(c.owned);self.assertTrue(d.owned)
        self.assertEqual([r['deck'] for r in pool.cleanup_descriptors()],[4])
        self.assertEqual([r['deck'] for r in pool.snapshot()['decks']],[4])
        self.assertFalse(any('deck 4' in cmd for cmd in p.commands))

    def test_normal_completion_failure_latches_and_stops_future_scheduling(self):
        s,p,j=self.owned();j.done=True;p.ignore_unload.add(3)
        s.background_job=j
        s.update(queuedUpdate={'id':'rev','status':'analyzing','tracks':[],'protectedIds':[],'reason':'fixture'})
        with self.assertRaisesRegex(BridgeError,'unload was not confirmed'):s.service_background(p,20)
        self.assertIsNone(s.background_job);self.assertTrue(s.state['resumeBlocked'])
        self.assertFalse(s.state['cleanupPending']['unknown'])
        self.assertEqual(s.state['cleanupPending']['analysis'][0]['deck'],3)
        self.assertEqual(s.state['queuedUpdate']['status'],'blocked')

    def test_cancelled_revision_failure_retains_ownership_before_worker_teardown(self):
        s,p,j=self.owned();s.background_job=j;p.values['deck 3 play']=True
        with self.assertRaises(BridgeError):s.service_background(p,20)
        self.assertIs(s.background_job,j);self.assertTrue(s.state['resumeBlocked'])
        self.assertEqual(p.commands,[])

    def test_worker_failure_retains_exact_ownership_and_the_native_error(self):
        s,p,j=self.owned();p.values['deck 3 play']=True;s.background_job=j
        s.factory=lambda *a,**kw:nullcontext(p);s.control_lock.acquire()
        def fail(client):raise BridgeError('Fixture transition timeout')
        s._work(fail)
        self.assertIsNone(s.background_job);self.assertTrue(s.state['resumeBlocked'])
        self.assertFalse(s.state['cleanupPending']['unknown'])
        self.assertTrue(any('deck 3 is no longer paused and isolated' in event['text'] for event in s.state['events']))
        self.assertEqual(p.commands,[])

    def test_descriptors_survive_empty_and_nonempty_checkpoints_without_engine_calls(self):
        from test_session_recovery import session
        for queued in (False,True):
            with self.subTest(queued=queued),tempfile.TemporaryDirectory() as directory:
                source=session() if queued else DJSession(threading.Lock())
                _,p,j=self.owned(session=source);self.latch(source,p,j)
                store=SessionRecovery(Path(directory)/'queue.json');store.save(source)
                recovered=DJSession(threading.Lock())
                with patch.object(recovered,'factory') as native:store.restore(recovered)
                native.assert_not_called();self.assertEqual(source.state['cleanupPending'],recovered.state['cleanupPending'])
                recovered.retry_paused_cleanup(p)
                self.assertFalse(recovered.state['resumeBlocked'])

    def test_legacy_unknown_cleanup_survives_invalid_queue_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'queue.json'
            path.write_text(json.dumps({'version':1,'session':{'order':'invalid',
                'resumeBlocked':True,'cleanupPending':{'ramps':[],'unknown':True}}}))
            recovered=DJSession(threading.Lock())
            with patch.object(recovered,'factory') as native:
                with self.assertRaises(ValueError):SessionRecovery(path).restore(recovered)
            native.assert_not_called();self.assertTrue(recovered.state['resumeBlocked'])
            self.assertEqual(recovered.state['cleanupPending'],{'ramps':[],'unknown':True})

    def test_malformed_or_conflicting_recovered_descriptors_cannot_mutate_engine(self):
        s,p,j=self.owned();valid=j.cleanup_descriptors()[0]
        rows=[{**valid,'deck':1},{**valid,'selectionId':'untrusted'},
              {**valid,'baseline':{**valid['baseline'],'effect':'Echo" & deck 1 play'}},
              {**valid,'baseline':{**valid['baseline'],'volume':float('nan')}}]
        for row in rows:
            with self.subTest(row=row):
                s.update(resumeBlocked=True,cleanupPending={'ramps':[],'analysis':[row],'unknown':False})
                s.retry_paused_cleanup(p)
                self.assertTrue(s.state['resumeBlocked']);self.assertEqual(p.commands,[])
        conflict={**valid,'ownerId':'a'*32,'selectionId':identity('other')}
        merged=merge_cleanup_pending({'analysis':[valid,conflict]})
        self.assertTrue(merged['unknown']);self.assertNotIn('analysis',merged)

    def test_final_main_deck_read_failure_retains_completed_cleanup_stage(self):
        s,p,j=self.owned();self.latch(s,p,j);p.fail_query='deck 1 play'
        with self.assertRaises(BridgeError):s.retry_paused_cleanup(p)
        self.assertTrue(s.state['resumeBlocked'])
        self.assertTrue(s.state['cleanupPending']['analysis'][0]['restoreRequested'])
        p.commands.clear();s.retry_paused_cleanup(p)
        self.assertFalse(s.state['resumeBlocked']);self.assertEqual(p.commands,[])

    def test_crossfade_cancellation_failure_has_a_fixed_owned_stop_path(self):
        s=DJSession(threading.Lock());p=CleanupPeer()
        handoff=NativeHandoff(Mock(),Mock(),Mock());handoff.ramps['crossfade']=1;s.handoff=handoff
        p.fail_ramp=True;s.factory=lambda *a,**kw:nullcontext(p);s.control_lock.acquire()
        s._work(lambda client:None)
        self.assertEqual(s.state['cleanupPending'],{'ramps':['1:hyphy_engine_crossfade'],'unknown':False})
        self.assertIsNone(s.handoff)
        p.fail_ramp=False;s.retry_paused_cleanup(p)
        self.assertFalse(s.state['resumeBlocked'])
        self.assertEqual(p.commands,["deck 1 repeat_stop 'hyphy_engine_crossfade'"]*2)

    def test_stop_distinguishes_paused_playback_from_spare_cleanup_failure(self):
        s, peer, job = self.owned()
        self.latch(s, peer, job)
        peer.values['deck 3 get_filepath'] = 'another recording'
        peer.values['deck 1 play'] = True
        s.factory = lambda *args, **kwargs: nullcontext(peer)
        s.control_lock.acquire()
        s.stop_audio = True
        s._work(lambda client: None)
        self.assertFalse(peer.values['deck 1 play'])
        self.assertTrue(peer.values['deck 3 loaded'])
        self.assertTrue(s.state['resumeBlocked'])
        self.assertIn('Both decks are paused. Native cleanup remains unconfirmed', s.state['message'])
        self.assertTrue(any('recording changed' in row['text'] for row in s.state['events']))

    def test_stop_rechecks_for_play_after_restoring_the_mixer(self):
        s, peer, _ = self.owned()
        mixer = TransitionMixer(Mock(), Mock())
        mixer.baselines[2] = {'level': .75}
        s.mixer = mixer
        original_send = peer.send

        def send(command):
            original_send(command)
            if 'deck 2 level 75' in command:
                peer.values['deck 1 play'] = True

        peer.send = send
        s.factory = lambda *args, **kwargs: nullcontext(peer)
        s.control_lock.acquire()
        s.stop_audio = True
        s._work(lambda client: None)
        self.assertTrue(peer.values['deck 1 play'])
        self.assertIn('paused state is unconfirmed', s.state['message'])
        self.assertEqual(sum('deck 1 pause' in command for command in peer.commands), 1)

    def test_owned_audible_ramps_are_stopped_before_slow_analysis_cleanup(self):
        s,p,j=self.owned();s.background_job=j
        handoff=NativeHandoff(Mock(),Mock(),Mock());handoff.ramps['crossfade']=1;s.handoff=handoff
        mixer=TransitionMixer(Mock(),Mock());mixer.ramps['out_low']=1;s.mixer=mixer
        close=j.close
        def cleanup(client):
            self.assertEqual(handoff.ramps,{});self.assertEqual(mixer.ramps,{})
            self.assertEqual(p.commands,["deck 1 repeat_stop 'hyphy_engine_crossfade'","deck 1 repeat_stop 'hyphy_engine_out_low'"])
            close(client)
        j.close=cleanup;s.factory=lambda *a,**kw:nullcontext(p);s.control_lock.acquire()
        s._work(lambda client:None)
        self.assertFalse(s.state.get('resumeBlocked'));self.assertFalse(j.owned)

    def test_explicit_stop_does_not_pause_a_spare_that_started_outside_its_worker(self):
        s,p,j=self.owned();self.latch(s,p,j);p.values['deck 3 play']=True
        s.factory=lambda *a,**kw:nullcontext(p)
        class InlineThread:
            def __init__(self,target,args,**kw):self.target,self.args=target,args
            def start(self):self.target(*self.args)
            def is_alive(self):return False
        with patch('hyphy_engine.vdj_session.threading.Thread',InlineThread):s.stop(pause=True)
        self.assertEqual(p.commands,['deck 1 pause & deck 2 pause'])
        self.assertTrue(p.values['deck 3 play']);self.assertTrue(s.state['resumeBlocked'])
        p.values['deck 3 play']=False;p.commands.clear()
        with patch('hyphy_engine.vdj_session.threading.Thread',InlineThread):s.stop(pause=True)
        self.assertFalse(s.state['resumeBlocked']);self.assertFalse(p.values['deck 3 loaded'])
        self.assertFalse(any('deck 3 pause' in cmd for cmd in p.commands))


if __name__=='__main__':unittest.main()

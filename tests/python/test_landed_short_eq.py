"""Replay a held out_high recheck through the session and native EQ adapter."""

from contextlib import nullcontext
from pathlib import Path
import re
import sys
import tempfile
from threading import Lock
import unittest
from unittest.mock import patch

from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.playback_requests import FreshSetBlocked
from hyphy_engine.session_recovery import SessionRecovery
from hyphy_engine.vdj_mixing import NativeHandoff, TransitionMixer
from hyphy_engine.vdj_session import DJSession
from hyphy_engine.virtualdj_playback import VirtualDJConnection


class Peer:
    def __init__(self,outgoing):
        self.outgoing=outgoing
        self.locators = ['netsearch://ap100','netsearch://bp200']
        self.physical = [True,True,False,False]
        self.position = [75747,3235]
        self.bands = [{'eq_low_freq':0,'eq_mid_freq':0,'eq_high_freq':.5},
                      {'eq_low_freq':.5,'eq_mid_freq':.46875,'eq_high_freq':.5}]
        self.side = ['left','right']
        self.fader = .4000000059604645 if outgoing==1 else .6000000238418579
        if outgoing==2:
            self.bands.reverse()
        self.scratch = {}
        self.armed = []
        self.changed = []
        self.cancelled = []
        self.before_guard = None
        self.before_stage = None
        self.before_dispatch = None
        self.after_eq = None
        self.drop_receipt = False
        self.fail_clear = False
        self.defer_guard = False
        self.count = 4

    def query(self,script,_kind=None):
        if script.startswith('get_var '):
            return self.scratch.get(script.split()[1],0)
        if script.startswith('deck '):
            _,index,verb=script.split(maxsplit=2)
            i=int(index)-1
            if verb=='play':return self.physical[i]
            if verb=='get_filepath':return self.locators[i]
            if verb=='get_time elapsed absolute':return self.position[i]
            if verb.startswith('cross_assign '):return verb.split("'")[1]==self.side[i]
            if verb in self.bands[i]:return self.bands[i][verb]
            if verb=='level':return .7
            if verb.startswith('stem '):return .5
        if script=='crossfader_hamster' and self.before_dispatch:
            self.before_dispatch()
        return {'get_decks':self.count,'mixermode':True,'crossfader':self.fader,'automix':False,
                'fake_eq':False,'fake_mixer':False,'crossfader_disable':False,'crossfader_hamster':False}[script]

    def send_text(self,script,value):
        if self.before_stage:
            self.before_stage()
        self.scratch[script.split()[1]]=value

    def native_deadline(self,_cutoff):
        return nullcontext()

    def check_budget(self):
        return None

    def send(self,script):
        if script.startswith('set_var '):
            _,slot,value=script.split()
            if self.fail_clear and value=='0':
                raise OSError('Simulated scratch cleanup failure')
            self.scratch[slot]=int(value)
            return
        if 'repeat_stop' in script:
            self.cancelled.append(script)
            return
        if script.startswith('deck 1 pause'):
            self.physical[:2]=False,False
            return
        self.armed.append(script)
        if self.defer_guard:
            return
        if self.before_guard:
            self.before_guard()
        ready=int(re.search(r"param_equal `get_var '\$heq'` (\d+)",script)[1])
        marker="'$heq'"
        if self.scratch[marker]!=ready:return
        self.scratch[marker]=ready+2
        if f'param_equal `get_decks` {self.count}' not in script:return
        out=self.outgoing
        pair=(out,3-out)
        expected_positions=[int(value) for value in re.findall(r'elapsed absolute` ([\d-]+)',script)]
        if (any(self.physical) or abs(self.fader-(.4 if out==1 else .6))>1e-6 or self.side!=['left','right']
                or expected_positions!=[self.position[deck-1] for deck in pair] or
                [self.scratch["'$heo'"],self.scratch["'$hei'"]]!=[self.locators[deck-1] for deck in pair]):
            return
        for band in ('eq_low_freq','eq_mid_freq'):
            if self.bands[out-1][band]!=0:return
        for band in ('eq_low_freq','eq_mid_freq'):
            assert f'`deck {out} {band}` 0%' in script and f'deck {out} {band} 50%' in script
            self.bands[out-1][band]=.5
            self.changed.append((out,band,.5))
        self.scratch[marker]=ready if self.drop_receipt else ready+1
        if self.after_eq:
            self.after_eq()


class LandedShortEQTests(unittest.TestCase):
    def held(self, *, landed_zero=True,outgoing=1):
        peer=Peer(outgoing)
        s=DJSession(Lock(),client_factory=lambda *_a,**_k:self.fail('No live connection allowed.'))
        self.addCleanup(s.crate.close)
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        SessionRecovery(Path(directory.name)/'queue.json').restore_landed_eq(s)
        s.connect=lambda **_:nullcontext(VirtualDJConnection(peer))
        incoming=3-outgoing
        pair = outgoing,incoming
        order=[{'id':recording_id('virtualdj',locator_digest(peer.locators[deck-1])),
                'title':'Synthetic track','bpm':124} for deck in pair]
        s.update(active=True,phase='mixing',startedAt=1,order=order,index=0)
        s.pair_decks=pair
        mixer=s.mixer=TransitionMixer(s.q,s.send)
        mixer.outgoing,mixer.incoming=pair
        mixer.lead_mode='frequency-eq'
        mixer.recipe={'fadeBeats':8}
        mixer.baselines={1:{'level':.7},2:{'level':.7}}
        mixer.armed={outgoing:{'eq_low_freq':.5,'eq_mid_freq':.5,'eq_high_freq':.5}}
        mixer.ramps={'out_low':outgoing,'out_mid':outgoing,'in_low':incoming,'in_mid':incoming}
        mixer.done={'out_low','out_lead','in_low','in_lead'}
        handoff=s.handoff=NativeHandoff(s.q,s.send,s.sleep)
        handoff.play_confirmed_at=1
        if not landed_zero:
            peer.bands[outgoing-1]['eq_low_freq']=.015625
        retry={'first':{'step':'out_high','status':'signal-quiet'},'controlReadback':{}}
        stage=handoff.short_fade={'phase':'overlap','hold':.4 if outgoing==1 else .6,'outgoingTrebleSignalRetry':retry}

        def work(client):
            try:
                mixer.verify_short_fade_controls(client,before_treble=True,readback=retry['controlReadback'])
            finally:
                retry['controlReadbackWithinWindow']=True
                s.update(activeHandoff={'from':order[0]['id'],'to':order[1]['id'],'status':'held','shortFade':dict(stage)})

        s.control_lock.acquire()
        s._work(work)
        self.assertEqual(s.state['phase'],'takeover')
        self.assertFalse(peer.changed)
        self.assertTrue(peer.cancelled)
        peer.physical[:2]=False,False
        s.update(telemetry={'decks':[{'deck':i,'playing':False} for i in (1,2)]})
        return s,peer

    def test_next_fresh_set_restores_only_owned_landed_cuts_before_replacing_its_identity(self):
        for outgoing in (1,2):
            with self.subTest(outgoing=outgoing):
                s,peer=self.held(outgoing=outgoing)
                original=s.state['id']
                peer.bands[2-outgoing]['eq_mid_freq']=.5
                seen=[]
                peer.before_guard=lambda:seen.append(s.state['id'])
                new=s.new_set()
                self.assertEqual(seen,[original])
                self.assertNotEqual(new['id'],original)
                self.assertEqual(peer.changed,[(outgoing,'eq_low_freq',.5),(outgoing,'eq_mid_freq',.5)])
                packet,=peer.armed
                self.assertLessEqual(len(('/vdj/'+packet).encode()),950)
                self.assertFalse(re.search(r'& deck [1-4] (?:play|pause)',packet))
                self.assertTrue(all(value==0 for value in peer.scratch.values()))
                self.assertFalse(s.landed_eq_recovery.landed_eq_path.exists())

    def test_refused_restore_never_writes_two_cuts_and_never_overwrites_foreign_controls(self):
        for cause in ('foreign record','EQ change','same track seek','spare starts','layout changes','authority changes'):
            with self.subTest(cause=cause):
                s,peer=self.held()
                peer.bands[1]['eq_mid_freq']=.5

                def mutate():
                    if cause=='foreign record':peer.locators[1]='netsearch://bp999'
                    if cause=='EQ change':peer.bands[0]['eq_mid_freq']=.25
                    if cause=='same track seek':peer.position[0]+=1
                    if cause=='spare starts':peer.physical[3]=True
                    if cause=='layout changes':peer.count=2

                peer.before_guard=mutate
                if cause=='authority changes':
                    peer.before_dispatch=lambda:s.state['copilot'].update(selectionEpoch=99)
                with self.assertRaises(FreshSetBlocked):
                    s.new_set()
                with self.assertRaises(FreshSetBlocked):
                    s.new_set()  # This retry never consumes another native authority.
                self.assertFalse(peer.changed)
                self.assertTrue(all(value==0 for value in peer.scratch.values()))
                self.assertFalse(s.landed_eq_recovery.landed_eq_path.exists())

    def test_partial_ramp_is_not_owned_and_other_unsettled_band_blocks_before_load(self):
        s,peer=self.held(landed_zero=False)
        self.assertIsNone(s._landed_eq)
        self.assertFalse(peer.armed)
        owned,peer=self.held()
        previous=owned.state['id']
        with self.assertRaisesRegex(FreshSetBlocked,'Deck B'):
            owned.new_set()
        self.assertEqual(owned.state['id'],previous)
        self.assertEqual(peer.bands[1]['eq_mid_freq'],.46875)
        self.assertEqual(len(peer.changed),2)

    def test_direct_start_checks_the_old_mixer_before_it_can_load(self):
        s,peer=self.held()
        with patch.object(s,'load',side_effect=AssertionError('Cannot load another recording.')) as load:
            with self.assertRaisesRegex(FreshSetBlocked,'Deck B'):
                s.start(immediate=True)
        load.assert_not_called()
        self.assertEqual(peer.bands[1]['eq_mid_freq'],.46875)

    def test_a_spare_start_after_restore_still_blocks_the_next_load(self):
        s,peer=self.held()
        original=s.state['id']
        peer.bands[1]['eq_mid_freq']=.5
        peer.after_eq=lambda:peer.physical.__setitem__(3,True)
        with self.assertRaisesRegex(FreshSetBlocked,'Every physical deck'):
            s.new_set()
        self.assertTrue(peer.physical[3])
        self.assertEqual(s.state['id'],original)
        self.assertEqual(peer.changed,[(1,'eq_low_freq',.5),(1,'eq_mid_freq',.5)])

    def test_uncertain_native_scratch_can_only_be_revoked_after_restart(self):
        s,peer=self.held()
        peer.fail_clear=True
        peer.drop_receipt=True
        with self.assertRaisesRegex(FreshSetBlocked,'guard cleanup is unconfirmed'):
            s.new_set()
        self.assertTrue(s.state['cleanupPending']['landedEqScratch'])
        self.assertEqual(len(peer.changed),2)
        self.assertEqual(len(peer.armed),1)
        command,=peer.armed
        recovery=s.landed_eq_recovery
        recovery.save(s)
        resumed=DJSession(Lock(),client_factory=lambda *a,**k:self.fail('No live connection.'))
        self.addCleanup(resumed.crate.close)
        recovery.restore(resumed)
        self.assertIsNone(resumed._landed_eq)
        self.assertTrue(resumed.state['cleanupPending']['landedEqScratch'])
        peer.fail_clear=False
        resumed.retry_paused_cleanup(VirtualDJConnection(peer))
        self.assertFalse(resumed.state['resumeBlocked'])
        self.assertFalse(recovery.landed_eq_path.exists())
        # The previous checkpoint still projects an outstanding cleanup flag.
        # A verified marker removal is the authority on immediate restart.
        clean=DJSession(Lock())
        self.addCleanup(clean.crate.close)
        self.assertEqual(recovery.restore(clean)['status'],'empty')
        self.assertFalse(clean.state.get('resumeBlocked'))
        self.assertEqual(len(peer.changed),2)
        self.assertEqual(peer.armed,[command])
        self.assertTrue(all(value==0 for value in peer.scratch.values()))

    def test_durable_marker_is_written_before_native_staging_and_protects_no_recovery_restart(self):
        from hyphy_engine import server

        class BeforeHTTP(Exception):
            pass

        s,peer=self.held()
        store=SessionRecovery(s.landed_eq_recovery.path.with_name('native-set.json'))
        store.restore_landed_eq(s)
        peer.before_stage=lambda:self.assertEqual(store.landed_eq_path.read_bytes(),b'{"landedEqScratch":true}\n')
        peer.defer_guard=peer.fail_clear=True
        with self.assertRaises(FreshSetBlocked):
            s.new_set()
        pending,=peer.armed
        self.assertTrue(peer.scratch["'$heq'"])
        self.assertTrue(store.landed_eq_path.exists())
        self.assertFalse(store.path.exists())
        restarted=DJSession(Lock(),client_factory=lambda *a,**k:self.fail('Startup must not touch native playback.'))
        self.addCleanup(restarted.crate.close)
        with (patch.object(sys,'argv',['engine','--no-recovery']),patch.object(server,'RUNTIME',store.path.parent),
              patch.object(server,'DJ_SESSION',restarted),
              patch.object(server.DJ_AGENT,'restore_settings',side_effect=BeforeHTTP),
              patch.object(SessionRecovery,'restore',side_effect=AssertionError('Automatic recovery is disabled.'))):
            with self.assertRaises(BeforeHTTP):
                server.main()
        self.assertIsNone(restarted._landed_eq)
        with self.assertRaisesRegex(FreshSetBlocked,'retained EQ guard'):
            restarted.prepare_fresh_set()
        with patch('hyphy_engine.vdj_session.validate_order',return_value=[]):
            with self.assertRaisesRegex(ValueError,'retained EQ guard'):
                restarted.prepare()
        restarted.update(analysis={'receipt':True},aiReview={'receipt':True})
        with patch('hyphy_engine.vdj_session.cue_planner.compile_plan',return_value={}):
            with self.assertRaisesRegex(ValueError,'retained EQ guard'):
                restarted.apply_plan()
        with patch.dict(restarted.state['cleanupPending'],analysis=[{'deck':3,'identityChanged':True}]):
            self.assertEqual(restarted.quarantined_preparation_decks(),())
        self.assertIsNone(restarted.worker)
        self.assertFalse(peer.changed)
        peer.fail_clear=peer.defer_guard=False
        restarted.retry_paused_cleanup(VirtualDJConnection(peer))
        self.assertFalse(store.landed_eq_path.exists())
        peer.send(pending)
        self.assertFalse(peer.changed)
        self.assertEqual(peer.bands[0]['eq_low_freq'],0)

    def test_lost_marker_sync_never_arms_the_native_guard(self):
        s,peer=self.held()
        recovery=s.landed_eq_recovery
        with patch.object(recovery,'_sync_directory',side_effect=OSError('Storage unavailable')):
            with self.assertRaisesRegex(FreshSetBlocked,'No mixer control was sent'):
                s.new_set()
        self.assertFalse(peer.armed)
        self.assertFalse(peer.scratch)
        self.assertTrue(s.state['cleanupPending']['landedEqScratch'])
        self.assertTrue(recovery.landed_eq_path.exists())

    def test_same_value_manual_command_revokes_the_automatic_restore(self):
        session,peer=self.held()
        command={'deck':1,'control':'bass','value':0}
        with (patch('hyphy_engine.vdj_controls.validate_control'),
              patch('hyphy_engine.vdj_session.console_control',return_value={
                  'message':'Operator confirmed bass','control':'bass','verified':True}),
              patch.object(session,'telemetry')):
            session.console_control(command)
        with self.assertRaises(FreshSetBlocked):
            session.prepare_fresh_set()
        self.assertIsNone(session._landed_eq[1])
        self.assertFalse(peer.armed)

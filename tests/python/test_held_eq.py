"""Held EQ cleanup through the real session worker and the native guard format."""

from contextlib import contextmanager, nullcontext
import re
import threading
import time
import unittest
from unittest.mock import patch

from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.held_eq import BANDS
from hyphy_engine.playback_requests import FreshSetBlocked
from hyphy_engine.vdj_mixing import NativeHandoff, ShortEQInputUnverified, TransitionMixer
from hyphy_engine.vdj_session import DJSession
from hyphy_engine.virtualdj_playback import VirtualDJConnection


class NativeMixer:
    def __init__(self):
        self.playing = {1}
        self.master = 1
        self.locators = {1:'netsearch://bp17821',2:'netsearch://ap304421'}
        self.eq = {(deck,band):.5 for deck in (1,2) for band in BANDS}
        self.other = {(deck,name):1. if name=='level' else .5 for deck in (1,2)
                      for name in ('eq_high_freq','level','stem Vocal','stem Instru')}
        self.crossfader = 0.
        self.commands = []
        self.guards = []
        self.variables = {}
        self.before_dispatch = lambda: None
        self.before_query = lambda _command: None
        self.lose_receipt = False

    def query(self, script, kind=None):
        self.before_query(script)
        if script == 'get_decks':
            return 4
        if script == 'automix':
            return False
        if script == 'crossfader':
            return self.crossfader
        if script.startswith('get_var '):
            return self.variables[script.split("'")[1]]
        match = re.fullmatch(r'deck ([1-4]) (.+)',script)
        deck,action = int(match[1]),match[2]
        if action == 'play':
            return deck in self.playing
        if action == 'loaded':
            return deck in self.locators
        if action == 'get_filepath':
            return self.locators[deck]
        if action == 'masterdeck':
            return self.master==deck
        if action.startswith('cross_assign'):
            return action==("cross_assign 'left'" if deck%2 else "cross_assign 'right'")
        if action.startswith('has_stems'):
            return False
        return self.eq[(deck,action)] if (deck,action) in self.eq else self.other[(deck,action)]

    def native_deadline(self, cutoff):
        return nullcontext()

    def send_text(self, command, value):
        self.variables[command.split("'")[1]] = value

    def send(self, command):
        self.commands.append(command)
        set_var = re.fullmatch(r"set_var '([^']+)' (\d+)",command)
        if set_var:
            self.variables[set_var[1]] = int(set_var[2])
        elif "param_equal `get_var '$heq'`" in command:
            self.guards.append(command)
            self.before_dispatch()
            ready = self.variables['$heq']
            observations = [((int(deck),band),float(value)/100) for deck,band,value in re.findall(
                r'param_equal `deck ([12]) (eq_(?:low|mid)_freq)` ([\d.]+)%',command)]
            ids_agree = (self.locators[1],self.locators[2]) == (self.variables['$he0'],self.variables['$he1'])
            if (self.playing or not ids_agree or self.crossfader!=.4
                    or any(self.eq[key]!=expected for key,expected in observations)):
                self.variables['$heq'] = ready+2
                return
            for deck,band,target in re.findall(r'deck ([12]) (eq_(?:low|mid)_freq) ([\d.]+)%',command):
                self.eq[(int(deck),band)] = float(target)/100
            if not self.lose_receipt:
                self.variables['$heq'] = ready+1
        else:
            for deck in re.findall(r'deck ([1-4]) pause',command):
                self.playing.discard(int(deck))
            for deck in re.findall(r'deck ([1-4]) play_sync',command):
                self.playing.add(int(deck))
            for action in command.split(' & '):
                setting = re.fullmatch(r'deck ([12]) (eq_(?:low|mid|high)_freq|level) ([\d.]+)%',action)
                if setting:
                    deck,band,value = int(setting[1]),setting[2],float(setting[3])/100
                    (self.eq if band in BANDS else self.other)[(deck,band)] = value


class HeldEQTests(unittest.TestCase):
    def held(self, *, changed_before_capture=None, prior_incoming_mid=.5, capture_read_delay=0.):
        peer = NativeMixer()
        peer.eq[(2,BANDS[1])] = prior_incoming_mid
        conn = VirtualDJConnection(peer)
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        ids = tuple(recording_id('virtualdj',locator_digest(peer.locators[d])) for d in (1,2))
        session.pair_decks = (1,2)
        session.mixer = TransitionMixer(session.q,session.send)
        mixer = session.mixer
        session.handoff = NativeHandoff(session.q,session.send,session.sleep)
        handoff = session.handoff
        clock = [time.time()]
        capture_delays = []
        session.update(active=True,phase='mixing',startedAt=clock[0]-3,index=0,
                       order=[{'id':tid,'title':str(i)} for i,tid in enumerate(ids)])

        @contextmanager
        def step_guard(name, cutoff):
            if name=='in_low':
                phase = {'playing':True,'bpm':124.,'phase':.42,'phaseClock':1.}
                observed = mixer.signal_observation({**phase,'level':.00709},phase)
                session.update(activeHandoff={'from':ids[0],'to':ids[1],'status':'held'})
                raise ShortEQInputUnverified({**observed,'step':name})
            yield

        def staged_handoff(client):
            mixer.baselines={deck:mixer.read(client,deck) for deck in (1,2)}
            mixer.arm(client,1,2,{'fadeBeats':8,'entryLevel':.62,'label':'Short frequency-EQ handoff'})
            handoff.prepare_transport(client,1,2,8)
            handoff.dispatch(client,1,2,8,play_guard=lambda:nullcontext({'beat':104.,'at':clock[0]}),
                             short_fade_guard=lambda *_:nullcontext(104.))
            mixer.begin(client)
            self.assertIsNone(mixer.arm_readback)
            self.assertEqual(mixer._held_eq_arm,((1,2),(.5,prior_incoming_mid),(0.,0.)))
            peer.crossfader=.4
            mixer.tick(client,2.29,step_guard=step_guard)
            self.assertEqual(mixer.done,{'out_low','out_lead'})
            peer.eq.update({(1,BANDS[0]):.03125,(1,BANDS[1]):.265625})
            session.update(transitionControl=mixer.tick(client,3.346,step_guard=step_guard))
            clock[0]+=.17
            mid = .171875 if changed_before_capture is None else changed_before_capture
            peer.eq.update({(1,BANDS[0]):0.,(1,BANDS[1]):mid})
            if capture_read_delay:
                def delay_capture_read(script):
                    if script=='get_decks' and not capture_delays:
                        self.assertTrue(any("repeat_stop 'hyphy_engine_out_mid'" in cmd for cmd in peer.commands))
                        time.sleep(capture_read_delay)
                        clock[0]+=capture_read_delay
                        capture_delays.append(capture_read_delay)
                peer.before_query = delay_capture_read
            mixer.tick(client,3.699,step_guard=step_guard)

        session.control_lock.acquire()
        with (patch.object(session,'connect',return_value=nullcontext(conn)),
              patch('hyphy_engine.held_eq.time.time',side_effect=lambda:clock[0])):
            session._work(staged_handoff)
        self.assertEqual(session.state['phase'],'takeover')
        self.assertIsNone(session.mixer)
        self.assertFalse(peer.guards)
        self.assertTrue(any("repeat_stop 'hyphy_engine_out_mid'" in cmd for cmd in peer.commands))
        self.assertEqual(capture_delays,[capture_read_delay] if capture_read_delay else [])
        return session,conn,peer

    def test_fresh_set_restores_the_exact_partly_cut_original_bands(self):
        session,conn,peer = self.held()
        witness = session._held_eq
        self.assertIn((1,BANDS[1],.171875,.5),witness.controls)
        self.assertEqual(witness.deck_count,4)
        self.assertEqual(peer.eq[(1,BANDS[1])],.171875)
        self.assertNotIn('_held_eq',session.snapshot())
        peer.playing.clear()
        with patch.object(session,'connect',return_value=nullcontext(conn)):
            result = session.new_set_when_clean()
        self.assertNotEqual(result['id'],witness.owner[0])
        self.assertEqual(set(peer.eq.values()),{.5})
        self.assertIsNone(session._held_eq)
        self.assertEqual(len(peer.guards),1)
        command = peer.guards[0]
        self.assertLessEqual(len(command)+len('/vdj/'),950)
        for deck in range(1,5):
            self.assertIn(f'deck {deck} play ? nothing',command)
        self.assertIn('param_equal `deck 1 eq_mid_freq` 17.1875%', command)
        self.assertIn('param_equal `deck 2 get_filepath`', command)
        self.assertIn('param_equal `crossfader` 40%', command)
        self.assertEqual(peer.variables['$he0'],0)
        self.assertEqual(peer.variables['$he1'],0)

    def test_idle_stop_restores_original_bands_after_owning_the_next_worker(self):
        session,conn,peer = self.held()
        with patch.object(session,'connect',return_value=nullcontext(conn)):
            session.stop()
            session.worker.join(timeout=2)
        self.assertFalse(session.worker.is_alive())
        self.assertFalse(peer.playing)
        self.assertEqual(set(peer.eq.values()),{.5})
        self.assertEqual(len(peer.guards),1)
        self.assertIsNone(session._held_eq)

    def test_slow_native_readback_does_not_move_the_projected_eq_step(self):
        for value, owned in ((.171875,True),(.203125,False)):
            with self.subTest(value=value):
                session,conn,peer = self.held(changed_before_capture=value,capture_read_delay=.035)
                self.assertEqual(session._held_eq is not None,owned)
                peer.playing.clear()
                with patch.object(session,'connect',return_value=nullcontext(conn)):
                    session.new_set_when_clean()
                self.assertEqual(len(peer.guards),int(owned))
                self.assertEqual(peer.eq[(1,BANDS[1])],.5 if owned else value)

    def test_owned_arm_restore_uses_the_actual_prior_control_position(self):
        session,conn,peer = self.held(prior_incoming_mid=.65)
        peer.playing.clear()
        with patch.object(session,'connect',return_value=nullcontext(conn)):
            session.new_set_when_clean()
        self.assertEqual(peer.eq[(2,BANDS[1])],.65)
        self.assertEqual(peer.eq[(1,BANDS[1])],.5)

    def test_uncertain_guard_is_never_dispatched_again(self):
        session,conn,peer = self.held()
        peer.playing.clear()
        peer.lose_receipt = True
        with patch.object(session,'connect',return_value=nullcontext(conn)):
            with self.assertRaisesRegex(FreshSetBlocked,'restoration is unconfirmed'):
                session.new_set_when_clean()
            self.assertIsNone(session._held_eq)
            session.new_set_when_clean()
        self.assertEqual(len(peer.guards),1)
        self.assertEqual(peer.variables['$he0'],0)
        self.assertEqual(peer.variables['$he1'],0)

    def test_a_deliberate_console_adjustment_withdraws_held_eq_ownership(self):
        session,conn,peer = self.held()
        identifier = session._held_eq.ids[0]
        applied = {'control':'mid','verified':True,'message':'Midrange confirmed.'}
        with (patch.object(session,'connect',return_value=nullcontext(conn)),
              patch('hyphy_engine.vdj_session.console_control',return_value=applied),
              patch.object(session,'telemetry')):
            session.console_control({'control':'mid','deck':1,'value':.17,'expectedTrackId':identifier,
                                     'observedAt':time.time()})
            self.assertIsNone(session._held_eq)
            peer.playing.clear()
            session.new_set_when_clean()
        self.assertFalse(peer.guards)

    def test_active_manual_deck_or_changed_mixer_never_gets_restored(self):
        for event in ('active-prepare','knob-before-capture','knob-after-capture','knob-at-dispatch',
                      'new-load','new-owner'):
            with self.subTest(event=event):
                mid = .203125 if event=='knob-before-capture' else None
                session,conn,peer = self.held(changed_before_capture=mid)
                peer.playing = {3} if event=='active-prepare' else set()
                if event=='knob-before-capture':
                    self.assertIsNone(session._held_eq)
                elif event=='knob-after-capture':
                    peer.eq[(1,BANDS[1])] = .333
                elif event=='knob-at-dispatch':
                    peer.before_dispatch = lambda: peer.eq.update({(1,BANDS[1]):.29})
                elif event=='new-load':
                    peer.locators[1]='netsearch://bp22192'
                elif event=='new-owner':
                    session._transport_generation += 1
                with patch.object(session,'connect',return_value=nullcontext(conn)):
                    if event=='active-prepare':
                        with self.assertRaisesRegex(FreshSetBlocked,'Pause all decks'):
                            session.new_set_when_clean()
                    else:
                        session.new_set_when_clean()
                self.assertNotEqual(set(peer.eq.values()),{.5})
                self.assertEqual(len(peer.guards),1 if event=='knob-at-dispatch' else 0)
                self.assertIsNone(session._held_eq)

    def test_a_too_old_paused_witness_cannot_restore_knobs(self):
        session,conn,peer = self.held()
        later = session._held_eq.captured_at+301
        peer.playing.clear()
        with (patch.object(session,'connect',return_value=nullcontext(conn)) as connect,
              patch('hyphy_engine.held_eq.time.monotonic',return_value=later)):
            session.new_set_when_clean()
        self.assertEqual(peer.eq[(1,BANDS[1])],.171875)
        self.assertFalse(peer.guards)
        connect.assert_not_called()

    def test_a_new_arm_clears_the_previous_handoff_witness(self):
        conn = VirtualDJConnection(NativeMixer())
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        mixer = TransitionMixer(session.q,session.send)
        mixer.baselines={deck:mixer.read(conn,deck) for deck in (1,2)}
        first = {'fadeBeats':8,'entryLevel':.62}
        mixer.arm(conn,1,2,first)
        mixer.begin(conn)
        self.assertIsNotNone(mixer._held_eq_arm)
        self.assertIsNone(mixer.arm_readback)
        mixer.arm(conn,1,2,{'fadeBeats':8,'entryLevel':.62})
        self.assertIsNone(mixer._held_eq_arm)
        self.assertIsNotNone(mixer.arm_readback)

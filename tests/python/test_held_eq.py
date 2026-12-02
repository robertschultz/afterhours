"""Held EQ cleanup through the real session worker and the native guard format."""

from contextlib import nullcontext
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
        self.playing = {1,2}
        self.locators = {1:'netsearch://bp17821',2:'netsearch://ap304421'}
        self.eq = {(1,BANDS[0]):0.,(1,BANDS[1]):.171875,(2,BANDS[0]):0.,(2,BANDS[1]):0.}
        self.crossfader = .4
        self.commands = []
        self.guards = []
        self.variables = {}
        self.before_dispatch = lambda: None
        self.lose_receipt = False

    def query(self, script, kind=None):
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
        return self.eq[(deck,action)]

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


class HeldEQTests(unittest.TestCase):
    def held(self, *, changed_before_capture=False, prior_incoming_mid=.5):
        peer = NativeMixer()
        if changed_before_capture:
            peer.eq[(1,BANDS[1])] = .44
        conn = VirtualDJConnection(peer)
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        ids = tuple(recording_id('virtualdj',locator_digest(peer.locators[d])) for d in (1,2))
        session.pair_decks = (1,2)
        session.mixer = TransitionMixer(session.q,session.send)
        mixer = session.mixer
        mixer.outgoing,mixer.incoming = (1,2)
        mixer.lead_mode = 'frequency-eq'
        mixer.done = {'out_low','out_lead'}
        mixer.recipe = {}
        mixer.ramps = {'out_low':1,'out_mid':1}
        mixer.armed = {1:dict.fromkeys(BANDS,.5),2:dict.fromkeys(BANDS,0.)}
        mixer.arm_readback = {BANDS[0]:.5,BANDS[1]:prior_incoming_mid},dict.fromkeys(BANDS,0.)
        session.handoff = NativeHandoff(session.q,session.send,session.sleep)
        session.handoff.short_fade = {'phase':'overlap','hold':.4}
        session.update(active=True,phase='mixing',startedAt=time.time()-3,index=0,
                       order=[{'id':tid,'title':str(i)} for i,tid in enumerate(ids)],
                       activeHandoff={'from':ids[0],'to':ids[1],'status':'held'},
                       transitionControl={'outgoingDeck':1,'incomingDeck':2,'readCompletedAt':time.time()-.17,
                                          'outgoing':dict(zip(BANDS,(.03125,.265625),strict=True))})

        def hold(_):
            raise ShortEQInputUnverified({'status':'signal-quiet','step':'in_low','outgoingBpm':124.})

        session.control_lock.acquire()
        with patch.object(session,'connect',return_value=nullcontext(conn)):
            session._work(hold)
        self.assertEqual(session.state['phase'],'takeover')
        self.assertIsNone(session.mixer)
        self.assertFalse(peer.guards)
        self.assertTrue(any("repeat_stop 'hyphy_engine_out_mid'" in cmd for cmd in peer.commands))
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
        for event in ('active-prepare','knob-before-capture','knob-after-capture','knob-at-dispatch','new-load','new-owner'):
            with self.subTest(event=event):
                session,conn,peer = self.held(changed_before_capture=event=='knob-before-capture')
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

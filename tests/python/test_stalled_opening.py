"""Exact single-record stall recovery with test-owned native playback."""
from contextlib import contextmanager, nullcontext
import json
from pathlib import Path
import tempfile
from threading import Lock
import re
import unittest
from unittest.mock import Mock, patch

from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.dj_bridge import BridgeDeadlineReached
from hyphy_engine.manual_opening import NATIVE_SCRIPT_LIMIT
from hyphy_engine.native_recording import ExactRecording
from hyphy_engine.opening_playback import start_and_prepare
from hyphy_engine.playback import PlaybackError
from hyphy_engine.session_recovery import SessionRecovery
from hyphy_engine.vdj_catalog import PausedTargetChanged, load_exact_recording, paused_load_target
from hyphy_engine.vdj_session import DJSession
from hyphy_engine.voice_stop_requests import VoiceStopRequests
from hyphy_engine.virtualdj_playback import VirtualDJConnection
from test_exact_recording_restore import Peer as LoadPeer


SUB_MICROBEAT = -1.2436053111741785e-06
SUB_MICROBEAT_LITERAL = '-0.0000012436053111741785'
FROZEN_BEAT = -4.616114165401086e-05
FROZEN_LEVEL = 0.20404931902885437


class OpeningPeer:
    def __init__(self, case):
        self.case = case
        self.connection = VirtualDJConnection(self)
        self.locator = 'netsearch://ap12345'
        self.folder = 'applemusic:'
        self.playing = [False]*4
        self.position_ms = -4
        self.beat = -.008
        if case=='sub-microbeat stall':
            self.position_ms,self.beat = 31_526,SUB_MICROBEAT
        self.frozen_positive = case.startswith('positive frozen')
        self.deck_level = FROZEN_LEVEL if self.frozen_positive else 0
        if self.frozen_positive:
            self.position_ms,self.beat = 318,FROZEN_BEAT
        self.fader = 0
        self.left = True
        self.automix = False
        self.scratch = {}
        self.starts = 0
        self.pauses = 0
        self.guards = []
        self.unscoped = []
        self.opening_reads = 0
        self.dispatch_hook = None
        self.stage_hook = None
        self.now = 0
        self.deadline = None
        self.in_flight = None
        self.moving_stop_stage = None
        self.fail_pause_cleanup = False

    def read(self, reading):
        return self.connection.read(reading)

    @contextmanager
    def native_deadline(self, cutoff):
        previous = self.deadline
        self.deadline = min(previous,cutoff) if previous is not None else cutoff
        try:
            yield
        finally:
            self.deadline = previous

    def check_budget(self):
        if self.deadline is not None and self.now>=self.deadline:
            raise BridgeDeadlineReached('Synthetic native deadline elapsed.')

    def guarded_service_opening(self, **options):
        if options.get('actions') is None:
            options['dispatch']('fixture Play')
            self.starts += 1
            self.playing[0] = True
            if self.case=='lost Play receipt':
                raise PlaybackError('Opening dispatch is unconfirmed.')
            if self.case=='another deck playing':
                self.playing[3] = True
            if self.case=='positive frozen away from opening cue':
                self.position_ms += 35

    def guarded_stalled_opening_pause(self, **options):
        return self.connection.guarded_stalled_opening_pause(**options)

    def guarded_held_opening_pause(self, witness, **options):
        return self.connection.guarded_held_opening_pause(witness,**options)

    def clear_stalled_opening_scratch(self, **options):
        return self.connection.clear_stalled_opening_scratch(**options)

    def clear_service_opening_scratch(self):
        return self.connection.clear_service_opening_scratch()

    def query(self, script, _kind=None):
        self.check_budget()
        if (self.moving_stop_stage=='late native clock' and script=='deck 1 get_beatpos'
                and self.deadline is not None):
            self.now=self.deadline+.001
        if script=='get_browsed_folder_path':
            return self.folder
        if script=='get_browsed_folder':
            return 'Apple Music'
        if script.startswith('get_var '):
            return self.scratch.get(script.split()[1],0)
        if script.startswith('deck '):
            _, deck, command = script.split(maxsplit=2)
            return {'get_deck':int(deck), 'play':self.playing[int(deck)-1], 'loaded':deck=='1',
                    'get_filepath':self.locator,'deck_has_error':False,'get_time total absolute':400_000,
                    'get_time elapsed absolute':self.position_ms,'get_beatpos':self.beat,'get_bpm':121,
                    "cross_assign 'left'":self.left,'loop':False,'pfl':False,'pitch':.5,'volume':.7,
                    'get_level':.2174261212348938 if self.frozen_positive and self.starts else
                                .0003 if self.starts and self.case=='residual deck signal' else 0,
                    'get_vu_meter':(str(self.deck_level) if self.case=='positive frozen unknown raw meter' else
                                    self.deck_level) if self.starts else 0,
                    'eq_low_freq':.5,'eq_mid_freq':.5,'eq_high_freq':.5,'level':.7}.get(command,.5)
        master_level = (.20404928922653198 if self.frozen_positive else
                        {'signal on master':.2,'residual master signal':.0003,'unknown meter':'0'}.get(self.case,0))
        return {'get_decks':4,'automix':self.automix,'crossfader':self.fader,'mixermode':True,'fake_eq':False,'fake_mixer':False,
                'get_vu_meter':0,'get_level':master_level if self.starts else 0}[script]

    def send_text(self, command, value):
        self.scratch[command.split()[1]] = value
        if self.stage_hook:
            self.stage_hook()

    def send(self, command):
        self.check_budget()
        if command=='fixture Play':
            if self.dispatch_hook:
                self.dispatch_hook()
            return
        if command.startswith(('deck 1 ','deck 2 ','deck 3 ','deck 4 ')):
            self.unscoped.append(command)
            for deck in re.findall(r'deck ([1-4]) pause',command):
                self.playing[int(deck)-1]=False
            return
        if command.startswith('set_var '):
            _, slot, value = command.split()
            if self.fail_pause_cleanup and slot in ("'$hop'","'$hor'") and value=='0':
                raise OSError('Synthetic moving Pause cleanup failure.')
            if self.case in ('unclear guard cleanup','positive frozen unclear cleanup') and slot=="'$hop'" and value=='0':
                raise OSError('Synthetic guard cleanup failure.')
            self.scratch[slot] = int(value)
            return
        self.guards.append(command)
        if self.case in ('delayed native packet','unclear guard cleanup','positive frozen delayed packet',
                         'positive frozen unclear cleanup'):
            self.now = self.deadline+.01
            self.in_flight = command
            return
        self.apply_guard(command)

    def apply_guard(self, command):
        ready = int(re.search(r"param_equal `get_var '\$hop'` (\d+)",command)[1])
        if 'param_bigger' in command:
            self.apply_moving_pause(command,ready)
            return
        position = float(re.search(r'param_equal `deck 1 get_time elapsed absolute` ([\d.-]+)',command)[1])
        beat = float(re.search(r'param_equal `deck 1 get_beatpos` ([\d.-]+)',command)[1])
        if self.frozen_positive:
            positive = re.search(r'param_equal `deck 1 get_vu_meter` ([\d.]+)%',command)
            assert positive and float(positive[1])/100==FROZEN_LEVEL,command
        else:
            assert all(f'param_equal `{meter}` 0%' in command for meter in ('get_vu_meter','get_level','deck 1 get_level'))
        if self.case in ('clock recovers at dispatch','positive frozen clock moves at dispatch'):
            self.position_ms = 140
            self.beat = .3
        elif self.case=='foreign deck at dispatch':
            self.locator = 'netsearch://ap54321'
        elif self.case=='positive frozen meter changes at dispatch':
            self.deck_level = .3
        marker = "'$hop'"
        if self.scratch[marker]!=ready:
            return
        if (self.locator!=self.scratch["'$hor'"] or self.position_ms!=position or self.beat!=beat
                or not self.playing[0] or any(self.playing[1:]) or self.case=='signal resumes at dispatch'
                or self.frozen_positive and self.deck_level!=FROZEN_LEVEL):
            self.scratch[marker] = ready+2
            return
        self.pauses += 1
        self.playing[0] = False
        if self.case=='positive frozen clock moves after Pause':
            self.position_ms += 1
        if self.case=='positive frozen meters drop after Pause':
            self.deck_level = 0
        if self.case not in ('lost Pause receipt','positive frozen lost Pause receipt'):
            self.scratch[marker] = ready+1

    def apply_moving_pause(self, command, ready):
        if self.scratch["'$hop'"]!=ready:
            return
        stage = self.moving_stop_stage
        if stage=='unreceived':
            self.in_flight = command
            return
        self.scratch["'$hop'"] = ready+2
        self.position_ms += 3
        self.beat += .006
        if stage=='foreign A':
            self.locator = 'netsearch://ap77777'
        if stage=='foreign B':
            self.playing[1] = True
        if stage=='spare D':
            self.playing[3] = True
        if stage=='changed route':
            self.fader = .25
        if stage=='forward seek':
            self.position_ms += 500
        if stage=='backward seek':
            self.position_ms -= 500
        if stage=='beat grid moves':
            self.beat += 4
        if (self.locator!=self.scratch["'$hor'"] or any(self.playing[1:]) or not self.playing[0]
                or self.fader!=0 or not self.left):
            return
        for query,value in (('get_time elapsed absolute',self.position_ms),('get_beatpos',self.beat)):
            limits = [float(re.search(fr'{query} & param_{sign} ([\d.-]+)',command)[1])
                      for sign in ('smaller','bigger')]
            if not limits[0]<=value<=limits[1]:
                return
        self.pauses += 1
        self.playing[0]=False
        if stage!='lost acknowledgement':
            self.scratch["'$hop'"] = ready+1


class StalledOpeningTests(unittest.TestCase):
    def run_opening(self, case='stalled', *, recovery=None, checkpoint=None, expected_starts=1):
        peer = OpeningPeer(case)
        session = DJSession(Lock())
        self.addCleanup(session.crate.close)
        session.solo_opening_recovery=recovery
        if checkpoint:
            peer.dispatch_hook=lambda:checkpoint(session)
        digest = locator_digest(peer.locator)
        identity = recording_id('virtualdj',digest)
        folder_id = locator_digest(peer.folder)
        track = {'id':identity,'title':'Quiet fixture','artist':'Fixture artist','bpm':121,
                 'engine':{'selection_id':digest,'folder_id':folder_id}}
        session.folder = {'id':folder_id}
        session.update(order=[track],phase='loading',active=True,startedAt=None)
        def sleep(seconds):
            peer.now += seconds

        session.sleep = sleep

        def telemetry(_client, *, clock_only=False):
            position_ms = peer.position_ms
            beat = peer.beat
            if peer.starts and peer.playing[0] and not clock_only:
                peer.opening_reads += 1
                sample = peer.opening_reads
                if case in ('open clock advances','open clock advances with signal'):
                    beat += .4*sample
                    position_ms += 200*sample
                elif case=='slow first telemetry after an early deck sample':
                    beat += 2*peer.now
                    position_ms += 1000*peer.now
                    if sample==1:
                        peer.now += .55
                elif case=='beat jumps before clock advances':
                    beat += .08 if sample==1 else .4*(sample-1)
                    position_ms += 200*(sample-1)
                elif case=='beat jumps without elapsed movement':
                    beat += .08
                elif case in ('cue seek after Play','cue seek before first read'):
                    if sample>=2 or case=='cue seek before first read':
                        beat += 10+.4*(sample-1)
                        position_ms += 5000+200*(sample-1)
                elif case=='recording changes while confirming' and sample==2:
                    peer.locator = 'netsearch://ap99999'
                elif case=='Stop before confirmation with a foreign Deck B' and sample==1:
                    session.stop()
                    peer.playing[1] = True
                elif case=='positive frozen still advances slightly' and sample==3:
                    position_ms += 1
                elif case=='positive frozen meter varies' and sample==3:
                    peer.deck_level = .3
                elif case=='positive frozen other physical deck starts' and sample==3:
                    peer.playing[3] = True
                elif case=='positive frozen request replaced' and sample==12:
                    session.state['copilot']['selectionEpoch'] = 1
                elif case=='beat rate jumps':
                    position_ms = -4+1000*peer.now
                    beat = -.008+2*peer.now+(18 if sample>=2 else 0)
                    peer.position_ms,peer.beat = position_ms,beat
                elif case in ('fader moves when confirming','routing moves when confirming',
                              'another program deck starts','spare deck starts outside frame','automix starts',
                              'opening request loses its epoch','recording changes after frame'):
                    beat += .4*sample
                    position_ms += 200*sample
                    if sample==2:
                        if case=='fader moves when confirming':peer.fader = 1
                        if case=='routing moves when confirming':peer.left = False
                        if case=='another program deck starts':peer.playing[1] = True
                        if case=='spare deck starts outside frame':peer.playing[2] = True
                        if case=='automix starts':peer.automix = True
                        if case=='opening request loses its epoch':session.state['copilot']['selectionEpoch'] = 1
            if peer.starts and case=='elapsed moves without beat':
                position_ms += 125
            exact = {'deck':1,'id':recording_id('virtualdj',locator_digest(peer.locator)),
                     'bpm':121,'playing':peer.playing[0],'beatPosition':beat,'position':position_ms/1000,
                     'level':peer.deck_level if peer.starts and peer.frozen_positive else
                             .2 if peer.starts and case in ('signal on deck','open clock advances with signal') else 0}
            state = {'decks':[exact,{'deck':2,'playing':peer.playing[1]}],'crossfader':peer.fader}
            session.update(telemetry=state)
            if case=='recording changes after frame' and peer.opening_reads==2:
                peer.locator = 'netsearch://ap99999'
            return state

        session.telemetry = telemetry
        session.connect = lambda **_:nullcontext(peer)
        session.load = Mock(side_effect=AssertionError('The exact preloaded recording is already owned.'))
        if case=='approval changes during staging':
            peer.stage_hook = lambda:session.state['copilot'].update(selectionEpoch=1)
        if case=='positive frozen foreign deck during staging':
            def replace_recording():
                peer.locator = 'netsearch://ap99999'
            peer.stage_hook = replace_recording
        run_rolling = Mock()
        with (patch('hyphy_engine.opening_playback.prepare_rolling_opener',run_rolling),
              patch('hyphy_engine.opening_playback.time.monotonic',side_effect=lambda:peer.now)):
            session.control_lock.acquire()
            session._work(lambda client:start_and_prepare(session,client,[track],single=True,startup_id='a'*32))
        self.assertEqual(peer.starts,expected_starts)
        session.load.assert_not_called()
        peer.session = session
        return session.snapshot(),peer,run_rolling

    def test_one_native_pause_for_a_quiet_exact_stall_then_publish_receipt(self):
        state,peer,rolling = self.run_opening()
        self.assertEqual(state['phase'],'error')
        self.assertEqual(state['startup']['stalledOpening']['pauseVerified'],True)
        self.assertEqual(state['startup']['stalledOpening']['pausedCue']['positionMs'],-4)
        self.assertIsNone(state['startedAt'])
        self.assertEqual(peer.pauses,1)
        self.assertFalse(any(peer.playing))
        self.assertTrue(all(value==0 for value in peer.scratch.values()))
        self.assertEqual(state['recordingAvailability'],[])
        rolling.assert_not_called()
        script, = peer.guards
        self.assertLessEqual(len(script.encode('ascii'))+len('/vdj/'),NATIVE_SCRIPT_LIMIT)
        self.assertIn('param_equal `deck 1 get_time elapsed absolute` -4',script)
        self.assertIn('param_equal `deck 1 get_beatpos` -0.008',script)
        self.assertIn('param_equal `get_level` 0%',script)
        self.assertIn('deck 4 play ?',script)
        self.assertNotIn('netsearch://',script)

    def test_frozen_positive_native_meters_allow_only_verified_cleanup(self):
        for case in ('positive frozen stable','positive frozen meters drop after Pause'):
            with self.subTest(case=case):
                state,peer,rolling = self.run_opening(case)
                self.assertEqual(peer.opening_reads,12)
                self.assertEqual(peer.pauses,1)
                self.assertEqual(state['phase'],'error')
                self.assertTrue(state['startup']['frozenOpeningPause']['pauseVerified'])
                self.assertNotIn('stalledOpening',state['startup'])
                self.assertNotIn('rejectedLoad',state['startup'])
                self.assertIsNone(state['startedAt'])
                self.assertFalse(any(peer.playing))
                self.assertFalse(state.get('resumeBlocked'))
                self.assertEqual(state['recordingAvailability'],[])
                rolling.assert_not_called()
                script, = peer.guards
                self.assertLessEqual(len(script.encode('ascii'))+len('/vdj/'),NATIVE_SCRIPT_LIMIT)
                self.assertIn('param_equal `deck 1 get_time elapsed absolute` 318.0',script)
                self.assertIn('param_equal `deck 1 get_beatpos` -0.00004616114165401086',script)
                self.assertNotIn('netsearch://',script)

    def test_positive_stall_needs_frozen_clocks_signal_route_and_receipt(self):
        for stage in ('still advances slightly','away from opening cue','meter varies','unknown raw meter','other physical deck starts',
                      'request replaced','foreign deck during staging','clock moves at dispatch','meter changes at dispatch',
                      'clock moves after Pause','lost Pause receipt','delayed packet','unclear cleanup'):
            with self.subTest(stage=stage):
                state,peer,rolling = self.run_opening('positive frozen '+stage)
                self.assertNotIn('frozenOpeningPause',state['startup'])
                self.assertNotIn('stalledOpening',state['startup'])
                self.assertNotIn('rejectedLoad',state['startup'])
                self.assertEqual(state['recordingAvailability'],[])
                self.assertEqual(peer.pauses,int(stage in ('clock moves after Pause','lost Pause receipt')))
                sends = stage in ('clock moves at dispatch','meter changes at dispatch','clock moves after Pause',
                                  'lost Pause receipt','delayed packet','unclear cleanup')
                self.assertEqual(len(peer.guards),int(sends))
                self.assertTrue(state.get('resumeBlocked'))
                rolling.assert_not_called()
                if stage=='delayed packet':
                    self.assertTrue(all(value==0 for value in peer.scratch.values()))
                    peer.apply_guard(peer.in_flight)
                    self.assertTrue(peer.playing[0])
                    self.assertEqual(peer.pauses,0)

    def test_merely_active_or_ambiguous_opening_gets_no_recovery_pause(self):
        for case in ('lost Play receipt','another deck playing','signal on master','signal on deck',
                     'residual master signal','residual deck signal','unknown meter',
                     'elapsed moves without beat','approval changes during staging'):
            with self.subTest(case=case):
                state,peer,rolling = self.run_opening(case)
                self.assertNotIn('stalledOpening',state['startup'])
                self.assertEqual(peer.pauses,0)
                self.assertEqual(peer.guards,[])
                self.assertTrue(peer.playing[0])
                rolling.assert_not_called()

    def test_native_guard_refuses_an_advancing_or_changed_recording(self):
        for case in ('clock recovers at dispatch','foreign deck at dispatch','signal resumes at dispatch'):
            with self.subTest(case=case):
                state,peer,rolling = self.run_opening(case)
                self.assertEqual(len(peer.guards),1)
                self.assertEqual(peer.pauses,0)
                self.assertNotIn('stalledOpening',state['startup'])
                self.assertTrue(peer.playing[0])
                rolling.assert_not_called()

    def test_installed_stall_clock_value_is_fixed_decimal_for_pause_and_replacement(self):
        with patch('hyphy_engine.virtualdj_playback.secrets.randbelow',return_value=999_998):
            state,peer,_=self.run_opening('sub-microbeat stall')
        pause,=peer.guards
        self.assertIn(f'param_equal `deck 1 get_beatpos` {SUB_MICROBEAT_LITERAL} ?',pause)
        self.assertIn('param_equal `deck 1 get_time elapsed absolute` 31526.0 ?',pause)
        self.assertLessEqual(len(pause.encode('ascii'))+len('/vdj/'),NATIVE_SCRIPT_LIMIT)
        self.assertEqual(state['startup']['stalledOpening']['pausedCue']['beat'],SUB_MICROBEAT)

        native=StalledLoadPeer(None,beat_literal=SUB_MICROBEAT_LITERAL,position_literal='31526.0')
        folder=locator_digest('beatport:')
        new=locator_digest('netsearch://bp2')
        target=paused_load_target(native,1)
        cue={'beat':SUB_MICROBEAT,'positionMs':31526.0,'crossfader':0,'deckCount':4,'target':target}
        with patch('hyphy_engine.vdj_catalog.secrets.randbelow',return_value=999_998):
            result=load_exact_recording(native,1,ExactRecording(new,'netsearch://bp2'),new,folder,target,
                                        wait=lambda _:None,atomic_target=target,stalled_cue=cue)
        self.assertTrue(result['verified'])
        self.assertEqual(native.loads,1)

    def test_unknown_pause_dispatch_never_becomes_a_replacement_receipt(self):
        state,peer,rolling = self.run_opening('lost Pause receipt')
        self.assertEqual(peer.pauses,1)
        self.assertEqual(len(peer.guards),1)
        self.assertNotIn('stalledOpening',state['startup'])
        self.assertTrue(all(value==0 for value in peer.scratch.values()))
        rolling.assert_not_called()

    def test_paused_opener_guard_is_revoked_before_delayed_packet_can_pause(self):
        state,peer,_ = self.run_opening('delayed native packet')
        self.assertNotIn('stalledOpening',state['startup'])
        self.assertIsNotNone(peer.in_flight)
        self.assertTrue(all(value==0 for value in peer.scratch.values()))
        peer.apply_guard(peer.in_flight)
        self.assertTrue(peer.playing[0])
        self.assertEqual(peer.pauses,0)

    def test_unconfirmed_guard_cleanup_blocks_another_launch(self):
        state,peer,_ = self.run_opening('unclear guard cleanup')
        self.assertNotIn('stalledOpening',state['startup'])
        self.assertTrue(state['resumeBlocked'])
        self.assertEqual(state['cleanupPending'],{'ramps':[],'unknown':False,'openingPauseScratch':True,'soloOpening':True})
        self.assertEqual(peer.scratch["'$hor'"],0)
        self.assertTrue(peer.playing[0])
        self.assertEqual(peer.pauses,0)
        peer.case = 'stalled'
        peer.playing[0] = False
        peer.session.stop()
        peer.session.worker.join(2)
        self.assertFalse(peer.session.snapshot()['resumeBlocked'])
        self.assertTrue(all(value==0 for value in peer.scratch.values()))

    def test_advancing_opening_continues_to_rolling_without_a_recovery_guard(self):
        for case,signal in (('open clock advances',False),('open clock advances with signal',True),
                            ('beat jumps before clock advances',False),
                            ('slow first telemetry after an early deck sample',False)):
            with self.subTest(case=case):
                state,peer,rolling = self.run_opening(case)
                self.assertIsNotNone(state['startedAt'])
                self.assertEqual(peer.opening_reads,2)
                self.assertEqual(peer.pauses,0)
                receipt = next(event for event in state['events'] if event['kind']=='playing')
                self.assertEqual(receipt['clockBasis'],'native-elapsed-and-beat')
                self.assertIs(receipt['deckSignalObserved'],signal)
                rolling.assert_called_once()

    def test_unrelated_clock_or_recording_change_does_not_confirm_or_retry(self):
        for case in ('beat jumps without elapsed movement','cue seek after Play','cue seek before first read',
                     'recording changes while confirming','beat rate jumps','fader moves when confirming',
                     'routing moves when confirming','another program deck starts','spare deck starts outside frame',
                     'automix starts','opening request loses its epoch','recording changes after frame'):
            with self.subTest(case=case):
                state,peer,rolling = self.run_opening(case)
                self.assertEqual(state['phase'],'takeover')
                self.assertIsNone(state['startedAt'])
                held = ('beat jumps without elapsed movement','cue seek after Play','cue seek before first read','beat rate jumps')
                self.assertEqual(state['startup']['status'],'playback-held' if case in held else 'playback-unconfirmed')
                self.assertTrue(state['cleanupPending']['soloOpening'])
                self.assertNotIn('stalledOpening',state['startup'])
                self.assertEqual(peer.pauses,0)
                rolling.assert_not_called()

    def test_opening_hold_blocks_automatic_work_and_explicit_stop_never_pauses_foreign_decks(self):
        state, peer, _ = self.run_opening('beat rate jumps')
        session = peer.session
        self.assertTrue(peer.playing[0])
        self.assertEqual(state['phase'],'takeover')
        self.assertEqual(state['startup']['status'],'playback-held')
        self.assertTrue(state['startup']['playAcknowledged'])
        self.assertIsNotNone(state['startup']['playDispatchedAt'])
        with self.assertRaisesRegex(ValueError,'Opening verification is unresolved'):
            session.discover('different artist')
        with self.assertRaisesRegex(ValueError,'Opening verification is unresolved'):
            session.prepare_fresh_set()
        peer.locator = 'netsearch://ap987654'
        session.stop()
        session.worker.join(2)
        self.assertEqual(session.snapshot()['phase'],'takeover')
        self.assertTrue(session.snapshot()['resumeBlocked'])
        self.assertTrue(peer.playing[0])
        self.assertEqual(peer.pauses,0)
        self.assertEqual(peer.starts,1)

        # The operator physically paused the transport. Stop verifies that state.
        peer.playing[0] = False
        peer.playing[3] = True
        session.stop()
        session.worker.join(2)
        self.assertTrue(session.snapshot()['resumeBlocked'])
        self.assertTrue(peer.playing[3])
        peer.playing[3] = False
        session.stop()
        session.worker.join(2)
        after = session.snapshot()
        self.assertEqual(after['phase'],'stopped')
        self.assertFalse(after['resumeBlocked'])
        self.assertTrue(after['startup']['pauseVerified'])
        self.assertEqual(peer.pauses,0)

    def test_stop_during_opening_verification_does_not_pause_a_foreign_deck(self):
        state, peer, rolling = self.run_opening('Stop before confirmation with a foreign Deck B')
        self.assertEqual(state['phase'],'takeover')
        self.assertEqual(state['startup']['status'],'playback-unconfirmed')
        self.assertTrue(state['startup']['playAcknowledged'])
        self.assertIsNotNone(state['startup']['playDispatchedAt'])
        self.assertTrue(state['resumeBlocked'])
        self.assertIsNone(state['startedAt'])
        self.assertTrue(peer.playing[1])
        self.assertEqual(peer.starts,1)
        self.assertEqual(peer.pauses,0)
        self.assertEqual(peer.unscoped,[])
        rolling.assert_not_called()

    def test_unacknowledged_play_cannot_execute_after_its_native_nonce_is_revoked(self):
        peer = OpeningPeer('staged but unacknowledged Play')
        locator = locator_digest(peer.locator)
        folder = locator_digest(peer.folder)
        pending = []
        with self.assertRaisesRegex(PlaybackError,'Opening dispatch is unconfirmed'):
            peer.connection.guarded_service_opening(selection_id=locator,folder_id=folder,deck_count=4,
                                                    level=.7,dispatch=pending.append)
        self.assertEqual(len(pending),1)
        command, = pending
        self.assertLessEqual(len(('/vdj/'+command).encode()),NATIVE_SCRIPT_LIMIT)
        marker = re.match(r"\( param_equal `get_var '\$hyphy_og'` (\d+) \?",command)
        self.assertIsNotNone(marker)
        nonce = int(marker[1])
        self.assertTrue(command.endswith(': nothing )'))
        self.assertEqual(peer.scratch["'$hyphy_og'"],0)
        self.assertEqual(peer.scratch["'$hyphy_or'"],0)
        peer.scratch["'$hyphy_og'"] = nonce+3
        peer.scratch["'$hyphy_or'"] = peer.locator
        if peer.scratch["'$hyphy_og'"]==nonce:
            peer.playing[0] = True
        self.assertFalse(peer.playing[0])
        self.assertEqual(peer.scratch["'$hyphy_og'"],nonce+3)

    def test_pending_play_checkpoint_restores_only_the_native_hold(self):
        with tempfile.TemporaryDirectory() as folder:
            store=SessionRecovery(Path(folder)/'queue.json')

            def checkpoint(session):
                self.assertTrue(store.solo_opening_path.is_file())
                # Simulate a restart both before and after the periodic queue save.
                for queue_written in (False,True):
                    with self.subTest(queue_written=queue_written):
                        if queue_written:
                            store.save(session)
                            record=json.loads(store.path.read_bytes())
                            self.assertIsNone(record['session'])
                            self.assertEqual(record['cleanup'],{'resumeBlocked':True,'cleanupPending':{
                                'soloOpening':True,'ramps':[],'unknown':False,
                            }})
                        native=Mock(side_effect=AssertionError('Recovery must not open the native connection.'))
                        restored=DJSession(Lock(),client_factory=native)
                        self.addCleanup(restored.crate.close)
                        result=SessionRecovery(store.path).restore(restored)
                        self.assertEqual(result['status'],'cleanup-required')
                        self.assertFalse(result['autoplay'])
                        self.assertTrue(restored.state['cleanupPending']['soloOpening'])
                        self.assertIsNone(restored.state['startup'])
                        self.assertIsNone(restored.state.get('startedAt'))
                        native.assert_not_called()

            state,peer,_=self.run_opening('beat rate jumps',recovery=store,checkpoint=checkpoint)
            self.assertTrue(state['resumeBlocked'])
            self.assertTrue(store.solo_opening_path.exists())
            peer.playing[0] = False
            peer.session.stop()
            peer.session.worker.join(2)
            self.assertFalse(peer.session.snapshot()['resumeBlocked'])
            self.assertFalse(store.solo_opening_path.exists())
            recovered=DJSession(Lock(),client_factory=Mock(side_effect=AssertionError('No native recovery call.')))
            self.addCleanup(recovered.crate.close)
            self.assertEqual(store.restore(recovered)['status'],'empty')
            self.assertFalse(recovered.state.get('resumeBlocked'))

    def test_durable_hold_write_must_succeed_before_native_play(self):
        with tempfile.TemporaryDirectory() as folder:
            store=SessionRecovery(Path(folder)/'queue.json')
            with patch.object(store,'_sync_directory',side_effect=OSError('Unavailable storage')):
                state,peer,rolling=self.run_opening('stalled',recovery=store,expected_starts=0)
            self.assertIn('No Play was sent',state['message'])
            self.assertTrue(store.solo_opening_path.exists())
            self.assertTrue(state['resumeBlocked'])
            self.assertFalse(any(peer.playing))
            rolling.assert_not_called()

    def test_pending_play_is_projected_in_the_periodic_checkpoint_without_restoring_authority(self):
        with tempfile.TemporaryDirectory() as folder:
            store=SessionRecovery(Path(folder)/'queue.json')
            self.run_opening('stalled',checkpoint=store.save)
            record=json.loads(store.path.read_bytes())
            self.assertEqual(record['cleanup'],{'resumeBlocked':True,'cleanupPending':{
                'soloOpening':True,'ramps':[],'unknown':False,
            }})
            self.assertTrue(record['soloOpeningMarker'])
            self.assertIsNone(record['session'])
            native=Mock(side_effect=AssertionError('Recovery must not open the native connection.'))
            restored=DJSession(Lock(),client_factory=native)
            self.addCleanup(restored.crate.close)
            self.assertEqual(store.restore(restored)['status'],'empty')
            self.assertFalse(restored.state.get('resumeBlocked'))
            self.assertIsNone(restored.state['startup'])
            native.assert_not_called()

    def test_verified_start_and_stalled_pause_release_the_pending_marker(self):
        for kind in ('open clock advances','stalled'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as folder:
                store=SessionRecovery(Path(folder)/'queue.json')
                self.run_opening(kind,recovery=store,checkpoint=store.save)
                self.assertFalse(store.solo_opening_path.exists())
                restored=DJSession(Lock(),client_factory=Mock(side_effect=AssertionError('No native recovery call.')))
                self.addCleanup(restored.crate.close)
                self.assertEqual(store.restore(restored)['status'],'empty')
                self.assertFalse(restored.state.get('resumeBlocked'))

    def test_resolved_solo_projection_keeps_unrelated_native_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            source=DJSession(Lock())
            self.addCleanup(source.crate.close)
            source.update(resumeBlocked=True,cleanupPending={'soloOpening':True,'openingPauseScratch':True})
            store=SessionRecovery(Path(folder)/'queue.json')
            store.save(source)
            native=Mock(side_effect=AssertionError('No native recovery call.'))
            restored=DJSession(Lock(),client_factory=native)
            self.addCleanup(restored.crate.close)
            self.assertEqual(store.restore(restored)['status'],'cleanup-required')
            self.assertTrue(restored.state['resumeBlocked'])
            self.assertEqual(restored.state['cleanupPending'],{
                'unknown':False,'ramps':[],'openingPauseScratch':True,
            })
            native.assert_not_called()

    def test_explicit_stop_pauses_only_the_verified_moving_solo_opener(self):
        for stage in ('normal','foreign A','foreign B','spare D','changed route','forward seek',
                      'backward seek','beat grid moves','lost acknowledgement','unreceived',
                      'manual restart earlier','late native clock'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as folder:
                store=SessionRecovery(Path(folder)/'queue.json')
                state,peer,_=self.run_opening('beat rate jumps',recovery=store)
                session=peer.session
                self.assertEqual(state['startup']['status'],'playback-held')
                bpm=121
                peer.now+=1
                peer.position_ms+=1000 if stage!='manual restart earlier' else 300
                peer.beat+=bpm/60
                peer.moving_stop_stage=stage
                before=session.voice_stop_progress()
                with patch('hyphy_engine.opening_playback.time.monotonic',side_effect=lambda:peer.now):
                    session.stop_voice('stop the opener')
                    session.worker.join(2)
                after=session.voice_stop_progress()
                request=VoiceStopRequests()
                request.begin('stop the opener',before,None,after=after)
                receipt=request.snapshot(after,None)
                self.assertEqual(receipt['status'],'confirmed' if stage=='normal' else 'unconfirmed')
                reported=session.snapshot()
                self.assertEqual(reported['phase'],'stopped' if stage=='normal' else 'takeover')
                self.assertEqual(reported['resumeBlocked'],stage!='normal')
                self.assertEqual(store.solo_opening_path.exists(),stage!='normal')
                self.assertFalse(peer.unscoped)
                self.assertEqual(peer.starts,1)
                self.assertEqual(peer.pauses,int(stage in ('normal','lost acknowledgement')))
                self.assertEqual(len(peer.guards),int(stage not in ('manual restart earlier','late native clock')))
                if peer.guards:
                    self.assertLessEqual(len(('/vdj/'+peer.guards[0]).encode()),NATIVE_SCRIPT_LIMIT)
                    self.assertNotRegex(peer.guards[0],r'deck [2-4] pause')
                if stage=='unreceived':
                    self.assertTrue(peer.playing[0])
                    peer.moving_stop_stage='normal'
                    peer.locator='netsearch://ap99889'
                    peer.playing[1]=True
                    peer.apply_guard(peer.in_flight)
                    self.assertTrue(peer.playing[0])
                    self.assertTrue(peer.playing[1])
                    self.assertEqual(peer.pauses,0)

    def test_explicit_stop_does_not_claim_a_record_with_unproven_elapsed_custody(self):
        state,peer,_=self.run_opening('cue seek after Play')
        self.assertEqual(state['startup']['status'],'playback-held')
        peer.now += 1
        peer.position_ms += 1000
        with patch('hyphy_engine.opening_playback.time.monotonic',side_effect=lambda:peer.now):
            peer.session.stop()
            peer.session.worker.join(2)
        self.assertTrue(peer.playing[0])
        self.assertEqual(peer.pauses,0)
        self.assertFalse(peer.guards)
        self.assertTrue(peer.session.snapshot()['resumeBlocked'])

    def test_same_recording_without_elapsed_progress_cannot_receive_a_moving_stop(self):
        _,peer,_=self.run_opening('beat rate jumps')
        session=peer.session
        peer.now+=.125  # A same-recording restart now reports the same cue again.
        peer.moving_stop_stage='normal'
        with patch('hyphy_engine.opening_playback.time.monotonic',side_effect=lambda:peer.now):
            session.stop()
            session.worker.join(2)
        self.assertTrue(peer.playing[0])
        self.assertFalse(peer.guards)
        self.assertEqual(peer.pauses,0)
        self.assertTrue(session.snapshot()['resumeBlocked'])

    def test_paused_stop_must_disarm_a_delayed_moving_pause_before_releasing_the_hold(self):
        for restarted in (False,True):
            with self.subTest(restarted=restarted), tempfile.TemporaryDirectory() as folder:
                store=SessionRecovery(Path(folder)/'queue.json')
                _,peer,_=self.run_opening('beat rate jumps',recovery=store)
                session=peer.session
                peer.now+=1
                peer.position_ms+=1000
                peer.beat+=121/60
                peer.moving_stop_stage='unreceived'
                peer.fail_pause_cleanup=True
                with patch('hyphy_engine.opening_playback.time.monotonic',side_effect=lambda:peer.now):
                    session.stop()
                    session.worker.join(2)
                command=peer.in_flight
                self.assertIsNotNone(command)
                self.assertTrue(session.snapshot()['cleanupPending']['openingPauseScratch'])
                self.assertTrue(store.solo_opening_path.exists())
                self.assertTrue(peer.scratch["'$hop'"])
                self.assertEqual(peer.scratch["'$hor'"],peer.locator)
                if restarted:
                    session=DJSession(Lock(),client_factory=Mock(side_effect=AssertionError('No native connection.')))
                    self.addCleanup(session.crate.close)
                    session.connect=lambda **_:nullcontext(peer)
                    session.telemetry=lambda _client,**_: {
                        'decks':[{'deck':deck,'playing':playing} for deck,playing in enumerate(peer.playing,1)],
                        'crossfader':peer.fader,
                    }
                    SessionRecovery(store.path).restore_solo_opening(session)  # --no-recovery path
                    self.assertFalse(store.path.exists())

                peer.playing[0]=False
                session.stop()
                session.worker.join(2)
                if session.snapshot()['phase']=='stopped':
                    # Replay the unchanged packet against the later exact-title
                    # run the engine had just claimed was safe to begin.
                    peer.playing[0]=True
                    peer.moving_stop_stage='normal'
                    peer.apply_guard(command)
                    self.assertTrue(peer.playing[0],'A delayed Stop paused the later run.')
                self.assertTrue(store.solo_opening_path.exists())
                self.assertTrue(session.snapshot()['cleanupPending']['openingPauseScratch'])
                self.assertEqual(session.snapshot()['phase'],'takeover')
                self.assertEqual(peer.pauses,0)

                peer.fail_pause_cleanup=False
                session.stop()
                session.worker.join(2)
                self.assertEqual(session.snapshot()['phase'],'stopped')
                self.assertFalse(store.solo_opening_path.exists())
                self.assertEqual((peer.scratch["'$hop'"],peer.scratch["'$hor'"]),(0,0))
                peer.playing[0]=True
                peer.moving_stop_stage='normal'
                peer.apply_guard(command)
                self.assertTrue(peer.playing[0])
                self.assertEqual(peer.pauses,0)

    def test_replacement_load_uses_the_guarded_exact_paused_occupant(self):
        session = DJSession(Lock())
        self.addCleanup(session.crate.close)
        session.folder = {'id':locator_digest('applemusic:')}
        client = object()
        old = locator_digest('netsearch://ap1')
        new = locator_digest('netsearch://ap2')
        row = {'id':recording_id('virtualdj',new),'engine':{'selection_id':new},
               'catalog':{'provider':'apple-music','track_id':'2'}}
        target = {'loaded':True,'selectionId':old,'volume':.7,'pitch':.5,'pfl':False}
        cue = {'beat':-.008,'positionMs':-4.0,'crossfader':0,'deckCount':4,'target':target}
        with (patch.object(session.loader,'paused_target',return_value=target) as observe,
              patch.object(session.loader,'load_restored',return_value={'verified':True}) as load,
              patch.object(session,'locate_for_load') as browser,
              session.preparation_authority(lambda:None)):
            session.load(client,row,1,stalled_occupant=old,stalled_cue=cue)
            observe.assert_called_once_with(client,1)
            self.assertEqual(load.call_args.args[2].value_for(new),'netsearch://ap2')
            self.assertIs(load.call_args.kwargs['atomic_target'],target)
            self.assertIs(load.call_args.kwargs['stalled_cue'],cue)
            browser.assert_not_called()

    def test_replacement_never_uses_browser_load_if_the_stalled_owner_is_gone(self):
        session = DJSession(Lock())
        self.addCleanup(session.crate.close)
        session.folder = {'id':locator_digest('applemusic:')}
        owner = locator_digest('netsearch://ap1')
        different = locator_digest('netsearch://ap2')
        row = {'id':recording_id('virtualdj',different),'engine':{'selection_id':different}}
        cue={'beat':-.008,'positionMs':-4.0,'crossfader':0,'deckCount':4,
             'target':{'loaded':True,'selectionId':owner,'volume':.7,'pitch':.5,'pfl':False}}
        for readback in ({'loaded':False}, {'loaded':True,'selectionId':different}):
            with (patch.object(session.loader,'paused_target',return_value=readback),
                  patch.object(session.loader,'load_restored') as load,patch.object(session,'locate_for_load') as browser,
                  session.preparation_authority(lambda:None)):
                with self.assertRaises(PausedTargetChanged):
                    session.load(object(),row,1,stalled_occupant=owner,stalled_cue=cue)
                load.assert_not_called()
                browser.assert_not_called()

    def test_replacement_worker_refuses_unchanged_recording_with_new_cue_or_route(self):
        for change in ('seek','crossfader'):
            with self.subTest(change=change):
                original,peer,_ = self.run_opening()
                receipt=original['startup']['stalledOpening']
                if change=='seek':
                    peer.position_ms,peer.beat = 30_000,65
                else:
                    peer.fader = .66
                session=peer.session
                alternate={**original['order'][0],'id':recording_id('virtualdj',locator_digest('netsearch://ap2')),
                           'engine':{'selection_id':locator_digest('netsearch://ap2')}}
                session.update(active=True,phase='loading',order=[alternate])
                with self.assertRaisesRegex(PlaybackError,'cue or mixer changed'):
                    start_and_prepare(session,peer,[alternate],single=True,startup_id='b'*32,
                                      replaces_rejected=receipt['selectionId'],replaces_stalled=receipt['pausedCue'])
                session.load.assert_not_called()

    def test_exact_native_load_fences_the_clock_and_route_after_host_checks(self):
        for change in (None,'clock','fader','folder','play B','play C','play D','automix','pfl','volume','pitch'):
            with self.subTest(change=change):
                native = StalledLoadPeer(change)
                folder=locator_digest('beatport:')
                new=locator_digest('netsearch://bp2')
                target=paused_load_target(native,1)
                cue={'beat':-.008,'positionMs':-4.0,'crossfader':0,'deckCount':4,'target':target}
                options={'atomic_target':target,'stalled_cue':cue}
                with patch('hyphy_engine.vdj_catalog.secrets.randbelow',return_value=999_998):
                    if change:
                        with self.assertRaisesRegex(PausedTargetChanged,'not confirmed'):
                            load_exact_recording(native,1,ExactRecording(new,'netsearch://bp2'),new,folder,target,
                                                 wait=lambda _:None,**options)
                    else:
                        result=load_exact_recording(native,1,ExactRecording(new,'netsearch://bp2'),new,folder,target,
                                                    wait=lambda _:None,**options)
                        self.assertTrue(result['verified'])
                self.assertEqual(native.loads,0 if change else 1)
                self.assertFalse(native.values['deck 1 play'])
                self.assertTrue(all(value=='0.0' for value in native.variables.values()))

    def test_lost_replacement_load_receipt_does_not_replay(self):
        native = StalledLoadPeer('lost receipt')
        folder=locator_digest('beatport:')
        new=locator_digest('netsearch://bp2')
        target=paused_load_target(native,1)
        cue={'beat':-.008,'positionMs':-4.0,'crossfader':0,'deckCount':4,'target':target}
        with self.assertRaisesRegex(PausedTargetChanged,'not confirmed'):
            load_exact_recording(native,1,ExactRecording(new,'netsearch://bp2'),new,folder,target,
                                 wait=lambda _:None,atomic_target=target,stalled_cue=cue)
        self.assertEqual(native.loads,1)
        self.assertTrue(all(value=='0.0' for value in native.variables.values()))
        self.assertFalse(native.values['deck 1 play'])


class StalledLoadPeer(LoadPeer):
    def __init__(self, change, *, beat_literal='-0.008', position_literal='-4.0'):
        super().__init__(1)
        self.values.update({'deck 1 loaded':True,'deck 1 get_filepath':'netsearch://bp1'})
        self.change=change
        self.loads=0
        self.beat_literal=beat_literal
        self.position_literal=position_literal

    def send_text(self, script, value):
        if script in ("set_var '$hlo'","set_var '$hlr'"):
            self.variables[script.split("'")[1]]=value
            return '/fixture/stage'
        return super().send_text(script,value)

    def send(self, script):
        if script.startswith("set_var '$hlg' "):
            self.variables['$hlg']=int(script.rsplit(' ',1)[1]) if not script.endswith(' 0') else '0.0'
            return '/fixture/marker'
        if not script.startswith("param_equal `get_var '$hlg'`"):
            return super().send(script)
        assert f'param_equal `deck 1 get_beatpos` {self.beat_literal} ?' in script
        assert f'param_equal `deck 1 get_time elapsed absolute` {self.position_literal} ?' in script
        assert 'param_equal `crossfader` 0%' in script
        assert 'param_equal `get_browsed_folder_path` "beatport:"' in script
        assert "deck 1 cross_assign 'left'" in script
        assert 'param_equal `deck 1 volume` 100%' in script
        assert 'param_equal `deck 1 pitch` 100%' in script
        assert all(f'deck {deck} play ? nothing' in script for deck in (1,2,3,4))
        assert 'deck 1 pfl ? nothing' in script
        assert 'automix ? nothing' in script
        assert " & param_cast 'text' & deck 1 load & set_var " in script
        assert '(' not in script
        assert len(script.encode('ascii'))+len('/vdj/') <= NATIVE_SCRIPT_LIMIT
        if self.change in (None,'lost receipt'):
            self.values['deck 1 get_filepath']=self.variables['$hlr']
            self.loads+=1
        if self.change is None:
            self.variables['$hlg'] += 1
        return '/fixture/load'


if __name__ == '__main__':
    unittest.main()

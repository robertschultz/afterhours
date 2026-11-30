"""Validate continuous-loop planning and handoff with semantic deck readbacks."""
from contextlib import contextmanager
import unittest
from unittest.mock import Mock, patch

from hyphy_engine.cue_planner import window_stats
from hyphy_engine.dj_bridge import BridgeDeadlineReached
from hyphy_engine.incoming_loop import ShortIntro, find_short_intro, schedule_loop
from hyphy_engine.playback import Action, PlaybackError, Reading
from hyphy_engine.vdj_mixing import MixerControlChanged, NativeHandoff, loop_cleanup_descriptor
from hyphy_engine.virtualdj_playback import VirtualDJConnection, native_action


RECORDING = 'b' * 64
TRACK = 'fixture:' + RECORDING


class LoopDecks:
    supports_continuous_loops = True

    def __init__(self):
        self.actions = []
        self.playing = {1: True, 2: False}
        self.master_deck = None
        self.looping = False
        self.roll = False
        self.back = False
        self.loop_start = 1000
        self.loop_end = 3000
        self.master_beat = 100
        self.bpm = 120
        self.local_beat = 2
        self.playhead = self.loop_start
        self.crossfader = 0
        self.source_signal = .5

    def read(self, reading):
        field, deck = reading.field, reading.deck
        values = {'playing': self.playing.get(deck), 'crossfader': self.crossfader,
                  'crossfader_side': True, 'master_deck': self.master_deck == deck,
                  'selection_id': RECORDING, 'recording_id': TRACK, 'loop_active': self.looping,
                  'loop_back': self.back, 'loop_roll_mode': self.roll, 'loop_beats': 4,
                  'loop_start_ms': self.loop_start, 'loop_end_ms': self.loop_end,
                  'beat_position': self.master_beat if deck == 1 else self.local_beat,
                  'position_ms': self.playhead, 'source_signal_level': self.source_signal, 'bpm': self.bpm}
        return values[field]

    def execute(self, *actions):
        for action in actions:
            self.actions.append(action)
            if action.kind == 'set_master_deck':
                self.master_deck = action.deck
            elif action.kind == 'enter_continuous_loop_if_paused':
                assert not self.playing[action.deck]
                self.looping = True
            elif action.kind == 'start_synced':
                self.playing[action.deck] = True
            elif action.kind == 'exit_loop':
                self.looping = False

    def sample(self, handoff, master, local):
        self.master_beat, self.local_beat = master, local
        outgoing = {'beatPosition': master, 'playing': True, 'id': TRACK, 'bpm': 120,
                    'phase': master % 1, 'phaseClock': master / 2}
        incoming = {'id': TRACK, 'beatPosition': local, 'playing': self.playing[2], 'bpm': 120,
                    'phase': local % 1, 'phaseClock': master / 2}
        return handoff.advance_incoming_loop(self, outgoing, incoming)

    def kinds(self):
        return [action.kind for action in self.actions]


class IncomingLoopTests(unittest.TestCase):
    def start(self, decks):
        handoff = NativeHandoff(None, None, lambda _: None)
        plan = schedule_loop(ShortIntro(2, 1000, 500, 8), 100, 16)
        receipt = handoff.dispatch(decks, 1, 2, 16, incoming_loop=plan,
                                   incoming_recording=RECORDING, incoming_track_id=TRACK)
        return handoff, plan, receipt

    def past_first_bars(self, decks, handoff):
        for elapsed in range(1, 4):
            decks.sample(handoff, 100+elapsed, 2+elapsed)

    def test_measured_intro_lands_one_bar_before_fade_completion(self):
        rows = [{'seconds': i/2, 'duration': .5, 'rmsDb': -28 if i < 8 else -20,
                 'lowDb': -32 if i < 8 else -16, 'highDb': -24, 'crestDb': 5}
                for i in range(16)]
        cue = {'entrySeconds': 0, 'introEndSeconds': 6, 'entryBeat': 0, 'replayVerified': True}
        evidence = {'variableTempo': False}
        intro = find_short_intro(cue, evidence, rows, 120, window_stats)
        self.assertEqual(intro.landmark_beats, 8)
        plan = schedule_loop(intro, 100, 16)
        self.assertEqual((plan.beats, plan.release_master_beat, plan.landing_master_beat), (4, 104, 112))
        self.assertIsNone(schedule_loop(intro, 100, 8))
        self.assertIsNone(find_short_intro(cue, {'variableTempo': True}, rows, 120, window_stats))

    def test_verified_release_and_landing_use_one_play_and_two_fade_legs(self):
        decks = LoopDecks()
        handoff, plan, receipt = self.start(decks)
        self.assertEqual(receipt['status'], 'looping')
        self.assertEqual(decks.kinds(), ['set_master_deck', 'enter_continuous_loop_if_paused', 'start_synced', 'ramp'])
        self.assertNotIn('repeat_start_fade', native_action(decks.actions[1]))
        self.assertEqual(decks.actions[-1].args[4:], (.4, 12))
        self.past_first_bars(decks, handoff)
        receipt = decks.sample(handoff, 104.3, 2.2)
        self.assertEqual((receipt['status'], receipt['wraps']), ('released', 1))
        decks.crossfader = .4
        receipt = decks.sample(handoff, 112.3, 10.2)
        self.assertEqual(receipt['status'], 'landed')
        self.assertAlmostEqual(receipt['landingErrorBeats'], .1)
        self.assertEqual(decks.actions[-1].args[3:], (.4, 1, 4))
        self.assertEqual(decks.kinds().count('start_synced'), 1)
        self.assertEqual(decks.kinds().count('exit_loop'), 1)
        self.assertFalse(decks.looping)
        self.assertEqual(plan.release_master_beat, receipt['releaseMasterBeat'])

    def test_aged_outgoing_sample_without_native_deadline_blocks_play(self):
        class DelayedReply(LoopDecks):
            clock = 10.

            def read(self, reading):
                value = super().read(reading)
                if reading.field == 'beat_position' and reading.deck == 1 and self.looping:
                    self.clock += .95
                    self.master_beat += .95 * self.bpm / 60
                return value

        decks = DelayedReply()
        handoff = NativeHandoff(None, None, lambda _: None)
        plan = schedule_loop(ShortIntro(2, 1000, 500, 8), 100, 16)
        with patch('hyphy_engine.vdj_mixing.time.monotonic', side_effect=lambda: decks.clock):
            with self.assertRaisesRegex(PlaybackError, 'too old for the loop launch. No Play'):
                handoff.dispatch(decks, 1, 2, 16, incoming_loop=plan,
                                 incoming_recording=RECORDING, incoming_track_id=TRACK)
        self.assertFalse(handoff.dispatched)
        self.assertEqual(decks.kinds(), ['set_master_deck', 'enter_continuous_loop_if_paused'])
        self.assertTrue(decks.playing[1])
        self.assertFalse(decks.playing[2])
        self.assertEqual(decks.crossfader, 0)
        self.assertEqual(handoff.release_loop(decks), 'released')
        self.assertEqual(decks.kinds().count('exit_loop'), 1)

    def test_armed_loop_uses_absolute_native_budgets_for_final_read_and_play(self):
        class BoundedDecks(LoopDecks):
            def __init__(self, reply_delay, skip):
                super().__init__()
                self.roll = skip
                self.clock = 10.
                self.bpm = 150
                self.reply_delay = reply_delay
                self.deadline = None
                self.final_read_deadline = None
                self.play_deadline = None
                self.tempo_read_while_armed = []

            @contextmanager
            def native_deadline(self, cutoff):
                previous = self.deadline
                self.deadline = cutoff if previous is None else min(previous, cutoff)
                try:
                    yield
                finally:
                    self.deadline = previous

            def read(self, reading):
                value = super().read(reading)
                if reading.field == 'bpm':
                    self.tempo_read_while_armed.append(self.looping)
                if reading.field == 'beat_position' and reading.deck == 1 and (self.looping or self.roll):
                    self.final_read_deadline = self.deadline
                    self.clock += self.reply_delay
                    if self.clock >= self.deadline:
                        raise BridgeDeadlineReached('Native read budget expired.')
                return value

            def execute(self, *actions):
                if any(action.kind == 'start_synced' for action in actions):
                    self.play_deadline = self.deadline
                return super().execute(*actions)

        for delay, skip, rejection in (
                (.1, False, None),
                (.3, True, 'beat reply was too old for the loop launch. No Play'),
                (.95, False, 'beat read missed the loop launch window. No Play')):
            with self.subTest(delay=delay, skip=skip):
                decks = BoundedDecks(delay, skip)
                with patch('hyphy_engine.vdj_mixing.time.monotonic', side_effect=lambda: decks.clock):
                    if rejection is None:
                        self.start(decks)
                        self.assertEqual(decks.kinds()[-2:], ['start_synced', 'ramp'])
                        self.assertAlmostEqual(decks.play_deadline, 10.26)
                    else:
                        with self.assertRaisesRegex(PlaybackError, rejection):
                            self.start(decks)
                        self.assertIsNone(decks.play_deadline)
                        expected = ['set_master_deck'] if skip else ['set_master_deck', 'enter_continuous_loop_if_paused']
                        self.assertEqual(decks.kinds(), expected)
                self.assertAlmostEqual(decks.final_read_deadline, 10.34 if skip else 10.26)
                self.assertEqual(decks.tempo_read_while_armed, [False])
                self.assertIsNone(decks.deadline)

    def test_final_loop_launch_rejects_changed_recording_crossfader_or_markers(self):
        class ChangedDecks(LoopDecks):
            def __init__(self, change):
                super().__init__()
                self.change = change
                self.changed = False

            def read(self, reading):
                if reading.field == 'beat_position' and reading.deck == 1 and self.looping and not self.changed:
                    self.changed = True
                    if self.change == 'crossfader':
                        self.crossfader = .35
                    elif self.change == 'markers':
                        self.loop_end += 100
                if self.changed and self.change == 'recording' and reading.deck == 2:
                    if reading.field == 'recording_id':
                        return 'fixture:' + 'c' * 64
                    if reading.field == 'selection_id':
                        return 'c' * 64
                return super().read(reading)

        for change in ('recording', 'crossfader', 'markers'):
            with self.subTest(change=change):
                decks = ChangedDecks(change)
                handoff = NativeHandoff(None, None, lambda _: None)
                plan = schedule_loop(ShortIntro(2, 1000, 500, 8), 100, 16)
                with self.assertRaisesRegex(MixerControlChanged, 'changed before launch. No Play'):
                    handoff.dispatch(decks, 1, 2, 16, incoming_loop=plan,
                                     incoming_recording=RECORDING, incoming_track_id=TRACK)
                self.assertTrue(decks.changed)
                self.assertFalse(handoff.dispatched)
                self.assertEqual(decks.kinds(), ['set_master_deck', 'enter_continuous_loop_if_paused'])
                if change != 'crossfader':
                    self.assertEqual(handoff.release_loop(decks), 'already-inactive' if change == 'recording' else 'ownership-changed')
                    self.assertNotIn('exit_loop', decks.kinds())

    def test_late_runtime_skip_never_falls_through_to_plain_play(self):
        class LateRollMode(LoopDecks):
            def read(self, reading):
                if reading.field == 'loop_roll_mode' and reading.deck == 2:
                    self.master_beat = 101.9
                return super().read(reading)

        decks = LateRollMode()
        decks.roll = True
        with self.assertRaisesRegex(PlaybackError, 'missed the launch beat. No Play'):
            self.start(decks)
        self.assertEqual(decks.kinds(), ['set_master_deck'])
        self.assertFalse(decks.playing[2])

    def test_hard_stop_at_last_armed_recording_read_reaches_session_send_guard(self):
        from threading import Lock

        from hyphy_engine.vdj_session import Cancelled, DJSession

        session = DJSession(Lock())
        self.addCleanup(session.crate.close)

        class StopAfterReading(LoopDecks):
            armed_identity_reads = 0

            def read(self, reading):
                value = super().read(reading)
                if reading.field == 'recording_id' and reading.deck == 2 and self.looping:
                    self.armed_identity_reads += 1
                    if self.armed_identity_reads == 2:
                        session.cancel.set()
                return value

        decks = StopAfterReading()
        handoff = NativeHandoff(session.q, session.send, session.sleep)
        plan = schedule_loop(ShortIntro(2, 1000, 500, 8), 100, 16)
        with self.assertRaises(Cancelled):
            handoff.dispatch(decks, 1, 2, 16, incoming_loop=plan,
                             incoming_recording=RECORDING, incoming_track_id=TRACK)
        self.assertEqual(decks.armed_identity_reads, 2)
        self.assertEqual(decks.kinds(), ['set_master_deck', 'enter_continuous_loop_if_paused'])
        self.assertEqual(handoff.release_loop(decks), 'released')

    def test_skipped_roll_leaves_the_original_fade_intact(self):
        decks = LoopDecks()
        decks.roll = True
        handoff, _, receipt = self.start(decks)
        self.assertEqual(receipt['status'], 'skipped')
        self.assertIsNone(handoff.loop)
        self.assertEqual(decks.kinds(), ['set_master_deck', 'start_synced', 'ramp'])
        self.assertEqual(decks.actions[-1].args[4:], (1, 16))

    def test_native_loop_back_read_distinguishes_smart_from_backward(self):
        transport = Mock()
        connection = VirtualDJConnection(transport)
        for mode, expected in (('Smart', False), ('No', False), ('Yes', True)):
            with self.subTest(mode=mode):
                transport.query.return_value = mode
                self.assertIs(connection.read(Reading('loop_back', 2)), expected)
                transport.query.assert_called_with("deck 2 setting 'loopBackMode'", 'text')
        for mode in ('', 'unrecognized', None, 0):
            with self.subTest(mode=mode):
                transport.query.return_value = mode
                with self.assertRaisesRegex(PlaybackError, 'did not confirm its loop-back'):
                    connection.read(Reading('loop_back', 2))

    def test_native_paused_loop_dispatch_rechecks_forward_or_smart_mode(self):
        self.assertEqual(
            native_action(Action('enter_continuous_loop_if_paused', 2, (4,))),
            "deck 2 play ? nothing : deck 2 loop ? nothing : deck 2 loop_roll_mode ? nothing : "
            "deck 2 param_equal `setting 'loopBackMode'` 'no' ? deck 2 loop 4 : "
            "deck 2 param_equal `setting 'loopBackMode'` 'smart' ? deck 2 loop 4 : nothing",
        )

    def test_detected_relative_phase_error_never_dispatches_late_exit(self):
        decks = LoopDecks()
        handoff, _, _ = self.start(decks)
        self.past_first_bars(decks, handoff)
        with self.assertRaisesRegex(PlaybackError, 'expired'):
            decks.sample(handoff, 104.6, 2.1)
        with self.assertRaisesRegex(PlaybackError, 'Stop explicitly'):
            handoff.release_loop(decks)
        self.assertNotIn('exit_loop', decks.kinds())
        self.assertTrue(decks.looping)
        cleanup = NativeHandoff(None, None, lambda _: None)
        cleanup.loop = loop_cleanup_descriptor(handoff.loop)
        self.assertEqual(cleanup.release_loop(decks), 'released')
        self.assertEqual(decks.kinds().count('exit_loop'), 1)

    def test_operator_changes_are_not_released(self):
        decks = LoopDecks()
        handoff, _, _ = self.start(decks)
        saved = loop_cleanup_descriptor(handoff.loop)
        self.assertEqual(saved['endMs'], decks.loop_end)
        decks.loop_end += 200
        self.assertEqual(handoff.release_loop(decks), 'ownership-changed')
        self.assertTrue(decks.looping)
        self.assertNotIn('exit_loop', decks.kinds())

    def test_unconfirmed_arm_cleanup_needs_a_fresh_paused_marker_and_identity_proof(self):
        for status in ('owned', 'changed-markers', 'changed-mode', 'playing'):
            with self.subTest(status=status):
                decks = LoopDecks()
                decks.looping = True
                saved = loop_cleanup_descriptor({'kind': 'incoming', 'deck': 2, 'recording': RECORDING,
                    'beats': 4, 'startMs': None, 'endMs': None,
                    'plannedMarkers': {'startMs': 1000, 'endMs': 3000}})
                cleanup = NativeHandoff(None, None, lambda _: None)
                cleanup.loop = saved
                if status == 'changed-markers':
                    decks.loop_end += 200
                elif status == 'changed-mode':
                    decks.roll = True
                elif status == 'playing':
                    decks.playing[2] = True
                if status == 'playing':
                    with self.assertRaisesRegex(PlaybackError, 'Pause the incoming deck'):
                        cleanup.release_loop(decks)
                else:
                    self.assertEqual(cleanup.release_loop(decks), 'released' if status == 'owned' else 'ownership-changed')
                self.assertEqual(decks.kinds(), ['exit_loop'] if status == 'owned' else [])

    def test_unconfirmed_arm_cannot_claim_a_loop_when_no_command_was_sent(self):
        class ExpiredArm(LoopDecks):
            def execute(self, *actions):
                if any(action.kind == 'enter_continuous_loop_if_paused' for action in actions):
                    self.looping = True  # A separate operator action, with identical anchors.
                    raise BridgeDeadlineReached('Arm command expired before dispatch.')
                super().execute(*actions)

        decks = ExpiredArm()
        handoff = NativeHandoff(None, None, lambda _: None)
        plan = schedule_loop(ShortIntro(2, 1000, 500, 8), 100, 16)
        with self.assertRaisesRegex(PlaybackError, 'activation was not verified'):
            handoff.dispatch(decks, 1, 2, 16, incoming_loop=plan,
                             incoming_recording=RECORDING, incoming_track_id=TRACK)
        cleanup = NativeHandoff(None, None, lambda _: None)
        cleanup.loop = loop_cleanup_descriptor(handoff.loop)
        with self.assertRaisesRegex(PlaybackError, 'ownership is unconfirmed'):
            cleanup.release_loop(decks)
        self.assertEqual(decks.kinds(), ['set_master_deck'])
        self.assertTrue(decks.looping)

    def test_unconfirmed_arm_cleanup_ignores_loop_replaced_during_paused_read(self):
        class ReplacedLoop(LoopDecks):
            pause_reads = 0

            def read(self, reading):
                if reading.field == 'playing' and reading.deck == 2:
                    self.pause_reads += 1
                    if self.pause_reads == 2:
                        self.loop_start, self.loop_end = 1500, 3500
                if reading.field == 'selection_id' and self.pause_reads >= 2:
                    return 'c' * 64
                return super().read(reading)

        decks = ReplacedLoop()
        decks.looping = True
        cleanup = NativeHandoff(None, None, lambda _: None)
        cleanup.loop = loop_cleanup_descriptor({'kind': 'incoming', 'deck': 2, 'recording': RECORDING,
            'beats': 4, 'startMs': None, 'endMs': None, 'plannedMarkers': {'startMs': 1000, 'endMs': 3000}})
        self.assertEqual(cleanup.release_loop(decks), 'ownership-changed')
        self.assertEqual(decks.kinds(), [])
        self.assertTrue(decks.looping)

    def test_existing_incoming_loop_is_left_for_the_operator(self):
        decks = LoopDecks()
        decks.looping = True
        with self.assertRaisesRegex(MixerControlChanged, 'already has a loop'):
            self.start(decks)
        self.assertNotIn('start_synced', decks.kinds())
        self.assertNotIn('exit_loop', decks.kinds())

    def test_stale_master_never_dispatches_a_loop_exit(self):
        decks = LoopDecks()
        with patch('hyphy_engine.vdj_mixing.time.monotonic', return_value=10):
            handoff, _, _ = self.start(decks)
            decks.sample(handoff, 100, 2)
        with patch('hyphy_engine.vdj_mixing.time.monotonic', return_value=11.1):
            with self.assertRaisesRegex(PlaybackError, 'stale'):
                decks.sample(handoff, 100, 2)
        self.assertNotIn('exit_loop', decks.kinds())

    def test_incoming_signal_loss_holds_the_tail_fade(self):
        decks = LoopDecks()
        decks.supports_source_signal = True
        handoff, _, _ = self.start(decks)
        self.past_first_bars(decks, handoff)
        decks.sample(handoff, 104, 2)
        decks.crossfader = .4
        decks.source_signal = 0
        with self.assertRaisesRegex(MixerControlChanged, 'signal or phase was lost'):
            decks.sample(handoff, 112, 10)
        self.assertEqual(decks.kinds().count('ramp'), 1)
        self.assertTrue(decks.playing[1])

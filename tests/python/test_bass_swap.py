"""Measured arrangement timing and signal gates for bass transfers."""
import os
from threading import Lock
import unittest
from unittest.mock import Mock, patch

from hyphy_engine.bass_swap import arrangement_swap, loop_arrangement_swap, swap_for_cues
from hyphy_engine.cue_planner import bass_bars
from hyphy_engine.vdj_mixing import MixerControlChanged, TransitionMixer
from hyphy_engine.vdj_session import DJSession
from hyphy_engine.virtualdj_playback import VirtualDJConnection


def bar(bass):
    return {'rmsDb': -18, 'bassDb': bass, 'silentFraction': 0}


def decks(level=.4, phase=.2, elapsed=0):
    outgoing = {'id': 'outgoing', 'playing': True, 'bpm': 120, 'phase': .2, 'phaseClock': 10}
    incoming = {'id': 'incoming', 'playing': True, 'bpm': 120, 'phase': phase,
                'phaseClock': 10 + elapsed, 'level': level}
    return incoming, outgoing


class BassSwapTests(unittest.TestCase):
    def setUp(self):
        self.outgoing = [bar(-18)] * 8
        self.incoming = [bar(-35)] * 4 + [bar(-18)] * 4
        self.swap = arrangement_swap(self.outgoing, self.incoming, 32)
        self.assertIsNotNone(self.swap)

    def test_sustained_bass_entrance_moves_old_low_down_then_new_low_up(self):
        self.assertEqual(self.swap, {'outBeat': 12, 'inBeat': 16, 'rampBeats': 4,
                                    'basis': 'measured-bass-entry'})

    def test_missing_silence_and_single_bar_spike_preserve_fixed_recipe(self):
        for incoming in (
            [],
            [bar(-18)] * 8,
            [bar(-35)] * 4 + [bar(-18), bar(-35), bar(-35), bar(-35)],
            [bar(-35)] * 4 + [{'rmsDb': -80, 'bassDb': -18, 'silentFraction': 1}] * 4,
        ):
            with self.subTest(incoming=incoming):
                self.assertIsNone(arrangement_swap(self.outgoing, incoming, 32))
        self.assertIsNone(arrangement_swap([bar(-50)] * 8, self.incoming, 32))
        self.assertIsNone(arrangement_swap(self.outgoing, self.incoming, 8))

    def test_retiming_excludes_expired_bar_evidence(self):
        outgoing = {'exitBeat': 32, 'bassBars': {'exit': self.outgoing}}
        incoming = {'entryBeat': 8, 'bassBars': {'entry': self.incoming}}
        self.assertEqual(swap_for_cues(outgoing, incoming, 36, 8, 32), self.swap)
        self.assertIsNone(swap_for_cues(outgoing, incoming, 33, 8, 32))
        self.assertIsNone(swap_for_cues(outgoing, incoming, 32, 12, 32))
        self.assertIsNone(swap_for_cues(outgoing, incoming, 56, 8, 32))

    def test_bars_are_derived_from_covered_audio_with_silent_windows_retained(self):
        rows = [
            {'seconds': i / 2, 'duration': .5, 'rmsDb': -20 if i < 4 else -60,
             'lowDb': -30 if i < 4 else -65, 'highDb': -25, 'crestDb': 4}
            for i in range(16)
        ]
        bars = bass_bars(rows, 0, 8, 16)
        self.assertEqual(bars[0], [-20, -30, 0])
        self.assertEqual(bars[1], [-60, -65, 1])
        self.assertEqual(bass_bars(rows[:5] + rows[8:], 0, 8, 16), [])

    def test_pre_fade_guard_rejects_silence_phase_and_wrong_pair(self):
        mixer = TransitionMixer(Mock(), Mock())
        for incoming, outgoing in (decks(level=0), decks(phase=.6), decks(elapsed=.6)):
            with self.subTest(incoming=incoming), self.assertRaises(MixerControlChanged):
                mixer.confirm_incoming(incoming, outgoing, expected_ids=('outgoing', 'incoming'))
        incoming, outgoing = decks(phase=.4, elapsed=.1)
        with self.assertRaises(MixerControlChanged):
            mixer.confirm_incoming(incoming, outgoing, expected_ids=('outgoing', 'different'))
        self.assertAlmostEqual(mixer.confirm_incoming(incoming, outgoing)['phaseErrorBeats'], 0)

    def test_destructive_eq_waits_for_fresh_incoming_proof_and_falls_closed(self):
        mixer = TransitionMixer(Mock(), Mock())
        mixer.recipe = {'label': 'Measured blend', 'fadeBeats': 32, 'leadControlNote': '',
                        'bassSwap': self.swap}
        mixer.outgoing, mixer.incoming = 1, 2
        mixer.lead_mode = 'frequency-eq'
        mixer.armed = {1: {'eq_low_freq': .5, 'eq_mid_freq': .5}}
        mixer.ramp = Mock()
        mixer.read = Mock(return_value={})
        mixer.read_field = Mock(return_value=0)
        mixer.confirm_incoming(*decks())
        incoming, outgoing = decks(level=0)
        mixer.tick(None, 8, incoming_state=incoming, outgoing_state=outgoing)
        mixer.ramp.assert_not_called()
        incoming, outgoing = decks()
        mixer.tick(None, 9, incoming_state=incoming, outgoing_state=outgoing)
        self.assertEqual([call.args[1] for call in mixer.ramp.call_args_list], ['out_mid'])
        incoming, outgoing = decks(phase=.6)
        mixer.tick(None, 12, incoming_state=incoming, outgoing_state=outgoing)
        self.assertNotIn('out_low', mixer.done)
        with self.assertRaisesRegex(MixerControlChanged, 'phase could not be reconfirmed'):
            mixer.tick(None, 16.1, incoming_state=incoming, outgoing_state=outgoing)
        self.assertEqual([call.args[1] for call in mixer.ramp.call_args_list], ['out_mid'])

    def test_measured_transfer_still_requires_actual_old_bass_to_be_down(self):
        mixer = TransitionMixer(Mock(), Mock())
        mixer.recipe = {'label': 'Measured blend', 'fadeBeats': 32, 'leadControlNote': '',
                        'bassSwap': self.swap}
        mixer.outgoing, mixer.incoming = 1, 2
        mixer.lead_mode = 'frequency-eq'
        mixer.armed = {1: {'eq_low_freq': .5, 'eq_mid_freq': .5}}
        mixer.ramp = Mock()
        mixer.read = Mock(return_value={})
        mixer.read_field = Mock(return_value=.5)
        incoming, outgoing = decks()
        mixer.confirm_incoming(incoming, outgoing)
        mixer.tick(None, 8, incoming_state=incoming, outgoing_state=outgoing)
        mixer.tick(None, 12, incoming_state=incoming, outgoing_state=outgoing)
        mixer.read_field.return_value = .2
        mixer.tick(None, 16, incoming_state=incoming, outgoing_state=outgoing)
        self.assertEqual([call.args[1] for call in mixer.ramp.call_args_list], ['out_mid', 'out_low'])
        mixer.read_field.return_value = 0
        mixer.tick(None, 17, incoming_state=incoming, outgoing_state=outgoing)
        self.assertIn('in_low', mixer.done)
        self.assertEqual(mixer.ramp.call_args_list[2].args[1], 'in_low')

    def test_session_requires_supported_meter_and_level_before_the_fade(self):
        session = DJSession(Lock())
        self.addCleanup(session.crate.close)
        session.mixer = TransitionMixer(Mock(), Mock())
        out = {'id': 'out-cue', 'trackId': 'outgoing', 'exitBeat': 40,
               'bassBars': {'exit': self.outgoing}}
        inc = {'id': 'in-cue', 'trackId': 'incoming', 'entryBeat': 8,
               'bassBars': {'entry': self.incoming}}
        plan = {'selections': [out, inc], 'orderIds': ['outgoing', 'incoming']}
        window = {'candidateId': out['id'], 'mixAtBeat': 40, 'fadeBeats': 32}
        recipe = {}
        options = dict(recipe=recipe, planned=plan, index=0, window=window, incoming_beat=8, outgoing=1, incoming=2)
        self.assertIsNone(session._arm_measured_bass(object(), **options))
        self.assertNotIn('bassSwap', recipe)
        callback = session._arm_measured_bass(Mock(supports_source_signal=True), **options)
        self.assertEqual(recipe['bassSwap'], self.swap)
        incoming, outgoing = decks()
        session.telemetry = Mock(return_value={'crossfader': 0, 'decks': [outgoing, incoming]})
        peak = Mock(return_value=0)
        session.read = Mock(side_effect=lambda _client, field, *_: True if field == 'crossfader_side' else peak())
        session.sleep = Mock()
        session._pause_unheard_incoming = Mock(return_value=True)
        with self.assertRaisesRegex(MixerControlChanged, r'source peak 0\.0000.*The incoming deck is paused'):
            callback()
        session._pause_unheard_incoming.assert_called_once_with(unittest.mock.ANY, 1, 2, ('outgoing', 'incoming'))
        self.assertEqual(peak.call_count, 5)
        session._pause_unheard_incoming.reset_mock()
        peak.reset_mock()
        peak.side_effect = [0, 0, .4]
        callback()
        self.assertEqual(peak.call_count, 3)
        self.assertEqual(recipe['bassSwapInitialProof']['level'], .4)
        session._pause_unheard_incoming.assert_not_called()
        # A control move while checking signal must not be treated as proof.
        peak.reset_mock(side_effect=True)
        session.telemetry.side_effect = [{'crossfader': 0, 'decks': [outgoing, incoming]},
                                         {'crossfader': .25, 'decks': [outgoing, incoming]}]
        with self.assertRaisesRegex(MixerControlChanged, 'Crossfader moved'):
            callback()
        self.assertEqual(peak.call_count, 1)

    def test_held_blend_pauses_only_the_known_inaudible_incoming_deck(self):
        session = DJSession(Lock())
        self.addCleanup(session.crate.close)
        session.execute = Mock()
        tracks, playing = {1: 'outgoing', 2: 'incoming'}, {1: True, 2: True}
        def read(_client, field, deck=None, side=None):
            return {'crossfader': 0, 'crossfader_side': True, 'internal_mixer': True,
                    'mixer_bypassed': False, 'playing': playing.get(deck), 'recording_id': tracks.get(deck)}[field]
        session.read = read
        def execute(_client, action):
            playing[action.deck] = False
        session.execute.side_effect = execute
        self.assertTrue(session._pause_unheard_incoming(None, 1, 2, ('outgoing', 'incoming')))
        self.assertTrue(playing[1])
        self.assertFalse(playing[2])
        self.assertEqual(session.execute.call_args.args[1].deck, 2)
        tracks[2] = 'manual replacement'
        playing[2] = True
        session.execute.reset_mock()
        self.assertFalse(session._pause_unheard_incoming(None, 1, 2, ('outgoing', 'incoming')))
        self.assertTrue(playing[2])
        session.execute.assert_not_called()

    def test_late_loop_landing_requires_measured_outgoing_support_and_incoming_bass(self):
        swap = loop_arrangement_swap(self.outgoing, self.incoming, 32, landing_offset=28, landmark_offset=16)
        self.assertEqual(swap, {'outBeat': 27, 'inBeat': 28, 'rampBeats': 1, 'basis': 'measured-loop-landing'})
        self.assertIsNone(loop_arrangement_swap(self.outgoing[:6], self.incoming, 32, landing_offset=28, landmark_offset=16))
        self.assertIsNone(loop_arrangement_swap(self.outgoing, self.incoming, 32, landing_offset=24, landmark_offset=12))
        self.assertIsNone(loop_arrangement_swap([bar(-50)] * 8, self.incoming, 32, landing_offset=28, landmark_offset=16))
        mixer = TransitionMixer(Mock(), Mock())
        mixer.recipe = {'label': 'Measured blend', 'fadeBeats': 32, 'leadControlNote': '', 'bassSwap': swap}
        mixer.outgoing, mixer.incoming = 1, 2
        mixer.lead_mode = 'frequency-eq'
        mixer.armed = {1: {'eq_low_freq': .5, 'eq_mid_freq': .5, 'eq_high_freq': .5}}
        mixer.ramp = Mock()
        mixer.read = Mock(return_value={})
        mixer.read_field = Mock(return_value=0)
        incoming, outgoing = decks()
        mixer.confirm_incoming(incoming, outgoing)
        for beat in (8, 16, 24):
            mixer.tick(None, beat, incoming_state=incoming, outgoing_state=outgoing)
        mixer.read_field.return_value = .5
        mixer.tick(None, 27, incoming_state=incoming, outgoing_state=outgoing)
        mixer.read_field.return_value = 0
        mixer.tick(None, 28, incoming_state=incoming, outgoing_state=outgoing)
        self.assertIn('out_low', mixer.done)
        self.assertNotIn('in_low', mixer.done)
        mixer.tick(None, 29, incoming_state={**incoming, 'loopLanded': True}, outgoing_state=outgoing)
        self.assertIn('in_low', mixer.done)

    def test_bundled_meter_requires_explicit_measured_transition_opt_in(self):
        with patch.dict(os.environ, clear=True):
            self.assertFalse(VirtualDJConnection(Mock()).supports_source_signal)
        with patch.dict(os.environ, {'HYPHY_ENGINE_MEASURED_TRANSITIONS': '1'}, clear=True):
            self.assertTrue(VirtualDJConnection(Mock()).supports_source_signal)

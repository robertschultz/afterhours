"""Exercise the native rehearsal observer with a test-owned clock and snapshots."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/verify-timed-set.py'


def handoff(started_at, from_id, to_id, elapsed):
    controls = {
        'leadControl': 'frequency-eq',
        'outgoing': {'eq_low_freq': 0, 'eq_mid_freq': 0, 'eq_high_freq': .25},
        'incoming': {'eq_low_freq': .5, 'eq_mid_freq': .5},
    }
    return {
        'from': from_id, 'to': to_id, 'at': started_at + elapsed, 'verified': True,
        'samples': [{'phaseDifference': .06, 'bpmA': 120, 'bpmB': 120}] * 4,
        'mixerSamples': [controls], 'timing': {'fadeBeats': 8},
    }


class NativeRehearsalObserverTests(unittest.TestCase):
    def test_short_fade_treble_uses_the_exact_live_overlap_receipt(self):
        spec = spec_from_file_location('verify_timed_set', SCRIPT)
        script = module_from_spec(spec)
        spec.loader.exec_module(script)
        row = handoff(1000,'one','two',30)
        row['completedAt'] = 1034
        row['mixerSamples'][0]['outgoingDeck'] = 1
        row['mixerSamples'][0]['outgoing']['eq_high_freq'] = .5
        proven = {'status':'verified','deck':1,'value':.28,'crossfader':.85,'sampledAt':1033.75}
        row['shortFade'] = {'finalDispatchedAt':1033}
        for changes, expected in (({},True),({'deck':2},False),({'value':.34},False),
                                  ({'crossfader':1},False),({'sampledAt':1034},False),
                                  ({'status':'unverified'},False)):
            with self.subTest(changes=changes):
                row['shortFade']['outgoingTreble'] = {**proven,**changes}
                checks = script.handoff_checks(row,1000,30,'none')
                self.assertEqual(checks['eqReadbacks']['treble'],expected)
                self.assertEqual(checks['checks']['eq'],expected)

    def observe(self, *arguments, count=1, seconds=105, restart=False, final_verified=True,
                launch=False, cadence=(30, 60), second_entry=90):
        spec = spec_from_file_location('verify_timed_set', SCRIPT)
        script = module_from_spec(spec)
        spec.loader.exec_module(script)
        started = 1000
        tracks = ('one', 'two', 'three')
        transitions = [handoff(started, 'one', 'two', 30), handoff(started, 'two', 'three', second_entry)]
        transitions[1]['verified'] = final_verified
        offsets = iter(range(seconds+1) if launch else [0, *range(seconds+1)])
        previous_start = started - 400
        pending = iter((previous_start, None)) if launch else iter(())
        old_transition = handoff(previous_start, 'one', 'two', 60)
        old_state = {'id': 'rehearsal', 'active': False, 'phase': 'completed',
                     'startedAt': previous_start, 'transitions': [old_transition]}
        initial = launch
        elapsed = 0

        def read_state(path, body=None, token=None):
            nonlocal elapsed, initial
            if path == '/api/config':
                return {'token': 'fixture'}
            if body:
                self.assertEqual((body['action'], token), ('start', 'fixture'))
                return {**old_state, 'active': True, 'phase': 'loading'}
            if initial:
                initial = False
                return old_state
            for old in pending:
                return {**old_state, 'active': True, 'phase': 'loading', 'startedAt': old,
                        'index': 0, 'order': [{'id': item, 'title': item} for item in tracks]}
            elapsed = next(offsets)
            finished = sum(row['at'] <= started + elapsed for row in transitions[:count])
            return {
                'id': 'rehearsal', 'active': True, 'phase': 'playing',
                'startedAt': started + int(restart and elapsed > 0),
                'index': finished, 'entryCadence': list(cadence),
                'order': [{'id': item, 'title': item} for item in tracks],
                'telemetry': {'sampledAt': started + elapsed, 'decks': [
                    {'id': tracks[finished], 'playing': True, 'level': .5}
                ]},
                'transitions': transitions[:finished],
            }

        clock = SimpleNamespace(monotonic=lambda: elapsed, time=lambda: started+elapsed, sleep=lambda _: None)
        with (patch.object(script, 'request', side_effect=read_state) as request,
              patch.object(script, 'time', clock),
              patch.object(script, 'emit') as emit,
              patch('sys.argv', [str(SCRIPT), '--seconds', str(seconds), '--loop-strategy', 'none', *arguments])):
            result = script.main()
            receipt = [call.kwargs for call in emit.call_args_list if call.args == ('complete',)][0]
            if not launch:
                self.assertEqual([call.args for call in request.call_args_list], [('/api/set-session',)] * (seconds+2))
        return result, receipt

    def test_one_handoff_cannot_pass_a_two_handoff_rehearsal(self):
        result, receipt = self.observe('--minimum-handoffs', '2')
        self.assertEqual(result, 1)
        self.assertEqual(receipt['passedHandoffs'], 1)
        self.assertEqual(receipt['minimumHandoffs'], 2)
        self.assertFalse(receipt['passed'])

    def test_two_verified_handoffs_pass(self):
        result, receipt = self.observe('--minimum-handoffs', '2', count=2)
        self.assertEqual(result, 0)
        self.assertEqual(receipt['passedHandoffs'], 2)
        self.assertEqual(receipt['minimumHandoffs'], 2)
        self.assertTrue(receipt['passed'])

    def test_unverified_second_handoff_does_not_pass(self):
        result, receipt = self.observe('--minimum-handoffs', '2', count=2, final_verified=False)
        self.assertEqual(result, 1)
        self.assertEqual(receipt['handoffs'], 2)
        self.assertEqual(receipt['passedHandoffs'], 1)

    def test_explicit_minimum_cannot_lower_the_cadence_floor(self):
        result, receipt = self.observe('--minimum-handoffs', '1', seconds=111)
        self.assertEqual(result, 1)
        self.assertEqual(receipt['minimumHandoffs'], 2)

    def test_default_short_observation_keeps_the_cadence_floor(self):
        result, receipt = self.observe()
        self.assertEqual(result, 0)
        self.assertEqual(receipt['minimumHandoffs'], 1)

    def test_restarted_run_with_same_session_id_invalidates_observation(self):
        with self.assertRaisesRegex(RuntimeError, 'different run'):
            self.observe(restart=True)

    def test_fixed_cadence_requires_the_live_configuration_and_matching_entries(self):
        with self.assertRaisesRegex(RuntimeError, 'requested entry cadence'):
            self.observe('--entry-interval', '30')
        options = ('--entry-interval', '30', '--entry-tolerance', '2', '--minimum-handoffs', '2')
        result, receipt = self.observe(*options, cadence=(30,), second_entry=61, count=2, seconds=72)
        self.assertEqual((result, receipt['passedHandoffs']), (0, 2))
        result, receipt = self.observe(*options, cadence=(30,), second_entry=33, count=2, seconds=72)
        self.assertEqual((result, receipt['passedHandoffs']), (1, 1))

    def test_start_waits_for_new_playing_run_before_counting_retained_receipts(self):
        result, receipt = self.observe('--start', '--minimum-handoffs', '2', count=2, launch=True)
        self.assertEqual(result, 0)
        self.assertEqual(receipt['handoffs'], 2)
        self.assertEqual(receipt['passedHandoffs'], 2)

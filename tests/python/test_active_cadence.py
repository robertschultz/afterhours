"""Live worker cadence rules using exact synthetic deck and cue readings."""

import copy
import threading
import time
import unittest
from unittest.mock import patch

from hyphy_engine import copilot_commands, cue_planner
from hyphy_engine.vdj_session import DJSession


def deck_reading(index, beat=20):
    decks = [
        {'deck': 1, 'id': 'a', 'playing': True, 'bpm': 120, 'beatPosition': beat},
        {'deck': 2, 'id': 'b', 'playing': False, 'bpm': 120, 'beatPosition': 4},
    ] if index == 0 else [
        {'deck': 1, 'id': 'c', 'playing': False, 'bpm': 120, 'beatPosition': 4},
        {'deck': 2, 'id': 'b', 'playing': True, 'bpm': 120, 'beatPosition': beat},
    ]
    return {'sampledAt': time.time(), 'crossfader': float(index), 'decks': decks}


def running():
    tracks = [{'id': tid, 'title': tid} for tid in 'abcd']
    cues = [
        {'id': f'cue-{tid}', 'trackId': tid, 'replayVerified': True,
         'entryBeat': 4, 'entrySeconds': 2, 'exitBeat': 64, 'exitSeconds': 32,
         'endBeat': 192, 'endSeconds': 96, 'maxBlendBeats': 128}
        for tid in 'abcd'
    ]
    tracks = [{**track, 'cueCandidates': [cue]} for track, cue in zip(tracks, cues)]
    tempo = [{'trackId': tid, 'fromBpm': 120, 'toBpm': 120, 'startOffsetBeats': 4,
              'durationBeats': 0, 'settleBeats': 8, 'maxPitchPercent': 8}
             for tid in 'abcd']
    plan = {'id': 'plan', 'applied': True, 'selections': copy.deepcopy(cues), 'tempoSchedule': tempo}
    timing = {'basis': 'cadence-measured-exit', 'entryBeat': 4, 'entrySeconds': 2, 'mixAtBeat': 64,
              'endBeat': 72, 'segmentBeats': 68, 'fadeBeats': 8, 'requestedEntryInterval': 30}
    session = DJSession(threading.Lock())
    session.state.update(phase='playing', active=True, startedAt=100, index=0, order=tracks,
                         analysis={'tracks': tracks}, executionPlan=plan, timing=timing,
                         entryCadence=[30, 60], entryCadenceAnchor=0)
    session.state['telemetry'] = deck_reading(0)
    return session


def following(session, beat=20):
    session.state.update(index=1, telemetry=deck_reading(1, beat), transitions=[
        {'from': 'a', 'to': 'b', 'verified': True, 'completedAt': time.time()},
    ])
    # This fixture has the prior 60s measured window on the odd pair.
    session.state['timing'] = {**session.state['timing'], 'mixAtBeat': 124, 'endBeat': 132,
                               'segmentBeats': 128, 'requestedEntryInterval': 60}
    return session.state['timing']


class ActiveCadenceTests(unittest.TestCase):
    def request(self, session, intervals=None, request_id='new', expected=None):
        scope = expected or copilot_commands.cadence_context(session.state)
        return session.request_cadence([60, 30] if intervals is None else intervals, request_id, scope)

    def test_applies_only_after_exact_verified_handoff_and_anchors_at_odd_index(self):
        session = running()
        before = session.state['timing'].copy()
        scope = copilot_commands.cadence_context(session.state)
        compact_scope = session.snapshot(compact=True)['cadenceContext']
        self.assertEqual(compact_scope, scope)
        session.state['executionPlan']['id'] = 'same-triplet-before-model-reply'
        with patch.object(session, 'execute') as execute, patch.object(session, 'send') as send:
            pending = self.request(session, expected=scope)
            self.assertEqual((pending['status'], pending['effectiveIndex']), ('pending', 1))
            self.assertEqual(self.request(session, expected=scope), pending)
            self.assertIsNone(session.service_cadence(deck_reading(0), before, 0))
            self.assertEqual(session.state['timing'], before)
            self.assertEqual(session.state['entryCadence'], [30, 60])

            old_following = following(session)
            # Ordinary suffix revisions may replace a plan ID without changing
            # the exact protected tracks and replay-verified cue identity.
            session.state['executionPlan']['id'] = 'same-cues-with-refill'
            pattern, anchor, timing = session.service_cadence(deck_reading(1), old_following, 4)
            self.assertEqual((pattern, anchor), ([60, 30], 1))
            self.assertEqual([cue_planner.cadence_interval(pattern, i, anchor) for i in range(1, 5)],
                             [60, 30, 60, 30])
            self.assertEqual((timing['entryBeat'], timing['entrySeconds'], timing['fadeBeats']), (4, 2, 8))
            self.assertEqual((timing['mixAtBeat'], timing['plannedEntryInterval']), (116, 60))
            settled = self.request(session, expected=scope)
            self.assertEqual(settled, session.reconciliation_snapshot()['cadenceControl'])
            self.assertEqual((settled['status'], settled['planId'], settled['handoffBeat']),
                             ('confirmed', 'same-cues-with-refill', 116))
            self.assertEqual(copilot_commands.cadence_context(session.state)['cadenceRevision'], 'new')
            self.assertEqual([track['id'] for track in session.state['order']], list('abcd'))
            execute.assert_not_called()
            send.assert_not_called()

    def test_stale_prepared_or_nonplaying_requests_leave_timing_and_receipts_alone(self):
        for mutation in (
            lambda s: s.state.update(phase='mixing'),
            lambda s: s.state['copilot'].update(held=True),
            lambda s: s.state['executionPlan']['selections'][2].update(replayVerified=False),
            lambda s: s.state['telemetry']['decks'][0].update(bpm=0),
            lambda s: s.state['executionPlan']['selections'][2].update(id='new-cue'),
            lambda s: s.state['executionPlan']['tempoSchedule'][1].update(settleBeats=32),
            lambda s: s.state['copilot'].update(selectionEpoch=4),
        ):
            session = running()
            before = copilot_commands.cadence_context(session.state)
            with self.subTest(mutation=mutation):
                mutation(session)
                with self.assertRaises(ValueError):
                    self.request(session, expected=before)
                self.assertIsNone(session.state['cadenceControl'])
                self.assertEqual(session.state['entryCadence'], [30, 60])

    def test_lost_boundary_cue_clock_or_authority_cannot_later_apply(self):
        for mutation in (
            lambda s: s.state['transitions'][0].update(verified=False),
            lambda s: s.state['transitions'][0].update(completedAt=None),
            lambda s: s.state['executionPlan']['selections'][2].update(id='replacement'),
            lambda s: s.state['executionPlan']['tempoSchedule'][1].update(durationBeats=24),
            lambda s: s.state['order'][2].update(id='replacement'),
            lambda s: s.state['copilot'].update(command={'id': 'go', 'status': 'confirmed'}),
            lambda s: s.state['telemetry']['decks'][1].update(beatPosition=120),
            lambda s: s.state['telemetry']['decks'][1].update(bpm=float('nan')),
            lambda s: s.state['telemetry'].update(crossfader=0),
            lambda s: s.pending_cadence.update(expiresAt=0),
        ):
            session = running()
            self.request(session)
            retained = following(session)
            with self.subTest(mutation=mutation):
                mutation(session)
                self.assertIsNone(session.service_cadence(session.state['telemetry'], retained, 0))
                self.assertEqual(session.state['cadenceControl']['status'], 'blocked')
                self.assertEqual(session.state['entryCadence'], [30, 60])
                self.assertEqual(session.state['timing'], retained)
                self.assertIsNone(session.service_cadence(deck_reading(1), retained, 0))

    def test_new_plan_clears_active_cadence_and_preserves_terminal_receipt(self):
        session = running()
        self.request(session)
        window = following(session)
        session.service_cadence(deck_reading(1), window, 0)
        receipt = session.cadence_receipt('new')
        self.assertEqual(receipt['status'], 'confirmed')
        self.assertEqual(session.state['entryCadenceAnchor'], 1)
        tracks = [{**track, 'bpm':120} for track in session.state['order']]
        session.state.update(active=False, phase='stopped', candidates=tracks)

        with self.assertRaises(ValueError):
            session.plan(['a'])
        self.assertEqual(session.state['entryCadenceRevision'], 'new')

        prepared = session.plan(['c', 'd'], source='operator')
        self.assertIsNone(prepared['entryCadence'])
        self.assertEqual(prepared['entryCadenceAnchor'], 0)
        self.assertIsNone(prepared['entryCadenceRevision'])
        self.assertEqual(session.cadence_receipt('new'), receipt)

    def test_following_pair_keeps_its_incompatible_tempo_reservation(self):
        session = running()
        self.request(session)
        retained = following(session)
        with patch.object(session, 'reserved_tempo_exit', return_value=64), \
                patch.object(session, 'execute') as execute:
            self.assertIsNone(session.service_cadence(deck_reading(1), retained, 0))
        execute.assert_not_called()
        self.assertEqual(session.state['cadenceControl']['status'], 'blocked')
        self.assertEqual(session.state['timing'], retained)

    def test_requested_interval_needs_a_verified_full_blend_near_the_target(self):
        session = running()
        self.request(session, [100, 60])
        retained = following(session)
        self.assertIsNone(session.service_cadence(deck_reading(1), retained, 0))
        self.assertIn('No verified full blend fits', session.state['cadenceControl']['message'])
        self.assertEqual(session.state['timing'], retained)

    def test_exact_cancellation_supersession_and_conflicting_reuse(self):
        session = running()
        scope = copilot_commands.cadence_context(session.state)
        self.request(session)
        self.assertFalse(session.cancel_cadence('other'))
        with self.assertRaisesRegex(ValueError, 'different'):
            self.request(session, intervals=[60])
        self.request(session, request_id='newer')
        previous = session.cadence_receipt('new')
        self.assertEqual(previous['status'], 'superseded')
        self.assertEqual(previous, self.request(session, expected=scope))
        previous['intervals'].append(180)
        previous['status'] = 'confirmed'
        self.assertEqual(session.cadence_receipt('new')['intervals'], [60, 30])
        self.assertEqual(session.cadence_receipt('new')['status'], 'superseded')
        self.assertEqual(session.state['cadenceControl']['id'], 'newer')
        self.assertIsNone(session.cadence_receipt('unknown'))
        self.assertTrue(session.cancel_cadence('newer'))
        self.assertEqual(self.request(session, request_id='newer', expected=scope)['status'], 'cancelled')
        retained = following(session)
        self.assertIsNone(session.service_cadence(deck_reading(1), retained, 0))
        self.assertEqual(session.state['entryCadence'], [30, 60])

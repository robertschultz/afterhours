"""Only an approved genre change may use the protected native refill window."""

import unittest
from threading import Event, RLock
from types import SimpleNamespace

from hyphy_engine import genre_redirect
from hyphy_engine.rolling_queue import RollingQueue
from hyphy_engine.vdj_discovery import RollingCatalogRevoked


def playing():
    return {
        'id': 'fixture-set', 'startedAt': 25, 'active': True, 'phase': 'playing', 'mixStyle': 'phrase',
        'rollingQueue': {'status': 'ready'}, 'catalogFolder': {'id': 'fixture-folder'}, 'index': 1,
        'copilot': {'mode': 'leading', 'selectionEpoch': 3}, 'executionPlan': {'applied': True},
        'order': [{'id': name} for name in ('heard', 'playing', 'cued', 'prepared', 'tail')],
        'agentDirection': 'Move to soulful house',
    }


class GenreRedirectTests(unittest.TestCase):
    def test_only_a_specific_destination_and_one_request_can_be_bound(self):
        self.assertEqual(genre_redirect.parse({'genre': '  Soulful-House ', 'requestId': 'request-1'}),
                         {'genre': 'soulful house', 'requestId': 'request-1'})
        for value in ('music', 'Unknown', 'only keep the current record playing', '', '1234'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                genre_redirect.parse({'genre': value, 'requestId': 'request-1'})
        with self.assertRaises(ValueError):
            genre_redirect.parse({'genre': 'Soulful House', 'requestId': 'request-1', 'trackId': 'optional'})
        self.assertIsNone(genre_redirect.parse(None))

    def test_same_request_survives_one_prepared_handoff_but_cannot_rebind(self):
        state = playing()
        receipt = {'requestId': 'request-1', 'genre': 'soulful house',
                   'status': 'pending', 'context': genre_redirect.context(state)}
        state['genreRedirect'] = receipt
        self.assertEqual(receipt['context']['trackIds'], ['playing', 'cued'])
        self.assertEqual(genre_redirect.active(state), receipt)
        self.assertEqual(genre_redirect.active(dict(state, index=2)), receipt)
        self.assertIsNone(genre_redirect.active(dict(state, index=3)))
        for override in (
            {'order': [{'id': name} for name in ('heard', 'playing', 'replacement', 'tail')]},
            {'catalogFolder': {'id': 'other-folder'}},
            {'copilot': {'mode': 'leading', 'selectionEpoch': 4}},
            {'copilot': {'mode': 'leading', 'selectionEpoch': 3, 'command': {'id': 'new-control'}}},
            {'copilot': {'mode': 'leading', 'selectionEpoch': 3, 'held': True}},
            {'agentDirection': 'Move to techno'},
            {'startedAt': 300},
            {'active': False},
            {'phase': 'mixing'},
            {'resumeBlocked': True},
            {'entryCadence': [30, 60]},
        ):
            with self.subTest(override=override):
                self.assertIsNone(genre_redirect.active(dict(state, **override)))

    def test_a_catalog_job_cannot_continue_after_the_cued_pair_moves(self):
        state = playing()
        receipt = {'requestId': 'request-1', 'genre': 'soulful house',
                   'status': 'pending', 'context': genre_redirect.context(state)}
        state['genreRedirect'] = receipt
        job = SimpleNamespace(clock=lambda: 10)
        session = SimpleNamespace(state=state, lock=RLock(), cancel=Event(), catalog_job=job,
                                  folder=state['catalogFolder'], loader=SimpleNamespace(namespace='fixture'))
        RollingQueue().authorize_genre_catalog(session, job, receipt, state, {'deadline': 12})
        self.assertEqual(job.deadline, 12)
        job.authorize()
        candidate = {'id': 'fixture:' + 'a'*64, 'title': 'A fresh recording', 'artist': 'New artist',
                     'genre': 'Soulful House', 'bpm': 124,
                     'engine': {'selection_id': 'a'*64, 'folder_id': 'fixture-folder'}}
        self.assertTrue(job.rolling_accepts(candidate))
        self.assertFalse(job.rolling_accepts(dict(candidate, genre='Deep House')))
        self.assertFalse(job.rolling_accepts(dict(candidate, engine={'selection_id': 'a'*64,
                                                                    'folder_id': 'unrelated-folder'})))
        state['index'] += 1
        with self.assertRaises(RollingCatalogRevoked):
            job.authorize()
        state['index'] -= 1
        job.clock = lambda: 12
        with self.assertRaises(RollingCatalogRevoked):
            job.authorize()


if __name__ == '__main__':
    unittest.main()

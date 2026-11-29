"""Queue preparation receipts use the actual post-cleanup ownership state."""
import copy
import threading
import unittest
from unittest.mock import patch

from hyphy_engine.background_analysis import BackgroundAnalysis
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.preparation_pool import PreparationPool
from hyphy_engine.rolling_queue import RollingQueue
from hyphy_engine.vdj_catalog import identity
from test_background_analysis import Peer

from hyphy_engine.vdj_session import DJSession


class BackgroundProgressTests(unittest.TestCase):
    def test_wrong_spare_recording_is_quarantined_only_while_isolated(self):
        for unsafe in ({}, {'deck 3 volume': .7}, {'deck 3 pfl': True},
                       {'deck 3 play': True}, {'deck 3 get_deck': 1},
                       {'deck 3 get_filepath': ''}, {'four decks': True}):
            with self.subTest(unsafe=unsafe):
                session = DJSession(threading.Lock())
                self.addCleanup(session.crate.close)
                tracks = [{'id': f'virtualdj:{identity(str(i))}', 'title': f'Track {i}',
                           'bpm': 124, 'artist': f'Artist {i}', 'genre': 'House',
                           'engine': {'selection_id': identity(str(i))}}
                          for i in range(4)]
                ids = [row['id'] for row in tracks]
                session.update(order=tracks[:2], candidates=tracks, active=True,
                               phase='playing', index=0, executionPlan={'applied': True},
                               rollingQueue={'status': 'preparing'},
                               queuedUpdate={'id': 'refill', 'status': 'analyzing',
                                             'tracks': tracks[:3], 'protectedIds': ids[:2],
                                             'rollingTrackId': ids[2]})
                peer = Peer()
                child = BackgroundAnalysis(session, 'refill', tracks[2:3], deck=3)
                child.acquire(peer)
                child.requested_load = tracks[2]['engine']['selection_id']
                child.done = True
                child.error = 'Background stream load was not confirmed.'
                peer.values.update({'deck 3 loaded': True,
                                    'deck 3 get_filepath': 'different'})
                if unsafe.get('four decks'):
                    session.decks = (1, 2, 3, 4)
                    session.pair_decks = (1, 2)
                else:
                    peer.values.update(unsafe)
                peer.commands.clear()
                job = PreparationPool(session, 'refill', tracks[2:3])
                job.jobs = [child]
                job.pending = []
                session.background_job = job

                if unsafe:
                    with self.assertRaises(BridgeError):
                        session.service_background(peer, 24)
                    self.assertEqual(session.quarantined_preparation_decks(), ())
                else:
                    session.service_background(peer, 24)
                    self.assertEqual(session.snapshot()['queuedUpdate']['analysisMissId'], ids[2])
                    self.assertEqual(session.preparation_decks(), (4,))
                    self.assertEqual(session.snapshot()['phase'], 'playing')
                    rolling = RollingQueue()
                    with patch.object(session, 'revise_queue', wraps=session.revise_queue) as revise:
                        rolling.tick(session, 24)
                    self.assertEqual(rolling.missed, {ids[2]})
                    self.assertEqual(revise.call_args.args[0], [*ids[:2], ids[3]])
                    # Hardware can invalidate isolation after quarantine.
                    peer.values['deck 3 pfl'] = True
                    with self.assertRaisesRegex(BridgeError, 'no longer paused and isolated'):
                        session.verify_preparation_quarantine(peer)
                    session.update(active=False, phase='stopped')
                    with self.assertRaisesRegex(ValueError, 'cleanup is unconfirmed'):
                        session.start()

                self.assertTrue(session.snapshot()['resumeBlocked'])
                self.assertEqual(session.snapshot()['order'], tracks[:2])
                self.assertIsNone(session.background_job)
                self.assertEqual(peer.commands, [])

    def test_missing_future_record_keeps_selected_queue_and_clears_released_deck_display(self):
        s=DJSession(threading.Lock());tracks=[{'id':str(i),'title':str(i)} for i in range(4)]
        pending={'id':'revision','status':'analyzing','tracks':copy.deepcopy(tracks),
                 'protectedIds':['0','1'],'reason':'Keep the selected continuation'}
        s.update(order=tracks[:2],queuedUpdate=pending,
                 setlist={'allowReorder':True,'lockedIds':['3'],'sourceById':{'2':'operator','3':'operator'}})
        class Job:
            revision='revision';done=True;error='House Dawgs — CamelPhat was not found; availability is unconfirmed.'
            cache={};owned=True
            def step(self,client,seconds):pass
            def close(self,client):self.owned=False
            def snapshot(self):
                return {'status':'blocked','message':self.error,'decks':[{'deck':3,'owned':True}] if self.owned else []}
        job=Job();s.background_job=job
        s.service_background(None,20)
        state=s.snapshot()
        self.assertEqual(state['backgroundAnalysis']['status'],'blocked')
        self.assertEqual(state['backgroundAnalysis']['decks'],[])
        self.assertEqual(state['queuedUpdate']['tracks'],tracks)
        self.assertEqual(state['queuedUpdate']['status'],'blocked')
        self.assertEqual(state['setlist']['lockedIds'],['3'])
        self.assertEqual([t['id'] for t in state['order']],['0','1'])
        self.assertIsNone(s.background_job)
        self.assertIn('House Dawgs',state['backgroundAnalysis']['message'])
        self.assertFalse(state.get('resumeBlocked'))


if __name__=='__main__':unittest.main()

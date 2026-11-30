"""Library routes use protected queue/load paths; synthetic deck only."""
import threading,unittest
from unittest.mock import Mock,patch
from hyphy_engine.library_actions import library_action
from hyphy_engine.vdj_session import DJSession
from hyphy_engine.dj_bridge import BridgeError

class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.s=DJSession(threading.Lock());self.tracks=[{'id':c,'title':c.upper(),'artist':'Fixture','bpm':125,'camelot':'8A'} for c in 'abcd']
        self.s.update(candidates=self.tracks)
    def test_starter_queue_is_idempotent_and_uses_existing_validation(self):
        self.assertEqual(len(library_action(self.s,{'action':'queue','trackId':'a'})['order']),1)
        self.assertEqual(len(library_action(self.s,{'action':'queue','trackId':'a'})['order']),1)
        with patch.object(self.s,'revise_queue',wraps=self.s.revise_queue) as revise:
            s=library_action(self.s,{'action':'queue','trackId':'b'});revise.assert_called_once()
        self.assertEqual([t['id'] for t in s['order']],['a','b']);self.assertEqual(s['setlist']['sourceById']['b'],'operator')

    def library_queue(self, heard, upcoming, *, playing):
        tracks = [{'id': f'fixture-{index}', 'title': f'Record {index}', 'artist': 'Fixture',
                   'bpm': 125, 'camelot': '8A'}
                  for index in range(heard + upcoming + 2)]
        order = tracks[:heard + upcoming]
        self.s.update(candidates=tracks, order=order, index=heard, active=playing,
                      phase='playing' if playing else 'paused',
                      telemetry={'decks': [{'playing': playing}]},
                      executionPlan={'applied': True} if playing else None,
                      rollingQueue={'status': 'ready'} if playing else None)
        return order, tracks[-2], tracks[-1]

    def test_live_library_addition_counts_only_the_upcoming_window(self):
        order, planned, picked = self.library_queue(40, 3, playing=True)
        self.s.revise_queue([track['id'] for track in [*order, planned]], source='planner')
        result = library_action(self.s, {'action': 'queue', 'trackId': picked['id']})
        self.assertEqual(result['order'], order)
        draft = result['queuedUpdate']
        self.assertEqual(draft['tracks'], [*order, planned, picked])
        self.assertEqual(draft['protectedIds'], [track['id'] for track in order[:42]])
        self.assertEqual(draft['sourceById'], {planned['id']: 'planner', picked['id']: 'operator'})
        self.assertEqual(draft['status'], 'needs-analysis')

    def test_live_library_rejects_addition_when_the_staged_window_is_full(self):
        order, planned, picked = self.library_queue(40, 11, playing=True)
        self.s.revise_queue([track['id'] for track in [*order, planned]], source='planner')
        before = self.s.snapshot()['queuedUpdate']
        with self.assertRaisesRegex(ValueError, 'holds twelve tracks'):
            library_action(self.s, {'action': 'queue', 'trackId': picked['id']})
        self.assertEqual(self.s.snapshot()['queuedUpdate'], before)

    def test_paused_library_does_not_infer_history_from_a_position(self):
        order, picked, extra = self.library_queue(2, 9, playing=False)
        result = library_action(self.s, {'action': 'queue', 'trackId': picked['id']})
        self.assertEqual(result['order'], [*order, picked])
        with self.assertRaisesRegex(ValueError, 'holds twelve tracks'):
            library_action(self.s, {'action': 'queue', 'trackId': extra['id']})
        self.assertEqual(self.s.snapshot()['order'], [*order, picked])

    def test_invalid_track_and_manual_playback_cannot_replace_set(self):
        with self.assertRaises(ValueError):library_action(self.s,{'action':'queue','trackId':'wrong'})
        self.s.update(telemetry={'decks':[{'playing':True}]})
        with self.assertRaises(ValueError):library_action(self.s,{'action':'queue','trackId':'a'})
        self.assertEqual(self.s.snapshot()['order'],[])
    def test_load_rechecks_actual_deck_and_does_not_play(self):
        self.s.folder='test';self.s.positions={'a':0}
        client=Mock();client.status.return_value={'automix':False,'decks':[{'playing':False},{'playing':True}]}
        with patch.object(self.s,'_launch',side_effect=lambda f,p:f(client)),patch.object(self.s,'load') as load:
            with self.assertRaises(BridgeError):library_action(self.s,{'action':'load','trackId':'a','deck':2})
            load.assert_not_called();client.status.return_value['decks'][1]['playing']=False
            library_action(self.s,{'action':'load','trackId':'a','deck':2});load.assert_called_once_with(client,self.tracks[0],2)
            client.send.assert_not_called()
    def test_scheduled_load_protected_and_search_uses_incremental_catalog(self):
        self.s.update(active=True)
        with patch.object(self.s,'_launch') as launch:
            with self.assertRaises(ValueError):library_action(self.s,{'action':'load','trackId':'a','deck':2})
            launch.assert_not_called()
        with patch.object(self.s,'discover_more',return_value={}) as discover:
            library_action(self.s,{'action':'search','query':'House'});discover.assert_called_once_with('House',bpm_min=40,bpm_max=300,recheck_missing=True)

if __name__=='__main__':unittest.main()

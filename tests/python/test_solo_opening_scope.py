"""Exercise timed first-successor scope from the actual guarded solo start."""
from threading import Lock
import time
import unittest
from unittest.mock import Mock, patch

from hyphy_engine import cue_planner
from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.opening_playback import start_and_prepare
from hyphy_engine.playback import PlaybackError
from hyphy_engine.preparation_pool import PreparationPool
from hyphy_engine.rolling_queue import RollingQueue
from hyphy_engine.vdj_session import Cancelled, DJSession
from test_stalled_opening import OpeningPeer


def recording(locator, artist, title, genre, provider, reference, folder):
    selection = locator_digest(locator)
    return {'id':recording_id('virtualdj',selection),'artist':artist,'title':title,'genre':genre,
            'bpm':121,'duration':260,'engineChecked':True,
            'catalog':{'provider':provider,'track_id':reference},
            'engine':{'selection_id':selection,'folder_id':folder}}


class SoloOpeningScopeTests(unittest.TestCase):
    def test_guarded_solo_start_gives_the_exact_successor_the_second_muted_spare(self):
        for variant in ('eligible','wrong genre','wrong provider','physical spare playing'):
            with self.subTest(variant=variant):
                self.check_solo_successor(variant)

    def check_solo_successor(self, variant):
        peer = OpeningPeer('open clock advances')
        session = DJSession(Lock(),client_factory=Mock(side_effect=AssertionError('No live connection')))
        self.addCleanup(session.crate.close)
        def sleep(duration):
            peer.now += duration

        session.sleep = sleep
        folder = locator_digest(peer.folder)
        first = recording(peer.locator,'Opening Artist','First recording','Disco','apple-music','12345',folder)
        other_provider = variant=='wrong provider'
        provider = 'beatport' if other_provider else 'apple-music'
        successor = recording('netsearch://bp23456' if other_provider else 'netsearch://ap23456',
                              'Related Artist','Next recording','Metal' if variant=='wrong genre' else 'Disco',
                              provider,'23456',folder)
        session.folder = {'id':folder}
        session.update(order=[first],candidates=[first,successor],active=True,phase='loading',
                       rollingQueue={'status':'starting'},curatorOpeningGenres=['disco'],entryCadence=[30,60])
        if variant == 'physical spare playing':
            peer.playing[3] = True
        peer.guarded_service_opening = Mock(wraps=peer.guarded_service_opening)

        def telemetry(_client, *, clock_only=False):
            elapsed = peer.now if peer.starts else 0
            reading = {'decks':[
                {'deck':1,'id':first['id'],'loaded':True,'playing':peer.playing[0],'bpm':121,'level':0,
                 'position':-.004+elapsed,'beatPosition':-.008+elapsed*121/60,'phaseClock':peer.now},
                {'deck':2,'id':None,'loaded':False,'playing':False}],
                'crossfader':0,'sampledAt':time.time()}
            session.update(telemetry=reading)
            return reading

        session.telemetry = telemetry
        original_read = session.read

        def read(client, field, deck=None, argument=None):
            if field == 'loop_active':
                return False
            return original_read(client,field,deck,argument)

        session.read = read
        lead = {'native_reference':(provider,'23456'),'artist':successor['artist'],'title':successor['title']}
        curator = Mock(enabled=True)
        curator.ready_native_hints.return_value = (lead,)
        curator.completed_archive_native_hints.return_value = ()
        rolling = RollingQueue(curator)

        opener_pool = Mock(done=False)
        opener_pool.jobs = [Mock(deck=3,loaded=first['engine']['selection_id'])]
        opener_pool.snapshot.return_value = {'message':'Verifying the loaded opener'}
        steps = 0

        def service_opener(_client, _runway):
            nonlocal steps
            steps += 1
            if steps > 10:
                raise Cancelled()

        opener_pool.step.side_effect = service_opener
        successor_pool = Mock(done=False,only_deck=4,jobs=[])
        successor_pool.step.side_effect = lambda *_:session.cancel.set()
        with (patch('hyphy_engine.opening_playback.time.monotonic',side_effect=lambda:peer.now),
              patch('hyphy_engine.opening_playback.BackgroundAnalysis',return_value=opener_pool) as scan,
              patch.object(PreparationPool,'for_opening_successor',return_value=successor_pool) as prepare):
            if variant == 'physical spare playing':
                with self.assertRaisesRegex(PlaybackError,'VirtualDJ deck 4 is playing'):
                    start_and_prepare(session,peer,[first],single=True,rolling=rolling)
            else:
                with self.assertRaises(Cancelled):
                    start_and_prepare(session,peer,[first],single=True,rolling=rolling)
            if variant == 'eligible':
                self.assertEqual(scan.call_args.kwargs['solo_opening_cadence'],
                                 cue_planner.SoloOpeningCadence(-.008,30,121))
                curator.ready_archive_native_hints.assert_called_once()
                prepare.assert_called_once()
                self.assertEqual(prepare.call_args.args[2]['id'],successor['id'])
                self.assertEqual(prepare.call_args.args[4],4)
                self.assertEqual(prepare.call_args.kwargs['following_cadence'],(60,121))
                self.assertEqual(session.state['startup']['deck'],1)
                self.assertEqual(session.state['startup']['status'],'analyzing')
                successor_pool.step.assert_called_once()
            else:
                prepare.assert_not_called()
        self.assertEqual(peer.starts,0 if variant=='physical spare playing' else 1)
        if peer.starts:
            self.assertTrue(all(call.kwargs['deck_count']==4 for call in peer.guarded_service_opening.call_args_list))
        self.assertFalse(any(peer.playing[1:3]))


if __name__ == '__main__':
    unittest.main()

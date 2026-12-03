"""Read-only fixture checks for the isolated VirtualDJ vocal meter."""

from contextlib import contextmanager
import threading
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hyphy_engine.background_analysis import BackgroundAnalysis
from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.playback import PlaybackError
from hyphy_engine.virtualdj_playback import IsolatedVocalMeterReading, VirtualDJConnection


LOCATOR = 'netsearch://bp20'
RECORDING = recording_id('virtualdj',locator_digest(LOCATOR))
POSITION = 12_345.25


class NativePeer:
    def __init__(self, deck=3):
        self.prefix=f'deck {deck} '
        self.meter=self.prefix+"get_level 'vocal'"
        self.values={'get_decks':4, **{self.prefix+name:value for name,value in {
            'get_deck':deck,'play':False,'volume':0.0,'pfl':False,
            'loaded':True,'deck_has_error':False,'get_filepath':LOCATOR,
            'has_stems "ready"':True,'get_time elapsed absolute':POSITION,
        }.items()},self.meter:.24}
        self.deadline=None
        self.deadlines=[]
        self.queries=[]
        self.after_meter=None
        self.send=Mock(side_effect=AssertionError('A stem reading must never send a write.'))
        self.send_text=Mock(side_effect=AssertionError('A stem reading must never send a write.'))

    @contextmanager
    def native_deadline(self, cutoff):
        self.deadlines.append(cutoff)
        original,self.deadline=self.deadline,cutoff
        try:yield
        finally:self.deadline=original

    def query(self, script, kind=None):
        if self.deadline is None:raise AssertionError('All stem reads need a bounded context.')
        self.queries.append((script,kind))
        if script not in self.values:raise PlaybackError('Unsupported native query.')
        if script==self.meter and self.after_meter:self.after_meter()
        return self.values[script]


class StemMeterTests(unittest.TestCase):
    def read(self, peer, deck=3, **options):
        params={'expected_recording_id':RECORDING,'expected_position_ms':POSITION,'cutoff':monotonic()+.4}
        params.update(options)
        result=VirtualDJConnection(peer).read_isolated_vocal_meter(deck,**params)
        peer.send.assert_not_called()
        peer.send_text.assert_not_called()
        return result

    def test_meter_returns_one_raw_numeric_sample_bracketed_by_exact_position_and_state(self):
        for deck,level in ((3,.24),(4,0)):
            with self.subTest(deck=deck):
                peer=NativePeer(deck)
                peer.values[peer.meter]=level
                original=peer.deadline=monotonic()+.3
                value=self.read(peer,deck)
                self.assertEqual(value,IsolatedVocalMeterReading(deck,RECORDING,POSITION,level))
                self.assertEqual(peer.deadlines,[original])
                self.assertEqual(peer.deadline,original)
                at=peer.queries.index((peer.meter,None))
                self.assertEqual(peer.queries[at-1],(peer.prefix+'get_time elapsed absolute',None))
                self.assertEqual(peer.queries[at+1],peer.queries[at-1])
                self.assertEqual(peer.queries.count((peer.prefix+'has_stems "ready"','bool')),2)
                self.assertEqual(peer.queries.count((peer.prefix+'get_filepath','text')),2)

    def test_rejects_missing_or_changed_isolation_identity_position_and_stem_readiness(self):
        fields=('get_decks','get_deck','play','volume','pfl','loaded','deck_has_error','get_filepath',
                'get_time elapsed absolute','has_stems "ready"')
        failed=(2,4,True,.2,True,False,True,'different recording',POSITION+1,False)
        for field,value in zip(fields,failed,strict=True):
            for when in ('before','after'):
                with self.subTest(field=field,when=when):
                    peer=NativePeer()
                    script=field if field=='get_decks' else peer.prefix+field
                    if when=='before':peer.values[script]=value
                    else:peer.after_meter=lambda:peer.values.update({script:value})
                    self.assertIsNone(self.read(peer))
                    self.assertEqual((peer.meter,None) in peer.queries,when=='after')

    def test_rejects_unsupported_paths_bad_input_and_uncertain_values_without_retry(self):
        for options in ({'deck':1},{'deck':True},{'expected_recording_id':'provider:/title'},
                        {'expected_position_ms':float('nan')},{'cutoff':monotonic()-1}):
            with self.subTest(options=options):
                peer=NativePeer()
                self.assertIsNone(self.read(peer,**options))
                self.assertEqual(peer.queries,[])
        peer=NativePeer()
        peer.native_deadline=None
        self.assertIsNone(self.read(peer))
        self.assertEqual(peer.queries,[])

        for value in (None,True,float('nan'),float('inf'),-.01,1.01,'unverified'):
            with self.subTest(value=value):
                peer=NativePeer()
                peer.values[peer.meter]=value
                self.assertIsNone(self.read(peer))
                self.assertEqual(peer.queries.count((peer.meter,None)),1)
        peer=NativePeer()
        del peer.values[peer.meter]
        self.assertIsNone(self.read(peer))
        self.assertEqual(peer.queries.count((peer.meter,None)),1)
        for uncertain in ('volume','pfl','get_time elapsed absolute'):
            with self.subTest(uncertain=uncertain):
                peer=NativePeer()
                peer.values[peer.prefix+uncertain]='unknown'
                self.assertIsNone(self.read(peer))
                self.assertNotIn((peer.meter,None),peer.queries)

    def test_expired_parent_or_local_budget_cannot_return_a_meter_value(self):
        peer=NativePeer()
        peer.deadline=100.3
        with patch('hyphy_engine.virtualdj_playback.monotonic',side_effect=[100,100.3]):
            self.assertIsNone(self.read(peer,cutoff=120))
        self.assertEqual(peer.deadlines,[100.3])
        with patch('hyphy_engine.virtualdj_playback.monotonic',return_value=100.4):
            self.assertIsNone(self.read(peer,cutoff=120))
        self.assertEqual(peer.deadlines,[100.3])
        peer=NativePeer()
        with patch('hyphy_engine.virtualdj_playback.monotonic',side_effect=[100,100.5]):
            self.assertIsNone(self.read(peer,cutoff=120))
        self.assertEqual(peer.deadlines,[100.5])

    def test_worker_probe_requires_a_current_job_owned_spare_and_optional_cue_lease(self):
        session=SimpleNamespace(lock=threading.RLock(),background_job=None,worker=threading.current_thread(),
                                pair_decks=(1,2),has_running_playlist=lambda:False)
        job=BackgroundAnalysis(session,'fixture',[],deck=3)
        job.clock(suspended=False,seconds_available=25)
        lease=job.begin_midtrack_cues()
        job.owned=True
        job.loaded=locator_digest(LOCATOR)
        peer=NativePeer()
        connection=VirtualDJConnection(peer)
        self.assertIsNone(job.read_owned_vocal_meter(connection,POSITION,lease))
        session.background_job=SimpleNamespace(jobs=[job])
        self.assertIsNone(job.read_owned_vocal_meter(connection,POSITION,object()))
        session.pair_decks=(2,3)
        self.assertIsNone(job.read_owned_vocal_meter(connection,POSITION,lease))
        session.pair_decks=(1,2)
        original_worker=session.worker
        session.worker=None
        self.assertIsNone(job.read_owned_vocal_meter(connection,POSITION,lease))
        session.worker=original_worker
        self.assertEqual(peer.queries,[])
        self.assertEqual(job.read_owned_vocal_meter(connection,POSITION,lease).recording_id,RECORDING)

        peer.after_meter=lambda:setattr(session,'background_job',None)
        self.assertIsNone(job.read_owned_vocal_meter(connection,POSITION,lease))
        self.assertEqual(peer.queries.count((peer.meter,None)),2)
        peer.send.assert_not_called()
        peer.send_text.assert_not_called()

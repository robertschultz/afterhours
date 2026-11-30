"""Verified foreground preloads keep their exact recording source."""

import unittest
from contextlib import nullcontext
from threading import Lock
from unittest.mock import Mock, patch

from hyphy_engine.catalog import CatalogTemporarilyUnavailable, locator_digest
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.hyphy_curator_refill import RelatedArtist
from hyphy_engine.vdj_catalog import VirtualDJRecordingLoader
from hyphy_engine.vdj_session import Cancelled, DJSession, NativeStreamRejected


class CatalogOutageTests(unittest.TestCase):
    def setUp(self):
        self.recordings = Mock()
        self.recordings.observed_exact.return_value = None
        self.loader = VirtualDJRecordingLoader(self.recordings)
        self.session = DJSession(Lock(),loader=self.loader)
        self.addCleanup(self.session.crate.close)
        self.session.folder = {'id':locator_digest('catalog fixture')}
        self.locator = 'netsearch://ap123456'
        digest = locator_digest(self.locator)
        self.track = {'id':'virtualdj:'+digest,'title':'Measured edition',
                      'engine':{'selection_id':digest,'folder_id':self.session.folder['id']},
                      'catalog':{'provider':'apple-music','track_id':'123456'}}
        self.peer = Mock(name='fixture peer')

    def test_measured_rearm_uses_exact_apple_edition_without_catalog_navigation(self):
        target = {'id':'paused-deck'}

        def load(peer,deck,handle,digest,folder,paused,*,before_dispatch,wait):
            self.assertIs(peer,self.peer)
            self.assertEqual([deck,handle.value_for(digest),folder,paused],
                             [2,self.locator,self.session.folder['id'],target])
            before_dispatch()
            return {'sent':True,'verified':True}

        with (patch.object(self.session,'select',side_effect=BridgeError('Catalog unavailable')) as search,
              patch.object(self.loader,'paused_target',return_value=target),
              patch.object(self.loader,'load_restored',side_effect=load) as restored,
              patch.object(self.loader,'load_selected') as selected):
            self.session.load(self.peer,self.track,2,measured_rearm=True)
        search.assert_not_called()
        selected.assert_not_called()
        restored.assert_called_once()
        self.recordings.find.assert_not_called()

    def test_wrong_provider_reference_cannot_replace_measured_edition(self):
        wrong = {**self.track,'catalog':{'provider':'beatport','track_id':'123456'}}
        with (patch.object(self.session,'select',side_effect=BridgeError('Recording browser unverified')) as search,
              patch.object(self.loader,'load_restored') as restored,
              patch.object(self.loader,'load_selected') as selected):
            with self.assertRaisesRegex(BridgeError,'unverified'):
                self.session.load(self.peer,wrong,2,measured_rearm=True)
        search.assert_called_once()
        restored.assert_not_called()
        selected.assert_not_called()

    def test_measured_browser_fallback_resets_the_pending_catalog_cursor(self):
        self.session.positions[self.track['id']] = {'query':'Measured edition','position':0}
        self.session.catalog_job = Mock()
        observed = {'id':self.track['engine']['selection_id']}

        def browse(client,query,*,send):
            self.assertEqual(query,'Measured edition')
            self.session.catalog_job.resume_search.assert_called_once()

        with (patch.object(self.loader,'automatic_preparation_handle',return_value=None),
              patch.object(self.loader,'load_restored') as restored,
              patch.object(self.loader,'load_selected',return_value={'sent':True,'verified':True}) as loaded,
              patch.object(self.session,'sleep'), patch.object(self.session,'wait_observed'),
              patch.object(self.session.catalog,'folder',return_value=self.session.folder),
              patch.object(self.session.catalog,'search',side_effect=browse) as search,
              patch.object(self.session.catalog,'reset'),
              patch.object(self.session.catalog,'selected',return_value=observed)):
            self.session.load(self.peer,self.track,2,measured_rearm=True)
        search.assert_called_once()
        restored.assert_not_called()
        loaded.assert_called_once()

    def test_entitlement_failure_never_reloads_or_falls_back_to_browser(self):
        def read(_,field,deck):
            return {'load_error':True,'loaded':False,'playing':False}[field]

        with (patch.object(self.session,'select') as search,
              patch.object(self.loader,'paused_target',return_value={}),
              patch.object(self.loader,'load_restored',return_value={'sent':True,'verified':False}) as restored,
              patch.object(self.loader,'load_selected') as selected,
              patch.object(self.session,'wait_observed'),
              patch.object(self.session,'read',side_effect=read)):
            with self.assertRaises(NativeStreamRejected):
                self.session.load(self.peer,self.track,2,measured_rearm=True)
        search.assert_not_called()
        selected.assert_not_called()
        restored.assert_called_once()

    def test_owner_or_stop_change_at_restore_admission_sends_no_load(self):
        for change, error in (('folder',BridgeError),('stop',Cancelled)):
            with self.subTest(change=change):
                previous_folder = self.session.folder
                self.session.cancel.clear()
                sent = Mock()

                def load(*args,before_dispatch,**kwargs):
                    if change=='folder':
                        self.session.folder={'id':locator_digest('different provider')}
                    else:
                        self.session.cancel.set()
                    before_dispatch()
                    sent()

                with (patch.object(self.loader,'paused_target',return_value={}),
                      patch.object(self.loader,'load_restored',side_effect=load)):
                    with self.assertRaises(error):
                        self.session.load(self.peer,self.track,2,measured_rearm=True)
                self.session.folder=previous_folder
                sent.assert_not_called()

    def search_job(self):
        self.session.update(active=True,phase='playing',startedAt=1,rollingQueue={'status':'ready'})
        self.session.discover_more('next artists')
        job = self.session.catalog_job
        clock = [10]
        job.rolling = True
        job.clock = lambda:clock[0]
        self.enterContext(patch.object(self.session.catalog,'folder',return_value=self.session.folder))
        return job, clock

    def test_temporary_metadata_failure_retries_then_recovers_without_transport(self):
        job, clock = self.search_job()
        failed = CatalogTemporarilyUnavailable('The provider manifest is restarting.')
        with (patch.object(self.session.catalog,'search',side_effect=[failed,None]) as search,
              patch.object(self.session,'send') as send):
            self.session.service_catalog(self.peer,25)
            self.assertEqual(job.retry_at,11)
            self.session.service_catalog(self.peer,25)
            search.assert_called_once()
            clock[0] = 11
            self.session.service_catalog(self.peer,25)
        self.assertEqual(search.call_count,2)
        self.assertFalse(job.done)
        self.assertIsNone(job.retry_at)
        self.assertEqual(job.phase,'settle')
        self.assertEqual(self.session.state['phase'],'playing')
        send.assert_not_called()

    def test_persistent_metadata_failure_has_a_bounded_retry_and_keeps_music(self):
        job, clock = self.search_job()
        with patch.object(self.session.catalog,'search',side_effect=CatalogTemporarilyUnavailable()) as search:
            for when in (10,11,13,17,24,40):
                clock[0] = when
                self.session.service_catalog(self.peer,25)
        self.assertEqual(search.call_count,4)
        self.assertTrue(job.done)
        self.assertEqual(self.session.state['catalogSearch']['status'],'error')
        self.assertEqual(self.session.state['phase'],'playing')

    def test_stop_and_changed_control_revoke_a_pending_catalog_retry(self):
        for change in ('hold','stop'):
            with self.subTest(change=change):
                self.session.catalog_job = None
                self.session.cancel.clear()
                self.session.state['copilot'].update(held=False,command=None)
                job, clock = self.search_job()
                with patch.object(self.session.catalog,'search',side_effect=CatalogTemporarilyUnavailable()) as search:
                    self.session.service_catalog(self.peer,25)
                    if change=='hold':
                        self.session.state['copilot'].update(held=True,command={'id':'new-hold','status':'confirmed'})
                    else:
                        self.session.stop()
                    clock[0] = 11
                    if change=='stop':
                        with self.assertRaises(Cancelled):
                            self.session.service_catalog(self.peer,25)
                    else:
                        self.session.service_catalog(self.peer,25)
                        self.assertTrue(job.done)
                search.assert_called_once()

    def test_generic_bridge_failure_does_not_start_a_catalog_retry(self):
        job, _ = self.search_job()
        with patch.object(self.session.catalog,'search',side_effect=BridgeError('Bridge readback failed')) as search:
            self.session.service_catalog(self.peer,25)
            self.session.service_catalog(self.peer,25)
        search.assert_called_once()
        self.assertTrue(job.done)
        self.assertIsNone(job.retry_at)

    def test_speculative_related_search_yields_on_outage_without_a_retry(self):
        job, clock = self.search_job()
        job.related_prefetch = RelatedArtist('Scoped artist','fixture-id','fixture-source')
        job.authorize = Mock()
        job.deadline = clock[0] + 4
        self.peer.catalog_step_budget = lambda seconds:nullcontext()
        with patch.object(self.session.catalog,'search',side_effect=CatalogTemporarilyUnavailable()) as search:
            self.session.service_catalog(self.peer,25,lookahead_seconds=25)
            self.session.service_catalog(self.peer,25,lookahead_seconds=25)
        search.assert_called_once()
        self.assertTrue(job.done)
        self.assertIsNone(job.retry_at)
        self.assertIn('temporarily unavailable',self.session.state['catalogSearch']['message'])

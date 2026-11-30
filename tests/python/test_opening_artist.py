"""Spoken artist correction can submit only one corroborated native lookup."""

import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hyphy_engine import queue_planning
from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.dj_agent import DJAgent
from hyphy_engine.opening_artist import LOOKUP_SECONDS
from hyphy_engine.vdj_discovery import CatalogSearch
from hyphy_engine.vdj_session import DJSession
from test_dj_agent import decision, settled


class OpeningArtistTests(unittest.TestCase):
    def setUp(self):
        self.folder=locator_digest('active fixture provider folder')
        self.session=DJSession(threading.Lock(),client_factory=Mock(side_effect=AssertionError('No native host')))
        self.addCleanup(self.session.crate.close)
        self.session.start=Mock()
        self.session.discover_more=Mock(side_effect=lambda *args,**kwargs:self.session.update(
            phase='discovering',catalogSearch={'status':'searching'}))
        self.now=10.
        self.suggestion=SimpleNamespace(name='Forrest Frank',artist_id='public fixture identity',
                                        source='musicbrainz',basis='repeated-letter')

    def row(self,label,title,artist,*,provider='fixture-playback',scope=None,track_id=None):
        digest=locator_digest(label)
        return {'id':recording_id('virtualdj',digest),'title':title,'artist':artist,'bpm':120,'camelot':'8A',
                'engine':{'selection_id':digest,'folder_id':scope or self.folder},
                'catalog':{'provider':provider,'track_id':track_id}}

    def agent(self,resolver=None):
        service=DJAgent(self.session,clock=lambda:self.now,evaluator=Mock(return_value=(decision([]),{})),
                        artist_resolver=resolver or Mock(return_value=self.suggestion),artist_clock=lambda:self.now)
        service.enable(True,seconds=60,requests=5)
        return service

    def complete(self,rows,*,nonce=None,scope=None):
        call=self.session.discover_more.call_args
        self.session.folder={'id':scope or self.folder}
        self.session.update(candidates=rows,phase='catalog-ready',catalogSearch={
            'status':'complete','query':call.args[0], 'openingNonce':nonce or call.kwargs.get('opening_nonce'),
            'folder':self.folder,'matched':len(rows),'foundIds':[row['id'] for row in rows],})

    def speak(self,agent,text='Play Forest Frank'):
        agent.message(text,source='voice',message_id='talk-misheard-name',approved=True)

    def test_actual_transcript_gets_one_corroborated_second_search(self):
        agent=self.agent()
        self.speak(agent)
        self.assertEqual(self.session.discover_more.call_args.args,('forest frank',))
        agent.opening_artist.future.result(1)
        self.now+=2.95
        self.complete([])
        agent.tick(force=True)
        self.assertEqual(self.session.discover_more.call_args.args,('Forrest Frank',))
        self.assertEqual(self.session.discover_more.call_args.kwargs['required_folder'],self.folder)
        self.assertEqual(self.session.discover_more.call_count,2)
        early=[self.row('cover','LEMONADE','Other Artist'),self.row('out','LEMONADE','Forrest Frank',scope=locator_digest('other')),
               self.row('same-source','LEMONADE','Forrest Frank',provider='musicbrainz')]
        expected=[self.row('a','LEMONADE','Forrest Frank'),self.row('b','Up!','Forrest Frank')]
        self.now+=1.92
        self.complete([*early,*expected])
        agent.tick(force=True)
        self.assertEqual([row['id'] for row in self.session.snapshot()['order']],[row['id'] for row in expected])
        self.session.start.assert_called_once_with(initialize_mixer=True,immediate=True,rolling_queue=True)
        agent.evaluator.assert_not_called()
        self.assertEqual(agent.state['messages'][0]['text'],'Play Forest Frank')
        self.assertEqual(self.session.state['agentDirection'],'Play Forrest Frank')
        self.assertAlmostEqual(self.now-10,4.87)

    def test_clean_exact_literal_native_pair_precedes_a_public_suggestion(self):
        agent=self.agent()
        self.speak(agent)
        agent.opening_artist.future.result(1)
        rows=[self.row('one','Exact One','Forest Frank'),self.row('two','Exact Two','Forest Frank')]
        self.complete(rows)
        agent.tick(force=True)
        self.assertEqual([row['id'] for row in self.session.snapshot()['order']],[row['id'] for row in rows])
        self.assertEqual(self.session.discover_more.call_count,1)
        self.assertNotIn('openingArtistCorrection',agent.playback_request)
        agent.evaluator.assert_not_called()

    def test_existing_exact_artist_is_not_replaced_when_second_track_is_missing(self):
        agent=self.agent()
        self.speak(agent)
        agent.opening_artist.future.result(1)
        self.complete([self.row('one','Exact One','Forest Frank')])
        agent.tick(force=True)
        settled(agent)
        self.assertEqual(self.session.discover_more.call_count,1)
        self.assertNotIn('openingArtistCorrection',agent.playback_request)
        self.session.start.assert_not_called()

    def test_qualified_correction_preserves_exact_song_and_a_distinct_successor(self):
        agent=self.agent()
        self.speak(agent,'Play Lemonade by Forest Frank')
        agent.opening_artist.future.result(1)
        self.complete([])
        agent.tick(force=True)
        expected=[self.row('a','LEMONADE','Forrest Frank'),self.row('b','Up!','Forrest Frank')]
        self.complete([self.row('cover','LEMONADE','Other Artist'),self.row('remix','LEMONADE','Forrest Frank'),*expected[1:]])
        agent.tick(force=True)
        self.assertEqual([row['title'] for row in self.session.snapshot()['order']],['LEMONADE','Up!'])
        self.assertEqual(self.session.snapshot()['order'][0]['artist'],'Forrest Frank')
        agent.evaluator.assert_not_called()

    def test_missing_or_ambiguous_public_identity_stays_with_original_query(self):
        agent=self.agent(Mock(return_value=None))
        self.speak(agent)
        agent.opening_artist.future.result(1)
        self.complete([])
        agent.tick(force=True)
        settled(agent)
        self.assertEqual(self.session.discover_more.call_count,1)
        self.assertNotIn('openingArtistCorrection',agent.playback_request)
        self.session.start.assert_not_called()

    def test_missing_exact_credit_cannot_apply_correction(self):
        agent=self.agent()
        self.speak(agent)
        agent.opening_artist.future.result(1)
        self.complete([])
        agent.tick(force=True)
        self.complete([self.row('similar','LEMONADE','Forrest H Frank'),self.row('other','2','Other Artist')])
        agent.tick(force=True)
        self.assertEqual(agent.playback_request['status'],'failed')
        self.session.start.assert_not_called()
        agent.evaluator.assert_not_called()

    def test_replaced_native_search_cannot_apply_correction(self):
        agent=self.agent()
        self.speak(agent)
        agent.opening_artist.future.result(1)
        self.complete([])
        agent.tick(force=True)
        self.complete([self.row('a','LEMONADE','Forrest Frank'),self.row('b','Up!','Forrest Frank')],nonce='different')
        agent.tick(force=True)
        self.assertIn('was replaced',agent.playback_request['message'])
        self.session.start.assert_not_called()
        agent.evaluator.assert_not_called()

    def test_stop_prevents_late_lookup_from_dispatching(self):
        release=threading.Event()
        self.addCleanup(release.set)
        agent=self.agent(lambda name:(release.wait(1),self.suggestion)[1])
        self.speak(agent)
        self.session.stop=Mock(side_effect=lambda **_:self.session.update(phase='stopped'))
        agent.message('Stop',source='voice',message_id='stop',approved=True)
        self.now+=LOOKUP_SECONDS+.1
        release.set()
        agent.opening_artist.future.result(1)
        self.complete([])
        agent.tick(force=True)
        self.assertEqual(self.session.discover_more.call_count,1)
        self.session.start.assert_not_called()

    def test_public_lookup_deadline_does_not_delay_native_search_or_adopt_late_result(self):
        release=threading.Event()
        self.addCleanup(release.set)
        agent=self.agent(lambda name:(release.wait(1),self.suggestion)[1])
        self.speak(agent)
        self.session.discover_more.assert_called_once()
        self.complete([])
        agent.tick(force=True)
        self.assertEqual(agent.state['status'],'searching')
        self.now+=LOOKUP_SECONDS+.01
        agent.tick(force=True)
        settled(agent)
        release.set()
        agent.opening_artist.future.result(1)
        agent.tick(force=True)
        self.assertEqual(self.session.discover_more.call_count,1)
        self.session.start.assert_not_called()

    def test_native_catalog_rejects_changed_folder_before_a_corrected_command(self):
        self.session.catalog=Mock()
        self.session.catalog.folder.return_value={'id':locator_digest('other folder')}
        search=CatalogSearch(self.session,['Forrest Frank'],'','',40,300,authorize=Mock(),
                             opening_nonce='fixture',required_folder=self.folder)
        with self.assertRaisesRegex(BridgeError,'catalog source changed'):
            search.step(Mock())
        self.session.catalog.search.assert_not_called()

    def test_native_row_read_loses_publication_if_control_changes(self):
        agent=self.agent()
        self.speak(agent)
        agent.opening_artist.future.result(1)
        self.complete([])
        agent.tick(force=True)
        call=self.session.discover_more.call_args
        self.session.catalog=Mock()
        self.session.catalog.folder.return_value={'id':self.folder}
        row=self.row('a','LEMONADE','Forrest Frank')
        self.session.catalog.selected.return_value={'id':row['id'],'artist':row['artist'],'metadata':row}
        search=CatalogSearch(self.session,[call.args[0]],'', '',40,300,**call.kwargs)
        search.phase='read'
        search.publish('searching','Looking through the exact catalog.')
        def revoke(_):
            self.session.state['copilot']['selectionEpoch']+=1
            return False
        with patch.object(self.session.availability,'blocked',side_effect=revoke):
            with self.assertRaisesRegex(BridgeError,'no longer owns'):
                search.step(Mock())
        self.assertEqual(search.seen,set())
        snapshot=self.session.snapshot()
        self.assertEqual(snapshot['catalogSearch']['foundIds'],[])
        self.assertEqual(snapshot['candidates'],[])
        self.assertIsNone(self.session.crate.get(row['id']))
        self.session.catalog.advance.assert_not_called()

    def test_stop_after_corrected_selection_prevents_plan_and_start(self):
        agent=self.agent()
        self.speak(agent)
        agent.opening_artist.future.result(1)
        self.complete([])
        agent.tick(force=True)
        self.complete([self.row('a','LEMONADE','Forrest Frank'),self.row('b','Up!','Forrest Frank')])
        choose=queue_planning.quick_opening
        self.session._launch=Mock(side_effect=lambda *args,**kwargs:self.session.update(phase='stopped'))
        def choose_then_stop(*args,**kwargs):
            result=choose(*args,**kwargs)
            self.assertEqual(len(result),2)
            self.session.stop()
            return result
        with patch.object(queue_planning,'quick_opening',side_effect=choose_then_stop):
            agent.tick(force=True)
        self.assertEqual(self.session.snapshot()['order'],[])
        self.assertEqual(self.session.snapshot()['phase'],'stopped')
        self.assertTrue(self.session.cancel.is_set())
        self.assertEqual(agent.playback_request['status'],'failed')
        self.session.start.assert_not_called()

    def apple_suggestion(self, links):
        return SimpleNamespace(name='Forrest Frank',artist_id='public fixture identity',source='itunes-store',
                               basis='recording-backed-repeat',recording_leads=links)

    def test_same_company_backup_requires_a_linked_exact_opener_and_provider(self):
        links=tuple((('itunes-store',identifier),f'https://music.apple.com/us/song/{identifier}')
                    for identifier in ('123','234'))
        agent=self.agent(Mock(return_value=self.apple_suggestion(links)))
        self.speak(agent)
        agent.opening_artist.future.result(1)
        self.complete([])
        agent.tick(force=True)
        witnessed=self.row('exact','LEMONADE','Forrest Frank',provider='apple-music',track_id='123')
        succession=self.row('unlinked','Up!','Forrest Frank',provider='apple-music',track_id='345')
        wrong=self.row('wrong','LEMONADE','Forrest Frank',provider='beatport',track_id='123')
        self.complete([wrong,succession,witnessed])
        agent.tick(force=True)
        order=self.session.snapshot()['order']
        self.assertEqual([row['id'] for row in order],[witnessed['id'],succession['id']])
        self.session.start.assert_called_once()
        agent.evaluator.assert_not_called()

    def test_weak_backup_witnesses_cannot_change_the_literal_search(self):
        links=((('itunes-store','123'),'https://music.apple.com/us/song/123'),
               (('itunes-store','234'),'https://unrelated.invalid/us/song/234'))
        agent=self.agent(Mock(return_value=self.apple_suggestion(links)))
        self.speak(agent)
        agent.opening_artist.future.result(1)
        self.complete([])
        agent.tick(force=True)
        settled(agent)
        self.session.discover_more.assert_called_once()
        self.session.start.assert_not_called()

    def test_canonical_native_result_outside_search_window_cannot_start(self):
        agent=self.agent()
        self.speak(agent)
        agent.opening_artist.future.result(1)
        self.complete([])
        agent.tick(force=True)
        self.now=agent.playback_request['openingArtistCorrection']['expiresAt']+1
        self.complete([self.row('a','LEMONADE','Forrest Frank'),self.row('b','Up!','Forrest Frank')])
        agent.tick(force=True)
        self.assertEqual(agent.playback_request['status'],'failed')
        self.session.start.assert_not_called()
        agent.evaluator.assert_not_called()

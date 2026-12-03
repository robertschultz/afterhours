"""Operator intent to verified start, with fake providers and no native audio."""
import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hyphy_engine.dj_agent import DJAgent, planning_request
from hyphy_engine.playback_requests import (
    explicit_talk_limit, fresh_voice_request, intent, matches_opening_selector, named_query,
    open_choice, opening_selector, requested_decade, talk_scope,
)
from test_agent_scenarios import ScenarioSession
from test_dj_agent import Session, decision, settled


WEIGHTED_OPENING = (
    'Play two hours. For the opening twelve tracks, choose about two disco tracks for every one boogie track, '
    'then bridge through six disco house or funky house picks into soulful house.'
)
SHORT_OPENING = 'Play a set. Start with twelve disco tracks, then move into soulful house.'
RESTRICTED_OPENINGS = (
    'Play a set capped at sixty minutes. Start with twelve disco tracks, then move into soulful house.',
    'Play a 20-track set. Start with twelve disco tracks, then move into soulful house.',
    SHORT_OPENING + ' End after an hour.',
    SHORT_OPENING[:-1] + ' if I ask.',
    'Play a set. Start with twelve disco tracks. Do not continue until I ask. Then move into soulful house.',
    'Play a set. Start with twelve disco tracks, then move into a short break.',
    'Play a set. Start with twelve disco tracks, then move into Winter Hymn.',
    'Play a set. Start with twelve disco tracks, then play House of the Rising Sun.',
    'Play a set. Start with twelve disco tracks, then move into soulful house, when available.',
    'Play a set. Start with twelve disco tracks with a hard limit of two tracks in the set, then move into soulful house.',
    'Play a set. Start with twelve disco tracks, make the whole run six tracks, then move into soulful house.',
    SHORT_OPENING + ' The entire set must fit in sixty minutes.',
    SHORT_OPENING + ' Cut the music after sixty minutes.',
    SHORT_OPENING[:-1] + ' provided I give the signal.',
    SHORT_OPENING[:-1] + ' on the condition that I ask.',
    'Play a set. Start with twelve disco tracks. Lower the volume. Then move into soulful house.',
    'Play a set. Start with twelve disco tracks. Then move into soulful house. Record the set.',
    WEIGHTED_OPENING.replace('one boogie track,', 'one boogie track and three funk tracks,'),
    SHORT_OPENING.replace('twelve', '0'),
    SHORT_OPENING.replace('twelve', 'zero'),
    SHORT_OPENING.replace('twelve', 'fifty'),
    SHORT_OPENING.replace('twelve', 'thirty-three'),
    WEIGHTED_OPENING.replace('six disco house', '33 disco house'),
    WEIGHTED_OPENING.replace('two disco tracks for every one', 'zero disco tracks for every one'),
    WEIGHTED_OPENING.replace('every one boogie', 'every 33 boogie'),
    WEIGHTED_OPENING.replace('one boogie track', 'one disco track'),
    'Play two hours.',
    'Start playing twenty-five minutes.',
)


class PlaybackSession(ScenarioSession):
    def start(self,initialize_mixer=False,immediate=False,rolling_queue=False,*,startup_id=None):
        assert immediate is True
        assert initialize_mixer is True
        self.calls.append(('start',))
        if startup_id:
            ids=[track['id'] for track in self.state['order']]
            self.update(startedAt=1234.0,startup={'id':startup_id,'status':'analyzing','requestedIds':ids,
                                                'openingId':ids[0],'playingAt':1234.0})
        self.update(active=True,phase='playing',index=0,message='Playing House A',
                    telemetry={'decks':[{'playing':True,'id':self.state['order'][0]['id']}]})
    def stop(self,pause=True):
        self.calls.append(('stop',));self.update(active=False,phase='stopped',telemetry={'decks':[]})


class PlaybackRequestTests(unittest.TestCase):
    def test_fresh_spoken_set_admission_handles_conversational_lead_ins(self):
        paused = {'active':False,'phase':'stopped'}
        request = 'Hey, can you play a funky house set for me'
        self.assertEqual(intent(request),'select-and-start')
        self.assertTrue(fresh_voice_request(request,paused))
        self.assertTrue(fresh_voice_request(request.replace(',',''),paused))
        self.assertEqual(opening_selector(request),{'kind':'genre','value':'funky house'})
        self.assertFalse(fresh_voice_request(request,{'active':True,'phase':'playing'}))
        self.assertEqual(intent('Actually, can you start another set?'),'fresh-start')
        self.assertEqual(intent('Hey, Dot, can you stop?'),'stop')
        self.assertFalse(fresh_voice_request('Hey, can you play a funky house set later?',paused))

    def test_simple_decade_requests_preserve_exact_dates_and_scope(self):
        for text, expected_year, expected_genre in (
            ('Play 90s music', 1990, None),
            ('Can you go play a 90s dance music set', 1990, 'dance'),
            ('Play a house music set from the nineties', 1990, 'house'),
            ('Hey Dot, play ‘90s dance music, please', 1990, 'dance'),
            ('Start playing 1990s house music now', 1990, 'house'),
            ('Put on dance music from the nineties', 1990, 'dance'),
            ('Play the nineteen eighties', 1980, None),
            ('Play 2000s electronic tracks', 2000, 'electronic'),
        ):
            with self.subTest(text=text):
                self.assertEqual(requested_decade(text), expected_year)
                self.assertEqual(talk_scope(text), 'ongoing')
                self.assertEqual(intent(text), 'select-and-start')
                self.assertIsNone(named_query(text))
                self.assertTrue(fresh_voice_request(text, {'active':False}))
                self.assertEqual(opening_selector(text), {
                    'kind':'era', 'startYear':expected_year, 'genre':expected_genre,
                })

    def test_simple_decade_does_not_claim_a_literal_title_or_complex_direction(self):
        catalog = [{'title':'90s Music', 'artist':'Fixture', 'year':2026}]
        self.assertEqual(talk_scope('Play 90s music', catalog), 'finite')
        self.assertEqual(named_query('Play 90s music', catalog), '90s music')
        self.assertIsNone(requested_decade('Play 90s music', catalog))
        self.assertIsNone(opening_selector('Play 90s music', catalog))
        self.assertIsNone(opening_selector('Play a 90s dance music set', [
            {'title': 'A 90s Dance Music Set', 'artist': 'Fixture'},
        ]))
        for text in (
            'Play "90s Music"', 'Play 90s music by Fixture', 'Play 90s Alternative Set',
            'Play 90s for an hour', 'Play 60 minutes of 90s music', 'Play three 90s songs',
            'Play 90s music until midnight', 'Play 90s music then house',
            'Play 90s dance; music', 'Play 90s dance. Music',
        ):
            with self.subTest(text=text):
                self.assertIsNone(requested_decade(text))
                self.assertIsNone(opening_selector(text))

    def test_simple_opening_accepts_only_matching_catalog_metadata(self):
        early_dance = {'title':'Original', 'artist':'Daft Punk & Guest', 'year':1990, 'genre':'Dance'}
        late_dance = dict(early_dance, year=1999)
        era = opening_selector('Play 1990s dance music')
        self.assertTrue(matches_opening_selector(early_dance, era))
        self.assertTrue(matches_opening_selector(late_dance, era))
        for year in (None, True, '1995', 1995.0, 1989, 2000, 2019, 2026):
            with self.subTest(year=year):
                self.assertFalse(matches_opening_selector(dict(early_dance, year=year), era))
        self.assertFalse(matches_opening_selector(dict(early_dance, provenance={'year':{'estimated':True}}), era))
        self.assertFalse(matches_opening_selector(dict(early_dance, provenance={'year':'unknown'}), era))
        self.assertFalse(matches_opening_selector(dict(early_dance, genre='House'), era))
        artist = opening_selector('Play some music by Daft Punk', [early_dance])
        self.assertEqual(artist, {'kind':'artist', 'value':'daft punk'})
        self.assertTrue(matches_opening_selector(early_dance, artist))
        self.assertFalse(matches_opening_selector(dict(early_dance, artist='Daft Punk Tribute'), artist))
        above = dict(early_dance, artist='Above & Beyond')
        joint_credit = opening_selector('Play Above & Beyond', [above])
        self.assertTrue(matches_opening_selector(above, joint_credit))
        self.assertFalse(matches_opening_selector(dict(above, artist='Above'), joint_credit))
        self.assertIsNone(opening_selector('Play Daft Punk'))
        self.assertIsNone(opening_selector('Play Original by Daft Punk', [early_dance]))
        self.assertEqual(opening_selector('Play some dance music'), {'kind':'genre', 'value':'dance'})
        self.assertIsNone(opening_selector('Play House', [{'title':'House', 'artist':'Fixture'}]))
        self.assertIsNone(opening_selector('Play House', [{'title':'Original', 'artist':'House'}]))
        self.assertIsNone(opening_selector(SHORT_OPENING))

    def test_spoken_limits_require_operator_words_or_exact_catalog_evidence(self):
        catalog = [
            {'title':'Get Lucky','artist':'Daft Punk','genre':'Disco'},
            {'title':'Digital Love','artist':'Daft Punk','genre':'House'},
            {'title':'House','artist':'Other Artist','genre':'Pop'},
            {'title':'Happy at Last','artist':'Forrest Frank','genre':'Christian Contemporary'},
        ]
        for text in ('Play Get Lucky', 'Play Digital Love by Daft Punk', 'Play me Get Lucky'):
            with self.subTest(text=text):
                self.assertEqual(talk_scope(text,catalog),'finite')
        for text in ('Play only Get Lucky and Digital Love',
                     'Play three tracks', 'Play two more songs', 'Play three Daft Punk songs',
                     'Start a 30-minute set', 'Play disco for half an hour', 'Play disco until midnight',
                     'Play disco and keep going for an hour', "Play disco, don't exceed 20 minutes",
                     'Only play Daft Punk', 'Play Daft Punk only', 'I only want to hear Daft Punk', 'Play the Discovery album',
                     'Play three tracks then keep going', 'Play some house and then stop'):
            with self.subTest(text=text):
                self.assertTrue(explicit_talk_limit(text))
                self.assertIsNone(talk_scope(text,catalog))
        for text in ('Play Forrest Frank', 'Start a set based on disco', 'Play some music by Daft Punk'):
            with self.subTest(text=text):
                self.assertEqual(talk_scope(text,catalog),'ongoing')
        self.assertIsNone(talk_scope('Play Forest Fran—',catalog))
        catalog.append({'title':'More to Come','artist':'Forrest Frank','genre':'Christian Contemporary'})
        self.assertEqual(talk_scope('Play Forest Fran—',catalog,selected=catalog),'ongoing')
        alternate={'title':'Another Recording','artist':'Forrest Franklin'}
        self.assertIsNone(talk_scope('Play Forest Fran—',[*catalog,alternate],selected=catalog))
        self.assertIsNone(talk_scope('Play House',catalog))  # Exact title and genre collide.
        self.assertIsNone(talk_scope('Play some house and then stop',catalog))
        self.assertIsNone(talk_scope('Play Unknown Track',catalog))
        self.assertFalse(explicit_talk_limit('Play disco for 40 seconds per track'))
        self.assertTrue(explicit_talk_limit('Just a few',clarification=True))
        self.assertFalse(explicit_talk_limit('Just a few'))

    def test_spoken_opening_counts_require_a_specific_musical_continuation(self):
        openings = (
            WEIGHTED_OPENING,
            SHORT_OPENING,
            SHORT_OPENING.replace('twelve', 'thirty two'),
            SHORT_OPENING.replace('twelve', '32'),
            'Play a two-hour set. Open with twelve picks split between disco and boogie, '
            'then use six disco house or funky house picks to bridge into soulful house.',
            'Start with 12 disco and boogie tracks, then move into soulful house.',
            'Play a set. Use the first 12 recordings for disco and boogie. After that, continue with soulful house.',
            'Play. Kick off with twelve disco tracks, then bridge through six funky house tracks into soulful house.',
            'Play a set. Open with twelve disco picks, followed by soulful house.',
            'Play a set. Start with twelve disco tracks, then play six funky house tracks before moving into soulful house.',
            'Play twenty minutes. Split the opening twelve picks between disco and boogie when available, '
            'then bridge through six disco house or funky house picks into soulful house.',
        )
        for text in openings:
            with self.subTest(text=text):
                self.assertFalse(explicit_talk_limit(text))
                self.assertEqual(talk_scope(text), 'ongoing')

        restricted = (
            'Play twelve disco tracks, then move into soulful house.',
            'Play a set. For the first twelve tracks, choose disco.',
            'Open with twelve disco tracks, then keep going.',
            'Start with twelve disco tracks, then move into something else.',
            'Play for two hours. Start with twelve disco tracks, then move into soulful house.',
            'Play a set of twelve tracks. Start with three disco tracks, then move into soulful house.',
            'Play the first twelve tracks from Discovery, then move into soulful house.',
            'Play a set. Start with twelve disco tracks, then move into soulful house and stop.',
            'Play a set. Start with twelve disco tracks, then move into soulful house. Stop after that.',
            'Play a set. Open with twelve disco tracks, then move into soulful house for five tracks.',
            'Play a set. Open with twelve tracks, then move into soulful house. Twelve tracks total.',
            'Play a set. Open with twelve disco tracks. Play five songs. Then move into soulful house.',
            'Play a set. Open with twelve disco tracks, then play only Daft Punk.',
            'Play a set. Open with twelve disco tracks, then play Get Lucky by Daft Punk.',
            'Play a set. Use exactly twelve tracks for the opening, then move into soulful house.',
            *RESTRICTED_OPENINGS,
        )
        for text in restricted:
            with self.subTest(text=text):
                self.assertTrue(explicit_talk_limit(text))
                self.assertIsNone(talk_scope(text))
        known = [{'title':'Digital Love','artist':'Daft Punk','genre':'French House'}]
        self.assertTrue(explicit_talk_limit('Play a set. Open with 12 disco tracks, then move into Digital Love.', known))
        self.assertFalse(explicit_talk_limit('Play a set. Open with 12 disco tracks, followed by French House.', known))
        niche = [{'title':'After Dark','artist':'Fixture','genre':'Broken Beat'}]
        niche_opening = 'Play a set. Open with 12 disco tracks, followed by Broken Beat.'
        self.assertFalse(explicit_talk_limit(niche_opening, niche))
        self.assertFalse(explicit_talk_limit(niche_opening))
        self.assertTrue(explicit_talk_limit(niche_opening, niche + [{'title':'Broken Beat','genre':'House'}]))
        literal_duration = [{'title':'Two Hours','artist':'Fixture','genre':'Disco'}]
        self.assertFalse(explicit_talk_limit('Play Two Hours', literal_duration))
        self.assertEqual(talk_scope('Play Two Hours', literal_duration), 'finite')
        self.assertIsNone(intent('Two hours'))
        self.assertEqual(intent('Stop the set'), 'stop')

    def test_scoped_opening_reaches_the_planner_with_the_original_talk_request(self):
        for text in (WEIGHTED_OPENING, SHORT_OPENING):
            with self.subTest(text=text):
                self.assert_opening_planner_packet(text)

    def assert_opening_planner_packet(self, text):
        session = Session()
        session.update(order=[], phase='idle')
        search = {'query':'disco; boogie','artist':'','genre':'','bpmMin':100,'bpmMax':130}
        trajectory = {'requestId':'weighted-opening','phases':[
            {'genres':['Disco','Boogie'],'minEntries':12,'basis':'requested'},
            {'genres':['Disco House','Funky House'],'minEntries':6,'basis':'requested'},
            {'genres':['Soulful House'],'minEntries':0,'basis':'requested'},
        ]}
        reply = {**decision(search=search), 'genreTrajectory':trajectory,
                 'sessionScope':{'mode':'ongoing','message':'A continuing set.'},
                 'playbackAction':{'requestId':'weighted-opening','action':'start-now'}}
        evaluator = Mock(return_value=(reply,{}))
        agent = DJAgent(session,evaluator=evaluator)
        agent.enable(True)
        agent.message(text, source='voice', message_id='weighted-opening', approved=True)
        settled(agent)

        evaluator.assert_called_once()
        packet = evaluator.call_args.args[0]
        self.assertEqual(packet['operatorRequest']['text'], text)
        self.assertEqual(packet['genreTrajectoryPolicy'], {'requestId':'weighted-opening'})
        self.assertEqual(agent.playback_request['scope'], 'ongoing')
        self.assertEqual(agent.playback_request['genreTrajectory']['phases'][0]['minEntries'], 12)
        self.assertEqual(session.calls, [('discover',('disco; boogie','','',100,130))])

    def test_restricted_opening_does_not_offer_planner_start_or_search(self):
        for text in RESTRICTED_OPENINGS:
            with self.subTest(text=text):
                session = Session()
                session.update(order=[], phase='idle')
                evaluator = Mock()
                agent = DJAgent(session,evaluator=evaluator)
                agent.enable(True)
                agent.message(text, source='voice', message_id='restricted-opening', approved=True)
                settled(agent)
                evaluator.assert_not_called()
                self.assertEqual(session.calls, [])
                self.assertEqual(agent.playback_request['status'], 'failed')

    def test_catalog_labels_cannot_set_the_counted_genre_vocabulary(self):
        for text, tag in (
            (SHORT_OPENING[:-1] + ' if I ask.', 'Soulful House If I Ask'),
            (SHORT_OPENING.replace('soulful house', 'do not continue'), 'Do Not Continue'),
            (SHORT_OPENING.replace('disco', 'house until I ask'), 'House Until I Ask'),
            (SHORT_OPENING[:-1] + ' provided I ask.', SHORT_OPENING[5:-1] + ' provided I ask'),
            (SHORT_OPENING.replace('soulful house', 'house after my cue'), 'House After My Cue'),
            (SHORT_OPENING.replace('soulful house', 'house before I ask'), 'House Before I Ask'),
            (SHORT_OPENING.replace('soulful house', 'house on my signal'), 'House On My Signal'),
            (SHORT_OPENING.replace('soulful house', 'house tomorrow'), 'House Tomorrow'),
            (SHORT_OPENING.replace('soulful house', 'house at seven'), 'House At Seven'),
            (SHORT_OPENING.replace('soulful house', 'next week'), 'Next Week'),
            (SHORT_OPENING.replace('soulful house', 'house in ten minutes'), 'House In Ten Minutes'),
            (SHORT_OPENING.replace('soulful house', 'house once you nod'), 'House Once You Nod'),
            (SHORT_OPENING.replace('disco', 'house at seven'), 'House At Seven'),
            (WEIGHTED_OPENING.replace('disco house or funky house', 'next week'), 'Next Week'),
        ):
            with self.subTest(text=text, tag=tag):
                session = Session()
                session.update(order=[], phase='idle')
                session.state['candidates'][0]['genre'] = tag
                evaluator = Mock()
                agent = DJAgent(session,evaluator=evaluator)
                agent.enable(True)
                agent.message(text, source='voice', message_id='invalid-genre', approved=True)
                settled(agent)
                evaluator.assert_not_called()
                self.assertEqual(session.calls, [])
                self.assertEqual(agent.playback_request['status'], 'failed')

        self.assertEqual(talk_scope(SHORT_OPENING.replace('soulful house', 'No Wave')), 'ongoing')
        catalog = [{'title':'Late Hours','genre':'After Hours Jazz'}]
        self.assertEqual(talk_scope('Play After Hours Jazz', catalog), 'ongoing')
        self.assertTrue(explicit_talk_limit(SHORT_OPENING.replace('soulful house', 'After Hours Jazz'), catalog))

    def test_literal_catalog_names_do_not_trigger_spoken_constraint_inference(self):
        catalog=[{'title':'Just Fine','artist':'Nothing But Thieves','genre':'Rock'},
                 {'title':'You Only','artist':'Fixture','genre':'Rock'}]
        self.assertEqual(talk_scope('Play Nothing But Thieves',catalog),'ongoing')
        self.assertEqual(talk_scope('Play Just Fine',catalog),'finite')
        self.assertFalse(explicit_talk_limit('Play You Only',catalog))
        for text in ('Play Nothing But Thieves','Play Just Fine'):
            self.assertFalse(explicit_talk_limit(text,catalog))
            self.assertFalse(explicit_talk_limit(text))

    def test_fresh_spoken_start_after_takeover_keeps_an_actionable_manual_mode_receipt(self):
        session, agent, evaluator = self.make()
        session.update(phase='stopped', copilot={'mode':'off'}, telemetry={'decks':[]}, setPins=['c'])
        original=session.snapshot()
        agent.enable(True, seconds=90, requests=4)
        with patch.object(session,'new_set',wraps=session.new_set) as clear:
            state = agent.message('Play Dom Dolla', source='voice', message_id='fresh-after-takeover',
                                  approved=True, approve_preparation=True)
            duplicates = agent.message('Play Dom Dolla', source='voice', message_id='fresh-after-takeover',
                                       approved=True, approve_preparation=True)
            clear.assert_not_called()
        request = state['playbackRequest']
        self.assertEqual((request['id'], request['status']), ('fresh-after-takeover','failed'))
        self.assertEqual(request['message'], 'A curated opening is unavailable. The booth is still in manual mode.')
        self.assertEqual(duplicates['messages'], state['messages'])
        agent.tick(force=True)
        self.assertEqual(agent.snapshot()['playbackRequest'], request)
        after=session.snapshot()
        for key in ('id','order','telemetry','phase','copilot','setPins'):
            self.assertEqual(after[key], original[key])
        self.assertEqual(session.calls, [])
        evaluator.assert_not_called()

    def test_casual_start_uses_existing_queue_without_model_work(self):
        for text in ('go play some music', 'Can you go play some music?', 'go ahead and start the music'):
            with self.subTest(text=text):
                self.assertEqual(intent(text), 'start')
                s,a,e=self.make(True)
                a.message(text, message_id='casual-start')
                self.drain(a)
                self.assertEqual(s.calls.count(('start',)),1)
                self.assertEqual(a.playback_request['status'],'playing')
                e.assert_not_called()
                self.assertIsNone(a.snapshot()['curation'])

    def test_casual_prefix_preserves_named_music_and_deferred_intent(self):
        self.assertEqual(intent('go play Daft Punk'), 'select-and-start')
        for text in ('go play some music later', 'go play some music if the room is ready',
                     'go play some music in two hours', 'please do not go play some music'):
            self.assertIsNone(intent(text), text)

    def test_unspecified_talk_choices_use_approved_semantic_start(self):
        for text in ('Surprise me.', 'Can you play something else?', 'You pick the music.'):
            with self.subTest(text=text):
                session, agent, evaluator = self.make()
                original = session.snapshot()
                agent.enable(True,seconds=120,requests=6)
                proposal = self.model_start('choose-for-me',['c','d'])
                if text.startswith('Surprise'):
                    proposal.pop('sessionScope')
                evaluator.return_value=(proposal,{})
                with patch.object(session,'new_set',wraps=session.new_set) as clear, \
                     patch.object(session,'start',wraps=session.start) as start:
                    agent.message(text,source='voice',message_id='choose-for-me',approved=True)
                    self.drain(agent)
                    clear.assert_not_called()
                    self.assertTrue(start.call_args.kwargs['rolling_queue'])
                request=agent.snapshot()['playbackRequest']
                self.assertEqual((request['id'],request['status'],request['orderIds']),
                                 ('choose-for-me','playing',['c','d']))
                self.assertEqual(session.snapshot()['id'],original['id'])
                self.assertEqual(session.calls,[('start',)])
                packet=evaluator.call_args.args[0]
                self.assertTrue(packet['canRequestStart'])
                self.assertEqual(packet['operatorRequest']['text'],text)
                instructions=json.loads(planning_request(packet)[0])['instructions']
                self.assertIn('Choose fitting music. Use concrete catalog terms.',instructions)
                unrelated={**packet,'reason':'refill upcoming queue'}
                self.assertNotIn('Choose fitting music. Use concrete catalog terms.',
                                 json.loads(planning_request(unrelated)[0])['instructions'])
                self.assertTrue(open_choice(text))
                self.assertIsNone(named_query(text))
        self.assertEqual(named_query('Play Something Else by a Named Artist'),'something else by a named artist')
        self.assertEqual(named_query('Play "Something Else"'),'"something else"')
        self.assertFalse(open_choice('Surprise me when I get back.'))

    def test_model_cannot_send_generic_voice_text_to_the_catalog(self):
        session, agent, evaluator = self.make(True)
        original = session.snapshot()
        agent.enable(True,seconds=120,requests=6)
        proposal=self.model_start('generic-search')
        proposal.update(trackIds=[],search={'query':'something else','artist':'','genre':'','bpmMin':40,'bpmMax':300})
        evaluator.return_value=(proposal,{})
        agent.message('Can you play something else?',source='voice',message_id='generic-search',approved=True)
        settled(agent)
        request=agent.snapshot()['playbackRequest']
        self.assertEqual((request['id'],request['status']),('generic-search','failed'))
        self.assertIn('concrete catalog search',request['message'])
        self.assertEqual(session.snapshot()['order'],original['order'])
        self.assertEqual(session.calls,[])

    def test_open_ended_talk_steers_the_playing_set_without_starting_or_resetting(self):
        for text in ('Surprise me','Start a fresh set'):
            with self.subTest(text=text):
                session, agent, evaluator = self.make(True)
                session.update(active=True,phase='playing',index=0,telemetry={'decks':[{'id':'a','playing':True}]})
                agent.enable(True,seconds=120,requests=6)
                agent.state['direction']='Previous strict disco set.'
                agent.state['messages']=[{'id':'previous','role':'user','source':'voice','text':'Only disco.','at':agent.clock()}]
                agent.audience_request('old request','a'*32)
                evaluator.return_value=(decision(['a','b','d']),{})
                agent.message(text,source='voice',message_id='steer-next',approved=True)
                settled(agent)
                packet=evaluator.call_args.args[0]
                self.assertNotIn('canRequestStart',packet)
                self.assertEqual([row['id'] for row in session.snapshot()['order']],['a','b','c'])
                self.assertEqual([row['id'] for row in session.snapshot()['queuedUpdate']['tracks']],['a','b','d'])
                self.assertIsNone(agent.snapshot()['playbackRequest'])
                self.assertEqual(session.calls,[])
                if text=='Start a fresh set':
                    self.assertEqual(packet['queueMode'],'replace')
                    self.assertEqual(packet['direction'],'')
                    self.assertEqual([m['id'] for m in packet['messages']],['steer-next'])
                    self.assertEqual(packet['audienceRequests'],[])
                    self.assertEqual(packet['pastSets'],[])
                    self.assertEqual(agent.audience_requests,[])
                else:
                    self.assertEqual(packet['queueMode'],'steer')
                    self.assertEqual(packet['direction'],'Previous strict disco set.')
                    self.assertEqual(packet['audienceRequests'][0]['text'],'old request')

    def test_pending_fresh_cleanup_gets_a_single_scoped_blocked_talk_receipt(self):
        for text in ('Can you play something else?', 'Surprise me', 'Play Daft Punk'):
            with self.subTest(text=text):
                session, agent, evaluator = self.make(True)
                session.update(phase='stopped',resumeBlocked=True,cleanupPending={'analysis':[
                    {'deck':3,'identityChanged':True,'error':'Private native path'},
                    {'deck':4,'identityChanged':True,'error':'Private native path'}]})
                original=session.snapshot()
                agent.enable(True,seconds=120,requests=6)
                with patch.object(session,'prepare_fresh_set',wraps=session.prepare_fresh_set) as cleanup:
                    state=agent.message(text,source='voice',message_id='blocked-voice',approved=True)
                    duplicate=agent.message(text,source='voice',message_id='blocked-voice',approved=True)
                    cleanup.assert_called_once()
                receipt=state['playbackRequest']
                self.assertEqual(receipt,duplicate['playbackRequest'])
                self.assertEqual((receipt['id'],receipt['status']),('blocked-voice','failed'))
                self.assertIn('spare decks C and D',receipt['message'])
                self.assertNotIn('Private native path',receipt['message'])
                self.assertEqual(session.snapshot(),original)
                self.assertEqual(session.calls,[])
                evaluator.assert_not_called()

    def test_active_fresh_search_has_the_original_running_owner(self):
        for change in ('stopped','new worker','normal handoff'):
            with self.subTest(change=change):
                session, agent, evaluator = self.make(True)
                session.update(active=True,phase='playing',index=0,startedAt=100,
                               telemetry={'decks':[{'id':'a','playing':True}]})
                before=session.snapshot()['order']
                agent.enable(True,seconds=120,requests=6)
                evaluator.return_value=(decision(search={'query':'Disco','artist':'','genre':'',
                                                          'bpmMin':40,'bpmMax':300}),{})
                agent.message('Start a fresh set',source='voice',message_id='fresh-search',approved=True)
                settled(agent)
                self.assertEqual(session.calls[0][0],'search')
                self.assertTrue(agent.awaiting_catalog)
                session.finish_search()
                if change=='stopped':
                    session.update(phase='stopped')
                else:
                    if change=='new worker':
                        session._transport_generation+=1
                    session.update(active=True,phase='playing',index=1,telemetry={'decks':[{'id':'b','playing':True}]})
                evaluator.return_value=(decision(['a','b','c','d']),{})
                agent.tick(force=True)
                settled(agent)
                self.assertEqual(session.snapshot()['order'],before)
                if change=='normal handoff':
                    self.assertEqual(evaluator.call_count,2)
                    for call in evaluator.call_args_list:
                        packet=call.args[0]
                        self.assertTrue(packet['freshActiveSet'])
                        instructions=json.loads(planning_request(packet)[0])['instructions']
                        self.assertIn('Fresh set: replace unprotected future picks.',instructions)
                    self.assertEqual([row['id'] for row in session.snapshot()['queuedUpdate']['tracks']],['a','b','c','d'])
                else:
                    self.assertEqual(evaluator.call_count,1)
                    self.assertIsNone(session.snapshot()['queuedUpdate'])
                    self.assertIn('original playing set changed',agent.snapshot()['message'])
                    self.assertFalse(agent.awaiting_catalog)

    def test_blocked_idle_start_retires_an_older_voice_selection_writer(self):
        session, agent, evaluator = self.make(True)
        agent.enable(True,seconds=120,requests=6)
        entered=threading.Event()
        release=threading.Event()
        self.addCleanup(release.set)

        def decide(packet):
            entered.set()
            if not release.wait(2):
                raise TimeoutError('Expected the replacement Talk request')
            return decision(['c','d']),{}

        evaluator.side_effect=decide
        agent.message('Select a different opening.',source='voice',message_id='old-directed-picks',approved=True)
        self.assertTrue(entered.wait(1))
        session.update(phase='stopped',resumeBlocked=True)
        previous=session.snapshot()['order']
        state=agent.message('Surprise me',source='voice',message_id='new-blocked',approved=True)
        self.assertEqual(state['playbackRequest']['status'],'failed')
        release.set()
        settled(agent)
        self.assertEqual(session.snapshot()['order'],previous)
        self.assertEqual(agent.snapshot()['playbackRequest'],state['playbackRequest'])
        self.assertEqual(session.calls,[])

    def test_open_choice_title_collision_requests_clarification_without_starting(self):
        session, agent, evaluator = self.make(True)
        agent.enable(True,seconds=120,requests=6)
        row={'id':'collision','title':'Something Else','artist':'Named Artist','genre':'House','bpm':124}
        session.update(candidates=[*session.state['candidates'],row])
        before=session.snapshot()
        self.assertEqual(talk_scope('Play Something Else',[row]),'finite')
        state=agent.message('Play something else',source='voice',message_id='title-collision',approved=True)
        self.assertIn('matches a track title',state['playbackRequest']['message'])
        self.assertEqual(session.snapshot()['order'],before['order'])
        self.assertEqual(session.calls,[])
        evaluator.assert_not_called()

    def test_failed_native_start_settles_with_copilot_off_without_replaying(self):
        session, agent, evaluator = self.make(True)
        session.update(copilot={'mode': 'off'})
        error = 'Catalog folder changed. Discover music again before starting.'

        def launch(**_):
            session.update(active=True, phase='loading')

        with patch.object(session, 'start', side_effect=launch) as start:
            agent.message('Play the queue', message_id='initial')
            session.update(phase='error', lastError=error)
            agent.tick()
            self.assertEqual(agent.snapshot()['playbackRequest']['status'], 'starting')
            session.update(active=False)
            agent.tick()
            receipt = agent.snapshot()['playbackRequest']
            self.assertEqual((receipt['id'], receipt['status'], receipt['message']),
                             ('initial', 'failed', error))
            agent.tick()
            start.assert_called_once()
            evaluator.assert_not_called()

    def test_explicit_retry_can_clear_a_terminal_start_before_the_next_tick(self):
        session, agent, evaluator = self.make()
        session.update(copilot={'mode': 'off'})
        with patch.object(session, 'start', side_effect=lambda **_: session.update(active=True, phase='loading')) as start:
            agent.message('Play the queue', message_id='initial')
            session.update(active=False, phase='error', lastError='Native startup refused.')
            agent.message('Play the queue', message_id='fresh-retry')
            self.assertEqual(agent.snapshot()['playbackRequest']['id'], 'fresh-retry')
            self.assertEqual(start.call_count, 2)
            evaluator.assert_not_called()

    def test_stopping_native_start_cancels_receipt_without_a_second_start(self):
        for phase in ('stopped', 'takeover'):
            with self.subTest(phase=phase):
                session, agent, evaluator = self.make(True)
                session.update(copilot={'mode': 'off'})
                with patch.object(session, 'start', side_effect=lambda **_: session.update(active=True, phase='loading')) as start:
                    agent.message('Play the queue', message_id='initial')
                    session.update(active=False, phase=phase, message='Operator stopped the startup.')
                    agent.tick()
                    receipt = agent.snapshot()['playbackRequest']
                    self.assertEqual((receipt['status'], receipt['message']), ('cancelled', 'Operator stopped the startup.'))
                    self.assertEqual(agent.snapshot()['status'], 'held' if phase == 'takeover' else 'idle')
                    self.assertEqual(agent.snapshot()['message'], receipt['message'])
                    start.assert_called_once()
                    evaluator.assert_not_called()

    def make(self,prepared=False):
        s=PlaybackSession();s.plan(['a','b','c'])
        if prepared:s.update(executionPlan={'applied':True,'id':'prepared'})
        e=Mock(return_value=(decision(['a','b','c']),{'responseId':'offline'}))
        return s,DJAgent(s,evaluator=e),e
    def drain(self,a):
        for _ in range(12):a.tick(force=True);settled(a)
    def model_start(self,request_id='natural',ids=None,scope='ongoing'):
        return {**decision(ids or ['a','b','c']),
                'playbackAction':{'requestId':request_id,'action':'start-now'},
                'sessionScope':{'mode':scope,'message':'A continuing set.'}}
    def test_model_classified_natural_start_uses_same_guarded_path_typed_and_voice(self):
        text='Start an ongoing Daft Punk-inspired house set, with a new track roughly every 30 seconds. Keep discovering and preparing compatible tracks as you go.'
        self.assertIsNone(intent(text),'Exercise the semantic fallback, not a new phrase regex.')
        for source in ('typed','voice'):
            s,a,e=self.make(True)
            if source=='voice':a.enable(True,1800,6)
            e.return_value=(self.model_start(),{})
            a.message(text,source=source,message_id='natural',approved=source=='typed',
                      approve_preparation=source=='typed',approve_session_curation=source=='typed');settled(a)
            self.assertTrue(e.call_args.args[0]['canRequestStart'])
            self.assertEqual(a.playback_request['id'],'natural')
            for _ in range(2):a.tick(force=True);settled(a)
            self.assertEqual(s.calls,[('start',)])
            self.assertEqual(a.playback_request['status'],'playing');self.assertEqual(e.call_count,1)
            self.assertEqual(bool(a.snapshot()['curation']),source=='typed')
            self.assertEqual(a.remaining,0 if source=='typed' else 5)
    def test_model_nonstart_questions_and_deferred_requests_never_create_transport(self):
        for text in ('Would a Daft Punk set work?', 'Discuss starting a set.', 'I prefer Daft Punk.',
                     'Start an ongoing set later.', 'Start an ongoing set if the room is ready.',
                     'What music would you play?', 'Tell me about your jacket.'):
            s,a,e=self.make(True)
            e.return_value=({**decision(), 'sessionScope':{'mode':'ongoing','message':'A possible ongoing set.'}}, {})
            a.message(text,message_id='question',approved=True,approve_preparation=True,approve_session_curation=True);settled(a)
            self.drain(a);self.assertIsNone(a.playback_request);self.assertIsNone(a.snapshot()['curation'])
            self.assertEqual(s.calls,[]);self.assertEqual(e.call_count,1)
    def test_model_start_rejects_wrong_id_expired_and_missing_source_permission(self):
        for cause in ('wrong-id','expired','typed-unapproved','preparation-unapproved','voice-inactive','catalog'):
            s,a,e=self.make(True);now=[1000.];a.clock=lambda:now[0]
            if cause=='typed-unapproved':a.enable(True,1800,6)
            def answer(packet):
                if cause=='expired':now[0]+=181
                return self.model_start('history' if cause=='wrong-id' else 'natural'),{}
            e.side_effect=answer
            a.message('Begin an ongoing house set.',message_id='natural',
                      source='voice' if cause=='voice-inactive' else 'typed',approved=cause!='typed-unapproved',
                      approve_preparation=cause!='preparation-unapproved',surface='catalog' if cause=='catalog' else None);settled(a)
            self.drain(a);self.assertIsNone(a.playback_request);self.assertEqual(s.calls,[])
    def test_catalog_followup_cannot_mint_start_but_retains_original_accepted_intent(self):
        for accepted,forged in ((True,False),(False,False),(False,True)):
            s,a,e=self.make(True)
            opening=self.model_start()
            opening.update(trackIds=[],search={'query':'Daft Punk','artist':'','genre':'','bpmMin':40,'bpmMax':300})
            if not accepted:opening['playbackAction']=None
            e.return_value=(opening,{})
            a.message('Begin an ongoing house set.',message_id='natural',approved=True,
                      approve_preparation=True,approve_session_curation=True);settled(a)
            self.assertEqual(bool(a.playback_request),accepted)
            s.finish_search()
            e.return_value=(self.model_start() if forged else decision(['a','b','c']),{})
            a.tick(force=True);settled(a)
            self.assertNotIn('canRequestStart',e.call_args.args[0])
            for _ in range(2):a.tick(force=True);settled(a)
            self.assertEqual(('start',) in s.calls,accepted)
            if not accepted:self.assertIsNone(a.playback_request)
    def test_model_start_keeps_clarification_binding_without_second_play(self):
        s,a,e=self.make(True)
        reply=self.model_start();reply.update(trackIds=[],sessionScope={'mode':'clarify','message':'A full set or just a few records?'})
        e.return_value=(reply,{})
        a.message('Begin an ongoing house set.',message_id='natural',approved=True,approve_preparation=True,approve_session_curation=True);settled(a)
        self.assertEqual(a.playback_request['status'],'clarifying');self.assertEqual(s.calls,[])
        e.return_value=({**decision(['a','b','c']),'sessionScope':{'mode':'ongoing','message':'A full set.'}}, {})
        a.message('A full set please.',message_id='answer',approved=True,approve_preparation=True,approve_session_curation=True);settled(a)
        for _ in range(2):a.tick(force=True);settled(a)
        self.assertEqual(a.playback_request['id'],'natural');self.assertEqual(s.calls,[('start',)])
    def test_late_model_start_cannot_follow_new_message_or_disabled_conversation(self):
        for cause in ('new-message','disabled'):
            s,a,e=self.make(True);entered=threading.Event();release=threading.Event()
            def answer(packet):
                entered.set();release.wait(2);return self.model_start(),{}
            e.side_effect=answer
            a.message('Begin an ongoing house set.',message_id='natural',approved=True,approve_preparation=True)
            self.assertTrue(entered.wait(1))
            if cause=='new-message':a.message('What is playing?',message_id='status')
            else:a.disable()
            release.set();settled(a);self.drain(a)
            self.assertIsNone(a.playback_request);self.assertEqual(s.calls,[])
    def test_explicit_commands_exclude_negation_future_and_conversation(self):
        for text in ['start playing','Can you start the music?','please play music','Play the set.']:
            self.assertEqual(intent(text),'start')
        self.assertEqual(intent('Can you play CamelPhat?'),'select-and-start')
        for text in ['do not start','play this later','can you DJ Christian music','I like playing house','start analyzing','search for house','play something when I return']:
            self.assertIsNone(intent(text),text)
    def test_artist_seeded_session_phrases_authorize_selection_then_start(self):
        for text in ['can you start a session based on daft punk',
                     'lets start a new session based on daft punk',
                     "Let's start a new set with Daft Punk.",
                     'Could we start a DJ session inspired by Daft Punk?',
                     'start a mix featuring Daft Punk']:
            self.assertEqual(intent(text),'select-and-start',text)
        for text in ['do not start a session based on daft punk',
                     'can you start a session based on daft punk later',
                     'how do I start a session based on Daft Punk',
                     'I want to discuss starting a new session based on Daft Punk']:
            self.assertIsNone(intent(text),text)
    def test_complete_current_queue_commands_and_continuation_are_distinct(self):
        for qualifier in ('current','retained','ready','loaded','existing','prepared','selected','saved'):
            for text in (f'Start the {qualifier} queue.',f'Can you play the {qualifier} queue?',
                         f'Please go ahead and start playing the {qualifier} queue now.'):
                self.assertEqual(intent(text),'start',text)
            for text in (f'Continue the {qualifier} queue.',f'Resume the {qualifier} queue.',
                         f'Keep the {qualifier} queue going.',f'Keep playing the {qualifier} queue.'):
                self.assertEqual(intent(text),'continue',text)
        for text in ('Keep going.','Could you keep the music going?','Continue playing.'):
            self.assertEqual(intent(text),'continue',text)
    def test_current_queue_aliases_do_not_grant_start_for_questions_names_or_future(self):
        for text in ('Do not start the current queue.','Never play the ready queue.',
                     'Start the current queue later.','Start the current queue when I return.',
                     'Start the loaded queue in five minutes.','Start the existing queue if it is ready.',
                     'Play the loaded queue in five minutes.','Play the current queue unless I object.',
                     'Play the current queue once everyone arrives.',
                     'Should we start the current queue?','How do I start the current queue?',
                     'Can you explain how to start the current queue?', 'Is the current queue ready?',
                     'Do you want to keep going?', 'Keep going after I return.',
                     'Start the current queue with Daft Punk.','Resume the current queue with Daft Punk.'):
            self.assertIsNone(intent(text),text)
        for text in ('Play Daft Punk.','Play Current Queue by Daft Punk.',
                     'Start playing The Current Queue by Daft Punk.'):
            self.assertEqual(intent(text),'select-and-start',text)
    def test_current_queue_starts_locally_once_with_identical_queue_and_no_model_allowance(self):
        for source in ('typed','voice'):
            for text in ('Start the current queue.','Play the ready queue.','Keep the current queue going.'):
                with self.subTest(source=source,text=text):
                    s,a,e=self.make(True);before=copy.deepcopy(s.snapshot()['order'])
                    a.message(text,source=source,message_id='queue-start',approved=True,approve_preparation=True)
                    self.drain(a)
                    a.message(text,source=source,message_id='queue-start',approved=True,approve_preparation=True)
                    self.assertEqual(s.calls,[('start',)]);e.assert_not_called()
                    self.assertEqual(s.snapshot()['order'],before)
                    self.assertEqual(a.remaining,0)
                    self.assertEqual(a.playback_request['orderIds'],[t['id'] for t in before])
                    self.assertEqual(a.playback_request['status'],'playing')
    def test_continuation_uses_guarded_handback_or_go_without_starting_the_opening_again(self):
        for phase,active,held,command in (('takeover',False,False,'resume'),
                                          ('error',False,False,'resume'),
                                          ('playing',True,True,'go')):
            s,a,e=self.make(True);s.update(phase=phase,active=active)
            s.state['copilot']['held']=held
            before=copy.deepcopy(s.snapshot()['order'])
            reply={**s.snapshot(),'copilot':{**s.snapshot()['copilot'],
                   'command':{'id':'continue','action':command,'status':'confirmed','message':'Guarded continuation.'}}}
            with patch.object(a,'copilot_action',return_value=reply) as action:
                a.message('Keep going.',message_id='continue',approved=True,approve_preparation=True)
            self.assertEqual(action.call_args.args[0],command)
            self.assertEqual(s.calls,[]);e.assert_not_called()
            self.assertEqual(s.snapshot()['order'],before)
            self.assertEqual(a.remaining,0)
    def test_current_queue_start_does_not_override_manual_playback(self):
        s,a,e=self.make(True);s.update(phase='takeover',telemetry={'decks':[{'playing':True,'id':'b'}]})
        with self.assertRaisesRegex(ValueError,'already playing manually'):
            a.message('Start the current queue.',message_id='start')
        self.assertEqual(s.calls,[]);e.assert_not_called()
    def ready_opening(self):
        s,a,e=self.make(True)
        s.state['executionPlan'].update(orderIds=[t['id'] for t in s.state['order']],secondsBetweenEntries=30)
        return s,a,e
    def test_go_starts_exact_prepared_opening_once_without_reanalysis_or_model(self):
        for source in ('typed','voice'):
            s,a,e=self.ready_opening();before=copy.deepcopy(s.snapshot())
            a.playback_request={'id':'historical','revision':0,'sessionId':s.state['id'],'status':'failed'}
            a.message('Go',source=source,message_id='go-start',approved=True,approve_preparation=True)
            self.drain(a)
            a.message('Go',source=source,message_id='go-start',approved=True,approve_preparation=True)
            self.assertEqual(s.calls,[('start',)]);e.assert_not_called()
            self.assertEqual(s.snapshot()['order'],before['order'])
            self.assertEqual(s.snapshot()['executionPlan'],before['executionPlan'])
            self.assertEqual(a.playback_request['status'],'playing')
            self.assertEqual(a.remaining,0)
    def test_go_cannot_restart_runs_or_borrow_unapplied_or_different_queue_plan(self):
        changes=[{'phase':p} for p in ('playing','mixing','takeover','error','stopped','completed')]
        changes += [{'active':True},{'index':0},{'startedAt':100},{'endedAt':100},
                    {'resumeBlocked':True},{'queuedUpdate':{'tracks':[{'id':'x'}]}},
                    {'executionPlan':{'id':'bad','applied':False,'orderIds':['a','b','c']}},
                    {'executionPlan':{'id':'bad','applied':True,'orderIds':['b','a','c']}},
                    {'executionPlan':None},{'copilot':{'mode':'off'}}]
        for change in changes:
            with self.subTest(change=change):
                s,a,e=self.ready_opening();s.update(**change)
                reply={**s.snapshot(),'copilot':{'command':{'id':'go','action':'go','status':'blocked','message':'Guarded handoff.'}}}
                with patch.object(a,'copilot_action',return_value=reply) as action:
                    a.message('Go',message_id='go',approved=True,approve_preparation=True)
                self.assertEqual(action.call_args.args[0],'go')
                self.assertEqual(s.calls,[]);e.assert_not_called();self.assertIsNone(a.playback_request)
    def test_go_ready_opening_keeps_manual_playback_and_native_failure_guards(self):
        s,a,e=self.ready_opening();s.update(telemetry={'decks':[{'playing':True}]})
        with self.assertRaisesRegex(ValueError,'already playing manually'):a.message('Go',message_id='go')
        self.assertEqual(s.calls,[]);e.assert_not_called()
        s,a,e=self.ready_opening();s.start=Mock(side_effect=ValueError('Native cue readback changed.'))
        a.message('Go',message_id='go');self.drain(a)
        a.message('Go',message_id='go');self.drain(a)
        s.start.assert_called_once();e.assert_not_called()
        self.assertEqual(a.playback_request['status'],'failed')
    def test_go_rechecks_opening_under_session_lock_before_dispatch(self):
        from hyphy_engine import playback_requests
        s,a,e=self.ready_opening();original=playback_requests.ready_opening
        def takeover(snapshot):
            accepted=original(snapshot)
            if accepted:s.update(phase='takeover')
            return accepted
        with patch.object(playback_requests,'ready_opening',side_effect=takeover):
            with self.assertRaisesRegex(ValueError,'opening changed'):
                a.message('Go',message_id='go')
        self.assertEqual(s.calls,[]);e.assert_not_called()
    def test_go_during_unfinished_selection_cannot_authorize_its_later_queue(self):
        for pending in ('evaluation','catalog'):
            with self.subTest(pending=pending):
                s,a,e=self.ready_opening();started=threading.Event();release=threading.Event()
                def slow(packet):
                    started.set();release.wait(2)
                    return decision(['b','a','c']),{'responseId':'later-queue'}
                if pending=='evaluation':
                    a.evaluator=slow
                    a.message('Try B first',message_id='select',approved=True)
                    self.assertTrue(started.wait(1))
                else:a.awaiting_catalog=True
                allowance=a.remaining
                try:
                    with self.assertRaisesRegex(ValueError,'No start was queued'):
                        a.message('Go',message_id='go',approved=True,approve_preparation=True)
                    self.assertEqual(a.remaining,allowance)
                    self.assertIsNone(a.playback_request)
                    self.assertNotIn(('start',),s.calls)
                finally:release.set();settled(a)
                if pending=='catalog':a.awaiting_catalog=False
                self.drain(a)
                self.assertIsNone(a.playback_request)
                self.assertNotIn(('start',),s.calls)
    def test_continuation_preserves_unconfirmed_cleanup_and_unknown_failure_latches(self):
        from test_copilot_commands import running
        for phase,blocked,error in (('takeover',True,None),('error',False,'Incoming cue moved.')):
            s=running();s.update(active=False,phase=phase,resumeBlocked=blocked,lastError=error)
            a=DJAgent(s,evaluator=Mock())
            with patch.object(s,'start') as start,patch.object(s,'factory') as factory:
                reply=a.message('Continue the current queue.',message_id='continue')
            self.assertEqual(reply['copilotControl']['status'],'blocked')
            start.assert_not_called();factory.assert_not_called();a.evaluator.assert_not_called()
            self.assertEqual(s.snapshot()['resumeBlocked'],blocked)
    def test_continuation_never_replays_a_stopped_or_completed_run_from_the_opening(self):
        for phase,index in (('stopped',1),('completed',2),('complete',2)):
            s,a,e=self.make(True);s.update(phase=phase,index=index,active=False,startedAt=100,endedAt=150)
            before=copy.deepcopy(s.snapshot())
            reply=a.message('Continue the current queue.',message_id='continue',approved=True,approve_preparation=True)
            self.drain(a)
            self.assertEqual(s.calls,[]);e.assert_not_called()
            self.assertEqual(s.snapshot(),before)
            self.assertEqual(reply['status'],'held')
            self.assertIn('No recording was restarted'.casefold(),reply['message'].casefold())
            self.assertIsNone(a.playback_request)
    def test_failed_selection_exits_choosing_and_fresh_request_can_recover(self):
        for source in ('typed','voice'):
            with self.subTest(source=source):
                s,a,e=self.make();s.update(order=[],candidates=[])
                if source=='voice':a.enable(True,120,3)
                e.side_effect=ValueError('Conversation context is too large for this bounded request.')
                a.message('start a session based on 90s house',source=source,
                          message_id='failed',approved=True,approve_preparation=True)
                settled(a)
                state=a.snapshot()
                self.assertEqual(state['status'],'error')
                self.assertEqual(state['playbackRequest']['status'],'failed')
                self.assertIn('context is too large',state['playbackRequest']['message'])
                self.assertFalse(state['evaluating']);self.assertEqual(a.remaining,0)
                self.drain(a);self.assertEqual(e.call_count,1)
                self.assertNotIn(('start',),s.calls)
                e.side_effect=None
                e.return_value=({**decision(search={'query':'Daft Punk','artist':'','genre':'','bpmMin':40,'bpmMax':300}),
                    'playbackAction':{'requestId':'fresh','action':'start-now'} if source=='typed' else None},{})
                if source=='voice':a.enable(True,120,3)
                a.message('start a session based on Daft Punk',source=source,
                          message_id='fresh',approved=True,approve_preparation=True)
                settled(a)
                self.assertEqual(a.playback_request['status'],'choosing')
                self.assertEqual(e.call_count,2)

    def test_artist_session_request_starts_selected_music_without_another_confirmation(self):
        for source in ('typed','voice'):
            with self.subTest(source=source):
                s,a,e=self.make();s.update(order=[],candidates=[])
                if source=='voice':a.enable(True,120,3)
                e.return_value=({**decision(search={'query':'Daft Punk','artist':'','genre':'','bpmMin':40,'bpmMax':300}),
                    'playbackAction':{'requestId':'artist-session','action':'start-now'} if source=='typed' else None},{})
                a.message('lets start a new session based on daft punk',source=source,
                          message_id='artist-session',approved=source=='typed',approve_preparation=source=='typed')
                settled(a)
                self.assertEqual(a.playback_request['status'],'choosing')
                self.assertNotIn(('start',),s.calls)
                s.finish_search();e.return_value=(decision(['a','b','c']),{})
                for _ in range(12):
                    a.tick(force=True);settled(a)
                    if (a.playback_request or {}).get('status')=='playing':break
                self.assertEqual([x[0] for x in s.calls],['search','start'])
                self.assertEqual(a.playback_request['status'],'playing')
                self.assertEqual(e.call_count,2)
    def test_prepared_queue_starts_once_without_a_model_call(self):
        s,a,e=self.make(True)
        a.message('start playing',message_id='start');self.drain(a)
        self.assertEqual(s.calls,[('start',)]);e.assert_not_called()
        self.assertEqual(a.snapshot()['playbackRequest']['status'],'playing')
        a.message('start playing',message_id='start');self.drain(a)
        a.message('start playing',message_id='another');self.drain(a)
        self.assertEqual(s.calls,[('start',)])
    def test_typed_start_does_not_wait_for_paused_full_set_analysis(self):
        s,a,e=self.make()
        a.message('start playing',message_id='start',approved=True,approve_preparation=True);self.drain(a)
        self.assertEqual(s.calls,[('start',)])
        self.assertEqual(a.snapshot()['playbackRequest']['status'],'playing');e.assert_not_called()
    def test_only_receipted_opening_subset_can_continue_a_start(self):
        for receipt in (True,False):
            s,a,e=self.make();s.start=Mock()
            a.message('start playing',message_id='start')
            s.update(order=[s.state['order'][0],s.state['order'][2]],active=True,phase='playing',
                     telemetry={'decks':[{'playing':True,'id':'a'}]})
            if receipt:s.update(startedAt=100.0,index=0,
                startup={'id':a.playback_request['startupId'],'requestedIds':['a','b','c'],
                'status':'ready','openingId':'a','playingAt':100.0,
                'skipped':[{'trackId':'b','code':'limited-decoded-audio','reason':'Only 30 seconds.'}]})
            a.advance_playback()
            self.assertEqual(a.playback_request['status'],'playing' if receipt else 'failed')

    def test_delayed_start_receipt_binds_to_exact_opening_and_adopted_append(self):
        for alteration in (None, 'wrong-startup', 'wrong-open', 'wrong-request-order', 'stale-time',
                           'unapplied', 'foreign-application', 'stale-application', 'reordered', 'wrong-deck', 'blocked'):
            with self.subTest(alteration=alteration):
                s,a,e=self.make()
                s.start=Mock()
                a.message('start playing',message_id='delayed')
                s.start.assert_called_once()
                self.assertEqual(a.playback_request['status'], 'starting')
                launched=s.start.call_args.kwargs['startup_id']
                self.assertEqual(a.playback_request['startupId'], launched)
                startup={'id':launched,'requestedIds':['a','b','c'],'openingId':'a','status':'ready','playingAt':100.0}
                pending={'id':'future','tracks':copy.deepcopy(s.records),'protectedIds':['a','b'],
                         'status':'ready','prepared':{'analysis':{'tracks':[]},
                                                      'executionPlan':{'id':'following-plan','transitions':[]}}}
                s.update(startup=startup,startedAt=100.0,queuedUpdate=pending,active=True,phase='playing',
                         index=1,telemetry={'decks':[{'playing':True,'id':'b'}]})
                with patch.object(s, 'verify_analysis_receipts') as verify:
                    self.assertIsNotNone(s.adopt_queue(1))
                verify.assert_called_once()
                after=s.state['lastQueueApplication']
                self.assertEqual(after['startupId'], launched)
                if alteration=='wrong-startup':s.state['startup']['id']=after['startupId']='someone-else'
                if alteration=='wrong-open':s.state['startup']['openingId']='b'
                if alteration=='wrong-request-order':s.state['startup']['requestedIds']=['a','c','b']
                if alteration=='stale-time':s.state['startedAt']=101.0
                if alteration=='unapplied':s.state['lastQueueApplication']=None
                if alteration=='foreign-application':after['startupId']='someone-else'
                if alteration=='stale-application':after['appliedAt']=99.0
                if alteration=='reordered':
                    s.state['order'][1:3]=reversed(s.state['order'][1:3])
                    after['trackIds']=['a','c','b','d']
                    s.state['telemetry']['decks'][0]['id']='c'
                if alteration=='wrong-deck':s.state['telemetry']['decks'][0]['id']='d'
                if alteration=='blocked':s.state['startup']['status']='blocked'
                a.advance_playback()
                self.assertEqual(a.playback_request['status'],'playing' if alteration is None else 'failed')
                s.start.assert_called_once()
                e.assert_not_called()

    def test_same_order_cannot_credit_a_different_immediate_start(self):
        for held in (False, True):
            for owned in (False, True):
                with self.subTest(held=held,owned=owned):
                    s,a,e=self.make()
                    s.start=Mock(side_effect=lambda **_:s.update(active=True,phase='loading'))
                    a.message('start playing',message_id='pending')
                    a.advance_playback()
                    self.assertEqual(a.playback_request['status'],'starting')
                    startup={'id':a.playback_request['startupId'] if owned else 'another-worker',
                             'requestedIds':['a','b','c'],'openingId':'a',
                             'status':'handoff-held' if held else 'analyzing','playingAt':100.0}
                    s.update(startup=startup,startedAt=100.0,index=0,active=not held,
                             phase='takeover' if held else 'playing',
                             telemetry={'decks':[{'playing':True,'id':'a'}]})
                    if held:a.settle_interrupted_start(s.snapshot())
                    else:a.advance_playback()
                    failed='cancelled' if held else 'failed'
                    self.assertEqual(a.playback_request['status'],'playing' if owned else failed)
                    s.start.assert_called_once()
                    e.assert_not_called()

    def test_unverified_solo_play_is_a_distinct_outcome_for_only_the_owning_request(self):
        for opening_status, expected in (('playback-held','manual'),('playback-unconfirmed','unconfirmed')):
            for same_request in (True,False):
                with self.subTest(opening_status=opening_status,same_request=same_request):
                    s,a,e=self.make()
                    s.start=Mock(side_effect=lambda **_:s.update(active=True,phase='loading'))
                    a.message('start playing',message_id='pending')
                    startup={'id':a.playback_request['startupId'] if same_request else 'another-worker',
                             'requestedIds':['a','b','c'],'openingId':'a','status':opening_status}
                    s.update(startup=startup,active=False,phase='takeover',message='Opening clock unverified.',
                             telemetry={'decks':[{'playing':True,'id':'a'}]})
                    a.settle_interrupted_start(s.snapshot())
                    self.assertEqual(a.playback_request['status'],expected if same_request else 'cancelled')
                    self.assertEqual(a.state['status'],'held')
                    self.assertEqual(a.playback_request['message'],'Opening clock unverified.')
                    s.start.assert_called_once()
                    e.assert_not_called()

    def test_replacing_an_existing_tail_does_not_stamp_an_append_receipt(self):
        s,a,e=self.make()
        s.start=Mock()
        a.message('start playing',message_id='delayed')
        startup_id=s.start.call_args.kwargs['startup_id']
        replacement={**s.records[-1],'id':'e'}
        pending={'id':'replacement','tracks':[*s.records[:3], replacement],'protectedIds':['a','b'],
                 'status':'ready','prepared':{'analysis':{'tracks':[]},
                                              'executionPlan':{'id':'following-plan','transitions':[]}}}
        s.update(order=copy.deepcopy(s.records),startup={'id':startup_id,'requestedIds':['a','b','c'],
            'openingId':'a','status':'ready','playingAt':100.0},startedAt=100.0,queuedUpdate=pending,
            active=True,phase='playing',index=1,telemetry={'decks':[{'playing':True,'id':'b'}]})
        with patch.object(s,'verify_analysis_receipts'):
            self.assertIsNotNone(s.adopt_queue(1))
        self.assertNotIn('startupId',s.state['lastQueueApplication'])
        a.advance_playback()
        self.assertEqual(a.playback_request['status'],'failed')
        s.start.assert_called_once()
        e.assert_not_called()

    def test_owned_native_failure_keeps_the_decoder_reason_after_order_changes(self):
        s,a,e=self.make()
        s.start=Mock()
        a.message('start playing',message_id='blocked')
        error='The audio decoder did not return a fresh end marker.'
        s.update(order=s.records[:2],startup={'id':a.playback_request['startupId'],
                 'status':'blocked','requestedIds':['a','b','c']},phase='error',active=False,lastError=error)
        a.advance_playback()
        self.assertEqual((a.playback_request['status'], a.playback_request['message']),('failed',error))
        s.start.assert_called_once()
        e.assert_not_called()

    def test_voice_start_needs_no_paid_review_and_keeps_existing_allowance(self):
        s,a,e=self.make();a.enable(True,120,3)
        a.message('start playing',source='voice',message_id='voice-start')
        self.assertEqual(a.remaining,3)
        a.disable(preserve_playback=True);self.drain(a)
        self.assertEqual(a.remaining,3)
        self.assertTrue(a.snapshot()['allowance']['background'])
        self.assertEqual(s.calls,[('start',)])

    def test_after_talk_closes_refill_uses_only_the_existing_count_and_deadline(self):
        s,a,e=self.make(True);now=[1000.0];a.clock=lambda:now[0]
        a.enable(True,120,3);a.state['direction']='House'
        a.message('start playing',source='voice',message_id='voice-start')
        original=a.deadline;a.disable(preserve_playback=True)
        e.return_value=(decision(['a','b','c','d']),{'responseId':'offline-refill'})
        self.drain(a)
        self.assertEqual(e.call_count,1)
        self.assertEqual(a.remaining,2);self.assertEqual(a.deadline,original)
        self.assertEqual([t['id'] for t in s.snapshot()['queuedUpdate']['tracks']],['a','b','c','d'])
        self.assertEqual(e.call_args.args[0]['reason'],'refill upcoming queue')
        self.assertEqual(s.calls,[('start',)])
        now[0]=original+1;s.update(queuedUpdate=None,index=1)
        self.drain(a)
        self.assertEqual(e.call_count,1);self.assertEqual(a.remaining,0)
        self.assertTrue(s.snapshot()['active']);self.assertFalse(a.snapshot()['allowance']['background'])

    def test_stop_takeover_and_completion_end_background_selection_and_update_start_receipt(self):
        for phase,receipt in [('stopped','stopped'),('takeover','manual'),('complete','completed'),('error','failed')]:
            s,a,e=self.make(True);a.enable(True,120,3)
            a.message('start playing',source='voice',message_id='start');self.drain(a)
            a.disable(preserve_playback=True)
            s.update(active=False,phase=phase,telemetry={'decks':[]});self.drain(a)
            self.assertEqual(a.playback_request['status'],receipt)
            self.assertEqual(a.remaining,0);self.assertFalse(a.background_allowance)
            e.assert_not_called()

    def test_new_voice_allowance_replaces_background_count_instead_of_adding_to_it(self):
        s,a,e=self.make(True);a.enable(True,120,3)
        a.message('start playing',source='voice',message_id='start');self.drain(a)
        a.disable(preserve_playback=True);a.enable(True,120,6)
        self.assertEqual(a.remaining,6);self.assertFalse(a.background_allowance)

    def test_closed_talk_without_explicit_play_never_keeps_background_permission(self):
        s,a,e=self.make(True);a.enable(True,120,3)
        s.update(active=True,phase='playing',index=0)
        a.disable(preserve_playback=True)
        self.assertEqual(a.remaining,0);self.assertFalse(a.background_allowance)
    def test_explicit_start_of_selected_music_spends_no_provider_allowance(self):
        s,a,e=self.make()
        a.message('start playing',source='voice',message_id='local');self.drain(a)
        self.assertEqual(s.calls,[('start',)]);e.assert_not_called()
        self.assertEqual(a.remaining,0)
    def test_status_question_does_not_cancel_a_pending_start_or_spend_another_call(self):
        s,a,e=self.make();a.message('play some music',message_id='start',approved=True,approve_preparation=True)
        revision=a.state['revision'];request=copy.deepcopy(a.playback_request)
        a.message('Why are you still analyzing?',source='voice',message_id='status')
        self.assertEqual(a.state['revision'],revision);self.assertEqual(a.playback_request,request)
        self.drain(a);self.assertIn(('start',),s.calls);e.assert_not_called()
    def test_play_artist_search_selects_and_prepares_before_starting(self):
        s,a,e=self.make();s.update(order=[],candidates=[])
        e.return_value=({**decision(search={'query':'CamelPhat','artist':'','genre':'','bpmMin':40,'bpmMax':300}),
            'playbackAction':{'requestId':'artist','action':'start-now'}},{})
        a.message('play CamelPhat',message_id='artist',approved=True,approve_preparation=True);settled(a)
        self.assertEqual(a.playback_request['status'],'choosing')
        self.assertNotIn(('start',),s.calls)
        s.finish_search();e.return_value=(decision(['a','b','c']),{})
        self.drain(a)
        self.assertEqual([x[0] for x in s.calls],['search','start'])
        self.assertEqual(e.call_count,2)
    def test_selection_without_play_intent_never_starts(self):
        s,a,e=self.make()
        a.message('Choose some house music',message_id='select',approved=True,approve_preparation=True);settled(a);self.drain(a)
        self.assertEqual(s.calls,[('analyze',),('review',),('apply',)])
        self.assertIsNone(a.playback_request)
    def test_manual_play_changed_queue_new_direction_and_expiry_cancel_pending_start(self):
        for change in ['manual','order','direction','expired']:
            s,a,e=self.make();s.update(active=True,phase='preparing')
            stop=s.stop;s.stop=Mock()
            a.message('start playing',message_id='start',approved=True,approve_preparation=True)
            s.update(active=False,phase='stopped')
            if change=='manual':s.update(telemetry={'decks':[{'playing':True}]})
            elif change=='order':s.update(order=s.state['order'][:2])
            elif change=='direction':a.message('Keep the mood steady',message_id='new');settled(a)
            else:a.playback_request['expiresAt']=0
            self.drain(a);self.assertNotIn(('start',),s.calls,change)
    def test_uncertain_start_is_not_retried_and_stop_cancels_it(self):
        s,a,e=self.make(True);s.start=Mock(side_effect=OSError('Start acknowledgement unavailable'))
        a.message('start playing',message_id='start');self.drain(a)
        a.message('start playing',message_id='start');self.drain(a)
        s.start.assert_called_once();self.assertEqual(a.playback_request['status'],'failed')
        a.message('stop music',message_id='stop');self.assertEqual(s.calls,[('stop',)])
    def test_restart_never_restores_playback_permission(self):
        with tempfile.TemporaryDirectory() as directory:
            s,a,e=self.make();s.update(active=True,phase='preparing');s.stop=Mock();a.path=Path(directory)/'agent.json'
            a.message('start playing',message_id='start',approved=True,approve_preparation=True)
            restored=DJAgent(s,a.path,evaluator=e);self.drain(restored)
            self.assertIsNone(restored.playback_request);self.assertNotIn(('start',),s.calls)

class PauseWordTests(unittest.TestCase):
    """Live use, 11 Nov 2026: a typed "pause" went to the planner, which said "Pause requested" and paused nothing."""
    def test_plain_pause_and_stop_phrasings_stop_the_music(self):
        from hyphy_engine import playback_requests
        for text in ('pause','Pause.','can you pause?','pause it','pause please','pause playback','pause the set','pause the track',
                     'stop it','stop the track','stop playback','hold the music','Stop the music now.', '. Stop the music now',
                     'Hey Dot, could you stop the music right now?', 'Dot, pause playback, please.'):
            self.assertEqual(playback_requests.intent(text),'stop',text)

    def test_pause_inside_a_longer_request_is_not_a_transport_command(self):
        from hyphy_engine import playback_requests
        for text in ('pause after this track','do not pause','add a pause before the drop','something with a long pause in it'):
            self.assertIsNone(playback_requests.intent(text),text)


if __name__=='__main__':unittest.main()

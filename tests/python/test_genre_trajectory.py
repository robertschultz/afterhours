"""Ordered phases consume only confirmed native entries and approved intent."""

import copy
import json
import threading
import unittest
from unittest.mock import Mock

from hyphy_engine import genre_trajectory, queue_planning
from hyphy_engine.dj_agent import DJAgent, planning_request
from hyphy_engine.catalog import locator_digest
from hyphy_engine.rolling_queue import RollingQueue
from hyphy_engine.vdj_discovery import RollingCatalogRevoked
from hyphy_engine.vdj_session import DJSession
from test_dj_agent import Session, decision, settled
from test_queue_planning import catalog_track


BRIEF = {'requestId':'music-request','phases':[
    {'genres':['Disco','Boogie'],'minEntries':2,'basis':'requested'},
    {'genres':['Disco House','Funky House'],'minEntries':2,'basis':'inferred'},
    {'genres':['Soulful House'],'minEntries':0,'basis':'requested'},
]}


def committed_plan(order, *, id='plan'):
    return {'id':id,'applied':True,'targetBpm':125,'selections':[
        {'trackId':row['id'],'id':f"cue-{row['id']}",'entryBeat':0,'exitBeat':64,'replayVerified':True}
        for row in order]}


class GenreTrajectoryTests(unittest.TestCase):
    def test_bad_phase_shape_fails_without_clamping_or_genre_family_merging(self):
        for field,value in (('minEntries',True),('minEntries',0),('minEntries',33),
                            ('genres',['Soulful House','soulful-house']),('genres',['a; b'])):
            with self.subTest(field=field,value=value):
                brief=copy.deepcopy(BRIEF)
                brief['phases'][0][field]=value
                with self.assertRaises(ValueError):
                    genre_trajectory.validate(brief)
        self.assertEqual(genre_trajectory.validate(BRIEF)['phases'][2]['genres'],['soulful house'])

    def test_verified_entries_only_and_distinct_bridge_credits(self):
        runtime=genre_trajectory.begin(BRIEF)
        self.assertIsNone(genre_trajectory.refill_target({'genreTrajectory':runtime,'startedAt':40}))
        entries=[('Disco','A'),('Boogie','B'),('Deep House','Z'),('Disco House','C'),
                 ('Funky House','C feat. D'),('Funky House','E'),('House','F'),('Soulful House','G')]
        wanted=['disco','disco house','disco house','disco house','disco house','soulful house',
                'soulful house','soulful house']
        for index, (genre,artist) in enumerate(entries):
            track={'id':str(index),'genre':genre,'artist':artist}
            runtime=genre_trajectory.observe(runtime,40,index,track)
            state={'genreTrajectory':runtime,'startedAt':40}
            self.assertEqual(genre_trajectory.refill_target(state)['genres'][0],wanted[index])
            self.assertIs(genre_trajectory.observe(runtime,40,index,track),runtime)
            self.assertIs(genre_trajectory.observe(runtime,41,index+1,track),runtime)
        self.assertEqual([r['trackId'] for r in runtime['phaseStarts']],['0','3','7'])
        self.assertEqual(runtime['phaseIndex'],2)
        self.assertIsNone(genre_trajectory.refill_target({'genreTrajectory':runtime,'startedAt':41}))

    def test_opening_pair_uses_exact_phase_labels_and_current_found_ids(self):
        session=Session().snapshot()
        for row,style in zip(session['candidates'],('Disco','Boogie','Soulful House')):
            row['genre']=style
        self.assertEqual(queue_planning.quick_opening(session,'',{'a','b','c'},
                         phase_genres=('disco','boogie')),['a','b'])
        self.assertIsNone(queue_planning.quick_opening(session,'',{'a','c'},phase_genres=('disco','boogie')))

    def test_offer_and_search_come_from_exact_approved_local_turn(self):
        session=Session()
        session.update(order=[],phase='idle')
        request_text='Start with disco and boogie, then take us into soulful house.'
        search={'query':'disco; boogie','artist':'','genre':'','bpmMin':100,'bpmMax':130}
        reply={**decision(search=search),'genreTrajectory':BRIEF,
               'sessionScope':{'mode':'ongoing','message':'An evolving set.'},
               'playbackAction':{'requestId':BRIEF['requestId'],'action':'start-now'}}
        evaluator=Mock(return_value=(reply,{}))
        agent=DJAgent(session,evaluator=evaluator,clock=lambda:100)
        agent.enable(True)
        agent.message(request_text,source='voice',message_id=BRIEF['requestId'],approved=True)
        settled(agent)
        packet=evaluator.call_args.args[0]
        self.assertEqual(packet['genreTrajectoryPolicy'],{'requestId':BRIEF['requestId']})
        body,_=planning_request(packet)
        request_schema=json.loads(body)['text']['format']['schema']['properties']['genreTrajectory']
        self.assertEqual(request_schema['anyOf'][1]['properties']['requestId']['enum'],[BRIEF['requestId']])
        self.assertEqual(agent.playback_request['genreTrajectory'],genre_trajectory.validate(BRIEF))
        self.assertEqual(session.calls,[('discover',('disco; boogie','','',100,130))])

    def test_unsolicited_or_wrong_trajectory_cannot_search_or_start(self):
        for approved, identifier in ((False,BRIEF['requestId']), (True,'different-request')):
            with self.subTest(approved=approved,identifier=identifier):
                session=Session()
                session.update(order=[],phase='idle')
                search={'query':'disco; boogie','artist':'','genre':'','bpmMin':100,'bpmMax':130}
                reply={**decision(search=search),'genreTrajectory':BRIEF,
                       'sessionScope':{'mode':'ongoing','message':'An evolving set.'},
                       'playbackAction':{'requestId':identifier,'action':'start-now'}}
                agent=DJAgent(session,evaluator=Mock(return_value=(reply,{})),clock=lambda:100)
                agent.enable(True)
                agent.message('Start with disco and boogie, then take us into soulful house.',
                              source='voice',message_id=identifier,approved=approved)
                settled(agent)
                self.assertFalse(session.calls)
                self.assertIsNone(agent.playback_request)

    def test_approved_redirect_supersedes_only_future_trajectory(self):
        session=Session()
        session.retire_stale_queue_revision=Mock()
        runtime=genre_trajectory.observe(genre_trajectory.begin(BRIEF),99,0,
                                         {'id':'a','genre':'Disco','artist':'A'})
        queue=copy.deepcopy(session.state['order'])
        session.update(genreTrajectory=runtime, startedAt=99, phase='playing', active=True, index=0,
                       executionPlan={'id':'plan','applied':True}, rollingQueue={'status':'ready'}, mixStyle='phrase',
                       catalogFolder={'id':'current-source'}, copilot={'mode':'leading','held':False})

        def answer(packet):
            offered=packet['genreRedirectPolicy']
            return {**decision(), 'genreRedirect':{'requestId':offered['requestId'],'genre':'House'}},{}

        agent=DJAgent(session,evaluator=answer,clock=lambda:100)
        agent.enable(True)
        agent.message('Change direction to house after the upcoming handoff.',
                      source='voice',message_id='steer-now',approved=True)
        settled(agent)
        self.assertEqual(session.state['genreTrajectory']['supersededBy'],'steer-now')
        self.assertIsNone(genre_trajectory.refill_target(session.state))
        session.retire_stale_queue_revision.assert_called_once_with()
        self.assertEqual(session.state['genreRedirect']['context']['trackIds'],['a','b'])
        self.assertEqual(session.state['order'],queue)
        self.assertEqual(session.state['index'],0)
        self.assertFalse(session.calls)

    def test_same_phase_catalog_work_survives_tail_growth_and_retires_after_redirect(self):
        session=DJSession(threading.Lock(),client_factory=Mock(side_effect=AssertionError('VirtualDJ must stay closed')))
        self.addCleanup(session.crate.close)
        session.folder={'id':locator_digest('genre catalog')}
        runtime=genre_trajectory.observe(genre_trajectory.begin(BRIEF),99,0,
                                         {'id':'a','genre':'Disco','artist':'A'})
        session.update(genreTrajectory=runtime, startedAt=99, phase='playing', active=True, index=0,
                       executionPlan=committed_plan([{'id':'a'},{'id':'b'}]), rollingQueue={'status':'ready'},
                       order=[{'id':'a'},{'id':'b'}])
        state=session.rolling_queue_snapshot()
        state['curatorGenrePhase']=genre_trajectory.refill_target(state)
        session.discover_more('disco')
        job=session.catalog_job
        job.rolling=True
        RollingQueue().authorize_reserved_catalog(session,job,state,state['order'],'disco')
        expanded=[*state['order'],{'id':'c'}]
        session.update(order=expanded,executionPlan=committed_plan(expanded,id='next-plan'))
        job.authorize()
        session.update(queuedUpdate={'id':'draft','source':'planner','status':'needs-analysis','rollingTrackId':'d',
            'genreTrajectoryScope':{'phase':genre_trajectory.refill_scope(state['curatorGenrePhase']),'trackId':'d',
                                    'context':genre_trajectory.draft_context(session.state,session.folder)}})
        session.retire_stale_queue_revision()
        self.assertEqual(session.state['queuedUpdate']['id'],'draft')
        session.update(genreTrajectory={**runtime,'supersededBy':'new-direction'})
        with self.assertRaises(RollingCatalogRevoked):
            job.authorize()
        session.retire_stale_queue_revision()
        self.assertIsNone(session.state['queuedUpdate'])
        self.assertEqual(session.state['order'],[{'id':'a'},{'id':'b'},{'id':'c'}])
        self.assertEqual(session.state['index'],0)

    def test_phase_rotation_uses_matching_distinct_genres_without_overriding_musical_fit(self):
        for key, expected_title in (('8A','Distinct approved bridge'),('2B','Repeat destination')):
            with self.subTest(key=key):
                session=DJSession(threading.Lock(),client_factory=Mock(
                    side_effect=AssertionError('No access to VirtualDJ is expected')))
                self.addCleanup(session.crate.close)
                session.folder={'id':locator_digest('genre catalog')}
                rows=[
                    {**catalog_track('one','Opener','Artist A'),'genre':'Disco'},
                    {**catalog_track('two','Playing','Artist B'),'genre':'Soulful House'},
                    {**catalog_track('three','Repeat destination','Artist B'),'genre':'Soulful House'},
                    {**catalog_track('four','Distinct approved bridge','Artist C'),'genre':'Disco House','camelot':key},
                    {**catalog_track('five','Generic house cannot fill the phase','Artist D'),'genre':'House'},
                ]
                for row in rows:
                    row['engine']['folder_id']=session.folder['id']
                order=rows[:2]
                runtime={**genre_trajectory.begin(BRIEF),'phaseIndex':2,'confirmedEntries':1,'lastIndex':1,'startedAt':99}
                session.update(genreTrajectory=runtime,startedAt=99,phase='playing',active=True,index=1,
                               candidates=rows,order=order,executionPlan=committed_plan(order),
                               rollingQueue={'status':'ready'})
                RollingQueue().tick(session,8)
                draft=session.state['queuedUpdate']
                self.assertEqual(draft['tracks'][-1]['title'],expected_title)
                self.assertEqual(draft['protectedIds'],[t['id'] for t in order])
                self.assertEqual(session.state['order'],order)

"""Only an approved genre change may use the protected native refill window."""

import unittest
from contextlib import nullcontext
from copy import deepcopy
from threading import Event, Lock, RLock
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hyphy_engine import genre_redirect, genre_trajectory
from hyphy_engine.catalog import locator_digest
from hyphy_engine.dj_agent import DJAgent
from hyphy_engine.record_crate import RecordCrate
from hyphy_engine.rolling_queue import RollingQueue
from hyphy_engine.vdj_discovery import RollingCatalogRevoked
from hyphy_engine.vdj_session import DJSession, TimedRefillRevoked
from test_dj_agent import decision, settled
from test_genre_trajectory import committed_plan
from test_queue_planning import catalog_track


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



class GenreRedirectRefillTests(unittest.TestCase):
    def setUp(self):
        self.session = DJSession(Lock(), client_factory=Mock(side_effect=AssertionError('No live connection')),
                                 crate=RecordCrate())
        self.addCleanup(self.session.crate.close)
        self.session.folder = {'id': locator_digest('isolated source')}
        self.rows = [self.track(index, *row) for index, row in enumerate((
            ('Opener', 'Disco', 125), ('Cued', 'Disco', 125), ('Future soul', 'Soulful House', 125),
            ('Future techno', 'Techno', 125), ('Manual selection', 'Disco', 125),
        ))]
        self.session.update(candidates=self.rows, order=self.rows[:2], index=0, startedAt=10, phase='playing',
                            active=True, rollingQueue={'status':'ready'},
                            executionPlan=committed_plan(self.rows[:2],id='applied'))
        self.roller = RollingQueue()
        self.agent = DJAgent(self.session, evaluator=self.evaluate, clock=lambda:11)
        self.agent.enable(True)

    def track(self, index, title, genre, bpm):
        row = catalog_track(str(index), title, f'Artist {index}', bpm=bpm)
        row['genre'] = genre
        row['engine']['folder_id'] = self.session.folder['id']
        return row

    @staticmethod
    def evaluate(packet):
        request = packet['genreRedirectPolicy']['requestId']
        target = {'soul':'Soulful House', 'techno':'Techno'}[request]
        return {**decision(), 'genreRedirect':{'requestId':request, 'genre':target}}, {}

    def request(self, name, genre):
        self.agent.message(f'Move into {genre} after the prepared handoff.', source='voice',
                           message_id=name, approved=True)
        settled(self.agent)
        self.assertEqual(self.session.state['genreRedirect']['requestId'], name)

    def stage_soul(self):
        self.request('soul', 'soulful house')
        self.roller.tick(self.session, 30, lookahead_seconds=28)
        staged = self.session.state['queuedUpdate']
        self.assertEqual(staged['rollingTrackId'], self.rows[2]['id'])
        self.session.require_queue_revision(staged['id'])
        return staged

    def assert_stale(self, draft):
        self.assertFalse(self.session.queue_revision_authorized(draft))
        with self.assertRaises(TimedRefillRevoked):
            self.session.require_queue_revision(draft['id'])
        self.assertEqual(self.session.state['order'], self.rows[:2])

    def test_second_approved_direction_retires_prior_draft_before_adoption(self):
        first = self.stage_soul()
        self.request('techno', 'techno')
        self.assert_stale(first)
        self.assertIsNone(self.session.state['queuedUpdate'])
        self.roller.tick(self.session, 30, lookahead_seconds=28)
        self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'], self.rows[3]['id'])

    def test_revision_keeps_manual_pick_without_inheriting_old_direction(self):
        first = self.stage_soul()
        second_manual = self.track(5, 'Second manual pick', 'Disco', 126)
        self.session.update(candidates=self.rows+[second_manual])
        requested = [row['id'] for row in self.rows[:3] + self.rows[4:] + [second_manual]]
        transitions = [{'fromId':first, 'toId':second, 'technique':'short-handoff', 'blendBeats':8,
                        'reason':'Requested explicit timing.'} for first,second in zip(requested,requested[1:])]
        self.session.revise_queue(requested, reason='Retain these operator picks.', source='operator',
                                 mix_transitions=transitions)
        mixed = self.session.state['queuedUpdate']
        manual = {self.rows[4]['id']:'operator', second_manual['id']:'operator'}
        self.assertEqual(mixed['sourceById'], {self.rows[2]['id']:'planner', **manual})
        self.request('techno', 'techno')
        self.assert_stale(first)
        self.assert_stale(mixed)
        kept = self.session.state['queuedUpdate']
        self.assertEqual([row['id'] for row in kept['tracks']], [requested[0],requested[1],*requested[3:]])
        self.assertEqual(kept['sourceById'], manual)
        self.assertEqual(kept['mixTransitions'], [transitions[0],None,transitions[-1]])
        self.assertEqual(kept['status'], 'needs-analysis')
        self.session.require_queue_revision(kept['id'])

    def test_redirect_retires_only_the_trajectory_pick_in_a_manual_queue_edit(self):
        trajectory = genre_trajectory.begin({'requestId':'start-trajectory', 'phases':[
            {'genres':['soulful house'],'minEntries':2,'basis':'requested'},
            {'genres':['techno'],'minEntries':0,'basis':'requested'},
        ]})
        self.session.update(genreTrajectory=genre_trajectory.observe(trajectory, 10, 0, self.rows[0]))
        self.roller.tick(self.session, 30, lookahead_seconds=28)
        original = self.session.state['queuedUpdate']
        automatic_id = self.rows[2]['id']
        manual_id = self.rows[4]['id']
        pair_ids = [row['id'] for row in self.rows[:2]]
        self.assertEqual(original['genreTrajectoryScope']['trackId'], automatic_id)
        self.session.revise_queue([*pair_ids,automatic_id,manual_id],source='operator')
        mixed = self.session.state['queuedUpdate']
        self.assertEqual(mixed['genreTrajectoryScope'], original['genreTrajectoryScope'])
        self.assertEqual(mixed['sourceById'], {automatic_id:'planner', manual_id:'operator'})

        self.request('techno', 'techno')

        self.assert_stale(mixed)
        kept = self.session.state['queuedUpdate']
        self.assertEqual([row['id'] for row in kept['tracks']], [*pair_ids,manual_id])
        self.assertEqual(kept['sourceById'], {manual_id:'operator'})
        self.assertEqual(kept['protectedIds'], pair_ids)
        self.session.require_queue_revision(kept['id'])

    def test_trajectory_draft_is_bound_to_catalog_control_and_measured_cues(self):
        trajectory = genre_trajectory.begin({'requestId':'start-trajectory', 'phases':[
            {'genres':['soulful house'],'minEntries':2,'basis':'requested'},
            {'genres':['techno'],'minEntries':0,'basis':'requested'},
        ]})
        opener,cued,automatic,unrelated,manual = self.rows
        self.session.update(genreTrajectory=genre_trajectory.observe(trajectory,10,0,opener))
        self.roller.tick(self.session,30,lookahead_seconds=28)
        pair = [opener['id'],cued['id']]
        self.session.revise_queue([*pair,automatic['id'],manual['id']],source='operator')
        mixed = self.session.state['queuedUpdate']
        self.session.require_queue_revision(mixed['id'])

        next_order = [opener,cued,unrelated]
        plan = committed_plan(next_order,id='later-plan')
        with patch.dict(self.session.state,{'order':next_order,'executionPlan':plan,'index':1,'phase':'mixing'}):
            self.session.require_queue_revision(mixed['id'])
            with patch.dict(self.session.state,{'index':2}):
                self.assertFalse(self.session.queue_revision_authorized(mixed))
            changed_cue = deepcopy(plan)
            changed_cue['selections'][1]['entryBeat'] += 4
            with patch.dict(self.session.state,{'executionPlan':changed_cue}):
                self.assertFalse(self.session.queue_revision_authorized(mixed))

        with patch.object(self.session,'folder',{'id':'different source'}):
            self.assert_stale(mixed)
        control = self.session.state['copilot']
        for changed in ({'held':True}, {'selectionEpoch':4}, {'command':{'id':'new-hold','status':'confirmed'}}):
            with self.subTest(control=changed), patch.dict(self.session.state,{'copilot':{**control, **changed}}):
                self.assert_stale(mixed)
        for gate in ({'rollingQueue':None}, {'agentDirection':'Start another direction'},
                     {'order':[opener,unrelated]}, {'resumeBlocked':True}):
            with self.subTest(gate=gate), patch.dict(self.session.state,gate):
                self.assertFalse(self.session.queue_revision_authorized(mixed))

        self.session.update(rollingQueue=None,order=[opener,unrelated],executionPlan=committed_plan([opener,unrelated]))
        self.session.retire_stale_queue_revision()
        salvaged = self.session.state['queuedUpdate']
        self.session.require_queue_revision(salvaged['id'])
        self.assertEqual([row['id'] for row in salvaged['tracks']],[opener['id'],unrelated['id'],manual['id']])
        self.assertEqual(salvaged['sourceById'],{manual['id']:'operator'})
        self.assertIsNone(self.session.state['rollingQueue'])
        self.assertEqual(self.session.state['order'],[opener,unrelated])

    def test_final_singleton_cue_can_prepare_the_next_trajectory_recording(self):
        trajectory = genre_trajectory.begin({'requestId':'start-trajectory','phases':[
            {'genres':['disco'],'minEntries':1,'basis':'requested'},
            {'genres':['soulful house'],'minEntries':0,'basis':'requested'},
        ]})
        opener,destination = self.rows[0],self.rows[2]
        self.session.update(genreTrajectory=genre_trajectory.observe(trajectory,10,0,opener),
                            order=[opener],candidates=[opener,destination],executionPlan=committed_plan([opener]))
        self.roller.tick(self.session,28,lookahead_seconds=28)
        draft = self.session.state['queuedUpdate']
        self.assertEqual(draft['rollingTrackId'],destination['id'])
        self.session.require_queue_revision(draft['id'])
        with patch.dict(self.session.state,{'index':1}):
            self.assertFalse(self.session.queue_revision_authorized(draft))

    def test_discover_setting_controls_new_trajectory_lookups(self):
        trajectory = genre_trajectory.begin({'requestId':'start-trajectory', 'phases':[
            {'genres':['soulful house'],'minEntries':2,'basis':'requested'},
            {'genres':['techno'],'minEntries':0,'basis':'requested'},
        ]})
        self.session.update(genreTrajectory=genre_trajectory.observe(trajectory,10,0,self.rows[0]),
                            candidates=self.rows[:2])
        self.roller.hyphy_curator=Mock(enabled=True,clock=lambda:11)
        self.roller.hyphy_curator.related_artists.return_value=()
        self.roller.hyphy_curator.hints.return_value=()

        def set_discover(value):
            expected=self.agent.settings.expected(self.session.snapshot(),self.agent.state['revision'])
            self.agent.settings_action(f'catalog-{value}',{'kind':'discover','value':value},expected)

        set_discover(False)
        with patch.object(self.session,'discover_more',wraps=self.session.discover_more) as discover:
            self.roller.tick(self.session,30,lookahead_seconds=28)
            discover.assert_not_called()
            self.roller.hyphy_curator.hints.assert_not_called()
            set_discover(True)
            self.roller.tick(self.session,30,lookahead_seconds=28)
            discover.assert_called_once()
            self.assertEqual(discover.call_args.args[0],'soulful house')

    def test_trajectory_probes_an_exact_distinct_credit_in_a_normal_handoff_window(self):
        for exact_match in (False,True):
            with self.subTest(exact_match=exact_match):
                trajectory = genre_trajectory.begin({'requestId':'start-trajectory', 'phases':[
                    {'genres':['disco'],'minEntries':1,'basis':'requested'},
                    {'genres':['soulful house'],'minEntries':0,'basis':'requested'},
                ]})
                opener,cued,repeat,_,fallback = self.rows
                repeat = dict(repeat,artist=cued['artist'])
                exact = self.track(6,'Compatible native destination','Soulful House',125)
                self.session.update(genreTrajectory=genre_trajectory.observe(trajectory,10,0,opener),
                                    candidates=[opener,cued,repeat,fallback],queuedUpdate=None)
                curator = Mock(enabled=True,clock=lambda:11)
                curator.hints.return_value=({'artist':exact['artist'],'title':exact['title']},)
                curator.related_artists.return_value=()
                roller=RollingQueue(curator)
                roller.tick(self.session,19.75,lookahead_seconds=19.75)
                job=self.session.catalog_job
                self.assertEqual(job.terms,[f"{exact['artist']} {exact['title']}"])
                self.assertTrue(job.trajectory_probe)
                self.assertEqual(job.target,1)
                self.assertLessEqual(job.deadline-job.clock(),1.75)
                self.assertTrue(job.rolling_accepts(exact))
                self.assertFalse(job.rolling_accepts(repeat))
                self.assertFalse(job.rolling_accepts(fallback))
                self.assertIsNone(self.session.state['queuedUpdate'])

                if exact_match:
                    self.session.update(candidates=[opener,cued,repeat,fallback,exact])
                    job.finish()
                else:
                    self.session.service_catalog(None,18,lookahead_seconds=18)
                    self.assertTrue(job.done)
                roller.tick(self.session,17,lookahead_seconds=17)
                draft=self.session.state['queuedUpdate']
                self.assertEqual(draft['rollingTrackId'],(exact if exact_match else fallback)['id'])
                self.assertEqual(draft['protectedIds'],[opener['id'],cued['id']])
                self.assertEqual(self.session.state['order'],[opener,cued])

    def test_trajectory_genre_pages_advance_and_keep_only_distinct_credits(self):
        trajectory = genre_trajectory.begin({'requestId':'start-trajectory', 'phases':[
            {'genres':['disco'],'minEntries':1,'basis':'requested'},
            {'genres':['soulful house'],'minEntries':0,'basis':'requested'},
        ]})
        opener,cued = self.rows[:2]
        self.session.update(genreTrajectory=genre_trajectory.observe(trajectory,10,0,opener),
                            candidates=[opener,cued])
        styles = ('Same peer','Same peer','Same peer','Other peer','Third peer','Fourth peer','Fifth peer','Sixth peer')
        rows = [dict(self.track(i+20,f'Destination {i}','Soulful House',125),artist=artist)
                for i,artist in enumerate(styles)]
        cursor = [0]
        scrolls = []

        def select(*_):
            row = rows[cursor[0]] if cursor[0]<len(rows) else None
            return {'metadata':row,'id':row['id'],'artist':row['artist']} if row else None

        def advance_cursor(_, amount, **kwargs):
            cursor[0] += amount
            scrolls.append(amount)

        class CatalogFixture:
            settle_seconds = 0
            validate_query = staticmethod(lambda query:query)
            folder = Mock(return_value=self.session.folder)
            search = Mock()
            reset = Mock(side_effect=lambda *args,**kwargs:cursor.__setitem__(0,0))
            selected = staticmethod(select)
            advance = staticmethod(advance_cursor)

        with patch.object(self.session,'catalog',CatalogFixture()):
            self.roller.tick(self.session,20,lookahead_seconds=20)
            first=self.session.catalog_job
            for _ in range(15):
                if first.done:break
                first.step(object())
            self.assertTrue(first.done)
            self.assertEqual(first.seen,{rows[i]['id'] for i in (0,3,4)})
            self.assertEqual(first.genre_page_next,5)
            self.roller.missed.update(first.seen)
            self.roller.tick(self.session,20,lookahead_seconds=20)
            second=self.session.catalog_job
            self.assertIsNot(second,first)
            self.assertEqual(second.position,5)
            for _ in range(15):
                if second.done:break
                second.step(object())
            self.assertTrue(second.done)
            self.assertIn(5,scrolls)
            self.assertEqual(second.seen,{rows[i]['id'] for i in (5,6,7)})
            self.assertEqual(self.session.state['order'],[opener,cued])

    def test_trajectory_page_reopens_after_a_background_preparation_uses_the_browser(self):
        opener,cued,_,_,manual = self.rows
        target = self.track(8,'Available destination','Soulful House',124)
        trajectory = genre_trajectory.begin({'requestId':'start-trajectory','phases':[
            {'genres':['disco'],'minEntries':1,'basis':'requested'},
            {'genres':['soulful house'],'minEntries':0,'basis':'requested'},
        ]})
        self.session.update(genreTrajectory=genre_trajectory.observe(trajectory,10,0,opener),
                            candidates=[opener,cued])
        query = [None]
        catalog = Mock(settle_seconds=0)
        catalog.folder.return_value = self.session.folder
        catalog.search.side_effect = lambda client,term,**kwargs:query.__setitem__(0,term)
        catalog.selected.side_effect = lambda *args: (
            {'metadata':target,'id':target['id'],'artist':target['artist']} if query[0]=='soulful house' else None)
        peer = Mock()
        peer.catalog_step_budget.side_effect = lambda seconds:nullcontext()
        with patch.object(self.session,'catalog',catalog):
            self.roller.tick(self.session,25,lookahead_seconds=25)
            page = self.session.catalog_job
            self.assertEqual(page.genre_page,(self.session.folder['id'],'soulful house'))
            for _ in range(2):
                self.session.service_catalog(peer,25,lookahead_seconds=25)
            self.assertEqual(page.phase,'read')
            page.genre_page_next = 4
            self.session.keep_catalog_candidate(manual,'Manual selection',0)
            self.session.revise_queue([opener['id'],cued['id'],manual['id']],source='operator')
            background = Mock(done=False,result=[],error=None)
            background.snapshot.return_value = {'message':'Fixture preparation'}
            background.navigation_idle.return_value = False

            def borrow_cursor(*args):
                query[0] = 'Manual selection'
                background.navigation_idle.return_value = True

            background.step.side_effect = borrow_cursor
            with (patch('hyphy_engine.vdj_session.BackgroundAnalysis',return_value=background),
                  patch.object(self.session,'verify_preparation_quarantine')):
                self.session.service_background(peer,25)
            self.assertEqual((page.phase,page.position),('begin',4))
            self.assertEqual(query[0],'Manual selection')
            for _ in range(4):
                self.session.service_catalog(peer,25,lookahead_seconds=25)
            self.assertFalse(page.genre_page_exhausted)
            self.assertIn(target['id'],page.seen)
            self.assertEqual(page.genre_page_next,5)
            catalog.advance.assert_any_call(peer,4,send=unittest.mock.ANY)
            self.assertEqual(self.session.state['queuedUpdate']['source'],'operator')

    def test_pending_target_survives_one_handoff_but_not_second_or_changed_owner(self):
        draft = self.stage_soul()
        state = self.session.state
        state['phase'] = 'mixing'
        self.session.require_queue_revision(draft['id'])
        state.update(index=1, phase='playing')
        self.session.require_queue_revision(draft['id'])
        for options in (
            {'index':2}, {'agentDirection':'Move to techno'}, {'resumeBlocked':True}, {'entryCadence':[30,60]},
            {'copilot':{**state['copilot'], 'held':True}}, {'active':False},
        ):
            with self.subTest(options=options), patch.dict(state, options):
                self.assert_stale(draft)
        with patch.object(self.session, 'folder', {'id':'different'}):
            self.assert_stale(draft)
        self.session.require_queue_revision(draft['id'])

    def test_incompatible_cached_destination_cannot_block_exact_native_lookup(self):
        self.rows[2] = self.track(2, 'Future soul', 'Soulful House', 207)
        self.session.remember_record(self.rows[2], source='analysis', analysis='analyzed')
        self.request('soul', 'soulful house')
        curator = Mock(enabled=True, clock=lambda:11)
        curator.related_artists.return_value = ()
        curator.hints.return_value = ({'artist':'Native Artist', 'title':'Compatible native destination'},)
        self.roller = RollingQueue(curator)
        with patch.object(self.session, 'discover_more', wraps=self.session.discover_more) as discover:
            self.roller.tick(self.session, 30, lookahead_seconds=28)
            discover.assert_called_once()
            self.assertEqual(discover.call_args.args[0], 'Native Artist Compatible native destination')
            self.assertEqual(self.session.state['genreRedirect']['status'], 'pending')
            self.assertIsNone(self.session.state['queuedUpdate'])
        candidate = self.track(5, 'Compatible native destination', 'Soulful House', 125)
        self.assertTrue(self.session.catalog_job.rolling_accepts(candidate))
        self.session.catalog_job.finish()
        self.session.update(candidates=self.rows+[candidate])
        self.roller.tick(self.session, 30, lookahead_seconds=28)
        self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'], candidate['id'])
        self.assertEqual(self.session.state['order'], self.rows[:2])

    def test_discover_off_does_not_start_redirect_catalog_lookup(self):
        self.rows[2] = self.track(2, 'Future soul', 'Soulful House', 207)
        self.session.remember_record(self.rows[2], source='analysis', analysis='analyzed')
        self.agent.settings.state['discover'] = False
        self.request('soul', 'soulful house')
        self.assertFalse(self.session.state['genreRedirect']['canDiscover'])
        self.roller.missed.update(row['id'] for row in self.rows[3:])
        with patch.object(self.session, 'discover_more') as discover:
            self.roller.tick(self.session, 30, lookahead_seconds=28)
            self.assertEqual(self.session.state['genreRedirect']['status'], 'fallback')
            self.assertIsNone(self.session.state['queuedUpdate'])
            self.roller.tick(self.session, 30, lookahead_seconds=28)
            discover.assert_not_called()

        expected = self.agent.settings.expected(self.session.snapshot(), self.agent.state['revision'])
        self.agent.settings_action('enable-catalog', {'kind':'discover','value':True}, expected)
        with patch.object(self.session, 'discover_more', wraps=self.session.discover_more) as discover:
            self.roller.tick(self.session, 30, lookahead_seconds=28)
            discover.assert_called_once()


if __name__ == '__main__':
    unittest.main()

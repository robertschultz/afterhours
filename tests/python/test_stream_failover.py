"""Exercise the playback worker with injected transport and a virtual clock."""

from contextlib import contextmanager
from threading import Lock
import unittest
from unittest.mock import Mock, patch

from hyphy_engine import ai_mix, cue_planner, deck_rotation
from hyphy_engine.playback import Action, PlaybackError, PlaybackReadTimeout
from hyphy_engine.vdj_catalog import identity
from hyphy_engine.vdj_mixing import NativeHandoff, TransitionMixer
from hyphy_engine.vdj_session import Cancelled, DJSession, NativeStreamRejected
from hyphy_engine.virtualdj_playback import VirtualDJConnection
from test_cue_planner import fixture


def record_id(index):
    return 'virtualdj:' + identity(f'netsearch://bp{index + 1}')


class PlaybackPeer:
    name = 'Simulated decks'
    supports_stems = False

    def __init__(self):
        self.now = 1.0
        self.crossfader = 0.0
        self.master = 1
        self.decks = {deck: dict(id=None, playing=False, beat=0, error=False) for deck in range(1, 5)}
        self.controls = {deck: {'eq_low_freq': .5, 'eq_mid_freq': .5, 'eq_high_freq': .5, 'level': 1}
                         for deck in self.decks}
        for controls in self.controls.values():
            controls['filter'] = .5
        self.actions = []
        self.prepared = []
        self.switches = []
        self.ramps = {}
        self.inject_drop = None
        self.failure = None
        self.before_promote = None
        self.clock_timeouts = 0

    @contextmanager
    def connect(self, **_options):
        yield self

    def status(self):
        return {'automix': False, 'decks': [{'playing': deck['playing']} for deck in self.decks.values()]}

    def sleep(self, seconds):
        self.now += seconds
        if self.now > 180:
            raise AssertionError('Virtual set did not finish.')
        for number, deck in self.decks.items():
            if deck['playing'] and not (self.failure == 'stationary successor' and number == 2):
                deck['beat'] += seconds * 155 / 60
        for started, action in self.ramps.values():
            _, control, deck, initial, endpoint, beats = action.args
            progress = min(1, (self.now - started) * 155 / (60 * beats))
            value = initial + progress * (endpoint - initial)
            if control == 'crossfader':
                self.crossfader = value
            else:
                self.controls[deck][control] = value
        if self.inject_drop:
            self.inject_drop()

    def prepare(self, _client, track, deck, _bpm, *, cue, **_options):
        assert not self.decks[deck]['playing']
        self.prepared.append((deck, track['id']))
        self.decks[deck] = dict(id=track['id'], playing=False, beat=cue['entryBeat'], error=False)

    def read(self, reading):
        field, number, argument = reading.field, reading.deck, reading.argument
        if field == 'beat_position' and self.clock_timeouts:
            self.clock_timeouts -= 1
            raise PlaybackReadTimeout('The simulated clock response was lost.')
        if field == 'control':
            return self.controls[number][argument]
        deck = self.decks.get(number, {})
        beat = deck.get('beat', 0)
        return {
            'recording_id': deck.get('id'), 'title': deck.get('id'), 'artist': 'Fixture',
            'loaded': deck.get('id') is not None, 'load_error': deck.get('error', False),
            'playing': deck.get('playing', False), 'beat_position': beat, 'bpm': 155,
            'bar_phase': 0, 'position_ms': beat * 60000 / 155, 'duration_ms': 400000,
            'synced': True, 'signal_level': .2 if deck.get('playing') else 0,
            'crossfader': self.crossfader, 'master_deck': self.master == number,
            'automix': False, 'internal_mixer': True, 'eq_bypassed': False, 'mixer_bypassed': False,
            'linked_pitch': False, 'deck_count': len(self.decks), 'deck_number': number,
            'crossfader_side': number is not None and argument == ('left' if number % 2 else 'right'),
            'original_bpm': 155, 'stems_ready': False, 'stem_quality': False,
        }[field]

    def execute(self, *actions):
        for action in actions:
            self.actions.append(action)
            kind, deck, args = action.kind, action.deck, action.args
            if kind in ('start', 'start_synced', 'pause'):
                self.decks[deck]['playing'] = kind != 'pause'
                if (kind == 'start' and self.failure in ('replacement rejected after play',
                        'replacement dropped after play','empty replacement overwritten')
                        and self.decks[deck]['id'] == record_id(1)):
                    self.decks[deck].update(playing=False, error=True)
                    if self.failure != 'replacement rejected after play':
                        self.decks[deck]['id'] = None
            elif kind == 'unload_if_paused':
                assert not self.decks[deck]['playing']
                self.decks[deck]['id'] = None
            elif kind == 'set_crossfader':
                self.crossfader = args[0]
            elif kind == 'set_master_deck':
                self.master = deck
            elif kind == 'set_control':
                name, value = args
                self.controls[deck][name] = value
            elif kind == 'ramp':
                self.ramps[args[0]] = self.now, action
            elif kind == 'cancel_ramp':
                self.ramps.pop(args[0], None)
            else:
                raise AssertionError(f'Unexpected playback action {action}.')

    def console_controls(self, _deck, _loaded):
        return {'sampledAt': self.now, 'unavailable': [], 'durationMs': 400000}

    def refresh_console_controls(self, _deck, cached):
        return cached

    def guarded_stream_switch(self, pair, ids, deck_count, *, promote=False, dispatch):
        self.switches.append((pair, ids, deck_count, promote))
        outgoing, incoming = pair
        if self.before_promote and promote:
            self.before_promote()
        if (deck_count != len(self.decks) or self.decks[outgoing]['playing']
                or self.decks[incoming]['playing'] != promote
                or tuple(self.decks[number]['id'] for number in pair) != tuple(ids)
                or any(deck['playing'] for number, deck in self.decks.items() if number not in pair)):
            raise PlaybackError('The simulated dispatch saw changed deck ownership.')
        kind = Action('set_crossfader', args=(float(incoming % 2 == 0),)) if promote else Action('start', incoming)
        dispatch((kind,))
        if self.failure == 'unconfirmed dispatch' and not promote:
            raise PlaybackReadTimeout('The simulated start acknowledgement was lost.')


class StreamFailoverTests(unittest.TestCase):
    def run_set(self, failure=None, *, rotation=deck_rotation.TWO):
        peer = PlaybackPeer()
        peer.failure = failure
        session = DJSession(Lock(), playback=peer)
        self.addCleanup(session.crate.close)
        retry = failure in ('replacement already rejected','replacement rejected after play',
                            'replacement dropped after play','paused replacement overwritten',
                            'empty replacement overwritten','next replacement load rejected')
        ready_tail = failure == 'ready tail after stream error'
        _, report, response = fixture(count=4 if retry else 3)
        order = report['tracks']
        ids = {track['id']: record_id(index) for index, track in enumerate(order)}
        for track in order:
            track['id'] = ids[track['id']]
            track['engine'] = {'selection_id': track['id'].removeprefix('virtualdj:')}
        for item in response['selections']:
            item['trackId'] = ids[item['trackId']]
        for item in response['transitions']:
            item['fromId'], item['toId'] = ids[item['fromId']], ids[item['toId']]
        report['fingerprint'] = cue_planner.fingerprint(order)
        session.update(candidates=order)
        initial = order[:2] if ready_tail else order
        session.plan([track['id'] for track in initial], seconds=30)
        if retry:
            session.state['setlist']['sourceById'] = {track['id']: 'planner' for track in order}
        review = ai_mix.validate_plan(response, report, 30)
        plan = cue_planner.compile_plan(review, report, order, 30)
        if ready_tail:
            initial_report = {**report, 'tracks':initial, 'fingerprint':cue_planner.fingerprint(initial)}
            initial_response = {**response, 'selections':response['selections'][:2],
                                'transitions':response['transitions'][:1]}
            initial_review = ai_mix.validate_plan(initial_response, initial_report, 30)
            initial_plan = cue_planner.compile_plan(initial_review, initial_report, initial, 30)
        else:
            initial_report, initial_review, initial_plan = report, review, plan
        session.update(analysis=initial_report, aiReview=initial_review, executionPlan={**initial_plan, 'applied': True})

        def inject_drop():
            active = 2 if ready_tail else 1
            if (session.state['phase'] != 'playing' or not peer.decks[active]['playing']
                    or peer.decks[active]['beat'] < 75):
                return
            peer.inject_drop = None
            if failure == 'clock read timeout':
                peer.clock_timeouts = 1
                return
            peer.decks[active].update(playing=False, error=failure != 'manual pause')
            if failure == 'stop':
                session.stop()
            elif failure == 'foreign deck':
                peer.decks[3].update(id='foreign', playing=True)
            elif failure in ('replacement already rejected','paused replacement overwritten','next replacement load rejected'):
                peer.decks[2]['error'] = True
            elif failure == 'background observed stream error':
                self.assertIsNotNone(session.tempo_ramp.row)
                session.service_telemetry(peer, refresh=True)
            elif ready_tail:
                session.update(queuedUpdate={'id':'measured-tail','status':'ready','tracks':order,
                               'protectedIds':[track['id'] for track in initial],
                               'prepared':{'analysis':report,'aiReview':review,'executionPlan':plan}})

        if failure:
            peer.inject_drop = inject_drop
        if failure == 'stop before promotion':
            peer.before_promote = session.stop

        def prepare(client,track,deck,bpm,**options):
            occupied = getattr(session._preparation_authority,'failed_occupant',None)
            if track['id'] == record_id(2) and deck == 2 and failure in (
                    'paused replacement overwritten','empty replacement overwritten'):
                peer.decks[2].update(id='operator',error=False)
            if occupied is not None:
                expected = 'virtualdj:'+occupied[1] if occupied[1] is not None else None
                if occupied[0] != deck or peer.decks[deck]['id'] != expected:
                    raise PlaybackError('The guarded incoming target changed.')
                self.assertTrue(options['measured_rearm'])
            peer.prepare(client,track,deck,bpm,**options)
            if track['id'] == record_id(2) and deck == 2 and failure == 'next replacement load rejected':
                peer.decks[2].update(id=None,error=True)
                raise NativeStreamRejected('Replacement cleared during a failed load.',failed_occupant=(2,None))

        with (patch.object(session, 'verify_analysis_receipts'),
              patch.object(session, 'prepare_deck', side_effect=prepare),
              patch.object(session, 'choose_rotation', return_value=rotation),
              patch.object(session, 'sleep', side_effect=peer.sleep),
              patch('hyphy_engine.vdj_session.time.monotonic', side_effect=lambda: peer.now),
              patch('hyphy_engine.vdj_session.time.time', side_effect=lambda: peer.now),
              patch('hyphy_engine.rolling_queue.RollingQueue') as rolling):
            def finish_fixture(worker, _slack, **_options):
                if worker.state['index'] == len(worker.state['order']) - 1:
                    worker.update(rollingQueue=None)

            rolling.return_value.tick.side_effect = finish_fixture
            session.start(rolling_queue=retry)
            session.worker.join(3)
            self.assertFalse(session.worker.is_alive())
        return session.snapshot(), peer

    def test_four_deck_start_and_mix_with_empty_standby_clock_rows(self):
        result, peer = self.run_set(rotation=deck_rotation.FOUR)
        self.assertEqual(result['phase'], 'completed', result['message'])
        self.assertEqual(peer.prepared, [(1, record_id(0)), (2, record_id(1)), (3, record_id(2))])
        self.assertEqual([action for action in peer.actions if action.kind.startswith('start')],
                         [Action('start', 1), Action('start_synced', 2), Action('start_synced', 3)])
        self.assertEqual(len([row for row in result['transitions'] if row['verified']]), 2)

    def test_operator_pause_does_not_start_the_next_record(self):
        result, peer = self.run_set('manual pause')
        self.assertEqual(result['index'], 0)
        self.assertEqual([action for action in peer.actions if action.kind.startswith('start')], [Action('start', 1)])
        self.assertEqual(peer.switches, [])
        self.assertEqual(peer.crossfader, 0)

    def test_missing_clock_sample_recovers_without_skips_or_repeated_play(self):
        result, peer = self.run_set('clock read timeout')
        self.assertEqual(result['phase'], 'completed', result['message'])
        self.assertEqual(peer.switches, [])
        self.assertEqual(len([row for row in result['transitions'] if row['verified']]), 2)
        self.assertEqual(len([action for action in peer.actions if action.kind.startswith('start')]), 3)

    def test_background_tempo_read_yields_to_the_stream_recovery_worker(self):
        result, peer = self.run_set('background observed stream error')
        self.assertEqual(result['phase'], 'completed', result['message'])
        self.assertEqual([action for action in peer.actions if action.kind.startswith('start')],
                         [Action('start', 1), Action('start', 2), Action('start_synced', 1)])
        self.assertEqual(len([row for row in result['events'] if row['kind'] == 'stream-recovered']), 1)

    def preload_fixture(self, peer, *, replay=True):
        session = DJSession(Lock(),playback=peer)
        self.addCleanup(session.crate.close)
        tracks = [{'id':record_id(index),'title':str(index),'artist':'Fixture','bpm':155,'camelot':'2A',
                   'engine':{'selection_id':record_id(index).removeprefix('virtualdj:')},'engineChecked':True}
                  for index in range(2)]
        cue = {'id':'chosen-cue','trackId':tracks[1]['id'],'entryBeat':16,'entrySeconds':16*60/155,
               'recordingDuration':240,'replayVerified':replay}
        applied = {'id':'applied','applied':True,'selections':[{},cue]}
        session.pair_decks = (1,2)
        session.update(order=tracks,index=0,phase='playing',active=True,startedAt=1,
                       rollingQueue={'status':'ready'},executionPlan=applied,
                       analysis={'tracks':[{'id':tracks[1]['id'],'cueCandidates':[dict(cue)]}]})
        peer.decks[1].update(id=tracks[0]['id'],playing=False,error=True,beat=85)
        peer.decks[2].update(id=tracks[1]['id'],playing=False,beat=0)
        return session,tracks,applied

    def test_preload_wakeup_needs_an_exact_paused_pair_current_route_and_replay(self):
        for change in ('none','still-playing','manual-pause','wrong-deck','spare-play','fader',
                       'incoming-error','replay','changed-cue','revoked'):
            with self.subTest(change=change):
                peer = PlaybackPeer()
                session,tracks,plan = self.preload_fixture(peer,replay=change!='replay')
                if change=='still-playing':
                    peer.decks[1].update(playing=True,error=False)
                elif change=='manual-pause':
                    peer.decks[1]['error'] = False
                elif change=='wrong-deck':
                    peer.decks[2]['id'] = 'operator-cue'
                elif change=='spare-play':
                    peer.decks[3]['playing'] = True
                elif change=='fader':
                    peer.crossfader = .2
                elif change=='incoming-error':
                    peer.decks[2]['error'] = True
                elif change=='changed-cue':
                    session.state['analysis']['tracks'][0]['cueCandidates'][0]['entrySeconds'] += 2
                observed = session.telemetry(peer,clock_only=True)
                scoped = session._preparation_authority
                with session.observe_preload_stream_loss(peer,(1,2),tracks,plan,1):
                    if change=='revoked':
                        session._transport_generation += 1
                    with patch.object(session,'read',wraps=session.read) as read:
                        self.assertEqual(scoped.preload_stream_loss(observed),change=='none')
                        unused = read.call_count
                        self.assertFalse(scoped.preload_stream_loss(observed))
                        self.assertEqual(read.call_count,unused)
                        if change=='still-playing':
                            read.assert_not_called()
                    self.assertEqual(getattr(scoped,'preload_stream_confirmed',False),change=='none')
                    if change=='none':
                        session._transport_generation += 1
                        with self.assertRaisesRegex(PlaybackError,'lost playback ownership'):
                            session.execute(peer,Action('start',2))
                self.assertIsNone(scoped.preload_stream_loss)
                self.assertFalse(scoped.preload_stream_confirmed)
                self.assertEqual(peer.actions,[])
                self.assertEqual(peer.switches,[])

    def test_preload_metadata_wait_only_accelerates_after_confirmed_load(self):
        for state in ('new-load','prior-occupant','unverified-cue','unconfirmed-load'):
            with self.subTest(state=state):
                peer = PlaybackPeer()
                session,tracks,plan = self.preload_fixture(peer,replay=state!='unverified-cue')
                if state!='prior-occupant':
                    peer.decks[2]['id'] = None
                timestamps = []
                read = session.read

                def metadata(client, field, deck=None, argument=None):
                    if field=='key':
                        return 'Am'
                    if field=='first_beat_ms':
                        timestamps.append(peer.now)
                        return 0
                    return read(client,field,deck,argument)

                def load(client, track, deck, **_options):
                    peer.decks[deck]['id'] = track['id']
                    session.wait_observed(client,.2)
                    self.assertFalse(getattr(session._preparation_authority,'preload_stream_confirmed',False))
                    if state=='unconfirmed-load':
                        raise PlaybackReadTimeout('No exact Load receipt.')

                with (session.observe_preload_stream_loss(peer,(1,2),tracks,plan,1),
                      patch('hyphy_engine.vdj_session.time.monotonic',side_effect=lambda:peer.now),
                      patch('hyphy_engine.vdj_session.time.time',side_effect=lambda:peer.now),
                      patch.object(session,'sleep',side_effect=peer.sleep),
                      patch.object(session,'read',side_effect=metadata),
                      patch.object(session,'execute'),
                      patch.object(session,'load',side_effect=load)):
                    if state=='unconfirmed-load':
                        with self.assertRaises(PlaybackReadTimeout):
                            session.analyze_deck(peer,tracks[1],2)
                        self.assertEqual(timestamps,[])
                    else:
                        result = session.analyze_deck(peer,tracks[1],2)
                        self.assertEqual(result['id'],tracks[1]['id'])
                        self.assertEqual(len(timestamps),4)
                        elapsed = timestamps[-1]-timestamps[0]
                        if state=='new-load':
                            self.assertLess(elapsed,1)
                            for first,second in zip(timestamps,timestamps[1:]):
                                self.assertGreaterEqual(second-first+.000001,.2)
                        else:
                            self.assertAlmostEqual(elapsed,1.8)
                self.assertEqual(peer.actions,[])
                self.assertEqual(peer.switches,[])

    def test_preload_rechecks_the_physical_pair_before_each_cue_write(self):
        for change in ('spare-play','fader','resumed','error-cleared','second-write','unchanged'):
            with self.subTest(change=change):
                peer = PlaybackPeer()
                session,tracks,plan = self.preload_fixture(peer)
                reading = session.telemetry(peer,clock_only=True)

                def dispatch(*actions):
                    peer.actions.extend(actions)
                    if change=='second-write':
                        peer.crossfader = .2

                with (session.observe_preload_stream_loss(peer,(1,2),tracks,plan,1),
                      patch.object(peer,'execute',side_effect=dispatch),
                      patch.object(session,'match_tempo') as match):
                    self.assertTrue(session._preparation_authority.preload_stream_loss(reading))
                    if change=='spare-play':
                        peer.decks[3]['playing'] = True
                    elif change=='fader':
                        peer.crossfader = .2
                    elif change=='resumed':
                        peer.decks[1].update(playing=True,error=False)
                    elif change=='error-cleared':
                        peer.decks[1]['error'] = False
                    else:
                        peer.decks[2]['beat'] = plan['selections'][1]['entryBeat']
                    args = peer,tracks[1],2,155
                    options = dict(cue=plan['selections'][1],checked=tracks[1])
                    if change=='unchanged':
                        session.prepare_deck(*args,**options)
                        match.assert_called_once()
                    else:
                        with self.assertRaisesRegex(PlaybackError,'native decks or route changed'):
                            session.prepare_deck(*args,**options)
                        match.assert_not_called()
                expected = [Action('key_lock',2),Action('seek_first_beat',2)]
                if change=='unchanged':
                    cue = plan['selections'][1]
                    expected.append(Action('seek_fraction',2,(cue['entrySeconds']/cue['recordingDuration'],)))
                elif change!='second-write':
                    expected = []
                self.assertEqual(peer.actions,expected)
                self.assertEqual(peer.switches,[])

    def test_stream_drop_at_tail_uses_an_existing_measured_queue_revision(self):
        result, peer = self.run_set('ready tail after stream error')
        self.assertEqual(result['phase'], 'completed', result['message'])
        self.assertEqual([action for action in peer.actions if action.kind.startswith('start')],
                         [Action('start', 1), Action('start_synced', 2), Action('start', 1)])
        self.assertEqual([row['trackId'] for row in result['events'] if row['kind'] == 'stream-recovered'], [record_id(2)])

    def test_explicit_stop_supersedes_a_failed_stream(self):
        result, peer = self.run_set('stop')
        self.assertEqual(result['phase'], 'stopped', result['message'])
        self.assertEqual([action for action in peer.actions if action.kind.startswith('start')], [Action('start', 1)])
        self.assertEqual(peer.switches, [])
        self.assertFalse(any(deck['playing'] for deck in peer.decks.values()))

    def test_failed_stream_does_not_open_the_fader_with_a_foreign_deck_playing(self):
        result, peer = self.run_set('foreign deck')
        self.assertEqual(result['index'], 0)
        self.assertEqual([action for action in peer.actions if action.kind.startswith('start')], [Action('start', 1)])
        self.assertTrue(peer.decks[3]['playing'])
        self.assertEqual(peer.crossfader, 0)

    def test_failed_audible_stream_plays_one_successor_and_continues_the_set(self):
        result, peer = self.run_set('stream error')
        self.assertEqual(result['phase'], 'completed', result['message'])
        self.assertEqual(peer.prepared, [(1, record_id(0)), (2, record_id(1)), (1, record_id(2))])
        self.assertEqual([action for action in peer.actions if action.kind.startswith('start')],
                         [Action('start', 1), Action('start', 2), Action('start_synced', 1)])
        self.assertIn(Action('set_crossfader', args=(1.0,)), peer.actions)
        expected = ((1, 2), (record_id(0), record_id(1)), 4)
        self.assertEqual(peer.switches, [(*expected, False), (*expected, True)])
        self.assertEqual(len([event for event in result['events'] if event['kind'] == 'stream-recovered']), 1)
        self.assertEqual([(row['from'], row['to']) for row in result['transitions'] if row['verified']],
                         [(record_id(1), record_id(2))])

    def test_never_promotes_or_repeats_a_start_without_clock_or_dispatch_proof(self):
        for failure in ('stationary successor', 'unconfirmed dispatch'):
            with self.subTest(failure=failure):
                result, peer = self.run_set(failure)
                self.assertEqual(result['index'], 0)
                self.assertEqual(peer.actions.count(Action('start', 2)), 1)
                self.assertEqual([switch[-1] for switch in peer.switches], [False])
                self.assertEqual(peer.crossfader, 0)

    def test_stop_revokes_the_fader_promotion_after_a_successor_starts(self):
        result, peer = self.run_set('stop before promotion')
        self.assertEqual(result['phase'], 'stopped', result['message'])
        self.assertEqual(peer.actions.count(Action('start', 2)), 1)
        self.assertEqual(peer.crossfader, 0)
        self.assertFalse(any(deck['playing'] for deck in peer.decks.values()))

    def test_definitively_rejected_replacement_is_omitted_in_queue_order(self):
        for failure in ('replacement already rejected','replacement rejected after play','replacement dropped after play'):
            with self.subTest(failure=failure):
                result, peer = self.run_set(failure)
                self.assertEqual(result['phase'], 'completed', result['message'])
                self.assertEqual([track['id'] for track in result['order']], [record_id(i) for i in (0, 2, 3)])
                self.assertEqual(peer.prepared, [(1, record_id(0)), (2, record_id(1)),
                                                 (2, record_id(2)), (1, record_id(3))])
                self.assertEqual([(row['from'], row['to']) for row in result['transitions'] if row['verified']],
                                 [(record_id(2), record_id(3))])
                promoted = [switch[1][1] for switch in peer.switches if switch[-1]]
                self.assertEqual(promoted, [record_id(2)])

    def test_guarded_replacement_preserves_a_manually_loaded_paused_record(self):
        for failure in ('paused replacement overwritten','empty replacement overwritten'):
            with self.subTest(failure=failure):
                result, peer = self.run_set(failure)
                self.assertIn('guarded incoming target changed',result['message'])
                self.assertEqual(peer.decks[2]['id'],'operator')
                self.assertEqual(peer.prepared,[(1,record_id(0)),(2,record_id(1))])
                self.assertEqual(result['index'],0)
                self.assertEqual(result['transitions'],[])
                self.assertFalse(any(switch[-1] for switch in peer.switches))

    def test_two_confirmed_rejections_keep_the_next_prepared_recording_in_order(self):
        result, peer = self.run_set('next replacement load rejected')
        self.assertEqual(result['phase'],'completed',result['message'])
        self.assertEqual([track['id'] for track in result['order']],[record_id(0),record_id(3)])
        self.assertEqual([row['trackId'] for row in result['events'] if row['kind']=='queue-skipped'],
                         [record_id(1),record_id(2)])
        self.assertEqual(peer.prepared,[(1,record_id(0)),(2,record_id(1)),(2,record_id(2)),(2,record_id(3))])
        self.assertEqual([switch[1][1] for switch in peer.switches if switch[-1]],[record_id(3)])
        self.assertEqual(result['transitions'],[])


class NativeGuardPeer:
    def __init__(self):
        self.locators = {1: 'netsearch://bp1', 2: 'netsearch://bp2'}
        self.variables = {}
        self.receipt_offset = 1
        self.scripts = []

    def send(self, script):
        action, name, value = script.split()
        assert action == 'set_var'
        self.variables[name] = int(value)

    def send_text(self, script, value):
        action, name = script.split()
        assert action == 'set_var'
        self.variables[name] = value

    def query(self, script, _kind):
        if script.startswith('get_var '):
            return str(self.variables[script.split()[1]])
        _, deck, action = script.split()
        assert action == 'get_filepath'
        return self.locators[int(deck)]

    def dispatch(self, script):
        self.scripts.append(script)
        name = "'$hyphy_overlap'" if '$hyphy_overlap' in script else "'$hyphy_stream'"
        self.variables[name] += self.receipt_offset


class ShortOverlapRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.peer = PlaybackPeer()
        self.session = DJSession(Lock(),playback=self.peer)
        self.addCleanup(self.session.crate.close)
        self.tracks = [{'id':record_id(index),'title':str(index)} for index in range(2)]
        for index, track in enumerate(self.tracks,1):
            self.peer.decks[index].update(id=track['id'],playing=index==1,error=index==2,beat=85)
        self.peer.crossfader = .4
        self.session.pair_decks = (1,2)
        self.session.update(order=self.tracks,index=0,phase='mixing',active=True,startedAt=1,
                            rollingQueue={'status':'ready'},entryCadence=[30,60],
                            executionPlan={'id':'applied','applied':True})
        handoff = NativeHandoff(self.session.q,self.session.send,self.session.sleep)
        handoff.short_fade = {'phase':'overlap','hold':.4,'end':1}
        handoff.dispatched = True
        handoff.play_confirmed_at = 1
        handoff.ramps = {'crossfade':1}
        mixer = TransitionMixer(self.session.q,self.session.send)
        mixer.outgoing,mixer.incoming,mixer.lead_mode = 1,2,'frequency-eq'
        mixer.armed = {1:mixer.read(self.peer,1)}
        mixer.ramps = {'out_low':1,'out_mid':1,'in_level':2}
        self.peer.controls[1].update(eq_low_freq=0,eq_mid_freq=0)
        self.session.handoff,self.session.mixer = handoff,mixer
        self.scope = self.session.timed_play_retry_scope(),self.session._transport_generation
        self.peer.guarded_overlap_restore = Mock(side_effect=self.apply)

    def apply(self, pair, ids, count, *, hold, observed, restore, ramps, dispatch):
        self.assertEqual((pair,ids,count,hold),((1,2),(record_id(0),record_id(1)),4,.4))
        self.assertEqual((observed['eq_low_freq'],observed['eq_mid_freq']),(0,0))
        dispatch(tuple([*(Action('cancel_ramp',deck,(f'hyphy_engine_{name}',)) for name,deck in ramps),
                        *(Action('set_control',1,(name,value)) for name,value in restore.items()),
                        Action('set_crossfader',args=(0,))]))
        self.peer.decks[1]['beat'] += .2

    def recover(self):
        return self.session.recover_short_overlap(self.peer,(1,2),self.tracks,self.scope)

    def test_failed_paused_incoming_restores_only_the_advancing_outgoing_deck(self):
        self.assertTrue(self.recover())
        self.assertEqual(self.peer.crossfader,0)
        self.assertTrue(self.peer.decks[1]['playing'])
        self.assertFalse(self.peer.decks[2]['playing'])
        self.assertEqual([self.peer.controls[1][name] for name in ('eq_low_freq','eq_mid_freq','eq_high_freq')],[.5]*3)
        self.assertEqual(self.session.state['transitions'],[])
        self.assertEqual(self.session.state['phase'],'playing')
        self.assertEqual(self.session.availability.snapshot()[0]['trackId'],record_id(1))
        self.assertEqual([action.kind for action in self.peer.actions].count('set_crossfader'),1)
        self.assertFalse(any(action.kind in ('pause','start','start_synced') for action in self.peer.actions))

    def test_hold_stop_uncertain_final_dispatch_and_manual_changes_prevent_writes(self):
        for condition in ('held','wrong fader','foreign playing deck','incoming still playing','incoming no error',
                          'final attempted','operator eq','different outgoing','outgoing lost stream'):
            with self.subTest(condition=condition):
                session, peer = self.session,self.peer
                try:
                    if condition == 'held': session.state['copilot']['held'] = True
                    if condition == 'wrong fader': peer.crossfader = .3
                    if condition == 'foreign playing deck': peer.decks[3]['playing'] = True
                    if condition == 'incoming still playing': peer.decks[2]['playing'] = True
                    if condition == 'incoming no error': peer.decks[2]['error'] = False
                    if condition == 'final attempted': session.handoff.short_fade_final_attempted = True
                    if condition == 'operator eq': peer.controls[1]['eq_low_freq'] = .72
                    if condition == 'different outgoing': peer.decks[1]['id'] = record_id(2)
                    if condition == 'outgoing lost stream': peer.decks[1]['error'] = True
                    self.assertFalse(self.recover())
                    self.peer.guarded_overlap_restore.assert_not_called()
                    self.assertEqual(self.peer.actions,[])
                finally:
                    session.state['copilot']['held'] = False
                    peer.crossfader = .4
                    peer.decks[3]['playing'] = peer.decks[2]['playing'] = False
                    peer.decks[2]['error'] = True
                    session.handoff.short_fade_final_attempted = False
                    peer.controls[1]['eq_low_freq'] = 0
                    peer.decks[1]['id'] = record_id(0)
                    peer.decks[1]['error'] = False
        self.session.cancel.set()
        with self.assertRaises(Cancelled):
            self.recover()
        self.assertEqual(self.peer.actions,[])

    def test_hold_after_receipt_preparation_revokes_the_mixer_dispatch(self):
        def request_hold(*args,**kwargs):
            self.session.state['copilot']['held'] = True
            self.apply(*args,**kwargs)

        self.peer.guarded_overlap_restore.side_effect = request_hold
        self.assertFalse(self.recover())
        self.assertEqual(self.peer.actions,[])

    def test_lost_recovery_receipt_never_replays_the_mixer_or_skips_the_recording(self):
        def lose_receipt(*args,**kwargs):
            self.apply(*args,**kwargs)
            raise PlaybackReadTimeout('Recovery receipt missing.')

        self.peer.guarded_overlap_restore.side_effect = lose_receipt
        with self.assertRaises(PlaybackReadTimeout):
            self.recover()
        self.assertEqual(self.peer.guarded_overlap_restore.call_count,1)
        self.assertEqual(self.session.availability.snapshot(),[])
        self.assertEqual(self.session.state['transitions'],[])


class VirtualDJStreamGuardTests(unittest.TestCase):
    def test_recovery_can_cut_from_b_into_a_while_physical_spares_are_guarded(self):
        peer = NativeGuardPeer()
        connection = VirtualDJConnection(peer)
        for promote in (False, True):
            connection.guarded_stream_switch((2, 1), (record_id(1), record_id(0)), 4,
                                             promote=promote, dispatch=peer.dispatch)
        start, promote = peer.scripts
        for script in peer.scripts:
            self.assertIn('deck 2 deck_has_error', script)
            self.assertIn('deck 3 play ?', script)
            self.assertIn('deck 4 play ?', script)
            self.assertIn('param_equal `crossfader` 100%', script)
            self.assertIn('param_equal `deck 1 get_filepath` `get_var ', script)
            self.assertIn('param_equal `deck 2 get_filepath` `get_var ', script)
            self.assertNotIn('netsearch://', script)
        self.assertTrue(all(not isinstance(value, str) for value in peer.variables.values()))
        self.assertIn('deck 1 play &', start)
        self.assertIn('crossfader 0% &', promote)
        self.assertNotIn('deck 1 play &', promote)

    def test_native_dispatch_is_never_retried_with_unknown_receipt(self):
        peer = NativeGuardPeer()
        peer.receipt_offset = 0
        connection = VirtualDJConnection(peer)
        with self.assertRaises(PlaybackError):
            connection.guarded_stream_switch((1, 2), (record_id(0), record_id(1)), 4,
                                             dispatch=peer.dispatch)
        self.assertEqual(len(peer.scripts), 1)

    def test_native_overlap_guard_restores_outgoing_without_any_transport_command(self):
        peer = NativeGuardPeer()
        connection = VirtualDJConnection(peer)
        connection.guarded_overlap_restore((1,2),(record_id(0),record_id(1)),4,hold=.4,
            observed={'eq_low_freq':0,'eq_mid_freq':0,'eq_high_freq':.5,'level':1},
            restore={'eq_low_freq':.5,'eq_mid_freq':.5},
            ramps=(('crossfade',1),('out_low',1),('out_mid',1),('in_level',2)),dispatch=peer.dispatch)
        script, = peer.scripts
        self.assertIn('param_equal `crossfader` 40%',script)
        self.assertIn('deck 2 deck_has_error ?',script)
        self.assertIn('deck 1 deck_has_error ?',script)
        for deck in (2,3,4):
            self.assertIn(f'deck {deck} play ?',script)
        self.assertIn("deck 1 repeat_stop 'hyphy_engine_crossfade'",script)
        self.assertIn('deck 1 eq_low_freq 50.0000% & deck 1 eq_mid_freq 50.0000% & crossfader 0%',script)
        self.assertNotIn(' play &',script)
        self.assertNotIn(' pause &',script)
        self.assertNotIn('netsearch://',script)
        self.assertTrue(all(not isinstance(value,str) for value in peer.variables.values()))


if __name__ == '__main__':
    unittest.main()

"""Native grid-anchor regression; simulated readbacks, real measured cue policy."""
from contextlib import contextmanager
import threading
import unittest
from unittest.mock import patch

from hyphy_engine import ai_mix, copilot_commands, cue_planner, tempo_planner
from hyphy_engine.background_analysis import OptionalCueBudgetReached
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.opening_successor import OpeningSuccessor
from hyphy_engine.playback import PlaybackReadTimeout
from hyphy_engine.playlists import cadence_for_preparation
from test_cue_planner import fixture
from hyphy_engine.vdj_catalog import identity
from hyphy_engine.vdj_session import DJSession


class PausedGridPeer:
    """A fixed native grid can begin before the first playable sample."""
    locator = '/fixture/negative-grid-anchor.flac'

    def __init__(self, anchor=-.002, negative_at=None, duration=400, bpm=155):
        self.anchor = anchor
        self.bpm = bpm
        self.duration = duration
        self.position = anchor
        self.beat = 0
        self.commands = []
        self.readbacks = []
        self.negative_at = negative_at
        self.stage = 'anchor'
        self.playing = False
        self.volume = 0
        self.pfl = False
        self.wrong_recording = False

    def query(self, script, kind=None):
        fixed = {'get_decks': 4, 'deck 3 get_deck': 3,
                 'deck 3 play': self.playing, 'deck 3 volume': self.volume,
                 'deck 3 pfl': self.pfl,
                 'deck 3 get_filepath': 'changed.flac' if self.wrong_recording else self.locator}
        if script in fixed:
            return fixed[script]
        if script == 'deck 3 get_beatpos':
            return self.beat
        if script == 'deck 3 get_time elapsed absolute':
            seconds = -.001 if self.negative_at == self.stage else self.position
            self.readbacks.append((self.stage, seconds))
            return seconds * 1000
        raise AssertionError(f'Unexpected native query: {script}')

    def send(self, script):
        self.commands.append(script)
        if script == 'deck 3 goto_first_beat':
            self.position, self.beat, self.stage = self.anchor, 0, 'anchor'
            return
        prefix = 'deck 3 goto '
        if not script.startswith(prefix):
            raise AssertionError(f'Unexpected native mutation: {script}')
        amount = script[len(prefix):]
        if amount.startswith('+'):
            self.beat = float(amount)
            self.position = self.anchor + self.beat * 60 / self.bpm
            self.stage = 'candidate'
        elif amount.endswith('%'):
            self.position = float(amount[:-1]) * self.duration / 100
            self.beat = (self.position - self.anchor) * self.bpm / 60
            self.stage = 'replay'
        else:
            raise AssertionError(f'Unexpected native seek: {script}')


class PlaylistGridPeer(PausedGridPeer):
    def __init__(self, *, runway=True, misses_replay=False, foreign=False):
        super().__init__(bpm=126.)
        self.runway = runway
        self.misses_replay = misses_replay
        self.foreign = foreign
        self.optional = False

    @contextmanager
    def optional_midtrack_cues(self):
        self.optional = self.runway
        try:yield self.runway
        finally:self.optional = False

    def query(self, script, kind=None):
        observed = super().query(script,kind)
        if (self.optional and self.stage=='replay' and abs(self.beat-140)<.03
                and script=='deck 3 get_beatpos'):
            if self.foreign:self.wrong_recording=True
            if self.misses_replay:return observed+4
        return observed

class NativeCueAnchorTests(unittest.TestCase):
    def measure(self, peer, seconds=30, *, silent_range=None, variable_tempo=False, track_id=None, **options):
        rows, report, _ = fixture(count=1)
        if silent_range is not None:
            lo, hi = silent_range
            for row in rows:
                if lo<=row['seconds']<hi:
                    row.update(rmsDb=-70,lowDb=-75,highDb=-80)
        report['tracks'][0].update(duration=peer.duration,bpm=peer.bpm,variableTempo=variable_tempo)
        if track_id is not None:
            report['tracks'][0]['id'] = track_id
        track = {**report['tracks'][0], 'engine': {'selection_id': identity(peer.locator)}}
        session = DJSession(threading.Lock())
        with patch('hyphy_engine.cue_planner.measured_rows', return_value=rows), patch.object(session, 'sleep'):
            return session.measure_cues(peer, track, report['tracks'][0], peer.bpm, seconds, deck=3, **options)

    def test_fixed_playlist_sixty_second_exit_adds_one_full_window_only_after_native_replay(self):
        timing = {'playlistId':'fixture-playlist','index':6,'interval':60,'bpm':122.625}
        existing = PlaylistGridPeer()
        baseline = self.measure(existing,60,timed=True)
        self.assertEqual((baseline[0]['entryBeat'],baseline[0]['exitBeat']), (16,144))
        measured = PlaylistGridPeer()
        result = self.measure(measured,60,timed=True,playlist_cadence=timing)
        self.assertEqual(result[:-1],baseline)
        self.assertEqual(measured.commands[:len(existing.commands)],existing.commands)
        self.assertEqual(len(measured.commands)-len(existing.commands),8)
        candidate=result[-1]
        self.assertEqual((candidate['entryBeat'],candidate['exitBeat'],candidate['endBeat']), (16,140,204))
        self.assertEqual(candidate['maxBlendBeats'],64)
        self.assertEqual(candidate['playlistCadence'],{**timing,'entryCandidateId':baseline[0]['id']})
        self.assertTrue(candidate['replayVerified'] and candidate['exitReplayVerified'])
        self.assertEqual(len(candidate['bassBars']['exit']),16)
        self.assertEqual(len(candidate['highBars']['exit']),16)
        self.assertEqual(candidate['exit']['silentFraction'],0)
        for peer in (PlaylistGridPeer(runway=False),PlaylistGridPeer(misses_replay=True)):
            self.assertEqual(self.measure(peer,60,timed=True,playlist_cadence=timing),baseline)
        with self.assertRaisesRegex(BridgeError,'recording changed'):
            self.measure(PlaylistGridPeer(foreign=True),60,timed=True,playlist_cadence=timing)
        already_fit = PlaylistGridPeer()
        self.assertEqual(self.measure(already_fit,60,timed=True,playlist_cadence={**timing,'bpm':127}),baseline)
        self.assertEqual(already_fit.commands,existing.commands)

    def test_playlist_append_recompiled_at_a_slower_tempo_reuses_verified_earlier_exit(self):
        # The exact current tail is already compiled at 126 BPM. A subsequent
        # key recheck releases that future tail and compiles a real slower exit.
        session = DJSession(threading.Lock())
        samples, report, proposed = fixture(3,seconds=60)
        records = [{**row,'bpm':bpm} for row,bpm in zip(report['tracks'],(126.,120.,122.))]
        for record, source in zip(records,report['tracks']):
            source['bpm'] = record['bpm']
        new_source = report['tracks'].pop()
        proposed['selections'].pop()
        proposed['transitions'].pop()
        proposed['transitions'][0]['blendBeats'] = 8
        report.update(targetBpm=126.,entryCadence=[60],tempoVersion=tempo_planner.VERSION,
                      frozenTempo=[{'trackId':row['id'],'fromBpm':126.,'toBpm':126.,'startOffsetBeats':4,
                                    'durationBeats':0,'settleBeats':8,'maxPitchPercent':8}
                                   for row in records[:2]],fingerprint=cue_planner.fingerprint(report['tracks']))
        review = ai_mix.validate_plan(proposed,report,60)
        previous = cue_planner.compile_plan(review,report,records[:2],60)
        previous['applied'] = True
        state = {**session.snapshot(),'order':records[:2],'executionPlan':previous,'analysis':report,'aiReview':review,
                 'playlist':{'id':'fixture-playlist'},'playlistOwnsQueue':True,'active':True,'entryCadence':[60],
                 'entryCadenceRevision':'fixture-clock-revision','secondsPerTrack':60,'mixStyle':'phrase'}
        pending = {'tracks':records,'playlistId':'fixture-playlist','reason':'Prepare the exact successor.'}
        timing = cadence_for_preparation(state,pending,records[-1],'fixture-playlist')
        self.assertEqual(timing['bpm'],126)
        self.assertTrue(timing['routePreview'])
        new_peer = PlaylistGridPeer()
        new_peer.bpm = 122.
        cues = self.measure(new_peer,60,timed=True,track_id=records[-1]['id'],playlist_cadence=timing)
        repaired = cues.pop()
        proof = {**repaired.pop('playlistCadence'),'cue':repaired}
        self.assertEqual((proof['bpm'],repaired['entryBeat'],repaired['exitBeat']), (122.625,16,140))
        self.assertNotIn('routePreview',proof)
        self.assertEqual(sum(command=='deck 3 goto +140' for command in new_peer.commands),1)
        evolved = {**new_source,'bpm':122.,'variableTempo':False,'cueCandidates':cues,'playlistCadenceExit':proof}
        order, prepared = session.fit_background_tracks(state,pending,records,[evolved],len(records)-1)
        adopted = {**state,**prepared,'order':order,'index':2}
        adopted['executionPlan']['applied'] = True
        self.assertEqual(adopted['executionPlan']['tempoSchedule'][-1]['fromBpm'],126)
        self.assertEqual(copilot_commands.retime(adopted,{'id':order[-1]['id'],'bpm':126,'beatPosition':42},
                                                 8,entry_interval=60)['mixAtBeat'],144)

        with patch.object(cue_planner,'read_scan',return_value=({'features':samples},'fixture')):
            _, recompiled = session.refresh_key_plan(adopted,{**order[1],'camelot':'6A'},1)
        recompiled['executionPlan']['applied'] = True
        program = {**adopted,**recompiled}
        schedule = program['executionPlan']['tempoSchedule']
        self.assertEqual((schedule[1]['fromBpm'],schedule[1]['toBpm'],schedule[1]['durationBeats']), (126,122.625,108))
        current = {'id':order[-1]['id'],'bpm':122.625,'beatPosition':42}
        for state_at_mix, exit_beat in ((program,140), ({**program,'entryCadenceRevision':'changed'},144)):
            window = copilot_commands.retime(state_at_mix,current,8,entry_interval=60)
            self.assertEqual((window['mixAtBeat'],window['fadeBeats']), (exit_beat,8))

        forecast_unusable = {**timing,'routePreview':{**timing['routePreview'],
            'prefix':{**timing['routePreview']['prefix'],'fromBpm':200.}}}
        no_projection = PlaylistGridPeer()
        no_projection.bpm = 122.
        ordinary = self.measure(no_projection,60,timed=True,track_id=records[-1]['id'],playlist_cadence=forecast_unusable)
        self.assertEqual(ordinary,cues)

    def test_timed_variable_outros_add_nearer_exit_without_losing_original_windows(self):
        class VariableGridPeer(PausedGridPeer):
            def __init__(self, *, lost_reply=False, foreign=False, runway=True, guard_read=None, guard_timeouts=1,
                         time_left=4, late_failure=None):
                super().__init__(anchor=.38, bpm=126.45527648925781)
                self.lost_reply = lost_reply
                self.foreign = foreign
                self.runway = runway
                self.guard_read = guard_read
                self.guard_timeouts = guard_timeouts
                self.in_optional_probe = False
                self.guard_replies_lost = 0
                self.time_left = time_left
                self.late_failure = late_failure

            @contextmanager
            def optional_midtrack_cues(self):
                self.in_optional_probe = self.runway
                try:
                    yield self.runway
                finally:
                    self.in_optional_probe = False

            def midtrack_cue_time_left(self):
                return self.time_left if self.in_optional_probe else 0

            def query(self, script, kind=None):
                if self.in_optional_probe and script == self.guard_read and self.guard_replies_lost < self.guard_timeouts:
                    self.guard_replies_lost += 1
                    self.wrong_recording = self.foreign
                    raise PlaybackReadTimeout('Optional ownership reply missing.')
                reading = super().query(script,kind)
                # The native coordinate differs beyond the grid region boundary.
                # Replay derives it from absolute time, independently of relative seeks.
                if script == 'deck 3 get_beatpos':
                    if self.lost_reply and self.stage == 'replay' and abs(self.beat - 112) < .03:
                        self.wrong_recording = self.foreign
                        raise PlaybackReadTimeout('Optional candidate reply missing.')
                    if self.in_optional_probe and self.stage=='replay' and abs(self.beat-240)<.03:
                        if self.late_failure=='expired':
                            raise OptionalCueBudgetReached()
                        if self.late_failure=='moved':
                            return reading+4
                        if self.late_failure=='foreign':
                            self.wrong_recording = True
                    if (self.in_optional_probe and self.stage=='replay' and abs(self.beat-208)<.03
                            and self.late_failure=='stale-intro'):
                        return reading+4
                    if self.beat > 320:
                        return reading + 4
                return reading

        def offsets(cues):
            return [cue['offsetBeats'] for cue in cues]

        # Production used a 32-beat fade window and ten attempts. The earliest
        # normally measured exits were exhausted by the time the draft arrived.
        ordinary = VariableGridPeer()
        baseline = self.measure(ordinary,timed=True,isolated=True,variable_tempo=True)
        peer = VariableGridPeer()
        result = self.measure(peer,timed=True,isolated=True,variable_tempo=True,reserve_midtrack_outros=True)
        self.assertEqual(result[:len(baseline)],baseline)
        self.assertEqual(peer.commands[:len(ordinary.commands)],ordinary.commands)
        self.assertEqual(offsets(result[len(baseline):]), [112,128,176])
        older_peer = VariableGridPeer(time_left=.9)
        legacy_optional = self.measure(older_peer,timed=True,isolated=True,variable_tempo=True,
                                       reserve_midtrack_outros=True)
        self.assertEqual(legacy_optional,result[:-1])
        self.assertEqual(older_peer.commands,peer.commands[:len(older_peer.commands)])
        self.assertEqual(len(peer.commands)-len(older_peer.commands),8)
        self.assertTrue(result[-1]['exitReplayVerified'])
        for failure in ('expired','moved','stale-intro'):
            with self.subTest(failure=failure):
                partial = self.measure(VariableGridPeer(late_failure=failure),timed=True,isolated=True,
                                       variable_tempo=True,reserve_midtrack_outros=True)
                self.assertEqual(partial,legacy_optional)
        with self.assertRaisesRegex(BridgeError,'recording changed'):
            self.measure(VariableGridPeer(late_failure='foreign'),timed=True,isolated=True,variable_tempo=True,
                         reserve_midtrack_outros=True)
        # A short deadline can require a distant measured window displaced in
        # the original implementation, despite its lower ranking score.
        kept = baseline[-3]['exitBeat']
        for cues in (baseline,result):
            exit_cue = copilot_commands.verified_outro(
                cues,kept-4,kept,16,allow_bar_shift=True,latest_beat=kept+16)
            self.assertEqual(exit_cue['exitBeat'],kept)
        self.assertTrue(all(cue['replayVerified'] for cue in result))
        self.assertTrue(all(command.startswith('deck 3 goto') for command in peer.commands))
        target = 143.999969
        needed = 203.8 + copilot_commands.HANDOFF_LEAD_BEATS
        nearer = copilot_commands.verified_outro(result,needed,target,8,allow_bar_shift=True)
        distant = copilot_commands.verified_outro(baseline,needed,target,8,allow_bar_shift=True)
        self.assertGreaterEqual(nearer['exitBeat'],needed)
        self.assertLess(nearer['exitBeat'],230)
        self.assertGreater(distant['exitBeat'] - nearer['exitBeat'],100)
        for fade in (8,16):
            later = copilot_commands.verified_outro(result,242.309,159.673,fade,allow_bar_shift=True)
            old = copilot_commands.verified_outro(legacy_optional,242.309,159.673,fade,allow_bar_shift=True)
            self.assertEqual(later['exitBeat'],244)
            self.assertGreater(old['exitBeat']-later['exitBeat'],100)
        fixed = self.measure(VariableGridPeer(),timed=True,isolated=True)
        self.assertEqual(self.measure(VariableGridPeer(),timed=True,isolated=True,
                                     reserve_midtrack_outros=True),fixed)
        missed = self.measure(VariableGridPeer(lost_reply=True),timed=True,isolated=True,
                              variable_tempo=True,reserve_midtrack_outros=True)
        self.assertEqual(missed,baseline)
        no_time = self.measure(VariableGridPeer(runway=False),timed=True,isolated=True,
                                variable_tempo=True,reserve_midtrack_outros=True)
        self.assertEqual(no_time,baseline)
        with self.assertRaisesRegex(BridgeError,'recording changed'):
            self.measure(VariableGridPeer(lost_reply=True,foreign=True),timed=True,isolated=True,
                         variable_tempo=True,reserve_midtrack_outros=True)
        for getter in ('deck 3 play','deck 3 get_filepath'):
            for count in (1,2):
                with self.subTest(getter=getter,count=count):
                    peer = VariableGridPeer(guard_read=getter,guard_timeouts=count)
                    kept = self.measure(peer,timed=True,isolated=True,variable_tempo=True,reserve_midtrack_outros=True)
                    self.assertEqual(peer.guard_replies_lost,count)
                    self.assertEqual(kept,baseline)
                    self.assertEqual(peer.commands,ordinary.commands)
            with self.assertRaisesRegex(BridgeError,'recording changed'):
                self.measure(VariableGridPeer(guard_read=getter,foreign=True),timed=True,isolated=True,
                             variable_tempo=True,reserve_midtrack_outros=True)

    def test_signed_opening_finds_earlier_verified_exit_and_preserves_later_cues(self):
        original = self.measure(PausedGridPeer(anchor=-.004,bpm=120),timed=True)
        self.assertEqual(original[0]['offsetBeats'],16)
        self.assertEqual(original[0]['spanBeats'],64)
        self.assertEqual(original[0]['exitBeat'],80)
        peer = PausedGridPeer(anchor=-.004,bpm=120)
        request = cue_planner.SoloOpeningCadence(0,30,120)
        cues = self.measure(peer,timed=True,solo_opening_cadence=request)
        early = cues[0]
        self.assertEqual((early['offsetBeats'],early['spanBeats'],early['exitBeat']),(16,44,60))
        self.assertAlmostEqual(early['exitSeconds'],29.996)
        self.assertTrue(early['replayVerified'] and early['exitReplayVerified'])
        self.assertEqual(cues[1:],original)
        self.assertTrue(all(command.startswith('deck 3 goto') for command in peer.commands))
        self.assertTrue(any(stage=='replay' and abs(position-29.996)<.01
                            for stage,position in peer.readbacks))
        self.assertEqual(copilot_commands.verified_outro(cues,50.8+8,60,8,allow_bar_shift=True)['exitBeat'],60)
        self.assertEqual(copilot_commands.verified_outro(cues,76,76,16,allow_bar_shift=True)['exitBeat'],80)
        cache = {'variableTempo':False,'bpm':120,'cueCandidates':original}
        self.assertFalse(cue_planner.cached_solo_opening_exit(cache,request))
        self.assertTrue(cue_planner.cached_solo_opening_exit(cache,cue_planner.SoloOpeningCadence(0,40,120)))

    def test_earlier_exit_replay_failure_keeps_original_safe_windows(self):
        class WrongExitPeer(PausedGridPeer):
            def query(self, script, kind=None):
                value = super().query(script,kind)
                if script=='deck 3 get_beatpos' and self.stage=='replay' and abs(self.position-29.996)<.01:
                    return value+1
                return value

        baseline = self.measure(PausedGridPeer(anchor=-.004,bpm=120),timed=True)
        peer = WrongExitPeer(anchor=-.004,bpm=120)
        request = cue_planner.SoloOpeningCadence(0,30,120)
        self.assertEqual(self.measure(peer,timed=True,solo_opening_cadence=request),baseline)
        otherwise_eligible = {**baseline[0],'cuePreparationScope':cue_planner.SOLO_OPENING_CUE_SCOPE,
                              'cueCandidates':baseline,'timedPreparation':True,'preparationSeconds':30}
        self.assertFalse(cue_planner.cached_cue_preparation(otherwise_eligible,30,True))
        otherwise_eligible.pop('cuePreparationScope')
        self.assertTrue(cue_planner.cached_cue_preparation(otherwise_eligible,30,True))

    def test_optional_exit_read_timeout_rechecks_owner_then_uses_ordinary_outros(self):
        class TimeoutPeer(PausedGridPeer):
            def __init__(self, fail, *, foreign=False, playing=False, command_failure=False):
                super().__init__(anchor=-.004,bpm=120)
                self.fail = fail
                self.foreign = foreign
                self.takes_spare = playing
                self.command_failure = command_failure
                self.failed = False

            def query(self, script, kind=None):
                value = super().query(script,kind)
                wanted = 'deck 3 '+self.fail
                if (self.stage=='replay' and abs(self.position-29.996)<.01 and not self.failed
                        and script==wanted):
                    self.failed = True
                    self.wrong_recording = self.foreign
                    self.playing = self.takes_spare
                    raise PlaybackReadTimeout('The optional native read had no reply.')
                return value

            def send(self, script):
                super().send(script)
                if self.command_failure and self.stage=='replay' and abs(self.position-29.996)<.01:
                    raise PlaybackReadTimeout('The optional seek dispatch is unconfirmed.')

        baseline = self.measure(PausedGridPeer(anchor=-.004,bpm=120),timed=True)
        request = cue_planner.SoloOpeningCadence(0,30,120)
        for getter in ('get_beatpos','get_time elapsed absolute'):
            with self.subTest(getter=getter):
                peer = TimeoutPeer(getter)
                self.assertEqual(self.measure(peer,timed=True,solo_opening_cadence=request),baseline)
                self.assertTrue(peer.failed)
        with self.assertRaisesRegex(BridgeError,'recording changed'):
            self.measure(TimeoutPeer('get_beatpos',foreign=True),timed=True,solo_opening_cadence=request)
        with self.assertRaisesRegex(BridgeError,'no longer paused and isolated'):
            self.measure(TimeoutPeer('get_beatpos',playing=True),timed=True,solo_opening_cadence=request)
        with self.assertRaisesRegex(PlaybackReadTimeout,'seek dispatch is unconfirmed'):
            self.measure(TimeoutPeer('get_beatpos',command_failure=True),timed=True,solo_opening_cadence=request)

    def test_shorter_opening_keeps_later_outro_when_earlier_fade_lacks_signal(self):
        request = cue_planner.SoloOpeningCadence(0,30,120)
        peer = PausedGridPeer(anchor=-.004,bpm=120)
        cues = self.measure(peer,timed=True,solo_opening_cadence=request,silent_range=(30,39))
        self.assertEqual(cues[0]['exitBeat'],80)
        self.assertTrue(all('exitReplayVerified' not in cue for cue in cues))
        self.assertFalse(any(stage=='replay' and abs(position-29.996)<.01
                             for stage,position in peer.readbacks))

    def test_first_successor_replays_four_verified_cues_with_cadence_and_recovery_outros(self):
        whole = self.measure(PausedGridPeer(anchor=.25),timed=True)
        peer = PausedGridPeer(anchor=.25)
        bounded = self.measure(peer,timed=True,first_successor_cadence=(60,155))
        self.assertEqual(len(whole),10)
        self.assertEqual(len(bounded),4)
        self.assertTrue(all(cue['replayVerified'] for cue in bounded))
        self.assertEqual(bounded[0]['id'],whole[0]['id'])
        continuation = bounded[0]['entryBeat']+155
        following = copilot_commands.verified_outro([bounded[1]],bounded[0]['entryBeat']+24,
            continuation,16,allow_bar_shift=True)
        self.assertLessEqual(abs(following['exitBeat']-continuation),4)
        self.assertGreater(bounded[2]['exitBeat'],continuation+16)
        self.assertEqual(sum(command.endswith('%') for command in peer.commands),4)

    def test_first_successor_stops_after_six_native_attempts_when_replays_are_rejected(self):
        class WrongReplayPeer(PausedGridPeer):
            def query(self, script, kind=None):
                value = super().query(script,kind)
                if script=='deck 3 get_beatpos' and self.stage=='replay':
                    return value+1
                return value
        peer = WrongReplayPeer(anchor=.25)
        with self.assertRaisesRegex(BridgeError,'No usable measured excerpt'):
            self.measure(peer,timed=True,first_successor_cadence=(60,155))
        self.assertEqual(sum(command.endswith('%') for command in peer.commands),6)

    def test_first_successor_on_sixty_second_base_proves_a_thirty_second_following_outro(self):
        ordinary = self.measure(PausedGridPeer(anchor=.25),seconds=60,timed=True)
        bounded = self.measure(PausedGridPeer(anchor=.25),seconds=60,timed=True,first_successor_cadence=(30,155))
        self.assertEqual({cue['spanBeats'] for cue in ordinary},{128})
        self.assertEqual({cue['spanBeats'] for cue in bounded},{64})
        self.assertEqual(len(bounded),4)
        entry = bounded[0]['entryBeat']
        target = entry+30*155/60
        following = copilot_commands.verified_outro(bounded,entry+24,target,16,allow_bar_shift=True)
        self.assertLessEqual(abs(following['exitBeat']-target)*60/155,cue_planner.TIMED_CUE_FIT_SECONDS)
        self.assertGreaterEqual(copilot_commands.verified_outro(
            bounded,target+16,target+16,16,allow_bar_shift=True)['exitBeat'],target+16)

    def test_first_successor_uses_the_same_two_second_fit_as_the_ordinary_planner(self):
        successor = OpeningSuccessor(None,None,{},None)
        successor.track = {'id':'second'}
        successor.scope = (None,(None,(30,60),0))
        for bpm, beat_error, accepted in ((110,4,False),(110,3,True),(120,4,True)):
            with self.subTest(bpm=bpm,beat_error=beat_error):
                # Neither window may be shifted earlier, and each leaves the
                # full native 16-beat measured fade. The later one is reserve.
                windows = [{'replayVerified':True,'exitBeat':bpm+offset,'endBeat':bpm+offset+16,
                            'exitSeconds':(bpm+offset)*60/bpm,'endSeconds':(bpm+offset+16)*60/bpm,
                            'maxBlendBeats':16} for offset in (beat_error,28)]
                prepared = {'executionPlan':{
                    'selections':[{}, {'trackId':'second','entryBeat':0,'maxBlendBeats':16}],
                    'tempoSchedule':[{}, {'toBpm':bpm,'startOffsetBeats':4,'durationBeats':0,'settleBeats':8}],
                    'transitions':[{'fadeBeats':16}]},
                    'analysis':{'tracks':[{}, {'id':'second','cueCandidates':windows,
                                               'cuePreparationScope':cue_planner.FIRST_SUCCESSOR_CUE_SCOPE}]}}
                self.assertIs(successor.proves_following_exit(prepared),accepted)

    def test_negative_native_anchor_keeps_actual_grid_and_all_cues_in_audio(self):
        peer = PausedGridPeer()
        cues = self.measure(peer)
        self.assertTrue(cues)
        self.assertTrue(all(cue['replayVerified'] for cue in cues))
        for cue in cues:
            # Preserve the native -2ms grid; do not silently clamp it to zero.
            self.assertAlmostEqual(cue['entrySeconds'], -.002 + cue['offsetBeats'] * 60 / 155, places=5)
            self.assertGreater(cue['entrySeconds'], 0)
            self.assertLess(cue['entrySeconds'], cue['introEndSeconds'])
            self.assertLessEqual(cue['introEndSeconds'], cue['exitSeconds'])
            self.assertLess(cue['exitSeconds'], cue['endSeconds'])
            self.assertLessEqual(cue['endSeconds'], 400)
        self.assertTrue(all(seconds >= 0 for stage, seconds in peer.readbacks if stage != 'anchor'))
        self.assertTrue(all(command.startswith('deck 3 goto') for command in peer.commands))
        self.assertFalse(peer.playing)

    def test_short_recording_keeps_the_longest_replay_verified_phrase_that_fits_the_fade(self):
        peer = PausedGridPeer(anchor=.25, duration=123)
        cues = self.measure(peer, seconds=120)
        self.assertTrue(cues)
        self.assertTrue(all(cue['spanBeats']==240 and cue['maxBlendBeats']==64 for cue in cues))
        self.assertTrue(all(cue['endSeconds']<peer.duration and cue['replayVerified'] for cue in cues))

    def test_anchor_outside_native_bounds_or_nonfinite_stops_before_candidate_seek(self):
        for anchor in (-6.001, float('nan'), float('inf'), float('-inf')):
            with self.subTest(anchor=anchor):
                peer = PausedGridPeer(anchor=anchor)
                with self.assertRaises(BridgeError):
                    self.measure(peer)
                self.assertEqual(peer.commands, ['deck 3 goto_first_beat'])

    def test_positive_native_anchor_preserves_existing_cue_behavior(self):
        peer = PausedGridPeer(anchor=.25)
        cues = self.measure(peer)
        self.assertTrue(cues)
        for cue in cues:
            self.assertTrue(cue['replayVerified'])
            self.assertAlmostEqual(cue['entrySeconds'], .25 + cue['offsetBeats'] * 60 / 155, places=5)

    def test_negative_candidate_and_replay_positions_are_still_rejected(self):
        for stage in ('candidate', 'replay'):
            with self.subTest(stage=stage):
                peer = PausedGridPeer(negative_at=stage)
                with self.assertRaisesRegex(BridgeError, 'outside its expected range'):
                    self.measure(peer)
                self.assertTrue(any(kind == stage for kind, _ in peer.readbacks))

    def test_lost_isolation_or_recording_identity_prevents_seek(self):
        for field, value in (('playing', True), ('volume', .2), ('pfl', True), ('wrong_recording', True)):
            with self.subTest(field=field):
                peer = PausedGridPeer()
                setattr(peer, field, value)
                with self.assertRaises(BridgeError):
                    self.measure(peer)
                self.assertEqual(peer.commands, [])


if __name__ == '__main__':
    unittest.main()

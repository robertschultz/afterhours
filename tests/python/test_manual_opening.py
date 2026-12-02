from dataclasses import dataclass, field
from types import SimpleNamespace
from threading import RLock
import re
import unittest
from unittest.mock import patch

from hyphy_engine import deck_rotation, manual_opening as opening
from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.playback import PlaybackError


FOLDER = locator_digest('beatport:')


def token(locator):
    return recording_id('virtualdj', locator_digest(locator))


@dataclass
class Deck:
    locator: str = ''
    playing: bool = False
    clock: float = 0.
    signal: float = .2
    pfl: bool = False
    key_lock: bool = False
    volume: dict = field(default_factory=lambda: {
        'level': .72, 'eq_low_freq': .5, 'eq_mid_freq': .5, 'eq_high_freq': .5, 'filter': .5,
    })
    duration_ms: float = 300_000

    @property
    def id(self):
        return token(self.locator) if self.locator else None


class Peer:
    supports_stems = False
    supports_pre_fader_signal = True
    supports_exact_automatic_preparation = True

    def __init__(self, active, cross, loaded):
        self.decks = {deck:Deck() for deck in (1, 2, 3, 4)}
        self.decks[active] = Deck('netsearch://bp10',True,30000.)
        self.decks[3-active].locator = 'netsearch://bp30' if loaded else ''
        self.decks[3-active].pfl = True
        self.cross = cross
        self.log = []
        self.variables = {}
        self.lock = RLock()
        self.state = {'id':'session', 'startup':{'id':'startup'}, 'phase':'loading', 'active':True}
        self._transport_generation = 1
        self.catalog = SimpleNamespace(folder=lambda client:{'id': FOLDER})
        self.availability = SimpleNamespace(require_track=lambda track:None)
        self.loader = self
        self.mixer = None
        self.native_script = None

    def query(self, command, kind=None):
        if command.startswith('get_var'):
            return self.variables.get(command.split("'")[1], '0')
        if command in ('crossfader_disable','crossfader_hamster'):
            return False
        deck = self.decks[int(command.split()[1])]
        if command.endswith('get_filepath'):
            return deck.locator
        if command.endswith('key_lock'):
            return deck.key_lock
        if command.endswith('pfl'):
            return deck.pfl
        if command.endswith('is_audible'):
            return deck.playing and deck.signal > 0 and (
                self.cross != deck_rotation.crossfader_end(3-int(command.split()[1])))
        raise AssertionError(command)

    def send_text(self, command, value):
        self.variables[command.split("'")[1]] = value

    def send(self, *args):
        script = args[-1]
        if script.startswith('set_var'):
            _, variable, value = script.split("'")
            self.variables[variable] = value.strip()
            return
        self.native_script = script
        receipts = re.findall(rf"set_var '{re.escape(opening.GUARD)}' (\d+)",script)
        self.variables[opening.GUARD] = next(
            value for value in receipts if int(value) == int(self.variables[opening.GUARD]) + 1)
        return 'sent'

    def read(self, client, field=None, deck=None, argument=None):
        if isinstance(client, opening.Reading):
            field, deck, argument = client.field, client.deck, client.argument
        row = self.decks.get(deck)
        if field in ('automix', 'eq_bypassed', 'mixer_bypassed','linked_pitch','load_error','loop_active'):
            return False
        if field == 'deck_count':
            return len(self.decks)
        if field == 'deck_number':
            return deck
        if field == 'internal_mixer':
            return True
        if field == 'crossfader':
            return self.cross
        if field == 'crossfader_side':
            return deck_rotation.side(deck) == argument
        if field == 'position_ms':
            return row.clock
        if field == 'duration_ms':
            return row.duration_ms
        if field == 'beat_position':
            return row.clock/500.
        if field in ('signal_level','pre_fader_signal_level'):
            return row.signal
        if field == 'playing':
            return row.playing
        if field == 'loaded':
            return bool(row.locator)
        if field == 'control':
            return row.volume[argument]
        if field == 'recording_id':
            return row.id
        raise AssertionError(field)

    def q(self, client, reading):
        return self.read(client,reading.field,reading.deck,reading.argument)

    def sleep(self, seconds):
        for deck in self.decks.values():
            if deck.playing:
                deck.clock += seconds * 1000

    def telemetry(self, client, *, clock_only):
        return {'decks':[{'deck':number,'id':deck.id,'playing':deck.playing,'position':deck.clock/1000}
                         for number,deck in self.decks.items()], 'crossfader':self.cross}

    @staticmethod
    def automatic_preparation_handle(track):
        return track

    def paused_target(self, client, deck, require_empty=False):
        row = self.decks[deck]
        if row.playing or require_empty and row.locator:
            raise PlaybackError('Native target no longer empty and paused')
        return {'selectionId':locator_digest(row.locator) if row.locator else None}

    def load_restored(self, client, deck, handle, digest, folder, target, **options):
        self.log.append(('load',deck,self.decks[deck].id))
        options['dispatch']('exact scoped load')
        next_row = self.decks[deck]
        next_row.locator = 'netsearch://bp20'
        return {'verified':True}

    def capture(self):
        return opening.capture(self,self)


def semantic_actions(guard, actions, ids, *, playing, cross, incoming_level, prepare=False, recovery=False):
    peer = guard.client
    (guard.authorize_safety if recovery else guard.authorize)()
    assert tuple(peer.decks[deck].id for deck in guard.pair) == ids
    assert set(playing) == {deck for deck, row in peer.decks.items() if row.playing}
    assert peer.cross == cross
    assert peer.decks[guard.pair[1]].volume['level'] == incoming_level
    for action in actions:
        peer.log.append((action.kind, action.deck, action.args))
        if action.kind == 'set_crossfader':
            peer.cross = action.args[0]
        elif action.kind == 'set_control':
            name, value = action.args
            peer.decks[action.deck].volume[name] = value
        elif action.kind in ('start','pause'):
            peer.decks[action.deck].playing = action.kind == 'start'
        elif action.kind == 'seek_first_beat':
            peer.decks[action.deck].clock = 200.
        elif action.kind == 'key_lock':
            peer.decks[action.deck].key_lock = True
    if prepare:
        peer.decks[guard.pair[1]].pfl = False
    peer.sleep(.01)


class ManualOpeningTests(unittest.TestCase):
    def setUp(self):
        digest = locator_digest('netsearch://bp20')
        self.requested = {'id':token('netsearch://bp20'), 'title':'Requested song', 'duration':300,
                          'catalog':{'provider':'beatport','track_id':'20'},
                          'engine':{'selection_id':digest,'folder_id':FOLDER}}

    def replace(self, peer, witness=None, authorize=lambda:None, *, requested=None, folder=FOLDER):
        return opening.replace(peer,peer,witness or peer.capture(),requested or self.requested,folder,authorize)

    def test_center_fade_reuses_unchanged_paused_occupancy_and_routes_either_direction(self):
        for current in (1,2):
            with self.subTest(current=current), patch.object(opening.NativeGuard,'actions',semantic_actions):
                peer = Peer(current,.5,True)
                opposite = 3-current
                reading, deck, entry_beat, entry_seconds = self.replace(peer)
                self.assertEqual(deck,opposite)
                self.assertAlmostEqual(entry_beat,.4)
                self.assertAlmostEqual(entry_seconds,.2)
                self.assertEqual(reading['crossfader'],deck_rotation.crossfader_end(opposite))
                self.assertEqual([row for row in peer.log if row[0]=='load'],
                                 [('load',opposite,token('netsearch://bp30'))])
                self.assertEqual([row for row in peer.log if row[0] in ('start','pause')],
                                 [('start',opposite,()),('pause',current,())])
                self.assertEqual([row for row in peer.log if row[0]=='set_control' and row[1]==current],[])
                self.assertEqual(peer.mixer.baselines[opposite]['level'],.72)
                self.assertIn(f'deck {opposite} play',peer.native_script)
                self.assertIn(f"param_equal `deck {opposite} get_filepath` `get_var '{opening.SLOTS[1]}'`",
                              peer.native_script)
                self.assertEqual([peer.variables[slot] for slot in opening.SLOTS],['0','0'])

    def test_changed_paused_occupant_and_extra_playing_deck_never_dispatch(self):
        for change in ('occupant','playing'):
            peer = Peer(1,0,True)
            witness = peer.capture()
            if change == 'occupant':
                peer.decks[2].locator = 'netsearch://bp990'
            else:
                peer.decks[4].playing = True
            with self.subTest(change=change), self.assertRaises(PlaybackError):
                self.replace(peer,witness)
            self.assertEqual(peer.log,[])
            self.assertIsNone(peer.native_script)

    def test_unconfirmed_muted_audio_pauses_only_that_exact_deck_without_fade(self):
        peer = Peer(1,.5,False)
        peer.decks[2].signal = 0.
        with patch.object(opening.NativeGuard,'actions',semantic_actions):
            with self.assertRaisesRegex(PlaybackError,'No crossfade'):
                self.replace(peer)
        self.assertEqual(peer.cross,.5)
        self.assertTrue(peer.decks[1].playing)
        self.assertFalse(peer.decks[2].playing)
        self.assertEqual([row for row in peer.log if row[0] in ('start','pause')],
                         [('start',2,()),('pause',2,())])
        self.assertIsNone(peer.mixer)

    def test_muted_preview_with_signal_never_fades_the_manual_deck(self):
        peer = Peer(2,1.,True)
        peer.decks[1].duration_ms = 30_000
        with (patch.object(opening.NativeGuard,'actions',semantic_actions),
              self.assertRaisesRegex(PlaybackError,'duration does not match the full recording')):
            self.replace(peer)
        self.assertEqual(peer.cross,1.)
        self.assertEqual(peer.decks[2].id,token('netsearch://bp10'))
        self.assertTrue(peer.decks[2].playing)
        self.assertFalse(peer.decks[1].playing)
        self.assertEqual([row for row in peer.log if row[0] in ('start','pause')],
                         [('start',1,()),('pause',1,())])
        self.assertFalse(any(row[0]=='set_crossfader' for row in peer.log))

    def test_muted_opener_without_runway_never_fades_the_manual_deck(self):
        for cue, late_movement, cadence, duration_reads in (
                (296_000, False, None, 1), (260_000, False, [60,30], 1), (200, True, None, 2)):
            with self.subTest(cue=cue, late_movement=late_movement, cadence=cadence):
                peer = Peer(2,1.,True)
                peer.state['entryCadence'] = cadence
                before = peer.decks[2].id
                duration_samples = []
                original_read = peer.read

                def read(client, field=None, deck=None, argument=None):
                    if field=='duration_ms':
                        duration_samples.append(deck)
                        if late_movement and len(duration_samples)==2:
                            peer.decks[1].clock = 296_000
                    return original_read(client,field,deck,argument)

                def load_actions(guard, actions, ids, **expected):
                    semantic_actions(guard,actions,ids,**expected)
                    if any(action.kind=='seek_first_beat' for action in actions):
                        peer.decks[1].clock = cue

                with (patch.object(peer,'read',side_effect=read),
                      patch.object(opening.NativeGuard,'actions',load_actions),
                      self.assertRaisesRegex(PlaybackError,'too close to its end')):
                    self.replace(peer)
                self.assertEqual(duration_samples,[1]*duration_reads)
                self.assertEqual(peer.cross,1.)
                self.assertEqual(peer.decks[2].id,before)
                self.assertTrue(peer.decks[2].playing)
                self.assertFalse(peer.decks[1].playing)
                self.assertEqual([row for row in peer.log if row[0] in ('start','pause','set_crossfader')],
                                 [('start',1,()),('pause',1,())])

    def test_slow_fade_restores_the_manual_route_before_pausing_either_program(self):
        peer = Peer(2,1.,True)
        original_sleep = peer.sleep

        def slow_fade(seconds):
            original_sleep(.60 if seconds==opening.FADE_STEP_SECONDS else seconds)

        def late_cue(guard, actions, ids, **expected):
            semantic_actions(guard,actions,ids,**expected)
            if any(action.kind=='seek_first_beat' for action in actions):
                peer.decks[1].clock = 284_000

        with (patch.object(peer,'sleep',side_effect=slow_fade),
              patch.object(opening.NativeGuard,'actions',late_cue),
              self.assertRaisesRegex(PlaybackError,'original manual route was restored')):
            self.replace(peer)
        self.assertEqual(peer.cross,1.)
        self.assertTrue(peer.decks[2].playing)
        self.assertFalse(peer.decks[1].playing)
        self.assertEqual([row for row in peer.log if row[0]=='pause'],[('pause',1,())])

    def test_revocation_after_start_stops_before_any_fade_or_manual_pause(self):
        peer = Peer(1,.5,True)

        def authorize():
            if peer.decks[2].playing:
                raise PlaybackError('new request replaced the old one')

        with patch.object(opening.NativeGuard,'actions',semantic_actions):
            with self.assertRaisesRegex(PlaybackError,'new request'):
                self.replace(peer,authorize=authorize)
        self.assertTrue(peer.decks[1].playing)
        self.assertEqual(peer.cross,.5)
        self.assertEqual(peer.decks[2].volume['level'],0)
        self.assertFalse(any(row[0]=='set_crossfader' for row in peer.log))
        self.assertEqual([row for row in peer.log if row[0]=='pause'],[('pause',2,())])

    def test_transport_takeover_does_not_allow_muted_cleanup(self):
        peer = Peer(1,.5,True)

        def authorize():
            if peer.decks[2].playing:
                peer._transport_generation += 1
                raise PlaybackError('transport was taken over')

        with patch.object(opening.NativeGuard,'actions',semantic_actions):
            with self.assertRaisesRegex(PlaybackError,'muted incoming deck could not be confirmed paused'):
                self.replace(peer,authorize=authorize)
        self.assertTrue(peer.decks[1].playing)
        self.assertEqual(peer.cross,.5)
        self.assertFalse(any(row[0] in ('set_crossfader','pause') for row in peer.log))

    def test_requested_record_can_already_be_cued_but_is_never_loaded_twice(self):
        peer = Peer(1,0,True)
        peer.decks[2].locator = 'netsearch://bp20'
        with patch.object(opening.NativeGuard,'actions',semantic_actions):
            self.replace(peer)
        self.assertFalse(any(row[0]=='load' for row in peer.log))
        self.assertEqual([row for row in peer.log if row[0]=='start'],[('start',2,())])

    def test_mid_fade_or_endpoint_audio_loss_restores_exact_manual_route(self):
        for loss in ('pre_fader_signal_level','signal_level'):
            with self.subTest(loss=loss):
                peer = Peer(1,.337,True)
                read = peer.read

                def signal(client, field=None, deck=None, argument=None):
                    if field==loss and deck==2 and peer.cross>.6:
                        return 0.
                    return read(client,field,deck,argument)

                with (patch.object(opening.NativeGuard,'actions',semantic_actions),
                      patch.object(peer,'read',side_effect=signal)):
                    with self.assertRaisesRegex(PlaybackError,'original manual route was restored'):
                        self.replace(peer)
                self.assertEqual(peer.cross,.337)
                self.assertTrue(peer.decks[1].playing)
                self.assertFalse(peer.decks[2].playing)
                self.assertEqual(peer.decks[1].volume['level'],.72)
                self.assertEqual(peer.decks[2].volume['level'],0)
                self.assertEqual([row for row in peer.log if row[0] in ('start','pause')],
                                 [('start',2,()),('pause',2,())])
                self.assertIsNone(peer.mixer)

    def test_changed_route_identity_or_outgoing_signal_prevents_recovery(self):
        for change in ('route','identity','signal'):
            with self.subTest(change=change):
                peer = Peer(1,.5,True)
                read = peer.read

                def signal(client, field=None, deck=None, argument=None):
                    if field=='signal_level' and deck==2:
                        if change=='route':
                            peer.cross = .78
                        elif change=='identity':
                            peer.decks[2].locator = 'netsearch://bp99'
                        else:
                            peer.decks[1].signal = 0.
                        return 0.
                    return read(client,field,deck,argument)

                with (patch.object(opening.NativeGuard,'actions',semantic_actions),
                      patch.object(peer,'read',side_effect=signal)):
                    with self.assertRaisesRegex(PlaybackError,'route is unsettled'):
                        self.replace(peer)
                self.assertTrue(peer.decks[1].playing)
                self.assertFalse(any(row[0]=='pause' for row in peer.log))
                self.assertEqual(peer.cross,.78 if change=='route' else 1.)

    def test_uncertain_fade_dispatch_does_not_repeat_or_drive_recovery(self):
        peer = Peer(1,.5,True)
        attempts = []

        def actions(guard, changes, ids, **expected):
            if any(action.kind=='set_crossfader' for action in changes):
                attempts.append(expected.get('recovery',False))
                raise PlaybackError('Native fade dispatch was unconfirmed.')
            return semantic_actions(guard,changes,ids,**expected)

        with patch.object(opening.NativeGuard,'actions',actions):
            with self.assertRaisesRegex(PlaybackError,'route is unsettled'):
                self.replace(peer)
        self.assertEqual(attempts,[False])
        self.assertTrue(peer.decks[1].playing)
        self.assertFalse(any(row[0]=='pause' for row in peer.log))

    def test_exact_title_waits_for_routed_audibility_before_one_guarded_release(self):
        folder = locator_digest('applemusic:')
        requested = {**self.requested, 'id':token('netsearch://ap20'), 'title':'Requested disco title',
                     'catalog':{'provider':'apple-music','track_id':'20'},
                     'engine':{'selection_id':locator_digest('netsearch://ap20'),'folder_id':folder}}
        peer = Peer(2,1,True)
        peer.decks[2].locator = 'netsearch://ap10'
        peer.decks[1].locator = 'netsearch://ap20'
        peer.catalog.folder = lambda client:{'id':folder}
        query = peer.query
        checked = []
        release = []

        def settle(command, kind=None):
            if command=='deck 1 is_audible':
                self.assertEqual(peer.cross,0.)
                self.assertTrue(peer.decks[2].playing)
                checked.append(command)
                return len(checked)>1
            return query(command,kind)

        def actions(guard, changes, ids, **expected):
            if list(changes)==[opening.Action('pause',2)]:
                release.append(list(checked))
                if len(checked)<2:
                    raise PlaybackError('The native manual release guard refused the Pause.')
            return semantic_actions(guard,changes,ids,**expected)

        with (patch.object(peer,'query',side_effect=settle),
              patch.object(opening.NativeGuard,'actions',actions)):
            result, incoming, _, _ = self.replace(peer,requested=requested,folder=folder)
        self.assertEqual(incoming,1)
        self.assertEqual(result['crossfader'],0.)
        self.assertEqual(release,[checked])
        self.assertEqual(len(checked),2)
        self.assertFalse(peer.decks[2].playing)
        self.assertTrue(peer.decks[1].playing)
        self.assertEqual([row for row in peer.log if row[0]=='pause'],[('pause',2,())])

    def test_release_readiness_never_pauses_a_changed_deck_or_extends_past_stream_end(self):
        for outcome in ('audibility','identity','folder','owner','remaining','deadline'):
            with self.subTest(outcome=outcome):
                peer = Peer(2,1,True)
                query = peer.query
                witness = peer.capture()
                changed = []
                clock = [10.]

                def settle(command, kind=None):
                    if command=='deck 1 is_audible' and not changed:
                        changed.append(outcome)
                        if outcome=='identity':
                            peer.decks[2].locator = 'netsearch://bp99'
                        elif outcome=='folder':
                            peer.catalog.folder = lambda client:{'id':'new-root'}
                        elif outcome=='owner':
                            peer._transport_generation += 1
                        elif outcome=='remaining':
                            peer.decks[1].clock = 294_000
                        elif outcome=='deadline':
                            clock[0] += opening.RELEASE_READ_SECONDS+.01
                            return True
                        return False
                    if outcome=='audibility' and command=='deck 1 is_audible':
                        return False
                    return query(command,kind)

                def authorize():
                    if peer._transport_generation!=1:
                        raise PlaybackError('Another transport owns the booth.')

                with (patch.object(peer,'query',side_effect=settle),
                      patch.object(opening,'monotonic',side_effect=lambda:clock[0]),
                      patch.object(opening.NativeGuard,'actions',semantic_actions),
                      self.assertRaisesRegex(PlaybackError,'fade reached|too close to its end')):
                    self.replace(peer,witness,authorize)
                self.assertEqual(changed,[outcome])
                self.assertTrue(peer.decks[2].playing)
                releases = [row for row in peer.log if row[:2]==('pause',2)]
                self.assertEqual(releases,[])

    def test_final_release_refusal_or_uncertain_receipt_does_not_repeat_or_replay_fade(self):
        for receipt, expect in (('skipped','refused to pause'),('unknown','did not confirm the Pause'),
                                ('read-timeout','did not confirm the Pause'),('changed-root','provider root changed')):
            with self.subTest(receipt=receipt):
                peer = Peer(2,1,True)
                attempts = []
                send = peer.send
                query = peer.query

                def native_send(*args):
                    script = args[-1]
                    if receipt=='changed-root' and script.startswith(f"set_var '{opening.GUARD}'") and peer.cross==0.:
                        peer.catalog.folder = lambda client:{'id':'another-root'}
                    if 'deck 2 pause' in script:
                        attempts.append(script)
                        if receipt=='skipped':
                            marker = peer.variables[opening.GUARD]
                            peer.variables[opening.GUARD] = str(int(marker)+2)
                        return 'sent'
                    return send(*args)

                def native_query(command, kind=None):
                    if receipt=='read-timeout' and attempts and command==f"get_var '{opening.GUARD}'":
                        raise opening.PlaybackReadTimeout('The synthetic peer omitted a receipt.')
                    return query(command,kind)

                native_actions = opening.NativeGuard.actions

                def actions(guard, changes, ids, **expected):
                    if list(changes)==[opening.Action('pause',2)]:
                        return native_actions(guard,changes,ids,**expected)
                    return semantic_actions(guard,changes,ids,**expected)

                with (patch.object(peer,'send',side_effect=native_send),
                      patch.object(peer,'query',side_effect=native_query),
                      patch.object(opening.NativeGuard,'actions',actions),
                      self.assertRaisesRegex(PlaybackError,expect)):
                    self.replace(peer)
                self.assertEqual(len(attempts),0 if receipt=='changed-root' else 1)
                self.assertEqual(sum(row[0]=='set_crossfader' for row in peer.log),opening.FADE_STEPS)
                self.assertEqual(peer.cross,0.)
                self.assertTrue(peer.decks[1].playing)
                self.assertTrue(peer.decks[2].playing)

    def test_native_pause_script_fences_the_physical_roster_route_and_both_identities(self):
        peer = Peer(1,0,True)
        peer.decks[2].locator = 'netsearch://bp20'
        witness = peer.capture()
        guard = opening.NativeGuard(peer,peer,witness,FOLDER,'beatport:',lambda:None)
        guard.actions([opening.Action('pause',1)],(peer.decks[1].id,peer.decks[2].id),
                      playing=(1,2),cross=1,incoming_level=.72)
        for part in ('param_equal `crossfader` 100%', 'get_decks 4',
                     'deck 4 play', 'deck 3 play', 'deck 1 pause',
                     'deck 2 is_audible', 'deck 1 is_audible', 'crossfader_disable', 'crossfader_hamster',
                     "`deck 1 get_filepath` `get_var '$hm0'`",
                     "`deck 2 get_filepath` `get_var '$hm1'`"):
            self.assertIn(part,peer.native_script)
        self.assertLessEqual(len(peer.native_script)+len('/vdj/'), opening.NATIVE_SCRIPT_LIMIT)

    def test_muted_start_validates_loops_and_lock_within_the_osc_limit(self):
        peer=Peer(2,.5,True)
        peer.decks[1].locator='netsearch://bp20'
        witness=peer.capture()
        guard=opening.NativeGuard(peer,peer,witness,FOLDER,'beatport:',lambda:None)
        guard.actions([opening.Action('start',1)],(peer.decks[2].id,peer.decks[1].id),
                      playing=(2,),cross=.5,incoming_level=0)
        for part in ('deck 1 key_lock','deck 1 loop','deck 2 loop','param_equal `deck 1 level` 0%'):
            self.assertIn(part,peer.native_script)
        self.assertLessEqual(len(peer.native_script)+len('/vdj/'),opening.NATIVE_SCRIPT_LIMIT)

    def test_manual_beat_count_stays_flat_while_native_time_advances(self):
        class RoundedBeatPeer(Peer):
            def read(self, client, field=None, deck=None, argument=None):
                if field=='beat_position' and deck==1:
                    return 18
                return super().read(client,field,deck,argument)

        peer=RoundedBeatPeer(1,.5,True)
        with patch.object(opening.NativeGuard,'actions',semantic_actions):
            _,new_deck,_,_=self.replace(peer)
        self.assertEqual(new_deck,2)
        self.assertFalse(peer.decks[1].playing)

    def test_capture_rejects_local_playing_or_paused_record_before_curation(self):
        for deck in (1,2):
            with self.subTest(deck=deck):
                peer = Peer(1,0,True)
                peer.decks[deck].locator = '/path/Existing Song.wav'
                with self.assertRaisesRegex(PlaybackError,'confirmed streaming'):
                    peer.capture()
                self.assertEqual(peer.log,[])
                self.assertEqual(peer.variables,{})
                self.assertIsNone(peer.native_script)

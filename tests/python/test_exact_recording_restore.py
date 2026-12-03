"""Source-aware restoration and owned C/D cleanup using a synthetic native peer."""
import copy
from pathlib import Path
from contextlib import nullcontext
import queue
import re
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hyphy_engine.background_analysis import BackgroundAnalysis
from hyphy_engine.dj_bridge import BridgeError, VirtualDJ
from hyphy_engine.native_recording import ExactRecording, NativeRecordings
from hyphy_engine.playback import PlaybackReadTimeout
from test_native_recording import database
from hyphy_engine.vdj_catalog import (identity, paused_load_target, load_exact_recording, dispatch_exact_load,
                         ExactRestoreCleanupUnconfirmed, ExactRestoreFolderChanged, PausedTargetChanged)
from hyphy_engine.vdj_session import DJSession, Cancelled, RecordingLookupIncomplete, TimedRefillRevoked


LOCATOR = 'netsearch://va347920'
TRACK = {'id': 'virtualdj:' + identity(LOCATOR), 'title': 'House Dawgs', 'artist': 'CamelPhat', 'bpm': 126,
         'engine': {'selection_id': identity(LOCATOR), 'folder_id': identity('beatport:/Top 100/Afro House')}}


class Peer:
    def __init__(self, deck=2):
        self.deck = deck
        self.sent = []
        self.stages = []
        self.clears = []
        self.variables = {}
        self.after_stage = None
        self.after_guards = None
        self.bad_stage = False
        self.lost_gate_seed = False
        self.lost_gate_receipt = False
        self.clear_failure = False
        self.reads = []
        self.wrong = False
        self.lost = False
        self.after_send = None
        self.values = {'get_browsed_folder_path': 'beatport:', 'get_browsed_folder': 'Beatport',
                       'automix': False, 'get_decks': 4, f'deck {deck} get_deck': deck,
                       f'deck {deck} loaded': False, f'deck {deck} get_filepath': '',
                       f'deck {deck} play': False, f'deck {deck} volume': 0 if deck > 2 else 1,
                       f'deck {deck} pfl': False, f'deck {deck} pitch': 1,
                       f'deck {deck} deck_has_error': False,
                       f'deck {deck} get_effect_name 1': 'Flanger', f'deck {deck} effect_active 1': False}

    def query(self, script, kind=None):
        self.reads.append(script)
        if self.lost and self.sent:
            raise BridgeError('Synthetic lost readback')
        if script.startswith('get_var '):
            name = script.split("'")[1]
            if name.startswith('$hyphy_engine_spare_gate_') and name not in self.variables:
                raise PlaybackReadTimeout('An unset marker has no response')
            return self.variables.get(name, 0)
        return self.values[script]

    def send(self, script):
        if script.startswith('set_var '):
            name = script.split("'")[1]
            if name.startswith('$hyphy_engine_spare_gate_'):
                if not self.lost_gate_seed:
                    self.variables[name] = int(script.rsplit(' ', 1)[1])
            else:
                self.clears.append(script)
                if not self.clear_failure:
                    self.variables[name] = '0.0'
        elif " & param_cast 'text' & " in script and ' load ) & ' in script:
            name = f'$hyphy_engine_restore_{self.deck}'
            clear = f"set_var '{name}' 0"
            literal = f"( get_var '{name}' & param_cast 'text' & deck {self.deck} load ) & {clear}"
            marker = f'$hyphy_engine_spare_gate_{self.deck}'
            applied = int(self.variables[marker]) + 1 if marker in self.variables else None
            rejected = f"{clear} & set_var '{marker}' {applied+1}" if applied is not None else None
            exact_spare = (f"deck {self.deck} play ? ( {rejected} ) : deck {self.deck} loaded ? ( {rejected} ) : "
                           f"( {literal} & set_var '{marker}' {applied} )")
            automatic = script == exact_spare
            guard = f'$hyphy_engine_failed_occupant_{self.deck}'
            failed_replacement = f"param_equal `deck {self.deck} get_filepath` `get_var '{guard}'`" in script
            expected = f"deck {self.deck} play ? {clear} : {literal}"
            if script != expected and not automatic and not failed_replacement:
                raise AssertionError('Unexpected load expression')
            value = self.variables[name]
            self.sent.append((script, value))
            if self.after_guards:
                self.after_guards()
            occupied = self.values[f'deck {self.deck} play'] or (automatic and self.values[f'deck {self.deck} loaded'])
            if failed_replacement:
                occupied = (occupied or not self.values[f'deck {self.deck} loaded']
                            or not self.values[f'deck {self.deck} deck_has_error']
                            or self.values[f'deck {self.deck} get_filepath'] != self.variables[guard])
            if not occupied:
                self.values[f'deck {self.deck} loaded'] = True
                self.values[f'deck {self.deck} get_filepath'] = 'netsearch://bpDifferent' if self.wrong else value
            if (automatic or failed_replacement) and not self.lost_gate_receipt:
                self.variables[marker] = applied+int(occupied)
            if not self.clear_failure:
                self.variables[name] = '0.0'
            if self.after_send:
                self.after_send()
        else:
            raise AssertionError('Unexpected browser or transport mutation: ' + script)
        return '/vdj/' + VirtualDJ.path(script)

    def send_text(self, script, value):
        if script not in (f"set_var '$hyphy_engine_restore_{self.deck}'",
                          f"set_var '$hyphy_engine_failed_occupant_{self.deck}'"):
            raise AssertionError('Text data must only be staged with set_var')
        self.stages.append((script, value))
        self.variables[script.split("'")[1]] = 'different' if self.bad_stage else value
        if self.after_stage:
            self.after_stage()
        return '/vdj/' + VirtualDJ.path(script)


class AtomicTargetPeer(Peer):
    def __init__(self, occupant):
        super().__init__()
        self.values.update({'get_browsed_folder_path':'applemusic:','get_browsed_folder':'Apple Music',
                            'deck 2 loaded':bool(occupant),'deck 2 get_filepath':occupant or ''})
        self.actual_loads = []
        self.browser_selected = 'netsearch://ap987'
        self.before_native_gate = lambda: None

    def send_text(self, script, value):
        if script!="set_var '$hyphy_engine_owner_2'":
            return super().send_text(script,value)
        self.variables['$hyphy_engine_owner_2'] = value
        self.stages.append((script,value))
        return '/vdj/' + VirtualDJ.path(script)

    def send(self, script):
        marker = '$hyphy_engine_spare_gate_2'
        if not script.startswith('deck 2 play ?') or f"set_var '{marker}'" not in script:
            return super().send(script)
        self.before_native_gate()
        owner_slot = '$hyphy_engine_owner_2'
        occupied_guard = f"param_equal `deck 2 get_filepath` `get_var '{owner_slot}'`"
        occupied = self.values['deck 2 loaded']
        if occupied_guard in script:
            same = occupied and self.values['deck 2 get_filepath']==self.variables[owner_slot]
        else:
            assert 'deck 2 loaded ?' in script
            same = not occupied
        applied = same and not self.values['deck 2 play']
        assert 'deck_has_error' not in script
        restore_slot = '$hyphy_engine_restore_2'
        assert "param_cast 'text'" in script
        desired = self.variables[restore_slot]
        self.sent.append((script,desired))
        if applied:
            # The installed host used the selected browser record when the
            # occupied guard split the private input and cleanup into groups.
            literal = f"get_var '{restore_slot}' & param_cast 'text' & deck 2 load & set_var '{marker}' "
            flat = literal in script and '(' not in script and f"set_var '{restore_slot}' 0" not in script
            loaded = desired if flat else self.browser_selected
            self.actual_loads.append(loaded)
            self.values.update({'deck 2 loaded':True,'deck 2 get_filepath':loaded})
        if not self.clear_failure and applied and f"set_var '{restore_slot}' 0" in script:
            self.variables[restore_slot] = '0.0'
        if not self.lost_gate_receipt:
            self.variables[marker] += 1 if applied else 2
        return '/vdj/' + VirtualDJ.path(script)


class RollingTargetPeer(Peer):
    def __init__(self, deck=2):
        super().__init__(deck)
        outgoing = 3-deck
        self.before_native_gate = lambda: None
        self.actual_loads = []
        self.values.update({'get_browsed_folder_path':'applemusic:','get_browsed_folder':'Apple Music',
                            f'deck {deck} loaded':True,f'deck {deck} get_filepath':'netsearch://bp19',
                            f'deck {outgoing} get_filepath':'netsearch://bp11',f'deck {outgoing} play':True,
                            'crossfader':float(outgoing-1),
                            'mixermode':True,'fake_mixer':False,'crossfader_disable':False,'crossfader_hamster':False,
                            "deck 1 cross_assign 'left'":True, "deck 2 cross_assign 'right'":True,
                            'deck 3 play':False,'deck 4 play':False})

    def send_text(self, script, value):
        name = script.split("'")[1]
        assert name in (f'$hro{self.deck}',f'$hri{self.deck}',f'$hrr{self.deck}')
        self.variables[name] = value
        return '/vdj/' + VirtualDJ.path(script)

    def condition(self, condition):
        if condition.startswith('get_decks '):
            return self.values['get_decks']==int(condition.split()[-1])
        if condition.startswith('param_equal '):
            lhs, ref, literal, pct = re.fullmatch(r'param_equal `([^`]+)` (?:`([^`]+)`|"([^"]+)"|(\d+)%)', condition).groups()
            expected = self.query(ref) if ref else literal if literal else int(pct)/100
            return self.query(lhs)==expected
        return self.values[condition]

    def send(self, script):
        deck = self.deck
        marker = f'$hr{deck}'
        if script.startswith(f"set_var '{marker}' "):
            self.variables[marker] = int(script.rsplit(' ',1)[1])
            return '/vdj/' + VirtualDJ.path(script)
        if not script.startswith(f'deck {deck} play ?') or f"set_var '{marker}'" not in script:
            return super().send(script)
        self.before_native_gate()
        tokens = re.split(r' ([?:]) ',script)

        def branch(index):
            expression = tokens[index]
            if index+1>=len(tokens) or tokens[index+1]!='?':
                return expression,index+1
            yes,divider = branch(index+2)
            assert tokens[divider]==':'
            no,end = branch(divider+1)
            return (yes if self.condition(expression) else no),end

        action,end = branch(0)
        assert end==len(tokens) and '(' not in script
        desired = self.variables[f'$hrr{deck}']
        self.sent.append((script,desired))
        if f" & param_cast 'text' & deck {deck} load & " in action:
            self.actual_loads.append(desired)
            self.values.update({f'deck {deck} loaded':True,f'deck {deck} get_filepath':desired})
        if not self.lost_gate_receipt:
            self.variables[marker] = int(action.rsplit(' ',1)[1])
        return '/vdj/' + VirtualDJ.path(script)


class ExactRestoreTests(unittest.TestCase):
    def session(self, locator=LOCATOR):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'database.xml'
        database(path, [locator])
        session = DJSession(threading.Lock(), recordings=NativeRecordings(path))
        session.folder = {'id': identity('beatport:')}
        session.positions[TRACK['id']] = {'query': 'CamelPhat', 'position': 0}
        session.update(candidates=[copy.deepcopy(TRACK)], order=[copy.deepcopy(TRACK)])
        session.wait_observed = lambda *_: None
        return session

    def test_saved_other_folder_restores_exact_namespace_without_browser_search_or_queue_change(self):
        session = self.session()
        peer = Peer()
        before = session.snapshot()
        with patch.object(session, 'select', side_effect=AssertionError('Unrelated source search')):
            session.load(peer, TRACK, 2)
        self.assertEqual(len(peer.sent), 1)
        self.assertEqual(peer.sent[0][1], LOCATOR)
        self.assertEqual(peer.variables['$hyphy_engine_restore_2'], '0.0')
        self.assertNotIn(LOCATOR, peer.sent[0][0])
        self.assertFalse(peer.values['deck 2 play'])
        self.assertEqual(session.snapshot(), before)
        self.assertNotIn(LOCATOR, str(session.snapshot()))

    def test_current_source_search_miss_can_restore_only_the_exact_local_identity(self):
        session = self.session()
        peer = Peer()
        track = {**TRACK, 'engine': {**TRACK['engine'], 'folder_id': session.folder['id']}}
        with patch.object(session, 'select', side_effect=RecordingLookupIncomplete('Unconfirmed')) as search:
            session.load(peer, track, 2)
        search.assert_called_once()
        self.assertEqual(peer.values['deck 2 get_filepath'], LOCATOR)

    def test_missing_local_identity_keeps_existing_search_guard_and_does_not_substitute(self):
        session = self.session('netsearch://bpDifferent')
        peer = Peer()
        with patch.object(session, 'select', side_effect=RecordingLookupIncomplete('Availability is unconfirmed')):
            with self.assertRaises(RecordingLookupIncomplete):
                session.load(peer, TRACK, 2)
        self.assertFalse(peer.sent)
        self.assertEqual(session.snapshot()['order'][0]['id'], TRACK['id'])
        self.assertIsNone(session.availability.blocked(TRACK['id']))

    def test_native_target_or_controls_changed_during_lookup_prevent_load(self):
        for changes in ({'deck 2 play': True}, {'deck 2 volume': .4}, {'deck 2 pitch': .9},
                        {'deck 2 pfl': True}, {'deck 2 loaded': True, 'deck 2 get_filepath': 'operator-record'},
                        {'get_browsed_folder_path': 'operator-folder'}, {'automix': True}):
            with self.subTest(changes=changes):
                session = self.session()
                peer = Peer()
                def changed(_):
                    peer.values.update(changes)
                    return ExactRecording(identity(LOCATOR), LOCATOR)
                with patch.object(session.recordings, 'find', side_effect=changed), self.assertRaises(BridgeError):
                    session.load(peer, TRACK, 2)
                self.assertFalse(peer.sent)

    def test_failed_occupant_is_bound_in_the_native_load_and_uncertain_receipts_are_not_replayed(self):
        failed = 'netsearch://bp710'
        for change in ('unchanged','foreign native load','unconfirmed receipt'):
            with self.subTest(change=change):
                peer = Peer()
                peer.values.update({'deck 2 loaded':True,'deck 2 get_filepath':failed,'deck 2 deck_has_error':True})
                target = paused_load_target(peer,2)
                if change == 'foreign native load':
                    peer.after_guards = lambda:peer.values.update({'deck 2 get_filepath':'Operator record'})
                if change == 'unconfirmed receipt':
                    peer.lost_gate_receipt = True

                def dispatch():
                    return dispatch_exact_load(peer,2,ExactRecording(identity(LOCATOR),LOCATOR),identity(LOCATOR),
                        identity('beatport:'),target,expected_occupant=identity(failed))

                if change == 'unchanged':
                    dispatch()
                    self.assertEqual(peer.values['deck 2 get_filepath'],LOCATOR)
                elif change == 'foreign native load':
                    with self.assertRaisesRegex(BridgeError,'failed incoming recording changed'):
                        dispatch()
                    self.assertEqual(peer.values['deck 2 get_filepath'],'Operator record')
                else:
                    with self.assertRaisesRegex(BridgeError,'remains unconfirmed'):
                        dispatch()
                self.assertEqual(len(peer.sent),1)
                script, _ = peer.sent[0]
                self.assertIn('deck 2 deck_has_error ?',script)
                self.assertNotIn(failed,script)
                self.assertEqual(peer.variables['$hyphy_engine_failed_occupant_2'],'0.0')
                self.assertEqual(peer.variables['$hyphy_engine_restore_2'],'0.0')

    def test_overlap_rearm_does_not_accept_a_foreign_paused_target_sample(self):
        session = self.session()
        peer = Peer()
        failed = identity('netsearch://bp710')
        replacement = identity('netsearch://bp711')
        track = {**TRACK,'id':'virtualdj:'+replacement,'engine':{'selection_id':replacement},
                 'catalog':{'provider':'beatport','track_id':'711'}}
        peer.values.update({'deck 2 loaded':True,'deck 2 get_filepath':'netsearch://bp799'})
        with (patch.object(session,'select',side_effect=AssertionError('No browser fallback')),
              session.preparation_authority(lambda:None,failed_occupant=(2,failed)),
              self.assertRaisesRegex(BridgeError,'failed incoming recording changed')):
            session.load(peer,track,2,measured_rearm=True)
        self.assertEqual(peer.sent,[])
        self.assertEqual(peer.stages,[])
        self.assertEqual(peer.values['deck 2 get_filepath'],'netsearch://bp799')

    def test_failed_occupant_guard_requires_a_canonical_service_locator(self):
        for original in ('netsearch://BP710','netsearch://va710','/Music/local.mp3'):
            with self.subTest(original=original):
                peer = Peer()
                peer.values.update({'deck 2 loaded':True,'deck 2 get_filepath':original,'deck 2 deck_has_error':True})
                target = paused_load_target(peer,2)
                with self.assertRaisesRegex(BridgeError,'No replacement was loaded'):
                    dispatch_exact_load(peer,2,ExactRecording(identity(LOCATOR),LOCATOR),identity(LOCATOR),
                        identity('beatport:'),target,expected_occupant=identity(original))
                self.assertEqual(peer.sent,[])
                self.assertEqual(peer.values['deck 2 get_filepath'],original)
                self.assertNotIn('$hyphy_engine_failed_occupant_2',peer.variables)

    def test_first_successor_load_checks_the_occupant_inside_the_native_action(self):
        desired = 'netsearch://ap123'
        source = identity('applemusic:')
        track = {'id':'virtualdj:'+identity(desired),'title':'Incoming',
                 'engine':{'selection_id':identity(desired),'folder_id':source},
                 'catalog':{'provider':'apple-music','track_id':'123'}}
        manual = 'netsearch://bp456'
        local = "/Private Music/Set 'demo'.flac"
        foreign = '/Private Music/Another song.flac'
        cases = (
            ('empty',None,None,False,True),
            ('inserted',None,foreign,False,False),
            ('unchanged manual',manual,manual,False,True),
            ('unchanged local',local,local,False,True),
            ('replaced',manual,foreign,False,False),
            ('unloaded',manual,None,False,False),
            ('started',manual,manual,True,False),
        )
        for name, initial, actual, playing, allowed in cases:
            with self.subTest(name=name):
                session = self.session()
                session.folder = {'id':source}
                observed = self.first_successor_pair(session,initial)
                peer = AtomicTargetPeer(initial)
                peer.before_native_gate = lambda: peer.values.update({
                    'deck 2 loaded':bool(actual),'deck 2 get_filepath':actual or '', 'deck 2 play':playing})
                refusal = nullcontext() if allowed else self.assertRaises(PausedTargetChanged)
                with (patch.object(session,'select') as browse,
                      session.preparation_authority(lambda:None,first_successor_target=observed),refusal):
                    session.load(peer,track,2,measured_rearm=True)
                browse.assert_not_called()
                self.assertEqual(peer.actual_loads,[desired] if allowed else [])
                self.assertEqual(len(peer.sent),1)
                script, _ = peer.sent[0]
                self.assertLess(len(('/vdj/' + VirtualDJ.path(script)).encode()),512)
                self.assertNotIn('(',script)
                self.assertNotIn("set_var '$hyphy_engine_restore_2' 0",script)
                self.assertIn("get_var '$hyphy_engine_restore_2' & param_cast 'text' & deck 2 load &",script)
                self.assertNotIn(desired,script)
                if initial:
                    self.assertNotIn(initial,script)
                    self.assertEqual(peer.variables['$hyphy_engine_owner_2'],'0.0')
                self.assertEqual(peer.variables['$hyphy_engine_restore_2'],'0.0')
                self.assertEqual(peer.values['deck 2 get_filepath'],desired if allowed else (actual or ''))
                self.assertEqual(peer.values['deck 2 play'],playing)

    def test_first_successor_refuses_unproven_or_stale_target_without_a_second_route(self):
        desired = 'netsearch://ap123'
        source = identity('applemusic:')
        track = {'id':'virtualdj:'+identity(desired),'title':'Incoming',
                 'engine':{'selection_id':identity(desired),'folder_id':source},
                 'catalog':{'provider':'apple-music','track_id':'123'}}
        manual = 'netsearch://bp456'
        for outcome in ('before first target read','uncomparable','stale scope','uncertain native result',
                        'operator changed before foreground read','current telemetry changed during staging','lost handle'):
            with self.subTest(outcome=outcome):
                session = self.session()
                session.folder = {'id':source}
                locator = 'https://private.example/secret.ogg' if outcome=='uncomparable' else manual
                observed = self.first_successor_pair(session,None if outcome=='before first target read' else locator)
                peer = AtomicTargetPeer(locator)
                scope_current = [True]
                if outcome=='stale scope':
                    peer.after_stage = lambda: scope_current.__setitem__(0,False)
                if outcome=='uncertain native result':
                    peer.lost_gate_receipt = True
                if outcome=='operator changed before foreground read':
                    self.first_successor_pair(session,'/Private Music/Operator.flac')
                if outcome=='current telemetry changed during staging':
                    peer.after_stage = lambda: self.first_successor_pair(session,'/Private Music/Operator.flac')
                handle = (patch.object(session.loader,'automatic_preparation_handle',return_value=None)
                          if outcome=='lost handle' else nullcontext())

                def authorize():
                    if not scope_current[0]:
                        raise TimedRefillRevoked('The scope changed.')

                with (handle,patch.object(session,'select') as browse,
                      session.preparation_authority(authorize,first_successor_target=observed),
                      self.assertRaises(BridgeError) as refused):
                    session.load(peer,track,2,measured_rearm=True)
                self.assertNotIn(locator,str(refused.exception))
                browse.assert_not_called()
                sent = int(outcome=='uncertain native result')
                self.assertEqual(len(peer.sent),sent)
                self.assertEqual(peer.actual_loads,[desired] if sent else [])
                self.assertEqual(peer.values['deck 2 get_filepath'],desired if sent else locator)
                if outcome in ('uncomparable','stale scope','uncertain native result','current telemetry changed during staging'):
                    self.assertEqual(peer.variables['$hyphy_engine_restore_2'],'0.0')
                elif outcome in ('operator changed before foreground read','lost handle'):
                    self.assertEqual(peer.stages,[])

    def first_successor_pair(self, session, paused_locator):
        import time

        playing = {'deck':1,'loaded':True,'playing':True,'id':TRACK['id']}
        paused_id = 'virtualdj:'+identity(paused_locator) if paused_locator else None
        paused = {'deck':2,'loaded':bool(paused_locator),'playing':False,'id':paused_id}
        session.update(order=[{'id':TRACK['id']}],index=0,telemetry={
            'sampledAt':time.time(),'crossfader':0,'decks':[playing,paused]})
        return [1,2,paused_id,bool(paused_locator)]

    def test_steady_recovery_into_empty_deck_refuses_native_occupancy_and_never_replays(self):
        digest = identity('netsearch://bp711')
        track = {**TRACK,'id':'virtualdj:'+digest,'engine':{'selection_id':digest},
                 'catalog':{'provider':'beatport','track_id':'711'}}
        for change in ('unchanged','sample already occupied','occupied during dispatch','unconfirmed receipt'):
            with self.subTest(change=change):
                session,peer = self.session(),Peer()
                occupy = lambda:peer.values.update({'deck 2 loaded':True,'deck 2 get_filepath':'Operator record'})
                if change == 'sample already occupied':
                    occupy()
                if change == 'occupied during dispatch':
                    peer.after_guards = occupy
                if change == 'unconfirmed receipt':
                    peer.lost_gate_receipt = True
                with (patch.object(session,'select',side_effect=AssertionError('No browser fallback')),
                      session.preparation_authority(lambda:None,failed_occupant=(2,None))):
                    if change == 'unchanged':
                        session.load(peer,track,2,measured_rearm=True)
                        self.assertEqual(peer.values['deck 2 get_filepath'],'netsearch://bp711')
                    else:
                        with self.assertRaises(BridgeError):
                            session.load(peer,track,2,measured_rearm=True)
                        if change != 'unconfirmed receipt':
                            self.assertEqual(peer.values['deck 2 get_filepath'],'Operator record')
                self.assertEqual(len(peer.sent),0 if change == 'sample already occupied' else 1)
                if peer.sent:
                    script, _ = peer.sent[0]
                    self.assertIn('deck 2 play ?',script)
                    self.assertIn('deck 2 loaded ?',script)

    def test_manual_cancellation_during_lookup_prevents_load(self):
        session = self.session()
        peer = Peer()
        def cancelled(_):
            session.cancel.set()
            return ExactRecording(identity(LOCATOR), LOCATOR)
        with patch.object(session.recordings, 'find', side_effect=cancelled), self.assertRaises(Cancelled):
            session.load(peer, TRACK, 2)
        self.assertFalse(peer.sent)

    def test_wrong_identity_and_lost_confirmation_never_replay_load_or_fall_back(self):
        for failure in ('wrong', 'lost'):
            with self.subTest(failure=failure):
                session = self.session()
                peer = Peer()
                setattr(peer, failure, True)
                now = [100.0]
                session.wait_observed = lambda _client, seconds: now.__setitem__(0, now[0] + seconds)
                with patch('hyphy_engine.vdj_session.time.monotonic', side_effect=lambda: now[0]), \
                     patch.object(session, 'select', side_effect=AssertionError('Load cannot fall back after dispatch')), \
                     self.assertRaisesRegex(BridgeError, 'unconfirmed'):
                    session.load(peer, TRACK, 2)
                self.assertEqual(len(peer.sent), 1)
                self.assertFalse(peer.values['deck 2 play'])
                self.assertEqual(session.snapshot()['order'][0]['id'], TRACK['id'])

    def test_rolling_exact_load_fences_host_scope_and_final_native_pair(self):
        changes = {
            'play':{'deck 1 play':False},
            'outgoing recording':{'deck 1 get_filepath':'netsearch://bp22'},
            'crossfader':{'crossfader':.55},
            'outgoing assignment':{"deck 1 cross_assign 'left'":False},
            'incoming assignment':{"deck 2 cross_assign 'right'":False},
            'automix':{'automix':True},
            'folder':{'get_browsed_folder_path':'beatport:'},
            'deck count':{'get_decks':2},
            'spare':{'deck 3 play':True},
            'paused recording':{'deck 2 get_filepath':'netsearch://bp44'},
        }
        verified = ('verified','verified reverse','verified two decks')
        for case in (*verified,'scope','lost',*changes):
            with self.subTest(case=case):
                target_deck = 1 if case=='verified reverse' else 2
                outgoing_deck = 3-target_deck
                session,peer = self.session(),RollingTargetPeer(target_deck)
                if case=='verified two decks':
                    peer.values['get_decks'] = 2
                session.folder = {'id':identity('applemusic:')}
                outgoing = {'id':'virtualdj:'+identity('netsearch://bp11'),
                            'catalog':{'provider':'beatport','track_id':'11'}}
                owner = session.loader.atomic_rolling_owner(outgoing,session.folder['id'])
                self.assertEqual(owner,identity('netsearch://bp11'))
                self.assertIsNone(session.loader.atomic_rolling_owner(outgoing,identity('other:')))
                self.assertIsNone(session.loader.atomic_rolling_owner({**outgoing,'catalog':{}},session.folder['id']))
                incoming_id = 'virtualdj:'+identity('netsearch://bp19')
                decks = [{'deck':outgoing_deck,'loaded':True,'playing':True,'id':outgoing['id']},
                         {'deck':target_deck,'loaded':True,'playing':False,'id':incoming_id}]
                session.update(phase='playing',active=True,order=[outgoing],index=0,telemetry={
                    'crossfader':float(outgoing_deck-1),'sampledAt':time.time(),
                    'decks':sorted(decks,key=lambda row:row['deck'])})
                track = {**TRACK,'catalog':{'provider':'beatport','track_id':'33'},
                         'id':'virtualdj:'+identity('netsearch://bp33'),
                         'engine':{'selection_id':identity('netsearch://bp33')}}
                original_authority = session.send
                authorized = True

                def authorize():
                    if not authorized:
                        raise TimedRefillRevoked('The timed queue scope changed.')

                def dispatch(client, script):
                    nonlocal authorized
                    if case=='scope':
                        authorized = False
                    return original_authority(client,script)

                peer.before_native_gate = lambda: peer.values.update(changes.get(case,{}))
                peer.lost_gate_receipt = case=='lost'
                with (patch.object(session,'locate_for_load',side_effect=AssertionError('No browser retry')),
                      patch.object(session,'send',side_effect=dispatch),
                      patch('hyphy_engine.vdj_catalog.secrets.randbelow',return_value=999_998),
                      session.preparation_authority(authorize,
                          first_successor_target=[outgoing_deck,target_deck,incoming_id,True],
                          rolling_load_owner=(outgoing_deck,owner))):
                    if case in verified:
                        session.load(peer,track,target_deck,measured_rearm=True)
                    else:
                        error = TimedRefillRevoked if case=='scope' else BridgeError if case=='lost' else PausedTargetChanged
                        with self.assertRaises(error):
                            session.load(peer,track,target_deck,measured_rearm=True)
                self.assertEqual(peer.actual_loads,['netsearch://bp33'] if case in (*verified,'lost') else [])
                self.assertEqual(len(peer.sent),int(case!='scope'))
                self.assertTrue(all(peer.variables[f'{slot}{target_deck}']=='0.0' for slot in ('$hro','$hri','$hrr')))

    def test_public_load_receipt_contains_only_exact_digest(self):
        peer = Peer()
        target = paused_load_target(peer, 2)
        result = load_exact_recording(peer, 2, ExactRecording(identity(LOCATOR), LOCATOR),
                                      identity(LOCATOR), identity('beatport:'), target, wait=lambda _: None)
        self.assertTrue(result['verified'])
        self.assertFalse(result['playback_verified'])
        self.assertNotIn(LOCATOR, str(result))

    def test_cast_load_keeps_quoted_local_filename_out_of_script_and_receipt(self):
        locator = '/Users/example/Music/a "quoted" \'release\' & `nothing`.mp3'
        peer = Peer()
        target = paused_load_target(peer, 2)
        result = load_exact_recording(peer, 2, ExactRecording(identity(locator), locator),
                                      identity(locator), identity('beatport:'), target, wait=lambda _: None)
        self.assertTrue(result['verified'])
        self.assertEqual(peer.values['deck 2 get_filepath'], locator)
        self.assertEqual(len(peer.stages), 1)
        self.assertEqual(len(peer.sent), 1)
        self.assertNotIn(locator, peer.sent[0][0])
        self.assertNotIn(locator, str(result))
        self.assertNotIn('`', peer.sent[0][0])
        self.assertFalse(peer.values['deck 2 play'])
        self.assertEqual(peer.variables['$hyphy_engine_restore_2'], '0.0')

    def background(self, session=None, *, native_lookup=False, track=TRACK):
        session = session or self.session()
        peer = Peer(3)
        job = BackgroundAnalysis(session, 'revision', [track])
        job.owned = True
        job.baseline = {'volume': 1, 'pfl': False, 'effect': 'Flanger'}
        job.thread = Mock()
        job.wait = lambda _: None
        if native_lookup:
            helper = session
        else:
            restored = (ExactRecording(identity(LOCATOR), LOCATOR), paused_load_target(peer, 3))
            helper = SimpleNamespace(folder=session.folder, locate_for_load=Mock(return_value=restored))
        def request(kind, script, argument):
            response = queue.Queue()
            job.pending.put((kind, script, argument, response))
            job.step(peer, 40)
            result = response.get_nowait()
            if isinstance(result, Exception):
                raise result
            return result
        job.request = request
        return peer, job, helper

    def test_spare_exact_restore_reports_each_folder_check_without_loading(self):
        for checkpoint in ('before-target', 'before-dispatch'):
            with self.subTest(checkpoint=checkpoint):
                session = self.session()
                peer, job, helper = self.background(session=session)
                job.exact_preparation = ExactRecording(identity(LOCATOR), LOCATOR)
                helper.loader = session.loader
                changed = 'synthetic:/private-operator-folder'

                def move_browser():
                    peer.values['get_browsed_folder_path'] = changed
                    if checkpoint == 'before-dispatch':
                        session.folder = {'id': identity(changed)}
                        session.catalog_job = SimpleNamespace(done=False,service_navigation=('prior-root',10))

                read = peer.query

                def query(script, kind=None):
                    if script == 'automix' and checkpoint == 'before-dispatch':
                        move_browser()
                    return read(script, kind)

                if checkpoint == 'before-target':
                    peer.after_stage = move_browser
                peer.query = query
                with self.assertRaisesRegex(BridgeError, 'catalog folder changed'):
                    job.load(helper, peer, TRACK, 3)
                self.assertFalse(peer.sent)
                self.assertEqual(len(peer.stages), 1)
                self.assertEqual(peer.variables['$hyphy_engine_restore_3'], '0.0')
                self.assertEqual(job.load_dispatches, 0)
                self.assertIsNone(job.requested_load)
                details = session.state['events'][-1]['restoreScope']
                self.assertEqual(details['checkpoint'], checkpoint)
                pending = checkpoint == 'before-dispatch'
                self.assertEqual(details['requestedFolderMatchesSession'], not pending)
                self.assertEqual(details['observedFolderMatchesSession'], pending)
                self.assertEqual(details['knownRootNavigationPending'], pending)
                self.assertTrue(details['emptyTargetRequired'])
                self.assertFalse(details['recordingFolderMatchesRequest'])
                self.assertNotIn(changed, str(details))
                self.assertNotIn(LOCATOR, str(details))

    def test_spare_exact_restore_preserves_folder_refusal_if_diagnostics_fail(self):
        query_counts = []
        for diagnostic_error in (None, RuntimeError('Event sink unavailable')):
            with self.subTest(diagnostic_error=diagnostic_error):
                session = self.session()
                peer, job, helper = self.background(session=session)
                job.exact_preparation = ExactRecording(identity(LOCATOR), LOCATOR)
                helper.loader = session.loader
                peer.after_stage = lambda: peer.values.update(get_browsed_folder_path='synthetic:/changed')
                peer.query = Mock(wraps=peer.query)
                with patch.object(job, 'record_restore_scope', side_effect=diagnostic_error) as diagnose:
                    with self.assertRaisesRegex(ExactRestoreFolderChanged, 'catalog folder changed') as raised:
                        job.load(helper, peer, TRACK, 3)
                self.assertEqual(raised.exception.checkpoint, 'before-target')
                self.assertIs(diagnose.call_args.args[1], raised.exception)
                self.assertFalse(peer.sent)
                self.assertEqual(job.load_dispatches, 0)
                self.assertEqual(peer.variables['$hyphy_engine_restore_3'], '0.0')
                query_counts.append(peer.query.call_count)
        self.assertEqual(query_counts[0], query_counts[1])

    def test_spare_same_folder_prefers_exact_provider_locator_over_browser_selection(self):
        beatport, apple_music = 'netsearch://bp317', 'netsearch://ap9317'
        session = self.session(beatport)
        database(session.recordings.database, [beatport, apple_music])
        track = {**TRACK, 'id':'virtualdj:'+identity(beatport),
                 'engine':{'selection_id':identity(beatport),'folder_id':session.folder['id']}}
        peer, job, helper = self.background(session,native_lookup=True,track=track)
        with (patch.object(session, 'select', side_effect=AssertionError('Browser could select another provider')),
              patch.object(session.loader, 'dispatch_selected', side_effect=AssertionError('Unparameterized spare Load'))):
            job.load(helper, peer, track, 3)
        self.assertEqual([value for _,value in peer.sent], [beatport])
        self.assertTrue(peer.values['deck 3 loaded'])
        self.assertFalse(peer.values['deck 3 play'])
        self.assertEqual(peer.values['deck 3 volume'],0)
        self.assertFalse(peer.values['deck 3 pfl'])
        self.assertEqual(job.loaded,track['engine']['selection_id'])
        self.assertEqual(peer.variables['$hyphy_engine_restore_3'],'0.0')

    def test_automatic_spare_load_uses_the_exact_apple_edition_without_browser_fallback(self):
        apple = 'netsearch://ap9020'
        session = self.session('netsearch://ap9010')
        track = {**TRACK,'id':'virtualdj:'+identity(apple),'title':'Give Life Back to Music',
                 'engine':{'selection_id':identity(apple),'folder_id':session.folder['id']},
                 'catalog':{'provider':'apple-music','track_id':'9020'}}
        for scenario in ('empty','occupied','occupied-at-dispatch'):
            with self.subTest(scenario=scenario):
                peer,job,helper = self.background(session,native_lookup=True,track=track)
                job.exact_preparation = session.loader.automatic_preparation_handle(track)
                self.assertIsNotNone(job.exact_preparation)
                def operator_load():
                    peer.values.update({'deck 3 loaded':True,'deck 3 get_filepath':'netsearch://ap9010'})
                if scenario=='occupied':
                    operator_load()
                elif scenario=='occupied-at-dispatch':
                    peer.after_guards = operator_load
                with (patch.object(session.loader,'find',side_effect=AssertionError('No timed database lookup')),
                      patch.object(session,'select',side_effect=AssertionError('No browser fallback')),
                      patch.object(session.loader,'dispatch_selected',side_effect=AssertionError('No implicit Load'))):
                    if scenario!='empty':
                        with self.assertRaisesRegex(BridgeError,'no longer empty|became occupied'):
                            job.load(helper,peer,track,3)
                        self.assertEqual(len(peer.sent),int(scenario=='occupied-at-dispatch'))
                        self.assertEqual(job.load_dispatches,len(peer.sent))
                        self.assertEqual(peer.values['deck 3 get_filepath'],'netsearch://ap9010')
                        self.assertFalse(job.owned)
                        self.assertIsNone(job.requested_load)
                        self.assertEqual(job.cleanup_descriptors(),[])
                        commands=list(peer.sent),list(peer.clears)
                        job.close(peer)
                        self.assertEqual((peer.sent,peer.clears),commands)
                        if scenario=='occupied-at-dispatch':
                            self.assertEqual(peer.variables['$hyphy_engine_restore_3'],'0.0')
                    else:
                        job.load(helper,peer,track,3)
                        self.assertEqual([value for _,value in peer.sent],[apple])
                        self.assertEqual(job.loaded,identity(apple))
                        self.assertFalse(peer.values['deck 3 play'])
                        self.assertEqual(peer.variables['$hyphy_engine_restore_3'],'0.0')

    def test_private_automatic_local_handle_requires_a_stable_verified_catalog_row(self):
        from test_vdj_catalog import CatalogPeer
        from hyphy_engine.vdj_catalog import selection

        session = self.session()
        peer = CatalogPeer()
        peer.locator = '/Fixture/Music/Daft Punk — Live.flac'
        value = peer.query

        def folder_moved(script, kind=None):
            result = value(script,kind)
            if script == 'get_browsed_artist':
                peer.folder = 'a different catalog'
            return result

        with patch('hyphy_engine.vdj_catalog.RECORDINGS',session.recordings):
            with patch.object(peer,'query',side_effect=folder_moved):
                with self.assertRaisesRegex(BridgeError,'Browser selection changed'):
                    selection(peer,True)
            self.assertIsNone(session.recordings.observed_exact(identity(peer.locator)))
            row = selection(peer,True)['metadata']
            proof = session.loader.automatic_preparation_handle(row)
            self.assertEqual(proof.value_for(row['engine']['selection_id']),peer.locator)
            self.assertNotIn(peer.locator,str(row))
            self.assertNotIn(peer.locator,repr(proof))
        self.assertEqual(peer.sent,[])

    def test_automatic_spare_load_requires_fresh_gate_receipts_and_never_replays_unknown_outcomes(self):
        apple = 'netsearch://ap9020'
        session = self.session()
        sid = identity(apple)
        track = {**TRACK,'id':'virtualdj:'+sid,'engine':{'selection_id':sid},
                 'catalog':{'provider':'apple-music','track_id':'9020'}}
        marker = '$hyphy_engine_spare_gate_3'
        for scenario in ('unavailable-before','stale-after'):
            with self.subTest(scenario=scenario):
                peer,job,helper = self.background(session,native_lookup=True,track=track)
                job.exact_preparation = session.loader.automatic_preparation_handle(track)
                if scenario=='unavailable-before':
                    peer.lost_gate_seed = True
                else:
                    peer.variables[marker] = '2'
                    peer.after_send = lambda:peer.variables.update({marker:'2'})
                with self.assertRaisesRegex(BridgeError,'unconfirmed'):
                    job.load(helper,peer,track,3)
                self.assertEqual(len(peer.sent),int(scenario=='stale-after'))
                self.assertEqual(job.load_dispatches,len(peer.sent))
                self.assertEqual(job.requested_load,sid if scenario=='stale-after' else None)
                self.assertTrue(job.owned)
                self.assertEqual(peer.variables['$hyphy_engine_restore_3'],'0.0')

    def test_spare_does_not_replace_an_operator_load_during_database_lookup(self):
        session = self.session()
        peer, job, helper = self.background(session,native_lookup=True)
        find = session.loader.find

        def operator_loaded(digest):
            peer.values.update({'deck 3 loaded':True,'deck 3 get_filepath':'netsearch://ap9317'})
            return find(digest)

        with (patch.object(session.loader,'find',side_effect=operator_loaded),
              patch.object(session,'select') as select,
              self.assertRaisesRegex(BridgeError,'target recording or controls changed')):
            job.load(helper,peer,TRACK,3)
        select.assert_not_called()
        self.assertFalse(peer.sent)
        self.assertEqual(job.load_dispatches,0)
        self.assertEqual(peer.values['deck 3 get_filepath'],'netsearch://ap9317')

    def test_spare_definite_database_miss_uses_one_guarded_browser_dispatch(self):
        session = self.session('netsearch://bpSameTitle')
        track = {**TRACK, 'engine': {**TRACK['engine'], 'folder_id': session.folder['id']}}
        peer, job, helper = self.background(session, native_lookup=True)

        def dispatch(connection, deck, digest, folder, *, before_dispatch):
            self.assertIs(connection, peer)
            self.assertEqual((deck,digest,folder),(3,track['engine']['selection_id'],session.folder['id']))
            before_dispatch()
            peer.values.update({'deck 3 loaded':True,'deck 3 get_filepath':LOCATOR})

        with (patch.object(session,'select') as select,
              patch.object(session.loader,'dispatch_selected',side_effect=dispatch) as selected,
              patch.object(session.loader,'dispatch_restored') as restored):
            job.load(helper,peer,track,3)
        select.assert_called_once()
        selected.assert_called_once()
        restored.assert_not_called()
        self.assertEqual(job.load_dispatches,1)
        self.assertEqual(job.loaded,track['engine']['selection_id'])

    def test_spare_browser_fallback_keeps_original_target_when_database_misses(self):
        session = self.session('netsearch://ap9317')
        track = {**TRACK, 'engine':{**TRACK['engine'], 'folder_id':session.folder['id']}}
        peer, job, helper = self.background(session,native_lookup=True,track=track)
        find = session.loader.find

        def operator_loaded_during_miss(digest):
            peer.values.update({'deck 3 loaded':True,'deck 3 get_filepath':'netsearch://ap9317'})
            return find(digest)

        with (patch.object(session.loader,'find',side_effect=operator_loaded_during_miss),
              patch.object(session,'select') as select,
              patch.object(session.loader,'dispatch_selected') as load,
              self.assertRaisesRegex(BridgeError,'controls changed before browser load')):
            job.load(helper,peer,track,3)
        select.assert_called_once()
        load.assert_not_called()
        self.assertFalse(peer.sent)
        self.assertEqual(job.load_dispatches,0)
        self.assertEqual(peer.values['deck 3 get_filepath'],'netsearch://ap9317')

    def test_spare_ambiguous_database_lookup_never_browses_or_dispatches(self):
        session = self.session()
        database(session.recordings.database,[LOCATOR,LOCATOR])
        peer, job, helper = self.background(session,native_lookup=True)
        with patch.object(session,'select') as select, self.assertRaisesRegex(BridgeError,'ambiguous duplicate'):
            job.load(helper,peer,TRACK,3)
        select.assert_not_called()
        self.assertFalse(peer.sent)
        self.assertEqual(job.load_dispatches,0)

    def test_foreground_same_folder_still_prefers_exact_browser_selection(self):
        session = self.session()
        track = {**TRACK, 'engine': {**TRACK['engine'], 'folder_id': session.folder['id']}}
        peer = Peer()
        with (patch.object(session,'select') as select,
              patch.object(session.loader,'find') as lookup,
              patch.object(session.loader,'load_selected',return_value={'verified':True}) as load):
            session.load(peer,track,2)
        select.assert_called_once()
        lookup.assert_not_called()
        load.assert_called_once()

    def test_spare_deck_restoration_retains_exact_cleanup_ownership_without_browser_selection(self):
        peer, job, helper = self.background()
        with patch('hyphy_engine.vdj_catalog.require_selection', side_effect=AssertionError('Unrelated selected row')):
            job.load(helper, peer, TRACK, 3)
        self.assertEqual(len(peer.sent), 1)
        self.assertEqual(peer.sent[0][1], LOCATOR)
        self.assertEqual(peer.variables['$hyphy_engine_restore_3'], '0.0')
        self.assertEqual(job.loaded, TRACK['engine']['selection_id'])
        descriptor = job.cleanup_descriptors()[0]
        self.assertEqual(descriptor['selectionId'], TRACK['engine']['selection_id'])
        self.assertFalse(descriptor['loadPending'])
        self.assertFalse(peer.values['deck 3 play'])

    def test_scoped_spare_restoration_clears_private_stage_after_authority_changes(self):
        peer, job, helper = self.background()
        original_query = peer.query
        changed = False
        folder_reads = 0

        def query(script, kind=None):
            nonlocal changed, folder_reads
            value = original_query(script, kind)
            if script == 'get_browsed_folder_path':
                folder_reads += 1
                if folder_reads == 2:changed = True
            return value

        def authorize():
            if changed:raise BridgeError('Timed catalog source changed.')

        peer.query = query
        job.authorize = authorize
        with self.assertRaisesRegex(BridgeError,'source changed'):
            job.load(helper,peer,TRACK,3)
        self.assertEqual(folder_reads,2)
        self.assertFalse(peer.sent)
        self.assertEqual(len(peer.stages),1)
        self.assertEqual(peer.variables['$hyphy_engine_restore_3'],'0.0')
        self.assertEqual(job.load_dispatches,0)
        self.assertIsNone(job.requested_load)

    def test_uncertain_spare_send_and_catalog_interrupt_cannot_replay_load(self):
        peer, job, helper = self.background()
        def uncertain():
            job.invalidate_catalog()
            raise BridgeError('Synthetic uncertain send')
        peer.after_send = uncertain
        with self.assertRaisesRegex(BridgeError, 'uncertain send'):
            job.load(helper, peer, TRACK, 3)
        helper.locate_for_load.assert_called_once_with(peer, TRACK, 3, prefer_restored=True)
        self.assertEqual(len(peer.sent), 1)
        descriptor = job.cleanup_descriptors()[0]
        self.assertTrue(descriptor['loadPending'])
        self.assertEqual(descriptor['selectionId'], TRACK['engine']['selection_id'])
        self.assertNotIn(LOCATOR, str(descriptor))

    def test_spare_preflight_failure_does_not_invent_pending_load_ownership(self):
        peer, job, helper = self.background()
        peer.values['automix'] = True
        with self.assertRaises(BridgeError):
            job.load(helper, peer, TRACK, 3)
        self.assertFalse(peer.sent)
        self.assertIsNone(job.requested_load)
        self.assertFalse(job.cleanup_descriptors()[0]['loadPending'])

    def dispatch(self, peer, before_dispatch=None):
        target = paused_load_target(peer, peer.deck)
        return dispatch_exact_load(peer, peer.deck, ExactRecording(identity(LOCATOR), LOCATOR),
                                   identity(LOCATOR), identity('beatport:'), target, before_dispatch)

    def test_stage_mismatch_clears_data_without_load_or_ownership_latch(self):
        peer = Peer()
        peer.bad_stage = True
        latch = Mock()
        with self.assertRaisesRegex(BridgeError, 'data was not verified'):
            self.dispatch(peer, latch)
        latch.assert_not_called()
        self.assertFalse(peer.sent)
        self.assertEqual(peer.variables['$hyphy_engine_restore_2'], '0.0')

    def test_target_change_after_staging_clears_data_without_load(self):
        peer = Peer()
        peer.after_stage = lambda: peer.values.update({'deck 2 volume': .4})
        with self.assertRaisesRegex(BridgeError, 'controls changed'):
            self.dispatch(peer)
        self.assertFalse(peer.sent)
        self.assertEqual(peer.variables['$hyphy_engine_restore_2'], '0.0')

    def test_atomic_native_guard_blocks_physical_play_after_host_checks(self):
        peer = Peer()
        peer.after_guards = lambda: peer.values.update({'deck 2 play': True})
        self.dispatch(peer)
        self.assertEqual(len(peer.sent), 1)
        self.assertFalse(peer.values['deck 2 loaded'])
        self.assertTrue(peer.values['deck 2 play'])
        self.assertEqual(peer.variables['$hyphy_engine_restore_2'], '0.0')

    def test_cancellation_immediately_before_dispatch_clears_staged_data(self):
        peer = Peer()
        with self.assertRaises(Cancelled):
            self.dispatch(peer, Mock(side_effect=Cancelled()))
        self.assertFalse(peer.sent)
        self.assertEqual(peer.variables['$hyphy_engine_restore_2'], '0.0')

    def test_clear_failure_is_explicit_and_does_not_replay_dispatched_load(self):
        peer, job, helper = self.background()
        peer.clear_failure = True
        peer.after_send = job.invalidate_catalog
        with self.assertRaisesRegex(ExactRestoreCleanupUnconfirmed, 'cleanup remains unconfirmed'):
            job.load(helper, peer, TRACK, 3)
        self.assertEqual(len(peer.sent), 1)
        self.assertEqual(len(peer.clears), 1)
        helper.locate_for_load.assert_called_once()
        self.assertTrue(job.cleanup_descriptors()[0]['loadPending'])

    def test_clear_failure_before_load_does_not_retry_or_invent_ownership(self):
        peer, job, helper = self.background()
        peer.clear_failure = True
        peer.bad_stage = True
        peer.after_stage = job.invalidate_catalog
        with self.assertRaises(ExactRestoreCleanupUnconfirmed):
            job.load(helper, peer, TRACK, 3)
        self.assertFalse(peer.sent)
        helper.locate_for_load.assert_called_once()
        self.assertIsNone(job.requested_load)


if __name__ == '__main__':
    unittest.main()

"""Offline checks for restoring a mixer arm after no native Play was sent."""
from contextlib import contextmanager, nullcontext
import re
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hyphy_engine.dj_bridge import BridgeDeadlineReached
from hyphy_engine.vdj_catalog import identity
from hyphy_engine.vdj_mixing import TransitionMixer
from hyphy_engine.vdj_session import DJSession, TimedHandoffWindowExpired, UnstartedMixerWindowExpired
from hyphy_engine.virtualdj_playback import VirtualDJConnection
from hyphy_engine.manual_opening import NATIVE_SCRIPT_LIMIT
from test_stream_failover import NativeGuardPeer, record_id


class ArmPeer(NativeGuardPeer):
    def __init__(self):
        super().__init__()
        self.controls = {deck:dict(eq_low_freq=.5,eq_mid_freq=.5,eq_high_freq=.5,level=1,
                                   **{'stem Vocal':.5,'stem Instru':.5}) for deck in (1,2)}
        self.playing = {deck:False for deck in range(1,5)}
        self.fader = 0
        self.mutation = None
        self.lost_receipt = False
        self.now = 0
        self.deadline = None
        self.inflight = None
        self.defer_first_restore = False
        self.fail_scratch_clear = False

    @contextmanager
    def native_deadline(self, cutoff):
        previous = self.deadline
        self.deadline = min(previous,cutoff) if previous is not None else cutoff
        try:
            yield
        finally:
            self.deadline = previous

    def check_budget(self):
        if self.deadline is not None and self.now >= self.deadline:
            raise BridgeDeadlineReached('Synthetically expired readback.')

    def query(self, script, kind=None):
        self.check_budget()
        if script=='crossfader':
            return self.fader
        if script in ('mixermode','fake_eq','fake_mixer','get_decks'):
            return {'mixermode': True,'fake_eq':False,'fake_mixer':False,'get_decks':4}[script]
        if script.startswith('deck '):
            _, text_deck, control = script.split(maxsplit=2)
            deck = int(text_deck)
            if control in self.controls.get(deck,{}):
                return self.controls[deck][control]
            if control=='play':
                return self.playing[deck]
            if control.startswith('cross_assign '):
                return control==("cross_assign 'left'" if deck==1 else "cross_assign 'right'")
            if control.startswith('has_stems'):
                return False
        return super().query(script,kind)

    def send(self, script):
        self.check_budget()
        if script.startswith('set_var '):
            if self.fail_scratch_clear and script=="set_var '$hma' 0":
                raise OSError('Synthetic marker revocation failure.')
            return super().send(script)
        if not script.startswith('( param_equal '):
            for action in script.split(' & '):
                self.set_control(action)
            return
        self.scripts.append(script)
        if self.defer_first_restore:
            self.defer_first_restore = False
            self.now = self.deadline+.01
            self.inflight = script
            return
        self.apply_guard(script)

    def apply_guard(self, script):
        marker = "'$hma'"
        ready = int(re.search(r"param_equal `get_var '\$hma'` (\d+)",script)[1])
        if self.variables[marker]!=ready:
            return
        if self.mutation:
            self.mutation()
        # Only the observed native values can authorize the final commands.
        incoming_changes = re.findall(r'param_equal `deck (\d) ([a-z_]+)` ([\d.]+)%',script)
        compare_recordings = re.findall(r"param_equal `deck (\d) get_filepath` `get_var ('[^']+')`",script)
        if (self.fader!=0 or any(self.playing[deck] for deck in (2,3,4)) or not self.playing[1]
                or any(self.locators[int(deck)]!=self.variables[slot] for deck,slot in compare_recordings)
                or any(self.controls[int(deck)][control]!=float(percent)/100
                       for deck,control,percent in incoming_changes)):
            self.variables[marker] += 2
            return
        for action in re.findall(r'deck \d (?:eq_[a-z_]+|level) [\d.]+%',script):
            self.set_control(action)
        if not self.lost_receipt:
            self.variables[marker] += 1

    def set_control(self, action):
        _, deck, control, value = action.split()
        self.controls[int(deck)][control] = float(value.rstrip('%'))/100


class UnstartedMixerArmTests(unittest.TestCase):
    def setUp(self):
        self.peer = ArmPeer()
        self.client = VirtualDJConnection(self.peer)
        self.session = DJSession(Lock())
        self.session.mixer = TransitionMixer(self.session.q,self.session.send)
        self.session.mixer.preflight(self.client)
        self.tracks = [{'id':record_id(i),'engine':{'selection_id':identity(self.peer.locators[i+1])}}
                       for i in range(2)]
        self.session.update(active=True,phase='playing',order=self.tracks,startedAt=123,index=0)
        self.session.state['copilot'].update(mode='leading',held=False)
        self.session.pair_decks = (1,2)
        self.peer.playing[1] = True
        self.recipe = {'entryLevel':.85}
        self.session.mixer.arm(self.client,1,2,self.recipe)
        self.scope = self.session.mixer_disarm_scope()

    def run_expiry(self, error=None):
        def miss(_client):
            raise error or UnstartedMixerWindowExpired('Mixer checks missed the transition window.',
                                                       self.scope,(1,2),self.recipe)

        self.session.control_lock.acquire()
        with patch.object(self.session,'connect',return_value=nullcontext(self.client)):
            self.session._work(miss)

    def test_restores_only_armed_paused_controls_and_next_preflight_is_usable(self):
        outgoing = self.peer.controls[1].copy()
        self.assertEqual((self.peer.controls[2]['eq_low_freq'],self.peer.controls[2]['eq_mid_freq']),(0,0))
        self.run_expiry()
        self.assertEqual(self.peer.controls[1],outgoing)
        self.assertEqual(self.peer.controls[2],outgoing)
        self.assertTrue(self.peer.playing[1])
        self.assertFalse(self.peer.playing[2])
        script, = self.peer.scripts
        self.assertLessEqual(len(script.encode('ascii'))+len('/vdj/'),NATIVE_SCRIPT_LIMIT)
        self.assertNotIn('netsearch://',script)
        self.assertNotIn(' play &',script)
        self.assertNotIn(' pause &',script)
        self.assertNotIn('deck 1 eq_',script)
        self.assertIn('crossfader_disable ?',script)
        self.assertIn('deck 2 pfl ?',script)
        self.assertIn('deck 4 play ?',script)
        self.assertIn('param_equal `deck 2 eq_mid_freq` 0%',script)
        self.assertIn('param_equal `deck 2 level` 85%',script)
        self.assertIn("param_equal `deck 1 get_filepath` `get_var '$hmo'`",script)
        self.assertIn("param_equal `deck 2 get_filepath` `get_var '$hmi'`",script)
        self.assertEqual(self.peer.variables["'$hmi'"],0)
        self.assertEqual(self.peer.variables["'$hmo'"],0)
        self.assertEqual(self.peer.variables["'$hma'"],0)
        self.assertEqual(self.session.snapshot()['phase'],'error')
        self.assertTrue(any(row.get('status')=='restored' for row in self.session.snapshot()['events']))
        self.peer.playing[1] = False
        TransitionMixer(self.session.q,self.session.send).preflight(self.client)

    def test_atomic_guard_preserves_manual_level_change_after_the_host_read(self):
        self.peer.mutation = lambda:self.peer.controls[2].update(level=.72)
        self.run_expiry()
        self.assertEqual(len(self.peer.scripts),1)
        self.assertEqual(self.peer.controls[2]['level'],.72)
        self.assertEqual(self.peer.controls[2]['eq_mid_freq'],0)
        self.assertTrue(self.peer.playing[1])

    def test_timed_terminal_expiration_restores_only_after_its_readback(self):
        error = TimedHandoffWindowExpired(self.session.timed_play_scope(),SimpleNamespace(dispatched=False),
                                          self.recipe,self.tracks,(1,2,3,4),disarm_scope=self.scope)
        self.run_expiry(error)
        self.assertEqual(len(self.peer.scripts),1)
        self.assertEqual(self.peer.controls[2]['eq_mid_freq'],.5)
        result = self.session.snapshot()
        self.assertEqual(result['phase'],'takeover')
        self.assertFalse(any(row.get('mixerArm') for row in result['events']))

    def test_owner_change_during_native_staging_revokes_the_one_write(self):
        stage = self.peer.send_text

        def stage_with_new_owner(script, value):
            stage(script,value)
            self.session.state['copilot']['mode'] = 'off'

        with patch.object(self.peer,'send_text',side_effect=stage_with_new_owner):
            self.run_expiry()
        self.assertEqual(self.peer.scripts,[])
        self.assertEqual(self.peer.controls[2]['eq_mid_freq'],0)
        self.assertEqual(self.peer.variables["'$hmi'"],0)
        self.assertEqual(self.peer.variables["'$hmo'"],0)

    def test_new_operator_command_never_dispatches_a_mixer_restore(self):
        self.session.state['copilot']['command'] = {'id':'different-turn','status':'confirmed'}
        self.run_expiry()
        self.assertEqual(self.peer.scripts,[])
        self.assertEqual(self.peer.controls[2]['eq_mid_freq'],0)

    def test_small_control_change_does_not_borrow_the_diagnostic_tolerance(self):
        self.peer.controls[2]['eq_low_freq'] = .0005
        self.assertTrue(self.session.mixer.unstarted_arm_readback(self.client,self.recipe))
        self.run_expiry()
        self.assertEqual(self.peer.scripts,[])
        self.assertEqual(self.peer.controls[2]['eq_low_freq'],.0005)
        self.assertEqual(self.peer.controls[2]['eq_mid_freq'],0)

    def test_atomic_guard_preserves_the_new_operator_program(self):
        def change_program():
            self.peer.locators[2] = 'netsearch://ap3'
            self.peer.fader = .25
            self.peer.playing[3] = True

        self.peer.mutation = change_program
        self.run_expiry()
        self.assertEqual(len(self.peer.scripts),1)
        self.assertEqual(self.peer.locators[2],'netsearch://ap3')
        self.assertEqual(self.peer.controls[2]['eq_mid_freq'],0)
        self.assertEqual(self.peer.fader,.25)
        self.assertTrue(self.peer.playing[3])

    def test_only_canonical_exact_stream_locators_are_eligible(self):
        self.peer.locators[2] = self.peer.locators[2].upper()
        self.run_expiry()
        self.assertEqual(self.peer.scripts,[])
        self.assertEqual(self.peer.controls[2]['eq_mid_freq'],0)

    def test_raw_locator_change_after_staging_refuses_even_a_case_only_change(self):
        stage = self.peer.send_text

        def stage_with_noncanonical_recording(script, value):
            stage(script,value)
            self.peer.locators[2] = 'netsearch://BP2'

        with patch.object(self.peer,'send_text',side_effect=stage_with_noncanonical_recording):
            self.run_expiry()
        self.assertEqual(self.peer.scripts,[])
        self.assertEqual(self.peer.controls[2]['eq_mid_freq'],0)

    def test_dispatched_handoff_cannot_restore(self):
        class Dispatched:
            dispatched = True

        self.assertFalse(self.session.restore_unstarted_mixer_arm(self.client,self.scope,(1,2),self.recipe,
                                                                handoff=Dispatched()))
        self.assertEqual(self.peer.scripts,[])

    def test_unknown_native_receipt_is_never_replayed_or_reported_as_success(self):
        self.peer.lost_receipt = True
        self.run_expiry()
        self.assertEqual(len(self.peer.scripts),1)
        self.assertTrue(any(row.get('status')=='unconfirmed' for row in self.session.snapshot()['events']))
        self.assertFalse(any(row.get('status')=='restored' for row in self.session.snapshot()['events']))

    def test_receipt_deadline_leaves_time_to_revoke_an_inflight_guard(self):
        self.peer.defer_first_restore = True
        self.run_expiry()
        self.assertEqual(len(self.peer.scripts),1)
        self.assertIsNotNone(self.peer.inflight)
        self.assertTrue(all(value==0 for value in self.peer.variables.values()))
        self.session.state['copilot']['mode'] = 'off'
        self.peer.apply_guard(self.peer.inflight)
        self.assertEqual(self.peer.controls[2]['eq_mid_freq'],0)

    def test_unconfirmed_scratch_clear_is_retained_and_verified_by_paused_cleanup(self):
        self.peer.defer_first_restore = True
        self.peer.fail_scratch_clear = True
        self.run_expiry()
        result = self.session.snapshot()
        self.assertTrue(result['resumeBlocked'])
        self.assertEqual(result['cleanupPending'], {'ramps': [], 'unknown': False, 'mixerArmScratch': True})
        self.assertEqual(self.peer.variables["'$hmo'"],0)
        self.assertEqual(self.peer.variables["'$hmi'"],0)
        self.peer.fail_scratch_clear = False
        self.peer.playing[1] = False
        self.session.retry_paused_cleanup(self.client)
        self.assertFalse(self.session.snapshot()['resumeBlocked'])
        self.assertTrue(all(value==0 for value in self.peer.variables.values()))
        self.assertEqual(len(self.peer.scripts),1)

    def test_stem_arm_is_outside_frequency_eq_recovery(self):
        self.session.mixer.lead_mode = 'stems'
        self.run_expiry()
        self.assertEqual(self.peer.scripts,[])


if __name__ == '__main__':
    unittest.main()

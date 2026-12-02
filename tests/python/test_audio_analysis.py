"""Simulated bridge boundaries, separate from the real paused scan evidence."""
import copy
import errno
import json
from unittest.mock import patch
from pathlib import Path
import tempfile
import unittest

from hyphy_engine.audio_analysis import (
    AudioAnalysisTimeout, DecodedDurationMismatch, PLUGIN, read_scan, restore_effect, scan_track, validate_scan, verified_energy,
)
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.vdj_catalog import identity

LOCATOR = 'fixture-local-recording'
SID = identity(LOCATOR)
TRACK = {'engine': {'selection_id': SID}}


def report():
    return {'version': 2, 'recordingId': SID, 'scanStartedAtMs': 100000,
            'sampleRate': 44100, 'duration': 10, 'totalFrames': 441000,
            'coveredFrames': 441000, 'bufferReadComplete': True, 'audioSaved': False,
            'features': [{'seconds': n*.5, 'duration': .5, 'rmsDb': -20,
                          'lowDb': -25, 'highDb': -30, 'crestDb': 10} for n in range(20)]}


class Peer:
    def __init__(self, root, zero_first=False):
        self.root = root; self.now = 0; self.commands = []; self.effect = 'Flanger'
        self.active = False; self.playing = False; self.scans = 0
        self.zero_first = zero_first; self.changed = False
    def wait(self, seconds): self.now += seconds
    def clock(self): return self.now
    def query(self, q, kind=None):
        if q in ('deck 1 play', 'deck 2 play'): return self.playing
        if q == 'deck 1 get_filepath': return 'changed' if self.changed else LOCATOR
        if q == 'deck 1 get_effect_name 1': return self.effect
        if q == 'deck 1 effect_active 1': return self.active
        if q == 'deck 1 get_effect_string 1 1': return 'Buffer read finished. Hyphy Engine must verify decoding.'
        raise AssertionError(q)
    def send(self, q):
        self.commands.append(q)
        if q.startswith('deck 1 effect_select 1 '): self.effect = q.split('"')[1]
        elif q == 'deck 1 effect_active 1 on': self.active = True
        elif q == 'deck 1 effect_active 1 off': self.active = False
        elif q == 'deck 1 effect_button 1 1':
            self.scans += 1; data = report(); data['scanStartedAtMs'] += self.scans
            if self.zero_first and self.scans == 1:
                for f in data['features'][10:]: f['rmsDb'] = f['lowDb'] = f['highDb'] = -120
            (self.root/(SID+'.json')).write_text(json.dumps(data))
        else: raise AssertionError(q)


class SavingPeer(Peer):
    def __init__(self, root, failures):
        super().__init__(root)
        self.failures = failures
        self.attempts = 0

    def send(self, command):
        if command == 'deck 1 effect_button 1 1':
            self.attempts += 1
            if self.attempts <= self.failures:
                self.commands.append(command)
                return
        super().send(command)

    def query(self, query, kind=None):
        if query == 'deck 1 get_effect_string 1 1' and self.attempts <= self.failures:
            return 'Could not save the local feature report.'
        return super().query(query,kind)


class AudioAnalysisTests(unittest.TestCase):
    def test_restore_waits_for_native_deactivation_before_reselecting(self):
        class DelayedPeer(Peer):
            off_at=None
            def send(self,q):
                if q=='deck 1 effect_active 1 off':
                    self.commands.append(q);self.off_at=self.now+.2;return
                if q.startswith('deck 1 effect_select') and self.active:
                    raise AssertionError('Cannot change the selection before deactivation is acknowledged')
                super().send(q)
            def query(self,q,kind=None):
                if self.off_at is not None and self.now>=self.off_at:self.active=False
                return super().query(q,kind)
        peer=DelayedPeer(None);peer.effect=PLUGIN;peer.active=True
        restore_effect(peer,1,'Flanger',wait=peer.wait,clock=peer.clock)
        self.assertGreaterEqual(peer.now,.2);self.assertEqual(peer.effect,'Flanger');self.assertFalse(peer.active)
        self.assertEqual(peer.commands.count('deck 1 effect_active 1 off'),1)

    def test_unconfirmed_deactivation_never_selects_replacement_and_is_bounded(self):
        peer=Peer(None);peer.effect=PLUGIN;peer.active=True
        peer.send=lambda q:peer.commands.append(q)
        with self.assertRaisesRegex(BridgeError,'deactivation was not confirmed'):
            restore_effect(peer,1,'Flanger',wait=peer.wait,clock=peer.clock)
        self.assertEqual(peer.commands,['deck 1 effect_active 1 off']);self.assertLess(peer.now,3.1)

    def test_cleanup_does_not_touch_operator_replacement(self):
        peer=Peer(None);peer.effect='Echo';peer.active=True
        restore_effect(peer,1,'Flanger',wait=peer.wait,clock=peer.clock)
        self.assertEqual(peer.commands,[]);self.assertEqual(peer.effect,'Echo');self.assertTrue(peer.active)

    def test_zero_filled_early_buffer_never_passes_as_quiet_audio(self):
        data = report()
        for f in data['features'][10:]: f['rmsDb'] = -120
        with self.assertRaisesRegex(ValueError, 'still silent'): validate_scan(data, 9.8)
        data = report()
        for f in data['features'][3:14]: f['rmsDb'] = -120
        with self.assertRaisesRegex(ValueError, 'interior'): validate_scan(data, 9.8)

    def test_inconsistent_missing_or_nonfinite_measurements_are_rejected(self):
        for field, value in [('bufferReadComplete', False), ('coveredFrames', 440999),
                             ('duration', float('nan')), ('sampleRate', True)]:
            bad = report(); bad[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError): validate_scan(bad, 9.8)
        bad = report(); bad['features'][4]['seconds'] += .1
        with self.assertRaises(ValueError): validate_scan(bad, 9.8)
        with self.assertRaises(ValueError): validate_scan(report(), None)

    def test_repeated_scans_confirm_settled_audio_and_restore_effect(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); peer = Peer(root, zero_first=True)
            result = scan_track(peer, TRACK, 9.8, root=root, clock=peer.clock, wait=peer.wait)
            self.assertEqual(result['passes'], 3)
            self.assertGreaterEqual(result['stableForSeconds'], 1)
            self.assertEqual(peer.effect, 'Flanger'); self.assertFalse(peer.active)
            self.assertTrue(all('effect_' in c for c in peer.commands))
            energy = verified_energy(SID, 10, root)
            self.assertEqual(energy['coverage'], 1)
            self.assertFalse(energy['vocalsDetected'])
            self.assertFalse(energy['semanticSections'])
            self.assertNotIn(LOCATOR, json.dumps(energy))

    def test_native_report_write_recovers_once_without_crediting_the_failed_pass(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); peer = SavingPeer(root,1)
            (root/(SID+'.json')).write_text(json.dumps(report()))
            result = scan_track(peer,TRACK,9.8,root=root,clock=peer.clock,wait=peer.wait)
            self.assertEqual((peer.attempts,result['passes']),(3,2))
            self.assertIsNotNone(verified_energy(SID,10,root))
            self.assertEqual(peer.effect,'Flanger')

    def test_native_report_write_failure_respects_deadline_and_exact_deck(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for timeout,attempts in ((.9,1),(40,2)):
                with self.subTest(timeout=timeout):
                    peer = SavingPeer(root,5)
                    with self.assertRaisesRegex(BridgeError,'report store') as caught:
                        scan_track(peer,TRACK,9.8,root=root,clock=peer.clock,wait=peer.wait,timeout=timeout)
                    self.assertEqual(caught.exception.kind,'native-write')
                    self.assertNotIsInstance(caught.exception,AudioAnalysisTimeout)
                    self.assertEqual(peer.attempts,attempts)
                    self.assertIsNone(verified_energy(SID,10,root))
                    self.assertEqual(peer.effect,'Flanger')
            peer = SavingPeer(root,5)

            def wait(seconds):
                peer.wait(seconds)
                if seconds >= 1:
                    peer.changed = True

            with self.assertRaisesRegex(BridgeError,'recording changed'):
                scan_track(peer,TRACK,9.8,root=root,clock=peer.clock,wait=wait)
            self.assertEqual(peer.attempts,1)
            self.assertIsNone(verified_energy(SID,10,root))

    def test_slow_effect_read_cannot_dispatch_a_native_store_retry_after_deadline(self):
        class SlowEffectPeer(SavingPeer):
            lost_owner = False

            def query(self,query,kind=None):
                if query=='deck 1 get_effect_name 1' and self.attempts==1 and 1 < self.now < 1.5:
                    self.wait(.5)
                    self.lost_owner = True
                return super().query(query,kind)

        with tempfile.TemporaryDirectory() as d:
            root = Path(d); peer = SlowEffectPeer(root,1)
            with self.assertRaisesRegex(BridgeError,'report store') as caught:
                scan_track(peer,TRACK,9.8,root=root,clock=peer.clock,wait=peer.wait,timeout=1.5)
            self.assertEqual(caught.exception.kind,'native-write')
            self.assertEqual(peer.attempts,1)
            self.assertIsNone(verified_energy(SID,10,root))
            self.assertEqual(peer.effect,'Flanger')
            self.assertFalse(peer.active)
            peer = SlowEffectPeer(root,1)

            def check():
                if peer.lost_owner:
                    raise BridgeError('The owning queue changed.')

            with self.assertRaisesRegex(BridgeError,'owning queue changed'):
                scan_track(peer,TRACK,9.8,root=root,clock=peer.clock,wait=peer.wait,check=check)
            self.assertEqual(peer.attempts,1)
            self.assertEqual(peer.effect,'Flanger')
            self.assertFalse(peer.active)

    def test_receipt_write_retries_capacity_but_not_access_errors(self):
        for code,recovery in ((errno.ENOSPC,True),(errno.EDQUOT,False),(errno.EACCES,False)):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as d:
                root = Path(d); peer = Peer(root); writes = []
                original = Path.replace

                def replace(path,target):
                    if path.name.endswith('.verified.partial'):
                        writes.append(path)
                        if len(writes)==1 or not recovery:
                            raise OSError(code,'fixture storage failure',str(path))
                    return original(path,target)

                with patch.object(Path,'replace',replace):
                    if recovery:
                        result = scan_track(peer,TRACK,9.8,root=root,clock=peer.clock,wait=peer.wait)
                        self.assertEqual(result['passes'],2)
                        self.assertIsNotNone(verified_energy(SID,10,root))
                    else:
                        with self.assertRaisesRegex(BridgeError,'report store') as caught:
                            scan_track(peer,TRACK,9.8,root=root,clock=peer.clock,wait=peer.wait)
                        self.assertEqual(caught.exception.kind,'access' if code==errno.EACCES else 'capacity')
                        self.assertIsNone(verified_energy(SID,10,root))
                self.assertEqual(len(writes),1 if code==errno.EACCES else 2)
                self.assertEqual(peer.scans,2)
                self.assertEqual(peer.effect,'Flanger')

    def test_receipt_retry_refuses_a_replaced_feature_report(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); peer = Peer(root); writes = []

            def replace(path,target):
                writes.append(path)
                new_report = report()
                new_report['scanStartedAtMs'] += 300
                (root/(SID+'.json')).write_text(json.dumps(new_report))
                raise OSError(errno.ENOSPC,'fixture storage failure')

            with patch.object(Path,'replace',replace), self.assertRaisesRegex(BridgeError,'report changed'):
                scan_track(peer,TRACK,9.8,root=root,clock=peer.clock,wait=peer.wait)
            self.assertEqual(len(writes),1)
            self.assertIsNone(verified_energy(SID,10,root))
            self.assertEqual(peer.effect,'Flanger')

    def test_receipt_retry_checks_deadline_after_identity_digest_and_partial_write(self):
        for slow_boundary in ('identity','digest','partial write'):
            with self.subTest(boundary=slow_boundary), tempfile.TemporaryDirectory() as d:
                root = Path(d); peer = Peer(root); swaps = []; partial_writes = 0
                original_query = peer.query
                original_replace = Path.replace
                original_write = Path.write_text

                def query(command,kind=None):
                    if swaps and slow_boundary=='identity' and command=='deck 1 get_filepath':
                        peer.wait(.5)
                    return original_query(command,kind)

                def read(identity,root):
                    if swaps and slow_boundary=='digest':
                        peer.wait(.5)
                    return read_scan(identity,root)

                def write(path,value):
                    nonlocal partial_writes
                    if path.name.endswith('.verified.partial'):
                        partial_writes += 1
                        if partial_writes==2 and slow_boundary=='partial write':
                            peer.wait(.5)
                    return original_write(path,value)

                def replace(path,target):
                    if path.name.endswith('.verified.partial'):
                        swaps.append(peer.now)
                        if len(swaps)==1:
                            raise OSError(errno.ENOSPC,'fixture storage failure')
                    return original_replace(path,target)

                with (patch.object(Path,'replace',replace),patch.object(Path,'write_text',write),
                      patch.object(peer,'query',query),patch('hyphy_engine.audio_analysis.read_scan',side_effect=read)):
                    with self.assertRaisesRegex(BridgeError,'report store') as caught:
                        scan_track(peer,TRACK,9.8,root=root,clock=peer.clock,wait=peer.wait,timeout=2.5)
                self.assertEqual(caught.exception.kind,'capacity')
                self.assertEqual(partial_writes,2 if slow_boundary=='partial write' else 1)
                self.assertEqual(len(swaps),1)
                self.assertIsNone(verified_energy(SID,10,root))
                self.assertEqual(peer.effect,'Flanger')
                self.assertFalse(peer.active)

    def test_verified_energy_accepts_only_bounded_quiet_decoder_padding(self):
        def padded_report():
            data=report()
            prototype=data['features'][0]
            duration=137.682
            frames=round(duration*data['sampleRate'])
            data.update(duration=duration,totalFrames=frames,coveredFrames=frames,features=[])
            for i in range(276):
                start=i/2
                level=-20 if start<136 else (-66,-73.4,-77.720207,-93.929435)[i-272]
                row={**prototype,'seconds':start,'duration':min(.5,duration-start),'rmsDb':level}
                data['features'].append(row)
            data['features'][-2]['crestDb']=-66.787173-(-77.720207)
            data['features'][-1]['crestDb']=-90.308999-(-93.929435)
            return data

        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for name,saved,end in [('quiet',137.140,135.590667),('shorter',137.8,135.590667),
                                   ('overlong',136.6,135.590667),('marker',137.140,137.2),
                                   ('straddling',137.140,135.590667),('late signal',137.140,135.590667),
                                   ('straddling impulse',137.140,135.590667),('late impulse',137.140,135.590667)]:
                with self.subTest(name=name):
                    data=padded_report()
                    if name=='straddling':data['features'][-2]['rmsDb']=-54.9
                    if name=='late signal':data['features'][-1]['rmsDb']=-30
                    if name in ('straddling impulse','late impulse'):
                        data['features'][-2 if name=='straddling impulse' else -1].update(rmsDb=-58.5,crestDb=46.5)
                    peer=Peer(root)
                    with patch(__name__+'.report',side_effect=lambda:copy.deepcopy(data)):
                        receipt=scan_track(peer,TRACK,end,root=root,clock=peer.clock,wait=peer.wait)
                    self.assertEqual(receipt['passes'],2)
                    if name=='quiet':
                        self.assertEqual(verified_energy(SID,saved,root)['reportDigest'],receipt['reportDigest'])
                    else:
                        self.assertIsNone(verified_energy(SID,saved,root))
                        with self.assertRaises(DecodedDurationMismatch) as error:
                            verified_energy(SID,saved,root,require_duration_match=True)
                        self.assertEqual(error.exception.recording_id,SID)
            # A stale or malformed receipt is never attributed to this recording as a duration miss.
            path=root/(SID+'.verified.json')
            for damaged in (dict(receipt,featureDigest='wrong'),dict(receipt,reportDigest='wrong'),
                            dict(receipt,stableForSeconds=.99),dict(receipt,passes=1),[]):
                path.write_text(json.dumps(damaged))
                self.assertIsNone(verified_energy(SID,137.14,root,require_duration_match=True))

    def test_receipt_cannot_validate_changed_partial_or_different_duration_data(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); peer = Peer(root)
            scan_track(peer, TRACK, 9.8, root=root, clock=peer.clock, wait=peer.wait)
            self.assertIsNone(verified_energy(SID, 11, root))
            path = root/(SID+'.json'); data = json.loads(path.read_text())
            data['features'][0]['rmsDb'] = -40; path.write_text(json.dumps(data))
            self.assertIsNone(verified_energy(SID, 10, root))

    def test_transport_recording_and_active_effect_guards_send_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            for field in ('playing', 'changed', 'active'):
                peer = Peer(Path(d)); setattr(peer, field, True)
                with self.subTest(field=field), self.assertRaises(BridgeError):
                    scan_track(peer, TRACK, 9.8, root=Path(d), clock=peer.clock, wait=peer.wait)
                self.assertEqual(peer.commands, [])

    def test_timeout_leaves_no_verified_receipt_and_restores_effect(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); peer = Peer(root)
            with self.assertRaises(BridgeError):
                scan_track(peer, TRACK, 9.8, root=root, clock=peer.clock, wait=peer.wait, timeout=.9)
            self.assertFalse(peer.active); self.assertEqual(peer.effect, 'Flanger')
            self.assertFalse((root/(SID+'.verified.json')).exists())

    def test_completed_native_scan_reports_split_storage_without_waiting(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            native = root / 'bridge-reports'
            native.mkdir()
            peer = Peer(native)
            with self.assertRaisesRegex(AudioAnalysisTimeout, 'same report folder'):
                scan_track(peer, TRACK, 9.8, root=root, clock=peer.clock, wait=peer.wait)
            self.assertTrue((native/(SID+'.json')).is_file())
            self.assertFalse((root/(SID+'.verified.json')).exists())
            self.assertLess(peer.now, 1)
            self.assertEqual(peer.effect, 'Flanger')
            self.assertFalse(peer.active)

    def test_legacy_identity_mismatch_and_symlink_are_not_trusted(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); path = root/(SID+'.json'); data = report(); data['version'] = 1
            path.write_text(json.dumps(data)); self.assertIsNone(read_scan(SID, root))
            data = report(); data['recordingId'] = 'a'*64
            path.write_text(json.dumps(data)); self.assertIsNone(read_scan(SID, root))
            path.unlink(); other = root/'fixture'; other.write_text(json.dumps(report())); path.symlink_to(other)
            self.assertIsNone(read_scan(SID, root))


if __name__ == '__main__': unittest.main()

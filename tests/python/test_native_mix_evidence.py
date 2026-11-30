"""Local WAV witnesses. No deck, relay, or provider connection is involved."""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import wave

import numpy as np

from hyphy_engine.native_mix_evidence import measure_native_handoff


class NativeMixEvidenceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'clip.wav'
        self.rate = 8000
        self.samples = np.repeat(np.rint(
            32767 * np.sin(2 * np.pi * 300 * np.arange(20 * self.rate) / self.rate)
            * np.repeat([.1, .15, .2], [8 * self.rate, 8 * self.rate, 4 * self.rate])
        ).astype('<i2'), 2)
        outgoing, incoming = 'virtualdj:' + 'a' * 64, 'virtualdj:' + 'b' * 64
        self.manifest = {'run': {'id': 'run', 'at': 1, 'startRequestId': 'request'},
                         'nativeStartAt': 50, 'nativeCompletedAt': 58,
                         'observedMixingAtSeconds': 8, 'windowSeconds': 20,
                         'outgoingRecordingId': outgoing, 'incomingRecordingId': incoming}
        self.receipt = {'owner': 'run', 'startedAt': 1, 'startRequestId': 'request', 'at': 50,
                        'completedAt': 58, 'type': 'transition', 'verified': True,
                        'from': {'id': outgoing}, 'to': {'id': incoming}}

    def write(self):
        with wave.open(str(self.path), 'wb') as output:
            output.setparams((2, 2, self.rate, 0, 'NONE', 'uncompressed'))
            output.writeframes(self.samples.tobytes())
        self.manifest['wavSha256'] = sha256(self.path.read_bytes()).hexdigest()

    def grade(self):
        return measure_native_handoff(self.manifest, self.path, [self.receipt])

    def test_guarded_equal_solos_and_separate_digests(self):
        self.samples[4 * 2 * self.rate:4 * 2 * self.rate + self.rate // 5] = 0
        self.samples[:self.rate] = 0
        self.samples[-1] = 32767
        self.samples[9 * self.rate * 2:9 * self.rate * 2 + 3] = (32767, -32767, -32768)
        self.manifest['packetDiscontinuities'] = 0
        self.write()
        result = self.grade()
        self.assertAlmostEqual(result['levelStepDb'], 6.02, places=2)
        self.assertEqual(result['maximumGapMs'], 100)
        self.assertEqual(result['clippedSamples'], 3)
        self.assertEqual(result['outgoingWindowCount'], 20)
        self.assertEqual(result['incomingWindowCount'], 20)
        self.assertEqual(result['packetContinuity'], 'unverified')
        self.assertEqual(result['reportedPacketDiscontinuities'], 0)
        self.assertEqual(result['clipDiagnostic'], {'quietWindows': 6, 'clippedSamples': 4})
        self.assertIs(result['signalInAllRegions'], True)
        self.assertEqual(result['binding']['pcmSha256'], sha256(self.samples.tobytes()).hexdigest())
        self.assertNotEqual(result['binding']['pcmSha256'], result['binding']['wavSha256'])
        self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)

    def test_equal_silence_is_not_a_measured_level_match(self):
        self.samples[:] = 0
        self.write()
        result = self.grade()
        self.assertIsNone(result['levelStepDb'])
        self.assertIsNone(result['overlapAboveLouderSoloDb'])
        self.assertIs(result['masterSignalObserved'], False)
        self.assertIs(result['signalInAllRegions'], False)
        self.assertEqual(result['maximumGapMs'], 13000)
        self.assertEqual(result['packetContinuity'], 'unverified')

    def test_wrong_run_request_pair_or_duplicate_receipt_cannot_grade(self):
        self.write()
        cases = (({'startedAt': 2}, 'matching verified handoff'),
                 ({'startRequestId': 'wrong'}, 'request'),
                 ({'to': self.receipt['from']}, 'recording pair'))
        for changed, reason in cases:
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, reason):
                measure_native_handoff(self.manifest, self.path, [{**self.receipt, **changed}])
        self.manifest['run'].pop('startRequestId')
        with self.assertRaisesRegex(ValueError, 'request'):
            self.grade()
        self.manifest['run']['startRequestId'] = 'request'
        with self.assertRaisesRegex(ValueError, 'one matching'):
            measure_native_handoff(self.manifest, self.path, [self.receipt, self.receipt])

    def test_capture_requires_full_guarded_sections_and_immutable_packet_data(self):
        self.write()
        for change, reason in [({'observedMixingAtSeconds': 3}, 'guarded outgoing'),
                               ({'observedMixingAtSeconds': 10}, 'guarded incoming'),
                               ({'observedMixingLagSeconds': float('nan')}, 'lag'),
                               ({'packetDiscontinuities': 1}, 'discontinuity'),
                               ({'wavSha256': 'wrong'}, 'digest')]:
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, reason):
                measure_native_handoff({**self.manifest, **change}, self.path, [self.receipt])
        self.path.write_bytes(self.path.read_bytes()[:-4])
        self.manifest['wavSha256'] = sha256(self.path.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, 'truncated|container size'):
            self.grade()

    def test_partial_trailing_stereo_frame_and_unverified_lag(self):
        self.write()
        self.manifest['observedMixingLagSeconds'] = 0
        result = self.grade()
        self.assertEqual(result['alignment']['earliestEntrySeconds'], 5)
        self.assertEqual(result['alignment']['latestEntrySeconds'], 8)
        malformed = bytearray(self.path.read_bytes())
        for offset in (4, 40):
            malformed[offset:offset + 4] = (int.from_bytes(malformed[offset:offset + 4], 'little') + 2).to_bytes(4, 'little')
        malformed.extend(b'\xff\x7f')
        self.path.write_bytes(malformed)
        self.manifest['wavSha256'] = sha256(malformed).hexdigest()
        with self.assertRaisesRegex(ValueError, 'partial stereo frame'):
            self.grade()

    def test_declared_stereo_chunk_cannot_exceed_the_file(self):
        self.write()
        original = self.path.read_bytes()
        for offsets in ((40,), (4, 40)):
            with self.subTest(offsets=offsets):
                malformed = bytearray(original)
                for offset in offsets:
                    declared = int.from_bytes(malformed[offset:offset + 4], 'little')
                    malformed[offset:offset + 4] = (declared + 2).to_bytes(4, 'little')
                self.path.write_bytes(malformed)
                self.manifest['wavSha256'] = sha256(malformed).hexdigest()
                with self.assertRaisesRegex(ValueError, 'chunk payload|container size'):
                    self.grade()

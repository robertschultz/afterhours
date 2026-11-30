"""Verify benchmark evidence matches the actual engine command replay and PCM."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import wave

import numpy as np

from hyphy_engine.transition_benchmark import ARMS, FIXTURES, RATE, cue_preview, expected_timing, fixture_sources, run


class TransitionBenchmarkTests(unittest.TestCase):
    def test_paired_wav_report_uses_equal_levels_and_records_verified_timing(self):
        fixture = FIXTURES[0]
        with TemporaryDirectory() as temp:
            output = Path(temp) / 'comparison'
            report = run(output, fixtures=(fixture,))
            saved = json.loads((output / 'comparison.json').read_text())
            self.assertEqual(report['listening'], 'unscored')
            result = saved['fixtures'][0]
            self.assertNotIn('levelStaging', result)
            self.assertEqual(tuple(result['arms']), ARMS)
            for arm in result['arms'].values():
                with wave.open(str(output / arm['audio']), 'rb') as handle:
                    self.assertEqual((handle.getframerate(), handle.getnchannels()), (RATE, 2))
                    pcm = np.frombuffer(handle.readframes(handle.getnframes()), dtype='<i2')
                    self.assertGreater(pcm.size, RATE)
                    self.assertLess(np.max(np.abs(pcm.astype(int))), 32767)
                    rms = np.sqrt(np.mean(np.square(pcm.astype(float) / 32767)))
                    self.assertAlmostEqual(20 * np.log10(rms), -23., delta=.1)
                self.assertEqual(arm['timing']['fixtureEntryErrorSeconds'], 0.)
                self.assertEqual(arm['metrics']['maxPhaseErrorBeats'], 0.)
                self.assertEqual(sum(row['kind'] == 'start_synced' for row in arm['actions']), 1)
            variants = result['comparedWithStraight']
            self.assertLess(variants['arrangement-bass']['lowBandDropoutBeatDelta'], 0)
            self.assertLess(variants['incoming-loop']['lowBandDropoutBeatDelta'], 0)
            self.assertEqual(variants['incoming-loop']['rmsDeltaDb'], 0.)
            self.assertEqual(result['arms']['outgoing-loop']['loop'], 'released')
            incoming = result['arms']['incoming-loop']
            self.assertEqual(incoming['loop']['status'], 'landed')
            self.assertEqual(incoming['timing']['observedLandingBeat'], incoming['timing']['targetLandingBeat'])
            self.assertGreaterEqual(incoming['loop']['wraps'], 1)
            self.assertLessEqual(incoming['loop']['wraps'], 4)
            crossfades = [row for row in incoming['actions']
                          if row['kind'] == 'ramp' and row['args'][1] == 'crossfader']
            self.assertEqual(len(crossfades), 2)
            self.assertEqual(crossfades[1]['beat'], incoming['timing']['observedLandingBeat'])
            self.assertLess(crossfades[1]['beat'], fixture.fade_beats)

    def test_level_staging_compares_the_same_pcm_sources_with_one_master_gain(self):
        with TemporaryDirectory() as temp:
            output = Path(temp) / 'comparison'
            run(output, arms=(), include_level_staging=True)
            report = json.loads((output / 'comparison.json').read_text())
            for fixture in report['fixtures']:
                with self.subTest(fixture=fixture['fixture']['name']):
                    result = fixture['levelStaging']
                    baseline, prepared = (result['arms'][name] for name in ('baseline', 'prepared'))
                    windows = result['measurementWindows']
                    outgoing = windows['outgoing']
                    self.assertEqual(baseline['incomingPreCueTrimDb'], 0.)
                    self.assertEqual(prepared['incomingPreCueTrimDb'], -6.)
                    self.assertAlmostEqual(baseline['incomingMinusOutgoingMedianRmsDb'], 6.33, delta=.02)
                    self.assertAlmostEqual(prepared['incomingMinusOutgoingMedianRmsDb'], .33, delta=.02)
                    self.assertGreater(baseline['levels']['entireRender']['prePcmRailSamples'], 0)
                    self.assertEqual(prepared['levels']['entireRender']['prePcmRailSamples'], 0)
                    self.assertLess(prepared['levels']['overlap']['peakDbfs'], baseline['levels']['overlap']['peakDbfs'])

                    pcm = []
                    for arm in (baseline, prepared):
                        self.assertEqual(arm['levels']['entireRender']['quiet100msWindowsBelowMinus65Dbfs'], 0)
                        with wave.open(str(output / arm['audio']), 'rb') as handle:
                            self.assertEqual((handle.getframerate(), handle.getnchannels()), (RATE, 2))
                            samples = np.frombuffer(handle.readframes(handle.getnframes()), dtype='<i2').reshape(-1, 2)
                        pcm.append(samples)
                        for phase, window in windows.items():
                            signal = samples[window['startSample']:window['endSample']].astype(float) / 32767
                            size = RATE // 10
                            chunks = signal[:len(signal) // size * size].reshape(-1, size, 2)
                            measured = np.median(10 * np.log10(np.mean(chunks ** 2, axis=(1, 2))))
                            self.assertAlmostEqual(arm['levels'][phase]['medianRmsDbfs'], measured, delta=.03)
                    self.assertEqual(pcm[0].shape, pcm[1].shape)
                    np.testing.assert_array_equal(pcm[0][:outgoing['endSample']], pcm[1][:outgoing['endSample']])

    def test_cue_preview_has_a_delayed_comparison(self):
        fixture = FIXTURES[1]
        timing = expected_timing(fixture)
        samples, chapters, metrics = cue_preview(fixture, timing, fixture_sources(fixture, timing))
        self.assertEqual([row['name'] for row in chapters],
                         ['outgoing', 'incoming', 'aligned preview', 'late cue control'])
        self.assertAlmostEqual(metrics['lateCueControl']['phaseOffsetBeats'], 1 / 8, delta=.001)
        count = round(chapters[0]['durationSeconds'] * RATE)
        self.assertFalse(np.array_equal(samples[2*count:3*count], samples[3*count:4*count]))


if __name__ == '__main__':
    unittest.main()

import unittest

from hyphy_engine.fixture_pcm import review


def deck(recording, at, level=.8):
    return recording,120,at*2,1,None,0,(.5,.5,.5,level)


def fixture_frames(blend_level=.8, incoming='incoming'):
    return [
        ((0,0,(deck('outgoing',0),None)),(1,0,(deck('outgoing',1),None))),
        ((1,0,(deck('outgoing',1,blend_level),deck(incoming,0,blend_level))),
         (3,1,(deck('outgoing',3,blend_level),deck(incoming,2,blend_level)))),
        ((3,1,(None,deck(incoming,2))),(4,1,(None,deck(incoming,3)))),
    ]


def grade(frames, *, deck_number=2, repeat=False):
    starts = [{'recordingId':'outgoing','deck':1,'commandAt':0,'firstAdvancingReadAt':.12},
              {'recordingId':'incoming','deck':deck_number,'commandAt':1,'firstAdvancingReadAt':1.12}]
    evidence = {'from':'outgoing','to':'incoming','at':101,'completedAt':103,'verified':True}
    return review({'id':'fixture','entrySeconds':30},'test-run',1,None,frames,starts,
                  [evidence] * (2 if repeat else 1),100)


class FixturePcmTests(unittest.TestCase):
    def test_exact_play_cannot_shift_the_claimed_handoff_window(self):
        starts = [{'recordingId':'outgoing','deck':1,'commandAt':0,'firstAdvancingReadAt':.12},
                  {'recordingId':'incoming','deck':2,'commandAt':1,
                   'fixturePlaySeconds':1,'firstAdvancingReadAt':1.12}]
        for declared_start in (100.82,101.18):
            with self.subTest(declared_start=declared_start):
                result = review({'id':'fixture','entrySeconds':30},'test-run',1,None,fixture_frames(),starts,
                                [{'from':'outgoing','to':'incoming','at':declared_start,
                                  'completedAt':103,'verified':True}],100)
                self.assertEqual(result['status'],'fail')
                self.assertEqual(result['handoffs'][0]['reason'],'unbound fixture Play timestamp')

    def test_uses_exact_fixture_play_sample_after_epoch_round_trip(self):
        at, epoch = 1.000125, 1_795_970_000
        frames = [((start-1+at, fader, decks),(end-1+at, next_fader, next_decks))
                  for (start,fader,decks),(end,next_fader,next_decks) in fixture_frames()]
        starts = [{'recordingId':'outgoing','deck':1,'commandAt':0,'firstAdvancingReadAt':.12},
                  {'recordingId':'incoming','deck':2,'commandAt':round(at,4),
                   'fixturePlaySeconds':at,'firstAdvancingReadAt':1.12}]
        result = review({'id':'fixture','entrySeconds':30},'test-run',1,None,frames,starts,
                        [{'from':'outgoing','to':'incoming','at':epoch+at,
                          'completedAt':epoch+at+2,'verified':True}],epoch)
        self.assertEqual(result['status'],'pass')

    def test_captures_executed_waveform_and_binds_cadence_and_recordings(self):
        frames = fixture_frames()
        result = grade(frames)
        self.assertEqual((result['status'],result['passedHandoffs'],result['score']),('pass',1,10))
        actual, = result['handoffs']
        self.assertEqual((actual['from'],actual['to'],actual['fromDeck'],actual['toDeck']),('outgoing','incoming',1,2))
        self.assertEqual((actual['entrySeconds'],actual['blendSampleFrames']),(1,24000))
        self.assertEqual(actual['pcmSha256'],grade(frames)['handoffs'][0]['pcmSha256'])
        self.assertEqual(result['requestedEntrySeconds'],30)

    def test_detects_muted_mix_clipping_and_relative_level_hole(self):
        for volume,gate in ((0,'noSilence'),(.012,'noRmsHole'),(4,'noClipping')):
            with self.subTest(gate=gate):
                result = grade(fixture_frames(volume))
                self.assertEqual((result['status'],result['measuredHandoffs']),('fail',1))
                self.assertFalse(result['handoffs'][0]['gates'][gate])

    def test_missing_or_replayed_evidence_cannot_pass(self):
        for result in (grade(fixture_frames(incoming='foreign')),grade(fixture_frames(),deck_number=1),
                       grade(fixture_frames()[1:]),grade(fixture_frames(),repeat=True)):
            with self.subTest(handoffs=result['handoffs']):
                self.assertEqual(result['status'],'fail')
                self.assertEqual(result['handoffs'][-1]['status'],'unmeasured')

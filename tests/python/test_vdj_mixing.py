"""Synthetic recipe and EQ safety tests; no audio or native connections."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.vdj_mixing import (CONTROLS, LEAD_CONTROLS, MixerControlChanged, TransitionMixer,
                                     band_profile_for_recipe, transition_recipe)


def track(genre='Drum & Bass',key='2A'):
    return {'genre':genre,'camelot':key}


def measured_recipe():
    return {**transition_recipe(track(), track(), seconds=60, bpm=120), 'fadeBeats':16,
            'bandProfile': {'basis':'measured-band-windows',
                            'binding': {'outCueId':'out-cue', 'inCueId':'in-cue', 'outBeat':40, 'inBeat':8},
                            'channel': {'entryLevel':.72, 'openBeat':8, 'rampBeats':4},
                            'mid': {'outBeat':6, 'outRampBeats':2, 'inBeat':9, 'inRampBeats':2},
                            'high': {'entryLevel':.32, 'inBeat':1, 'inRampBeats':4, 'outBeat':11, 'outRampBeats':2}}}


class MixerTests(unittest.TestCase):
    def test_requested_quick_blends_round_to_full_bars_within_one_second(self):
        for seconds in (15,20,30):
            recipe=transition_recipe({}, {},'quick',60,124,quick_blend_seconds=seconds)
            self.assertEqual(recipe['fadeBeats']%4,0)
            self.assertLessEqual(abs(recipe['fadeBeats']*60/124-seconds),1)

    def test_short_trial_caps_overlap_but_preserves_genre_technique(self):
        for genre in ('Drum & Bass','House','Techno','Hip-Hop',''):
            p=transition_recipe(track(genre),track(genre),seconds=30,bpm=155)
            self.assertLessEqual(p['fadeBeats'],32)
            self.assertEqual(p['phraseBeats'],4)
            self.assertTrue(p['trial'])
        self.assertEqual(transition_recipe(track('House'),track('House'),seconds=60,bpm=120)['fadeBeats'],128)

    def test_genres_choose_different_lengths_and_overlap(self):
        for genre,length,label in [('Drum & Bass',64,'D&B bass swap'),('Progressive House',128,'House blend'),
                                   ('Techno',64,'Percussion blend'),('Hip-Hop',16,'Short bass handoff'),('',32,'Restrained handoff')]:
            with self.subTest(genre=genre):
                result=transition_recipe(track(genre),track(genre))
                self.assertEqual(result['fadeBeats'],length)
                self.assertEqual(result['label'],label)
                self.assertLessEqual(result['entryLevel'],.85)
        unknown=transition_recipe(track('Techno'),track('Hip-Hop'))
        self.assertEqual(unknown['genreFamily'],'unknown')
        self.assertFalse(unknown['tonalOverlap'])

    def test_key_changes_restrict_overlap_and_house_blend_length(self):
        for key in ('7B',None,'99A'):
            p=transition_recipe(track('House'),track('House',key))
            self.assertFalse(p['tonalOverlap']);self.assertEqual(p['fadeBeats'],64)
        for key in ('2A','2B','1A','3A'):
            p=transition_recipe(track(),track(key=key))
            self.assertTrue(p['harmonicCompatible']);self.assertFalse(p['tonalOverlap'])
        self.assertFalse(transition_recipe(track(),track(key='3B'))['tonalOverlap'])
        self.assertEqual(transition_recipe(track(),track(),'quick')['technique'],'crossfade')

    def mixer(self, stems=True):
        values={deck:{**dict.fromkeys(CONTROLS[:3]+LEAD_CONTROLS,.5),'level':.8,'play':False,'stems':stems} for deck in (1,2)}
        sent=[]
        def query(client,script,kind=None):
            if script=='mixermode':return True
            if script=='crossfader':return 0
            if script in ('fake_eq','fake_mixer'):return False
            _,deck,key=script.split(maxsplit=2)
            return values[int(deck)]['stems'] if key.startswith('has_stems') else values[int(deck)][key]
        def send(client,script):
            sent.append(script)
            if script.startswith('deck') and 'repeat_start_fade' not in script:
                for part in script.split(' & '):
                    head,amount=part.rsplit(' ',1);_,deck,key=head.split(maxsplit=2)
                    values[int(deck)][key]=float(amount.rstrip('%'))/100
        m=TransitionMixer(query,send);m.preflight(None)
        return m,values,sent

    def test_explicit_opening_restores_paused_channels_and_preserves_master_and_usable_level(self):
        m,v,sent=self.mixer();v[1].update(level=.5,eq_low_freq=.9,filter=.8)
        v[2].update(level=0,eq_high_freq=0,eq_mid_freq=0,filter=.1)
        m.initialize_opening(None)
        for deck in (1,2):
            self.assertEqual(v[deck]['level'],.5);self.assertEqual(v[deck]['filter'],.5)
            self.assertTrue(all(v[deck][key]==.5 for key in CONTROLS[:3]+LEAD_CONTROLS))
        self.assertFalse(any(' play' in s or 'master' in s for s in sent))

    def test_opening_never_normalizes_a_playing_channel(self):
        m,v,sent=self.mixer();v[2]['play']=True
        with self.assertRaises(BridgeError):m.initialize_opening(None)
        self.assertEqual(sent,[])

    def test_arm_is_silent_and_starts_with_no_incoming_bass(self):
        m,v,sent=self.mixer();m.arm(None,1,2,transition_recipe(track(),track(key='7B')))
        self.assertEqual(v[2]['eq_low_freq'],0)
        self.assertEqual(v[2]['eq_mid_freq'],.5)
        self.assertEqual([v[2][key] for key in LEAD_CONTROLS],[0,0])
        self.assertLess(v[2]['level'],v[1]['level'])
        self.assertFalse(any(' play' in script for script in sent))
        self.assertEqual(m.targets(),{'2':{'fader':.8,'low':.5},'1':{'low':0}})
        # The engine crossfades out; it does not promise an outgoing fader move.
        self.assertNotIn('fader',m.targets()['1'])
        v[2]['play']=True;before=len(sent)
        with self.assertRaises(BridgeError):m.arm(None,1,2,transition_recipe(track(),track()))
        self.assertEqual(len(sent),before)

    def test_bass_is_removed_before_other_bass_is_raised(self):
        m,v,sent=self.mixer();m.arm(None,1,2,transition_recipe(track(),track()));m.begin(None)
        m.tick(None,16)
        self.assertTrue(any('hyphy_engine_out_low' in s for s in sent))
        m.tick(None,24)
        self.assertFalse(any('hyphy_engine_in_low' in s for s in sent))
        v[1]['eq_low_freq']=0;m.tick(None,24.5)
        self.assertTrue(any('hyphy_engine_in_low' in s for s in sent))
        count=len(sent);m.tick(None,25)
        self.assertEqual(len(sent),count)

    def test_measured_overlap_introduces_treble_before_low_mid_and_channel_on_both_sides(self):
        for source, target in ((1,2), (2,1)):
            with self.subTest(source=source):
                mixer, values, commands = self.mixer(stems=False)
                client = SimpleNamespace(supports_pre_fader_signal=True)
                recipe = measured_recipe()
                mixer.arm(client, source, target, recipe)
                self.assertAlmostEqual(values[target]['level'], .8 * .72)
                self.assertEqual(values[target]['eq_high_freq'], .32)
                self.assertEqual(values[source]['eq_high_freq'], .5)
                self.assertEqual(values[target]['eq_low_freq'], 0)
                self.assertEqual(values[target]['eq_mid_freq'], 0)
                self.assertEqual(mixer.restrict_band_profile(client,
                    window={'candidateId':'out-cue', 'mixAtBeat':40, 'fadeBeats':16},
                    incoming_cue={'id':'in-cue'}, incoming_beat=8), 'pre_fader_signal_level')
                before = len(commands)
                mixer.begin(client)
                self.assertEqual(len(commands), before)
                outgoing = {'id':'outgoing', 'phase':.2, 'barPhase':.05, 'bpm':120, 'playing':True, 'phaseClock':10}
                incoming = {**outgoing, 'id':'incoming', 'level':.4}
                mixer.confirm_incoming(incoming, outgoing)

                def tick(beat):
                    return mixer.tick(client, beat, incoming_state=incoming, outgoing_state=outgoing, routed_input=True)

                tick(1)
                self.assertIn(f"deck {target} repeat_start_fade 'hyphy_engine_in_high' 0.320000 0.500000 4bt", commands[-1])
                self.assertEqual(mixer.done, {'in_high'})
                tick(4)
                self.assertIn(f"deck {source} repeat_start_fade 'hyphy_engine_out_low'", commands[-1])
                tick(6)
                self.assertIn('out_lead', mixer.done)
                self.assertNotIn('in_low', mixer.done)
                values[source]['eq_low_freq'] = 0
                tick(6.5)
                self.assertIn(f"deck {target} repeat_start_fade 'hyphy_engine_in_low'", commands[-1])
                tick(8)
                self.assertAlmostEqual(values[target]['level'], .8 * .72)
                self.assertIn(f"deck {target} repeat_start_fade 'hyphy_engine_in_level'", commands[-1])
                tick(9)
                self.assertNotIn('in_lead', mixer.done)
                values[source]['eq_mid_freq'] = 0
                tick(9.5)
                self.assertIn(f"deck {target} repeat_start_fade 'hyphy_engine_in_mid'", commands[-1])
                tick(11)
                self.assertNotIn('out_high', mixer.done)
                values[target].update(eq_low_freq=.5, eq_mid_freq=.5, eq_high_freq=.5, level=.8)
                receipt = tick(11.5)
                self.assertIn(f"deck {source} repeat_start_fade 'hyphy_engine_out_high'", commands[-1])
                self.assertIn('measured-band-windows', receipt['bandProfile']['basis'])
                with self.assertRaisesRegex(BridgeError, 'outgoing EQ changed before release'):
                    mixer.verify_handoff(client)
                values[source]['eq_high_freq'] = .30
                mixer.verify_handoff(client)
                held = {'outgoing':values[source], 'incoming':values[target]}
                self.assertTrue(mixer.band_fade_ready(held))
                values[source]['eq_low_freq'] = .25
                self.assertFalse(mixer.band_fade_ready(held))
                with self.assertRaisesRegex(BridgeError, 'outgoing EQ changed before release'):
                    mixer.verify_handoff(client)

    def test_moved_binding_rearms_legacy_on_the_silent_side_and_short_profiles_never_arm(self):
        mixer, values, commands = self.mixer(stems=False)
        client = SimpleNamespace(supports_pre_fader_signal=True)
        recipe = measured_recipe()
        mixer.arm(client, 1, 2, recipe)
        window = {'candidateId':'out-cue', 'mixAtBeat':40, 'fadeBeats':16}
        with self.assertRaisesRegex(MixerControlChanged, 'Armed mixer controls changed'):
            values[2]['eq_high_freq'] = .45
            mixer.restrict_band_profile(client, window=window, incoming_cue={'id':'in-cue'}, incoming_beat=12)
        values[2]['eq_high_freq'] = .32
        self.assertIsNone(mixer.restrict_band_profile(client, window=window,
            incoming_cue={'id':'in-cue'}, incoming_beat=12))
        self.assertEqual(recipe['bandProfileStatus'], 'fixed-fallback')
        self.assertEqual(values[2]['eq_high_freq'], .5)
        self.assertAlmostEqual(values[2]['level'], .8 * recipe['entryLevel'])
        self.assertNotIn('deck 1', commands[-1])
        self.assertIsNone(band_profile_for_recipe({**measured_recipe(), 'fadeBeats':8}))

    def test_profile_loses_phase_before_any_outgoing_band_can_be_cut(self):
        mixer, _, commands = self.mixer(stems=False)
        client = SimpleNamespace(supports_pre_fader_signal=True)
        mixer.arm(client, 1, 2, measured_recipe())
        mixer.begin(client)
        outgoing = {'id':'outgoing', 'phase':.2, 'barPhase':.05, 'bpm':120, 'playing':True, 'phaseClock':10}
        incoming = {**outgoing, 'id':'incoming', 'level':.4}
        mixer.confirm_incoming(incoming, outgoing)
        mixer.tick(client, 1, incoming_state=incoming, outgoing_state=outgoing)
        before = len(commands)
        with self.assertRaisesRegex(MixerControlChanged, 'phase could not be reconfirmed'):
            mixer.tick(client, 6.1, incoming_state={**incoming, 'barPhase':.30}, outgoing_state=outgoing, routed_input=True)
        self.assertEqual(len(commands), before)

    def test_good_source_meter_never_trims_the_outgoing_bands_when_route_is_silent(self):
        mixer, _, commands = self.mixer(stems=False)
        client = SimpleNamespace(supports_pre_fader_signal=True)
        mixer.arm(client, 1, 2, measured_recipe())
        mixer.begin(client)
        outgoing = {'id':'outgoing', 'phase':.2, 'barPhase':.05, 'bpm':120, 'playing':True, 'phaseClock':10}
        incoming = {**outgoing, 'id':'incoming', 'level':.4}
        mixer.confirm_incoming(incoming, outgoing)
        mixer.tick(client, 1, incoming_state=incoming, outgoing_state=outgoing)
        mixer.tick(client, 4, incoming_state=incoming, outgoing_state=outgoing)
        self.assertEqual(mixer.done, {'in_high'})
        before = len(commands)
        with self.assertRaisesRegex(MixerControlChanged, 'Routed incoming playback was not confirmed'):
            mixer.tick(client, 6.1, incoming_state=incoming, outgoing_state=outgoing)
        self.assertEqual(len(commands), before)

    def test_session_binds_profile_to_live_pair_and_preserves_bass_meter_opt_in(self):
        from threading import Lock
        from hyphy_engine.vdj_session import DJSession

        session = DJSession(Lock())
        self.addCleanup(session.crate.close)
        session.mixer = TransitionMixer(Mock(), Mock())
        outgoing = {'id':'outgoing', 'phase':.2, 'barPhase':.05, 'bpm':120, 'playing':True, 'phaseClock':10}
        incoming = {**outgoing, 'id':'incoming'}
        session.telemetry = Mock(return_value={'crossfader':0, 'decks':[outgoing,incoming]})
        session.read = Mock(side_effect=lambda _client, name, *_: True if name == 'crossfader_side' else .4)
        levels = [[-18, -20, 0]] * 4
        out_cue = {'id':'out-cue', 'trackId':'outgoing', 'exitBeat':40, 'bassBars':{'exit':levels}}
        in_cue = {'id':'in-cue', 'trackId':'incoming', 'entryBeat':8, 'bassBars':{'entry':levels}}
        window = {'candidateId':'out-cue', 'mixAtBeat':40, 'fadeBeats':16}
        options = dict(planned={'orderIds':['outgoing','incoming'], 'selections':[out_cue,in_cue]},
                       index=0, window=window, incoming_beat=8, outgoing=1, incoming=2)
        standard = SimpleNamespace(supports_pre_fader_signal=True)
        recipe = measured_recipe()
        before_fade = session._arm_measured_bass(standard, recipe=recipe, band_meter='pre_fader_signal_level', **options)
        before_fade()
        session.read.assert_called_with(standard, 'pre_fader_signal_level', 2)
        self.assertEqual(recipe['bandProfileInitialProof']['level'], .4)
        self.assertEqual(recipe['bassSwap']['basis'], 'measured-bass-support')

        opt_in = SimpleNamespace(supports_source_signal=True)
        fixed_recipe = {}
        self.assertIsNone(session._arm_measured_bass(opt_in, recipe=fixed_recipe, **options))
        self.assertNotIn('bassSwap', fixed_recipe)
        recipe = measured_recipe()
        before_fade = session._arm_measured_bass(opt_in, recipe=recipe, band_meter='source_signal_level', **options)
        before_fade()
        session.read.assert_called_with(opt_in, 'source_signal_level', 2)
        self.assertEqual(recipe['bassSwap']['basis'], 'measured-bass-support')
        self.assertEqual(recipe['bassSwapInitialProof'], recipe['bandProfileInitialProof'])

    def test_session_route_proof_rejects_silent_input_stale_pair_and_wrong_bars(self):
        from threading import Lock
        from hyphy_engine.vdj_session import DJSession

        session = DJSession(Lock(), analysis=Mock())
        self.addCleanup(session.crate.close)
        session.mixer = TransitionMixer(Mock(), Mock())
        session.read = Mock(side_effect=lambda _client, name, *_: name in ('internal_mixer','master_deck','crossfader_side'))
        outgoing = {'id':'outgoing', 'deck':1, 'phase':.2, 'barPhase':.05, 'beatPosition':40,
                    'bpm':120, 'playing':True, 'phaseClock':10, 'level':.17}
        incoming = {**outgoing, 'id':'incoming', 'deck':2, 'beatPosition':8, 'level':.4}
        observation = {'crossfader':.35, 'decks':[outgoing,incoming]}
        session.telemetry = Mock(return_value=observation)
        args = (None,(1,2),('outgoing','incoming'),(1,2),.35)
        proof, _ = session.prove_band_fade_route(*args)
        self.assertEqual(proof['meter'],'signal_level')
        self.assertEqual(proof['barErrorBeats'],0)
        for invalid in ({'level':0}, {'barPhase':.3}, {'id':'other-recording'}):
            with self.subTest(invalid=invalid), self.assertRaises(MixerControlChanged):
                observation['decks'][1] = {**incoming,**invalid}
                session.prove_band_fade_route(*args)
        observation['decks'][1] = incoming
        with self.assertRaises(MixerControlChanged):
            session.prove_band_fade_route(*args, previous=(outgoing,{**incoming,'beatPosition':4}))
        observation['crossfader'] = 1
        outgoing['level'] = 0
        session.prove_band_fade_route(*args[:-1],1,endpoint=True)
        incoming['level'] = 0
        with self.assertRaises(MixerControlChanged):
            session.prove_band_fade_route(*args[:-1],1,endpoint=True)

    def test_late_step_stops_without_bursting_missed_mutations(self):
        m,v,sent=self.mixer();m.arm(None,1,2,transition_recipe(track(),track()));m.begin(None)
        count=len(sent)
        with self.assertRaises(BridgeError):m.tick(None,30)
        self.assertEqual(len(sent),count)

    def test_two_bar_handoff_waits_for_native_bass_completion(self):
        m,v,sent=self.mixer()
        recipe={**transition_recipe(track(),track(key='7B')),'fadeBeats':8,'technique':'short-handoff'}
        m.arm(None,2,1,recipe);m.begin(None)
        m.tick(None,2.2)
        # Measured native regression: bass still above threshold at 3.64 beats.
        v[2]['eq_low_freq']=.076923;m.tick(None,3.64)
        self.assertFalse(any('hyphy_engine_in_low' in script for script in sent))
        v[2]['eq_low_freq']=0;m.tick(None,4.77)
        self.assertEqual(sum('hyphy_engine_in_low' in script for script in sent),1)
        m.tick(None,4.9)
        self.assertEqual(sum('hyphy_engine_in_low' in script for script in sent),1)

    def test_short_handoff_starts_treble_early_enough_to_settle(self):
        mixer, values, commands = self.mixer(stems=False)
        recipe = {**transition_recipe(track(), track(key='7B')), 'fadeBeats': 8}
        mixer.arm(None, 1, 2, recipe)
        mixer.begin(None)
        mixer.tick(None, 2.2)
        values[1].update(eq_low_freq=0, eq_mid_freq=0)
        mixer.tick(None, 4.7)
        self.assertFalse(any('hyphy_engine_out_high' in command for command in commands))
        mixer.tick(None, 5.4)
        high = [command for command in commands if 'hyphy_engine_out_high' in command]
        self.assertEqual(len(high), 1)
        self.assertIn('2bt & deck 1 eq_high_freq', high[0])

    def test_short_handoff_dependency_deadline_remains_bounded(self):
        m,v,sent=self.mixer()
        recipe={**transition_recipe(track(),track(key='7B')),'fadeBeats':8}
        m.arm(None,2,1,recipe);m.begin(None);m.tick(None,2.2)
        v[2]['eq_low_freq']=0;count=len(sent)
        # Even with bass clear, an overdue stage must stop before any catch-up.
        with self.assertRaises(BridgeError):m.tick(None,5.1)
        self.assertEqual(len(sent),count)

    def test_takeover_cancels_owned_ramps_without_resetting_live_eq(self):
        m,v,sent=self.mixer();m.arm(None,1,2,transition_recipe(track(),track()));m.begin(None)
        client=Mock();m.cancel_ramps(client)
        script=client.send.call_args.args[0]
        self.assertIn("deck 2 repeat_stop 'hyphy_engine_in_level'",script)
        self.assertNotIn('eq_',script);self.assertNotIn(' play',script)
        m.cancel_ramps(client);client.send.assert_called_once()

    def test_reset_requires_paused_deck_and_preflight_rejects_nonflat_eq(self):
        m,v,sent=self.mixer();v[1]['play']=True
        with self.assertRaises(BridgeError):m.reset_paused(None,1)
        self.assertFalse(sent)
        v[1]['play']=False;v[1]['eq_mid_freq']=.1
        with self.assertRaises(BridgeError):m.preflight(None)

    def test_resume_restores_only_the_confirmed_silent_channel(self):
        m,v,sent=self.mixer();baseline={k:dict(row) for k,row in m.baselines.items()}
        m.arm(None,1,2,transition_recipe(track(),track()))
        v[1]['play']=True;sent.clear();query=m.q
        m.q=lambda c,script,kind=None:0 if script=='crossfader' else query(c,script,kind)
        m.resume_preflight(None,1,baseline)
        self.assertEqual(len(sent),1);self.assertNotIn('deck 1',sent[0])
        self.assertEqual(m.read(None,2),baseline[2]);self.assertTrue(v[1]['play'])

    def test_resume_rejects_changed_audible_controls_before_any_write(self):
        m,v,sent=self.mixer();v[1]['play']=True;v[1]['eq_mid_freq']=.2
        with self.assertRaisesRegex(BridgeError,'playing mixer'):m.resume_preflight(None,1,m.baselines)
        self.assertFalse(sent)

    def test_explicit_handback_preserves_live_controls_and_fades_from_their_actual_values(self):
        for stems in (False,True):
            m,v,sent=self.mixer(stems=stems);baseline={k:dict(row) for k,row in m.baselines.items()}
            v[1].update(play=True,eq_low_freq=.77,eq_mid_freq=.86,eq_high_freq=1,level=.48)
            v[1].update({'stem Vocal':.4,'stem Instru':.3})
            actual=m.read(None,1)
            m.resume_preflight(None,1,baseline,adopt_playing=True)
            self.assertEqual(m.read(None,1),actual);self.assertEqual(m.baselines,baseline)
            self.assertTrue(all('deck 1' not in command for command in sent))
            recipe=transition_recipe(track(),track())
            m.arm(None,1,2,recipe);m.validate_armed(None)
            self.assertEqual(m.read(None,1),actual)
            m.tick(None,recipe['fadeBeats']/4)
            self.assertTrue(any("'hyphy_engine_out_low' 0.770000 0.000000" in command for command in sent))
            if stems:
                self.assertTrue(any("'hyphy_engine_out_vocal' 0.400000 0.000000" in command for command in sent))
                self.assertTrue(any("'hyphy_engine_out_instru' 0.300000 0.000000" in command for command in sent))
            else:
                self.assertTrue(any("'hyphy_engine_out_mid' 0.860000 0.000000" in command for command in sent))

    def test_explicit_handback_rechecks_new_movements_and_never_raises_a_muted_fader(self):
        m,v,sent=self.mixer();v[1].update(play=True,level=0)
        with self.assertRaisesRegex(BridgeError,'fader is down'):
            m.resume_preflight(None,1,m.baselines,adopt_playing=True)
        self.assertFalse(sent)
        v[1].update(level=.48,eq_mid_freq=.86)
        m.resume_preflight(None,1,m.baselines,adopt_playing=True)
        v[1]['eq_mid_freq']=.5;count=len(sent)
        with self.assertRaisesRegex(BridgeError,'controls changed'):
            m.arm(None,1,2,transition_recipe(track(),track()))
        self.assertEqual(len(sent),count)

    def test_resume_rejects_overlap_or_missing_original_baselines(self):
        m,v,sent=self.mixer();v[1]['play']=True;query=m.q
        m.q=lambda c,script,kind=None:.5 if script=='crossfader' else query(c,script,kind)
        with self.assertRaisesRegex(BridgeError,'silent'):m.resume_preflight(None,1,m.baselines)
        with self.assertRaises(BridgeError):m.resume_preflight(None,1,None)
        self.assertFalse(sent)

    def test_endpoint_requires_neutral_incoming_eq_and_baseline_level(self):
        m,v,sent=self.mixer();m.arm(None,1,2,transition_recipe(track(),track()))
        with self.assertRaises(BridgeError):m.verify_handoff(None)
        v[2].update(eq_low_freq=.5,eq_mid_freq=.5,eq_high_freq=.5,level=.8)
        v[2].update(dict.fromkeys(LEAD_CONTROLS,.5));m.done.update(('out_lead','in_lead','in_low'))
        m.verify_handoff(None)

    def test_stem_handoff_waits_for_both_outgoing_lead_parts(self):
        m,v,sent=self.mixer();recipe={**transition_recipe(track('House'),track('House'),seconds=30,bpm=125),'fadeBeats':32}
        m.arm(None,1,2,recipe);m.validate_armed(None);m.begin(None)
        m.tick(None,8);v[1]['eq_low_freq']=0;m.tick(None,12)
        v[1]['stem Vocal']=0;v[1]['stem Instru']=.1;m.tick(None,16)
        self.assertFalse(any('hyphy_engine_in_vocal' in script for script in sent))
        v[1]['stem Instru']=0;m.tick(None,16.4)
        self.assertEqual(sum('hyphy_engine_in_vocal' in script for script in sent),1)
        self.assertEqual(sum('hyphy_engine_in_instru' in script for script in sent),1)

    def test_unavailable_stems_use_explicit_eq_guard_without_stem_mutation(self):
        m,v,sent=self.mixer(stems=False);recipe=transition_recipe(track(),track());m.arm(None,1,2,recipe);m.begin(None)
        self.assertEqual(recipe['leadControl'],'frequency-eq');self.assertEqual(v[2]['eq_mid_freq'],0)
        m.tick(None,16);v[1]['eq_low_freq']=0;m.tick(None,24);m.tick(None,32)
        self.assertFalse(any('hyphy_engine_in_mid' in script for script in sent))
        v[1]['eq_mid_freq']=0;m.tick(None,32.5)
        self.assertTrue(any('hyphy_engine_in_mid' in script for script in sent))
        self.assertFalse(any('stem ' in script for script in sent))

    def test_short_timed_rolling_prefers_guarded_eq_even_when_stems_are_ready(self):
        for timed, beats, pre_meter, source_meter, expected in (
                (True, 8, True, False, 'frequency-eq'),
                (False, 8, True, False, 'stems'),
                (True, 16, True, False, 'stems'),
                (True, 8, True, True, 'stems'),
                (True, 8, False, False, 'stems')):
            with self.subTest(timed=timed, beats=beats, pre_meter=pre_meter, source_meter=source_meter):
                mixer, values, sent = self.mixer(stems=True)
                recipe = {**transition_recipe(track(),track()), 'fadeBeats':beats}
                client = SimpleNamespace(supports_pre_fader_signal=pre_meter,supports_source_signal=source_meter)
                before = values[1].copy()
                mixer.arm(client,1,2,recipe,timed_rolling=timed)
                self.assertEqual(recipe['leadControl'],expected)
                self.assertEqual(values[1],before)
                if expected=='frequency-eq':
                    self.assertEqual(values[2]['eq_mid_freq'],0)
                    self.assertTrue(all(values[2][name]==.5 for name in LEAD_CONTROLS))
                    self.assertFalse(any('stem ' in action for action in sent))
                    self.assertIn('routed overlap checks',recipe['leadControlNote'])
                else:
                    self.assertEqual(values[2]['eq_mid_freq'],.5)
                    self.assertTrue(all(values[2][name]==0 for name in LEAD_CONTROLS))

    def test_stem_loss_before_play_rearms_only_the_silent_deck_for_eq(self):
        mixer,values,sent=self.mixer()
        recipe=transition_recipe(track(),track())
        mixer.arm(None,1,2,recipe)
        before=values[1].copy()
        values[2]['stems']=False
        sent.clear()
        self.assertTrue(mixer.fallback_from_unready_stems(None))
        mixer.validate_armed(None)
        self.assertEqual(values[1],before)
        self.assertEqual(values[2]['eq_mid_freq'],0)
        self.assertEqual([values[2][name] for name in LEAD_CONTROLS],[.5,.5])
        self.assertEqual(recipe['leadControl'],'frequency-eq')
        self.assertEqual(len(sent),1)
        self.assertTrue(all(part.startswith('deck 2 ') for part in sent[0].split(' & ')))
        self.assertFalse(mixer.fallback_from_unready_stems(None))

    def test_stem_fallback_preserves_manual_mixer_changes(self):
        for field,value in (('play',True),('eq_high_freq',.2)):
            with self.subTest(field=field):
                mixer,values,sent=self.mixer()
                mixer.arm(None,1,2,transition_recipe(track(),track()))
                values[2].update(stems=False,**{field:value})
                sent.clear()
                with self.assertRaises(BridgeError):mixer.fallback_from_unready_stems(None)
                self.assertEqual(sent,[])

    def test_stem_loss_or_manual_edit_prevents_mix_and_late_lead_cannot_catch_up(self):
        m,v,sent=self.mixer();m.arm(None,1,2,transition_recipe(track(),track()));before=len(sent)
        v[2]['stems']=False
        with self.assertRaisesRegex(BridgeError,'no longer ready'):m.validate_armed(None)
        self.assertEqual(len(sent),before);v[2]['stems']=True;v[2]['stem Vocal']=.5
        with self.assertRaisesRegex(BridgeError,'controls changed'):m.validate_armed(None)
        v[2]['stem Vocal']=0;m.begin(None);m.tick(None,16);v[1]['eq_low_freq']=0;m.tick(None,24);m.tick(None,32)
        count=len(sent)
        with self.assertRaisesRegex(BridgeError,'timing window'):m.tick(None,36.1)
        self.assertEqual(len(sent),count)


if __name__=='__main__':unittest.main()

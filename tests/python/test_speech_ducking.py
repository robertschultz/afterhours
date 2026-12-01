"""Exercise asynchronous Talk speech ordering without audio or hardware."""
from unittest import TestCase
from unittest.mock import patch

from hyphy_engine.speech_ducking import SpeechDucking
from hyphy_engine.virtualdj_playback import VirtualDJPlayback, talk_duck_script


class SpeechDuckingTests(TestCase):
    def setUp(self):
        self.commands = []
        self.duck = SpeechDucking(self.commands.append)

    def test_attacks_renews_and_releases_only_once(self):
        for sequence, speaking in enumerate((False, True, True, False, False), 1):
            self.assertTrue(self.duck.update('voice-one', sequence, speaking))
        self.assertEqual(self.commands, [True, True, False])

    def test_out_of_order_speech_never_reducks_after_release(self):
        self.duck.update('voice-one', 1, True)
        self.duck.update('voice-one', 3, False)
        self.assertFalse(self.duck.update('voice-one', 2, True))
        self.assertEqual(self.commands, [True, False])

    def test_a_previous_session_cannot_release_the_current_one(self):
        self.duck.update('voice-one', 8, True)
        self.duck.update('voice-two', 1, True)
        self.duck.release('voice-one')
        self.duck.release('voice-two')
        self.assertEqual(self.commands, [True, False, True, False])

    def test_rejects_malformed_updates_without_commands(self):
        for sequence, speaking in ((True, True), (0, True), (2**31, True), (1, 1)):
            with self.assertRaises(ValueError):
                self.duck.update('voice-one', sequence, speaking)
        self.assertEqual(self.commands, [])


    def test_virtualdj_uses_only_its_owned_master_effect_slot_without_contending_for_reads(self):
        with patch('hyphy_engine.virtualdj_playback.socket') as socket:
            transport = socket.return_value.__enter__.return_value
            adapter = VirtualDJPlayback(7474)
            adapter.set_talk_speaking(True, 2)
            data, target = transport.sendto.call_args.args
            self.assertEqual(target, ('127.0.0.1', 7474))
            self.assertIn(b'get_effect_name/2', data)
            self.assertIn(b'Hyphy/Engine/Speech/Duck', data)
            self.assertIn(b"effect_string/'Hyphy/Engine/Speech/Duck'/1/", data)
            self.assertNotIn(b'master_volume', data)
            transport.bind.assert_not_called()
        self.assertIn("'123.0'", talk_duck_script(False, 2, 123))
        with self.assertRaises(ValueError):
            talk_duck_script(True, '1 & play', 123)

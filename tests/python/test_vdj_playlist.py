from contextlib import nullcontext
import unittest

from hyphy_engine.catalog import locator_digest
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.vdj_playlist import read_playlist


PLAYLIST = "beatport:/Winter Test (Mix)"
ROOT = 'beatport:'


class PlaylistPeer:
    def __init__(self, entries=(11, 12, 11), *, playing=None):
        self.entries = list(entries)
        self.position = 0
        self.scope = ROOT
        self.playing = playing
        self.automix = False
        self.scratch = {}
        self.scripts = []
        self.order_available = True
        self.redirect = None
        self.stick = False
        self.edit_after_read = False
        self.fail_cleanup = False
        self.ever_scrolled_back = False
        self.sorted = False

    def native_deadline(self, _):
        return nullcontext()

    def transport_status(self):
        return {'connected':True, 'automix':self.automix, 'deckCount':4,
                'decks':[{'deck':deck, 'playing':self.playing==deck} for deck in range(1,5)]}

    def send_text(self, verb, text):
        self.scratch[verb.split("'")[1]] = text

    def send(self, script):
        self.scripts.append(script)
        if script.startswith('set_var'):
            if not self.fail_cleanup:
                self.scratch[script.split("'")[1]] = '0'
            return
        if self.automix or self.playing:
            return
        if 'browser_gotofolder' in script:
            self.scope = self.redirect or self.scratch['$hyphy_playlist_target']
        if 'Original Sort Order' in script:
            self.sorted = True
        if "'top'" in script:
            self.position = 0
        if '+1' in script and not self.stick:
            self.position = min(self.position+1,len(self.entries)-1)
        if '-1' in script:
            self.position = max(self.position-1,0)
            if self.edit_after_read and not self.ever_scrolled_back:
                self.entries[self.position] = 91
            self.ever_scrolled_back = True

    def query(self, script, kind=None):
        if script.startswith('get_var'):
            return self.scratch.get(script.split("'")[1],'0')
        if script=='get_browsed_folder_path':
            return self.scope
        if script=='get_browsed_folder':
            return 'Winter Test (Mix)'
        if script=='file_count':
            return len(self.entries)
        if script=="get_browsed_song 'order'":
            return self.position+1 if self.order_available and self.sorted else ''
        row = self.entries[self.position]
        return {
            'get_browsed_filepath': f'netsearch://bp{row}', 'get_browsed_bpm':124.5,
            'get_browsed_title':f'Song {row}', 'get_browsed_artist':f'Artist {row}',
            'get_browsed_album':'Album', 'get_browsed_genre':'House', 'get_browsed_key':'Am',
            "get_browsed_song 'remix'":'', "get_browsed_song 'label'":'', "get_browsed_song 'year'":'2023',
            "get_browsed_song 'length' 'ms'":280000,
        }[script]


def read(peer, value=PLAYLIST, limit=500, wait=lambda _: None):
    return read_playlist(peer, value, send=lambda connection, script: connection.send(script),
                         wait=wait, limit=limit)


class PlaylistTests(unittest.TestCase):
    def test_literal_path_exact_order_and_repeated_occurrence(self):
        peer = PlaylistPeer()
        folder, rows = read(peer)
        self.assertEqual(folder, {'id':locator_digest(PLAYLIST),'name':'Winter Test (Mix)','provider':'beatport'})
        self.assertEqual([row['title'] for row in rows],['Song 11','Song 12','Song 11'])
        self.assertEqual([row['engine']['folder_id'] for row in rows],[folder['id']]*3)
        self.assertEqual(rows[0]['id'],rows[2]['id'])
        self.assertEqual(peer.position,0)
        self.assertEqual(set(peer.scratch.values()),{'0'})
        self.assertTrue(peer.ever_scrolled_back)
        self.assertTrue(all(PLAYLIST not in script for script in peer.scripts))
        self.assertTrue(all('deck 4 play' in script and 'automix ? nothing' in script
                            for script in peer.scripts if not script.startswith('set_var')))

    def test_wrong_folder_is_never_read_as_requested_playlist(self):
        peer = PlaylistPeer()
        peer.redirect = 'beatport:/Similar name'
        with self.assertRaisesRegex(BridgeError,'exact saved playlist'):
            read(peer)
        self.assertFalse(peer.sorted)
        self.assertEqual(set(peer.scratch.values()),{'0'})

    def test_unknown_order_and_stuck_cursor_refuse_partial_list(self):
        for unavailable in (True,False):
            peer = PlaylistPeer()
            peer.order_available = not unavailable
            peer.stick = not unavailable
            with self.assertRaisesRegex(BridgeError,f'position {1 if unavailable else 2}'):
                read(peer)
            self.assertEqual(set(peer.scratch.values()),{'0'})

    def test_same_count_edit_is_rejected_by_identity_recheck(self):
        peer = PlaylistPeer()
        peer.edit_after_read = True
        with self.assertRaisesRegex(BridgeError,'position 2 changed'):
            read(peer)

    def test_full_long_list_is_read_within_native_command_envelope(self):
        entries = list(range(1001,1501))
        peer = PlaylistPeer(entries)
        folder, rows = read(peer)
        self.assertEqual(len(rows),500)
        self.assertEqual([row['title'] for row in rows],[f'Song {entry}' for entry in entries])
        self.assertEqual(max(len(script.encode('ascii')) for script in peer.scripts)<950,True)
        self.assertEqual(folder['id'],locator_digest(PLAYLIST))

    def test_filter_and_sort_commands_do_not_parse_the_private_path_as_script(self):
        peer = PlaylistPeer()
        name = '''beatport:/Dance "Night" `set_var x 1`'''
        folder, _ = read(peer,name)
        self.assertEqual(folder['id'],locator_digest(name))
        self.assertFalse(any(name in script or 'set_var x 1' in script for script in peer.scripts))

    def test_full_roster_guard_and_public_limit(self):
        peer = PlaylistPeer(playing=4)
        with self.assertRaisesRegex(BridgeError,'Pause all VirtualDJ decks'):
            read(peer)
        self.assertEqual(peer.scripts,[])
        self.assertEqual(peer.scratch,{})
        peer = PlaylistPeer()
        with self.assertRaisesRegex(BridgeError,'3 visible tracks'):
            read(peer,limit=2)
        self.assertFalse(peer.ever_scrolled_back)
        self.assertEqual(set(peer.scratch.values()),{'0'})

    def test_bad_locator_and_cleanup_failure(self):
        for value in ('beatport:', 'beatport:/', 'applemusic:/Sample', 'beatport:/bad/../name', 'beatport:/bad\nname'):
            peer = PlaylistPeer()
            with self.assertRaises(ValueError):
                read(peer,value)
            self.assertEqual(peer.scripts,[])
        peer = PlaylistPeer()
        peer.fail_cleanup = True
        with self.assertRaisesRegex(BridgeError,'did not confirm playlist navigation cleanup'):
            read(peer)

    def test_cancelled_read_still_clears_private_paths_without_scanning_again(self):
        peer = PlaylistPeer()
        def wait(delay):
            if delay==1.5:
                raise InterruptedError('Cancelled')
        with self.assertRaises(InterruptedError):
            read(peer,wait=wait)
        self.assertEqual(set(peer.scratch.values()),{'0'})
        self.assertFalse(peer.ever_scrolled_back)

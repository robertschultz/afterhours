"""Exercise catalog discovery through the VirtualDJ adapter with a native-style peer."""

from threading import Lock
import unittest

from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.vdj_catalog import VirtualDJCatalog, identity
from hyphy_engine.vdj_discovery import CatalogSearch
from hyphy_engine.vdj_session import DJSession


class BrowserPeer:
    def __init__(self, folder, tracks, unavailable=()):
        self.folder = folder
        self.tracks = tracks
        self.unavailable = unavailable
        self.commands = []
        self.rows = ()
        self.index = 0

    def send(self, script):
        self.commands.append((self.folder, script))
        if script.startswith('browser_gotofolder '):
            path = script.split('"')[1]
            if path not in self.unavailable:
                self.folder = path
        elif script.startswith('search '):
            self.rows = self.tracks.get(self.folder, ())
            self.index = 0
        elif script.startswith('browser_window '):
            self.index = 0
        elif script == 'browser_scroll +1':
            self.index = min(len(self.rows)-1, self.index+1)

    def query(self, script, kind=None):
        if script == 'get_browsed_folder_path':
            return self.folder
        if script == 'get_browsed_folder':
            return self.folder
        if not self.rows:
            assert script == 'get_browsed_filepath', script
            return ''
        locator, title, duration, *artists = self.rows[self.index]
        return {
            'get_browsed_filepath': locator,
            'get_browsed_title': title,
            'get_browsed_artist': artists[0] if artists else 'The Orb',
            'get_browsed_bpm': 122,
            'get_browsed_key': '8A',
            'get_browsed_album': '',
            'get_browsed_genre': 'Electronica',
            "get_browsed_song 'remix'": '',
            "get_browsed_song 'label'": '',
            "get_browsed_song 'year'": str(artists[1]) if len(artists)>1 else '',
            "get_browsed_song 'length' 'ms'": duration,
        }[script]


class ServiceRootDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.session = DJSession(Lock(), catalog=VirtualDJCatalog())
        self.addCleanup(self.session.crate.close)
        self.child = 'beatport:/Top 100/Afro House'
        self.beatport = 'beatport:'
        self.apple = 'applemusic:'

    def job(self, **scope):
        return CatalogSearch(self.session, ['The Orb'], '', '', 40, 300, clock=lambda: self.now, **scope)

    def run_search(self, job, peer):
        for _ in range(85):
            job.step(peer)
            if job.done:
                return
            self.now += .25
        self.fail('Catalog test search never terminated')

    def test_general_search_leaves_chart_and_never_searches_it(self):
        peer = BrowserPeer(self.child, {
            self.beatport: (('netsearch://bp11', 'Off-chart recording', 300_000),),
        })
        job = self.job(search_services=True)
        self.run_search(job, peer)
        self.assertEqual(peer.commands[:2], [
            (self.child, 'browser_gotofolder "beatport:"'),
            (self.beatport, 'search "The Orb"'),
        ])
        self.assertNotIn((self.child, 'search "The Orb"'), peer.commands)
        self.assertEqual(self.session.state['candidates'][0]['title'], 'Off-chart recording')
        self.assertEqual(self.session.state['candidates'][0]['engine']['folder_id'], identity(self.beatport))

    def test_skips_continuous_album_and_falls_back_to_next_verified_root(self):
        peer = BrowserPeer(self.beatport, {
            self.beatport: (('netsearch://bp11', 'Continuous album', 4_000_000),
                            ('netsearch://ap99', 'Stale Apple result', 300_000)),
            self.apple: (('netsearch://ap12', 'Individual recording', 360_000),),
        })
        job = self.job(search_services=True)
        self.run_search(job, peer)
        searches = [(folder, script) for folder, script in peer.commands if script.startswith('search ')]
        self.assertEqual(searches, [(self.beatport, 'search "The Orb"'), (self.apple, 'search "The Orb"')])
        self.assertEqual([row['title'] for row in self.session.state['candidates']], ['Individual recording'])
        self.assertEqual(self.session.folder['id'], identity(self.apple))

    def test_named_opening_falls_back_when_first_root_only_returns_near_matches(self):
        peer = BrowserPeer(self.beatport, {
            self.beatport: (('netsearch://bp11', 'Closer', 300_000, 'Orbital'),),
            self.apple: (('netsearch://ap12', 'Individual recording', 360_000),),
        })
        job = self.job(search_services=True, opening_match=True)
        self.run_search(job, peer)
        self.assertEqual(self.session.folder['id'], identity(self.apple))
        self.assertEqual(job.matched, 1)
        self.assertEqual(job.seen, {'virtualdj:'+identity('netsearch://ap12')})

    def test_fuzzy_matches_cannot_exhaust_named_opening_quota(self):
        peer = BrowserPeer(self.beatport, {
            self.beatport: (
                ('netsearch://bp11', 'Fuzzy album', 300_000, 'Orbital'),
                ('netsearch://bp12', 'Fuzzy remix', 310_000, 'Orbital'),
                ('netsearch://bp13', 'Fuzzy track', 305_000, 'Orbital'),
                ('netsearch://bp14', 'Confirmed opener', 300_000, 'The Orb'),
            ),
        })
        job = self.job(search_services=True, opening_match=True)
        self.run_search(job, peer)
        self.assertEqual(self.session.folder['id'], identity(self.beatport))
        self.assertIn('virtualdj:'+identity('netsearch://bp14'), job.seen)
        self.assertEqual(job.examined, 4)

    def test_unavailable_root_and_unchanged_child_do_not_leak_a_chart_search(self):
        peer = BrowserPeer(self.child, {
            self.apple: (('netsearch://ap12', 'Individual recording', 360_000),),
        }, unavailable=(self.beatport,))
        self.run_search(self.job(search_services=True), peer)
        searches = [(folder, script) for folder, script in peer.commands if script.startswith('search ')]
        self.assertEqual(searches, [(self.apple, 'search "The Orb"')])

    def test_manual_folder_change_before_root_proof_is_not_adopted(self):
        peer = BrowserPeer(self.child, {}, unavailable=(self.beatport,))
        job = self.job(search_services=True)
        job.step(peer)
        peer.folder = '/local/other'
        with self.assertRaisesRegex(BridgeError, 'before the service root was verified'):
            job.step(peer)
        self.assertEqual(peer.commands, [(self.child, 'browser_gotofolder "beatport:"')])
        self.assertFalse(self.session.state['candidates'])

    def test_manual_folder_change_before_alternate_search_is_not_overwritten(self):
        peer = BrowserPeer(self.beatport, {
            self.beatport: (('netsearch://bp11', 'Continuous album', 4_000_000),),
        })
        job = self.job(search_services=True)
        for _ in range(20):
            job.step(peer)
            self.now += .25
            if job.service_index==1:
                break
        else:
            self.fail('Alternate provider was not scheduled')
        peer.folder = '/local/other'
        with self.assertRaisesRegex(BridgeError, 'before the next service search'):
            job.step(peer)
        self.assertFalse(any(script.startswith('browser_gotofolder') for _, script in peer.commands))

    def test_deliberate_chart_scope_stays_in_that_chart(self):
        peer = BrowserPeer(self.child, {self.child: (('netsearch://bp11', 'Chart entry', 300_000),)})
        self.run_search(self.job(required_folder=identity(self.child)), peer)
        self.assertEqual(peer.commands[0], (self.child, 'search "The Orb"'))
        self.assertTrue(all(not script.startswith('browser_gotofolder') for _, script in peer.commands))

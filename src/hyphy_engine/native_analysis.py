"""Read-only, identity-bound native analysis. Never reads streamed audio or auth."""
import hashlib
import json
import math
from pathlib import Path
import time
import xml.etree.ElementTree as ET
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.catalog import locator_digest as identity
from hyphy_engine.audio_analysis import verified_energy
from hyphy_engine.playback import PlaybackReadTimeout

class NativeAnalysisUnsettled(BridgeError):
    """A confirmed, paused recording never exposed a stable native grid."""


class PausedMetadataReadTimeout(PlaybackReadTimeout):
    """The paused metadata window expired after a missing native reading."""


DATABASE = Path.home() / 'Library/Application Support/VirtualDJ/database.xml'


def finite(value, low=0, high=86400):
    try:
        n=float(value)
        return n if math.isfinite(n) and low <= n <= high else None
    except (ValueError,TypeError):
        return None


def track_analysis(tracks, database=DATABASE, *, require_duration_match=False):
    """Match exact engine identities; filenames/provider locators never leave here."""
    wanted={t['engine']['selection_id']:t for t in tracks}
    found={}
    if not database.is_file() or database.stat().st_size > 128*1024*1024:
        raise ValueError('VirtualDJ analysis database is unavailable or exceeds the bounded reader size.')
    try:
        for _,song in ET.iterparse(database,events=('end',)):
            if song.tag != 'Song':continue
            sid=identity(song.get('FilePath',''))
            if sid not in wanted:
                song.clear();continue
            track=wanted[sid];info=song.find('Infos');scan=song.find('Scan')
            duration=finite(info.get('SongLength')) if info is not None else None
            points=[]
            for poi in song.findall('Poi')[:128]:
                seconds=finite(poi.get('Pos'))
                kind=poi.get('Type','')
                if seconds is None or duration is None or seconds>duration or kind not in ('automix','remix','cue'):continue
                label=(poi.get('Point') or poi.get('Name') or 'Cue')[:100]
                point_id=hashlib.sha256(f'{sid}:{kind}:{label}:{seconds:.6f}'.encode()).hexdigest()[:16]
                points.append({'id':point_id,'type':kind,'label':label,'seconds':round(seconds,6),
                               'source':'VirtualDJ saved analysis'})
            energy = verified_energy(sid, duration, require_duration_match=require_duration_match)
            found[sid]={'id':track['id'],'title':track['title'],'artist':track.get('artist',''),
                        'bpm':track['bpm'],'camelot':track.get('camelot'),'genre':track.get('genre',''),
                        'duration':duration,'points':points,'variableTempo':bool(scan is not None and scan.get('BeatGrid')),
                        'vocals':None,'energyMap':energy,'gridAuditioned':False,
                        'limitations':['Saved markers are engine estimates, not verified song sections.',
                                       'No vocal or semantic section detection. Energy does not verify phrase alignment.' if energy else
                                       'No verified decoded-audio energy map is available.']}
            song.clear()
    except ET.ParseError as exc:
        raise ValueError('VirtualDJ is updating its analysis database. Try preparing again.') from exc
    items=[]
    for track in tracks:
        sid=track['engine']['selection_id']
        items.append(found.get(sid,{'id':track['id'],'title':track['title'],'artist':track.get('artist',''),
                    'bpm':track['bpm'],'camelot':track.get('camelot'),'genre':track.get('genre',''),
                    'duration':None,'points':[],'variableTempo':None,'vocals':None,'energyMap':None,
                    'gridAuditioned':False,'limitations':['No saved analysis matched this exact recording.']}))
    report={'tracks':items,'source':'VirtualDJ native markers and verified local audio features; exact recording identity',
            'databaseModifiedAt':database.stat().st_mtime,'preparedAt':time.time(),
            'audioIncluded':False,'status':'evidence-ready'}
    report['fingerprint']=hashlib.sha256(json.dumps(items,sort_keys=True).encode()).hexdigest()
    return report

"""Provider-neutral track facts. No network, audio access or invented analysis."""
from datetime import datetime, timezone
import math
import re

from hyphy_engine.catalog import is_digest, recording_id
from hyphy_engine.dj_discovery import credit, normalized

SCHEMA = "afterhours.track.v1"
TEXT_FIELDS = ("title", "artist", "album", "genre", "remix", "label")
FACT_FIELDS = (*TEXT_FIELDS, "year", "bpm", "key", "camelot", "duration", "energy")
# Pitch classes C through B. A is minor; B is major in Camelot notation.
WHEEL = {
    "major": ("8B", "3B", "10B", "5B", "12B", "7B", "2B", "9B", "4B", "11B", "6B", "1B"),
    "minor": ("5A", "12A", "7A", "2A", "9A", "4A", "11A", "6A", "1A", "8A", "3A", "10A"),
}
NOTES = ("C", "D-flat", "D", "E-flat", "E", "F", "G-flat", "G", "A-flat", "A", "B-flat", "B")
PITCH = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


BRACKETED_EDITION = re.compile(r'\(([^()]+)\)\s*$|\[([^\[\]]+)\]\s*$')
SEPARATED_EDITION = re.compile(r'^(.*)\s+[-–—]\s+(.+)$')
YEAR_EDITION = re.compile(r'^(.*\S)\s+(?:19|20)\d{2}$')
REWORK_TYPE = re.compile(r'\b(?:remix|dub|edit|remaster(?:ed)?|rework)\b')
KNOWN_EDITION = re.compile(r'(?:original mix|extended (?:mix|remix|edit|version)|radio (?:edit|mix)|'
                           r'single version|'
                           r'club (?:mix|remix|edit)|remastered(?: \d{4})?|'
                           r'(?:lofi|lo fi)(?: (?:mix|remix|edit|version))?)')
EDITION_TYPE = re.compile(r'\b(?:mix|remix|edit|version|dub|remaster|remastered)\b')
DOTTED_INITIALISM = re.compile(r'\b(?:[A-Za-z]\.)+[A-Za-z]\.?(?!\w|\.\w)')


def portable_recording_edition(title, annotation):
    """Read an edition from either catalog field and reject conflicting labels."""
    title = str(title or '').strip()
    edition = normalized(annotation)
    original = ('','original','original mix')
    bracketed = BRACKETED_EDITION.search(title)
    separated = None if bracketed else SEPARATED_EDITION.fullmatch(title)
    if bracketed or separated:
        if bracketed:
            base, suffix = title[:bracketed.start()], bracketed[1] or bracketed[2]
        else:
            base, suffix = separated.groups()
        label = normalized(suffix)
        if normalized(base) and (label in original[1:] or KNOWN_EDITION.fullmatch(label) or EDITION_TYPE.search(label)):
            if edition and edition != label and not (edition in original and label in original):
                return None
            title, edition = base, label
    return normalized(title), '' if edition in original else edition


def work_credits(track):
    """Match track editions by a recognized title suffix and overlapping credits."""
    title = str(track.get('title') or '').strip()
    edition = normalized(track.get('remix') or (track.get('metadata') or {}).get('remix'))
    variant = False
    rework = bool(REWORK_TYPE.search(edition))
    while title:
        bracketed = BRACKETED_EDITION.search(title)
        separated = None if bracketed else SEPARATED_EDITION.fullmatch(title)
        if bracketed:
            base, suffix = title[:bracketed.start()].rstrip(), bracketed[1] or bracketed[2]
        elif separated:
            base, suffix = separated[1].rstrip(), separated[2]
        else:
            break
        label = normalized(suffix)
        if not normalized(base) or not (KNOWN_EDITION.fullmatch(label)
                                       or (label == edition and EDITION_TYPE.search(label))):
            break
        title, variant = base, True
        rework = rework or bool(REWORK_TYPE.search(label))
    dated = YEAR_EDITION.fullmatch(title)
    if dated and rework:
        title, variant = dated[1], True
    work = normalized(DOTTED_INITIALISM.sub(lambda part: part[0].replace('.', ''), title))
    return {(work, artist) for artist in credit(track.get('artist')) if work}, variant


def remember_work(history, track):
    keys, variant = work_credits(track)
    all_works, known_editions = history
    all_works.update(keys)
    if variant:
        known_editions.update(keys)


def work_history(order):
    history = (set(), set())
    for track in order:
        remember_work(history, track)
    return history


def repeats_work(track, history):
    keys, variant = work_credits(track)
    all_works, known_editions = history
    return bool(keys & (all_works if variant else known_editions))


def clean_text(value, limit=300):
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())[:limit]
    return value or None


def finite_number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and low <= result <= high else None


def musical_key(value):
    """Return canonical name and Camelot code, or (None, None), never guess mode."""
    value = clean_text(value, 40)
    if not value:
        return None, None
    wheel = re.fullmatch(r"0?([1-9]|1[0-2])([AB])", value, re.I)
    if wheel:
        camelot = f"{int(wheel[1])}{wheel[2].upper()}"
        mode = "minor" if camelot.endswith("A") else "major"
        pitch = WHEEL[mode].index(camelot)
    else:
        value = value.replace("♯", "#").replace("♭", "b")
        value = re.sub(r"-flat", "b", value, flags=re.I)
        value = re.sub(r"-sharp", "#", value, flags=re.I)
        parsed = re.fullmatch(r"([A-Ga-g])([#b]?)(?:\s*(major|minor|maj|min|M|m))?", value)
        if not parsed:
            # Full words are case-insensitive; M and m retain their distinct modes.
            parsed = re.fullmatch(r"([A-Ga-g])([#b]?)\s*(major|minor|maj|min)", value, re.I)
        if not parsed:
            return None, None
        suffix = parsed[3] or "major"  # Bare note names conventionally mean major.
        mode = "minor" if suffix == "m" or suffix.lower() in ("minor", "min") else "major"
        pitch = (PITCH[parsed[1].upper()] + {"": 0, "#": 1, "b": -1}[parsed[2]]) % 12
        camelot = WHEEL[mode][pitch]
    return f"{NOTES[pitch]} {mode}", camelot


def catalog_track(raw, *, namespace, source, observed_at=None):
    """Normalize a catalog snapshot. Locator and credentials remain in its adapter."""
    if not isinstance(raw, dict) or not is_digest(raw.get("id")):
        raise ValueError("Track needs the catalog selection digest.")
    folder = raw.get("folder")
    if not isinstance(folder, dict) or not is_digest(folder.get("id")):
        raise ValueError("Track needs the catalog scope digest.")
    observed_at = observed_at or datetime.now(timezone.utc).isoformat()
    key, camelot = musical_key(raw.get("key"))
    milliseconds = finite_number(raw.get("duration_ms"), 1, 86_400_000)
    year = finite_number(raw.get("year"), 1000, 9999)
    reference = raw.get("catalog")
    provider = clean_text(reference.get("provider"), 80) if isinstance(reference, dict) else None
    track_id = clean_text(reference.get("track_id"), 300) if isinstance(reference, dict) else None
    if not provider or not track_id:
        provider = track_id = None
    track = {
        "schema": SCHEMA, "id": recording_id(namespace, raw["id"]),
        "engine": {"name": namespace, "selection_id": raw["id"], "folder_id": folder["id"]},
        "catalog": {"provider": provider, "track_id": track_id},
        "observed_at": observed_at,
        **{field: clean_text(raw.get(field)) for field in TEXT_FIELDS},
        "year": int(year) if year is not None and year.is_integer() else None,
        "bpm": finite_number(raw.get("bpm"), 20, 400),
        "key": key, "camelot": camelot,
        "duration": milliseconds / 1000 if milliseconds is not None else None,
        "energy": None,
        "playback_verified": False,
    }
    track["provenance"] = {
        field: {"source": source if track[field] is not None else None,
                "confidence": None, "estimated": None,
                "transform": "key-notation" if field in ("key", "camelot") and track[field] is not None
                             else "milliseconds-to-seconds" if field == "duration" and track[field] is not None else None}
        for field in FACT_FIELDS
    }
    track["missing_fields"] = [field for field in FACT_FIELDS if track[field] is None]
    return track

def vdj_track(raw, *, observed_at=None):
    """Normalize a guarded VirtualDJ browser selection."""
    return catalog_track(raw, namespace="virtualdj", source="virtualdj.browser", observed_at=observed_at)

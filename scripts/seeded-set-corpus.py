#!/usr/bin/env python3
"""Generate a reproducible, stratified collection of spoken DJ requests."""

import argparse
import json
from pathlib import Path
from random import Random

GENRES = (
    "House", "Deep House", "Tech House", "Progressive House", "Melodic House & Techno",
    "Afro House", "Funky House", "Soulful House", "Disco", "Nu Disco", "UK Garage",
    "Breakbeat", "Drum & Bass", "Trance", "Ambient House", "Techno", "Electro",
    "Dance Pop", "Jazz", "Contemporary Christian", "Hip Hop", "Funk", "Soul",
)
ARTISTS = (
    ("Daft Punk", "French House"), ("Dom Dolla", "Tech House"), ("The Orb", "Ambient House"),
    ("Forrest Frank", "Contemporary Christian"), ("Nina Simone", "Jazz"),
    ("Disclosure", "UK Garage"), ("Fred again..", "Dance Pop"), ("Honey Dijon", "House"),
    ("Carl Cox", "Techno"), ("Sasha", "Progressive House"), ("Black Coffee", "Afro House"),
    ("Peggy Gou", "House"), ("Fatboy Slim", "Breakbeat"), ("Chic", "Disco"),
    ("Purple Disco Machine", "Nu Disco"), ("Paul van Dyk", "Trance"), ("Goldie", "Drum & Bass"),
    ("Herbie Hancock", "Jazz"), ("Stevie Wonder", "Soul"), ("A Tribe Called Quest", "Hip Hop"),
    ("The Chemical Brothers", "Breakbeat"), ("Frankie Knuckles", "House"),
)
TRACKS = (
    ("One More Time", "Daft Punk", "French House"),
    ("Get Lucky", "Daft Punk", "Disco"), ("San Frandisco", "Dom Dolla", "Tech House"),
    ("Little Fluffy Clouds", "The Orb", "Ambient House"),
    ("LEMONADE", "Forrest Frank", "Contemporary Christian"),
    ("Feeling Good", "Nina Simone", "Jazz"), ("Latch", "Disclosure", "Dance Pop"),
    ("I Feel Love", "Donna Summer", "Disco"), ("Good Times", "Chic", "Disco"),
    ("Inspector Norse", "Todd Terje", "Nu Disco"), ("Children", "Robert Miles", "Trance"),
    ("For an Angel", "Paul van Dyk", "Trance"), ("Inner City Life", "Goldie", "Drum & Bass"),
    ("Pacific State", "808 State", "Ambient House"), ("Windowlicker", "Aphex Twin", "Electro"),
    ("Superstition", "Stevie Wonder", "Funk"), ("Music Sounds Better With You", "Stardust", "French House"),
    ("Move Your Body", "Marshall Jefferson", "House"),
    ("The Bomb! (These Sounds Fall into My Mind)", "The Bucketheads", "House"),
    ("Gypsy Woman", "Crystal Waters", "House"), ("Around the World", "Daft Punk", "French House"),
)
ERAS = {
    1960: ("Jazz", "Funk", "Soul"),
    1970: ("Jazz", "Funk", "Soul", "Disco", "music"),
    1980: ("Disco", "House", "Electro", "Funk", "Dance Pop"),
    1990: ("House", "Funky House", "Trance", "UK Garage", "Drum & Bass", "Ambient House", "Techno", "Breakbeat"),
    2000: ("Deep House", "Progressive House", "Tech House", "Electro", "Trance", "Hip Hop"),
    2010: ("Nu Disco", "Deep House", "Afro House", "Dance Pop", "Tech House", "Jazz"),
    2020: ("Afro House", "Tech House", "Melodic House & Techno", "Contemporary Christian", "UK Garage"),
}
MOODS = (
    ("a warm-up for a room that's just filling up", "House"),
    ("dancing in a warehouse at two in the morning", "Techno"),
    ("sunset on the beach, with room to talk", "Deep House"),
    ("a slow, melodic groove that doesn't rush", "Melodic House & Techno"),
    ("soulful instrumentals over coffee", "Jazz"), ("disco for a crowded dancefloor", "Disco"),
    ("driving the coast at night", "Progressive House"), ("a laid-back Sunday morning", "Soul"),
    ("a late afterparty where the bass is doing the work", "UK Garage"),
    ("big, uplifting melodies with a steady kick", "Trance"),
    ("a bright outdoor crowd before the sun goes down", "Afro House"),
    ("one more dance before the lights come on", "Funky House"),
    ("a mellow head-nod for a rainy night", "Hip Hop"),
    ("a really fast breakbeat wind-up", "Drum & Bass"), ("something bright and hopeful", "Contemporary Christian"),
)
STYLES = (
    "with a warm groove", "with plenty of swing", "with syncopated percussion",
    "with a steady bassline", "with roomy drums", "with a little grit", "with some melody",
    "with room for the mix to build", "without rushing the energy", "with long blends",
    "with space between the vocals", "with tight drums",
)
AFTER = (
    "and keep it rolling", "then take it somewhere related", "then build a set from there",
    "and surprise me with the next track", "then keep that energy going", "and mix in some related tracks",
    "then take it from there", "and stay in that pocket", "and keep the music going",
    "as the first track in a longer set", "then find some connections", "and let the mix develop",
)


def make_rows(category):
    if category == 'artist':
        return [(f'{lead} {artist} {tail}.', {'artist':artist, 'fixtureGenre':genre})
                for artist, genre in ARTISTS for tail in AFTER
                for lead in ('Play some', 'Start us off with', 'Put on something by')]
    if category == 'title':
        return [(f'{lead} {title} by {artist} {tail}.', {'artist':artist, 'title':title, 'fixtureGenre':genre})
                for title, artist, genre in TRACKS for tail in AFTER
                for lead in ('Play', 'Start with', 'Put on')]
    if category == 'genre':
        return [(f'{lead} {genre.lower()} {style}.', {'genres':[genre]})
                for genre in GENRES for style in STYLES
                for lead in ('Play some', 'Start a set of', 'Put on some')]
    if category == 'era':
        return [(f'{lead} {year % 100:02d}s {genre.lower()} {style}.',
                 {'genres':[genre if genre != 'music' else 'Disco'], 'startYear':year})
                for year, genres in ERAS.items() for genre in genres for style in STYLES
                for lead in ('Play some', 'Give me some', 'Build a set of')]
    return [(f'{lead} {mood} {tail}.', {'genres':[genre]})
            for mood, genre in MOODS for tail in AFTER
            for lead in ('Play something for', 'Put on a set for', 'Give me a mix for')]


def corpus(seed):
    rng = Random(seed)
    cases = []
    for category in ('artist','title','genre','era','mood'):
        selected = rng.sample(make_rows(category), 100)
        for index, (prompt, expected) in enumerate(selected):
            cases.append({'id':f'{category}-{index+1:03}', 'category':category, 'prompt':prompt,
                          'opener':expected, 'source':'typed' if index % 2 else 'voice',
                          'entrySeconds':60 if index % 4 >= 2 else 30})
    rng.shuffle(cases)
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--seed', type=int, default=120126)
    options = parser.parse_args()
    rows = corpus(options.seed)
    if len({row['prompt'].casefold() for row in rows}) != 500:
        raise ValueError('Each generated prompt must be distinct.')
    options.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()

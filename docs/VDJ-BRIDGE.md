# VirtualDJ OSC bridge

Use the VirtualDJ adapter to connect Hyphy Engine to VirtualDJ over OSC on loopback. Install VirtualDJ and configure OSC in its settings. Check the application's licensing requirements for your setup.

## Physical controllers

Pair and map the controller in VirtualDJ. VirtualDJ handles device discovery, hardware mappings and audio routing. Hyphy Engine receives deck and mixer state through the adapter. Operator changes to mapped controls are reflected through the same readback used for changes made in VirtualDJ's own interface.

For a different DJ application, use an adapter for that application's deck and mixer controls. The DJ application remains responsible for any controller it supports.

## Connect

Set the VirtualDJ OSC command port to `7474`. Configure replies on `7475` or return-to-sender if supported by your VirtualDJ configuration. Hyphy Engine uses these ports by default. To select different ports, run `./start-dj --vdj-port PORT --vdj-reply-port PORT` from the repository root.

```sh
./dj doctor
./dj status
./dj play --deck 1
./dj pause --deck 1 --execute
```

The doctor checks the local VirtualDJ installation and queries its OSC endpoint. Verify controller mappings by moving a mapped control and checking that the corresponding deck or mixer value changes. Check master and headphone audio separately.

Transport commands preview by default. Use `--execute` to dispatch a live change. Confirm each change through deck or mixer readback.

For streaming catalogs, sign in and select the catalog inside VirtualDJ. Hyphy Engine reads the supported catalog and deck APIs. The bridge does not grant access to a provider catalog or bypass track access restrictions. For feature measurements, see the [optional native bridge](../native/analysis-bridge/README.md).

## Check an isolated vocal meter

VirtualDJ documents a deck-scoped vocal meter and a stem-readiness query for the current position. Whether that meter updates meaningfully at a paused cue is still unverified. The probe returns a raw value only when the same loaded recording and position are confirmed around the read, with the deck paused, its volume at zero, and PFL off. [VirtualDJ VDJScript verbs](https://virtualdj.com/manuals/virtualdj/appendix/vdjscriptverbs.html)

Use a separate test session when no other process owns the OSC reply port. In a four-deck layout, prepare the stems on a local test recording and cue it manually on C or D. Keep that deck paused, set its volume to zero, and switch PFL off. Run this read-only probe in the Engine environment and set `deck` to the test deck.

```python
from time import monotonic

from hyphy_engine.playback import Reading
from hyphy_engine.virtualdj_playback import VirtualDJPlayback

deck = 3
with VirtualDJPlayback().connect(timeout=.25, budget_seconds=1) as connection:
    recording = connection.read(Reading("recording_id", deck))
    position = connection.read(Reading("position_ms", deck))
    sample = connection.read_isolated_vocal_meter(
        deck,
        expected_recording_id=recording,
        expected_position_ms=position,
        cutoff=monotonic() + .5,
    )
    print(sample)
```

Repeat the probe at a known vocal passage, a known instrumental passage, then the original vocal passage. Use a recording with an independently checked vocal reference. Record the VirtualDJ build, stem mode, positions, and repeated readings. Compare the two positions against their reference passages and check that the value returns when revisiting the vocal position. A missing reading, constant zero, or a value that follows the last played audio leaves native validation open. A single paused reading cannot establish vocal content or phase-aligned overlap between decks.

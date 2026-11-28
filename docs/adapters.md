# Embed Hyphy Engine

Hyphy Engine owns set planning, queue state, beat timing and verification. The host application supplies the adapters it wants to use. The packaged CLI uses VirtualDJ for playback and catalog access.

## Install from a wheel

From the Hyphy Engine checkout, build a wheel for distribution.

```sh
python -m pip wheel --no-deps --wheel-dir dist .
```

On the target host, install that wheel into a Python 3.11+ virtual environment. The distribution name is `hyphy-engine` and the Python import is `hyphy_engine`.

```sh
python -m pip install /path/to/hyphy_engine-0.1.0-py3-none-any.whl
hyphy-engine --check
```

The packaged CLI supports macOS and Linux. It starts local services and expects a configured VirtualDJ host for real playback.

## Connect your adapters

```python
from hyphy_engine.engine import create_session

session = create_session(
    playback=playback,
    catalog=catalog,
    loader=loader,
    analysis=analysis,
    discovery=discovery,
)
state = session.snapshot()
```

The application supplies the objects in this example. Construction leaves the session idle with in-memory state by default. Use `observe_once()` to read the decks. Call `discover()` to populate the crate and `plan()` to select an order. Use the session's preparation and transport methods when the operator is ready. The application owns the lifecycle of the session and any stores supplied to it. Wait for active work to finish before closing those stores.

| Interface | What the adapter owns |
| --- | --- |
| [PlaybackBackend and PlaybackConnection](../src/hyphy_engine/playback.py) | Bounded connections, deck and mixer readback, and transport commands. Commands return observed state or report uncertainty. |
| [CatalogBackend](../src/hyphy_engine/catalog.py) | Catalog query, result cursors and scope. The catalog returns normalized metadata from a library or music service. |
| [RecordingLoader](../src/hyphy_engine/catalog.py) | Resolving a recording to an exact playable source and loading it onto a confirmed paused deck. The loader owns private locators and entitlement checks. |
| [AnalysisBackend](../src/hyphy_engine/analysis.py) | Optional measured cue evidence and waveforms for the exact decoded recording. |
| [DiscoveryHints](../src/hyphy_engine/catalog.py) | Optional related-track suggestions for queue refill. |

Playback and loading must agree on exact recording IDs. Use a stable adapter namespace and an opaque digest. Provider metadata can suggest a recording. The loader and playback readback confirm that the same recording is loaded. Analysis and transport verify the audio separately. A timeout leaves the operation unconfirmed.

Optional discovery hints suggest recordings for the queue. The catalog and loader still verify each exact match. Embedded sessions prepare a set before starting. The bundled runtime also supports immediate starts and background analysis using the VirtualDJ spare-deck plugin. Preview clearance and archived waveform contours also use its native evidence format.

The mixer works with logical decks A/B and optional C/D preparation. A backend maps its deck numbering, crossfader sides and clock readings to that layout. Connect physical controllers to the DJ host using the host's MIDI or HID mappings. Hyphy Engine receives transport and mixer state from the playback adapter, so manual control and takeover use the same path for any supported hardware.

The [VirtualDJ adapter guide](VDJ-BRIDGE.md) covers the current production integration, including its OSC configuration and optional analysis plugin. Existing client routes such as `/api/virtualdj` are compatibility routes for that integration. The embedded session is the adapter entry point for a new application.

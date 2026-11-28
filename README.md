# Hyphy Engine

Hyphy Engine is a local-first, agentic DJ engine. It turns musical direction into a set plan, prepares a queue, and supervises transitions using deck readback. Embed the Python library with your own adapters or use the local HTTP service with VirtualDJ, the bundled playback adapter.

## Quick start

Use Python 3.11 or later on a POSIX system. Use Node.js 24 or later for the JavaScript tests. The optional native analysis bridge targets Apple Silicon Macs.

```sh
git clone https://github.com/robertschultz/hyphy-engine.git
cd hyphy-engine
./setup
./start-hyphy-engine
```

The music service listens on `127.0.0.1:8765` and the performance service on `127.0.0.1:8768`. For a music-only process, run `./start-dj`. Startup leaves the decks idle. If your default `python3` is older, run `HYPHY_ENGINE_PYTHON=/path/to/python3 ./setup`.

For live mixing on a host with VirtualDJ, follow the [OSC setup guide](docs/VDJ-BRIDGE.md). For a dry run, start Hyphy Engine without VirtualDJ and inspect the idle session or run the test suites.

Runtime data defaults to `${XDG_DATA_HOME:-$HOME/.local/share}/hyphy-engine`. To reuse data from the Crategent checkout, set `HYPHY_ENGINE_DATA_ROOT` to its existing data directory. See the [upgrade notes](docs/CONFIGURATION.md#upgrading-from-crategent).

For background discovery, install and enable [Hyphy Curator](https://github.com/robertschultz/hyphy-curator) using the [configuration guide](docs/CONFIGURATION.md). Hyphy Engine resolves each proposal against the available catalog and prepares the playable recording in VirtualDJ.

The legacy Afterhours launcher, environment and data directory are supported during migration. [Upgrade an existing installation](docs/CONFIGURATION.md#upgrading-from-afterhours)

Hyphy Engine plans and verifies playback. The [Hyphy CLI](https://github.com/robertschultz/hyphy-cli) operates it over HTTP. [Hyphy Audio](https://github.com/robertschultz/hyphy-audio) provides the separate Rust renderer used in native headless deployments.

## Connect a client

```sh
curl --fail http://127.0.0.1:8765/api/set-session
curl --fail http://127.0.0.1:8765/api/program
curl --fail http://127.0.0.1:8768/api/performance
```

The music service identifies itself as `hyphy-engine-music`. Clients obtain a local session token from `/api/config` and send it as `X-DJ-Token` for protected actions. Performance endpoints use a separate token and `X-Performance-Token`. Tokens are local process credentials. Keep the services bound to loopback.

The music adapter reports unavailable or stale deck readings when it cannot verify native state. Model planning, media generation, hardware response, and listening quality each require their own verification.

## Verification

```sh
./setup
.venv/bin/python scripts/test-python.py
npm test
```

Tests use disposable state and simulated peers.

## Documentation

See [Embed Hyphy Engine](docs/adapters.md) for the wheel and the playback, catalog, and analysis contracts.

See [DJ transition research](docs/dj-technique-research.md) for tutorial findings and listening tests.

See [testing](docs/TESTING.md), [architecture](docs/AGENT-ARCHITECTURE.md), and [configuration](docs/CONFIGURATION.md).

The project is licensed under the [MIT License](LICENSE). VirtualDJ and its SDK are separate dependencies. See [release checklist](docs/release-checklist.md) for the publication checklist.

# Configuration

See the [project README](../README.md) for setup. The music service owns the catalog, session queue, transition plan, and VirtualDJ controls. The performance service owns optional visuals. The crowd listener can be enabled separately for guest requests.

## Configuration

| Setting | Behavior |
| --- | --- |
| `HYPHY_ENGINE_DATA_ROOT` | Local data and runtime workspace. Defaults to `${XDG_DATA_HOME:-$HOME/.local/share}/hyphy-engine`. |
| `HYPHY_ENGINE_PYTHON` | Interpreter override for setup and the launchers. An override used to launch must have Hyphy Engine installed. |
| `HYPHY_ENGINE_ANALYSIS_REPORTS_DIR` | Optional directory for native feature reports. Defaults to `.runtime/audio-analysis` under the data root. |
| `HYPHY_ENGINE_HYPHY_CURATOR` | Set to `1` to use Hyphy Curator for background catalog discovery. Run setup with the same flag to install the pinned revision. If unset, setup and the worker read `AFTERHOURS_HYPHY_CURATOR`, then `AFTERHOURS_ALGORHYTHM`. |
| `HYPHY_ENGINE_CURATOR_CONTRIBUTOR_EVIDENCE` | Optional path to a local [Curator contributor evidence file](https://github.com/robertschultz/hyphy-curator/blob/0ae95da9e860378d0b93a7f007013c2d47f77a5e/docs/curation.md#contributor-credits). Supply exact, explicitly sourced producer and remixer credits. Background discovery reads updates from this file. Missing evidence leaves candidate ranking available, and saved playlists keep their order. |
| `HYPHY_ENGINE_MEASURED_TRANSITIONS` | Set to `1` for controlled VirtualDJ rehearsals of measured bass and incoming loops. Verify the source meter with the incoming side closed before using this mode in a live set. |
| `HYPHY_ENGINE_TRACK_SECONDS` | Default track span for queues that do not use the Booth cadence. Accepts 15–300 seconds and defaults to 30. |
| `HYPHY_ENGINE_ROLLING_ENTRY_CADENCE` | Optional entry timing for new Curator-led sets from Chat or Talk. Applies until you save a Mix cadence choice in DAWT Booth controls. Supply one to eight comma-separated intervals from 30 to 180 seconds. `30,60` repeats the two intervals. The engine fits each handoff to measured cues and a verified beat grid. |
| `HYPHY_ENGINE_CURATION_MINUTES` | Default ongoing curation allowance. Accepts 1–360 and defaults to 30. The decision and cost ceilings still apply. |
| `HYPHY_ENGINE_PLANNER_MODEL` | Optional OpenAI text planner model override. The model must support the existing structured output and tool contracts. |
| `HYPHY_ENGINE_PLANNER_INPUT_USD_PER_MILLION` | Required with a model override. Set the highest applicable input rate, including cache writes. |
| `HYPHY_ENGINE_PLANNER_OUTPUT_USD_PER_MILLION` | Required with a model override. Set the applicable output rate, including reasoning tokens. |
| `OPENAI_API_KEY` | Optional planning and voice credential. Live use requires an explicit session allowance. |
| `FAL_KEY` | Optional provider credential for performance media. Submission limits default to zero. |

Create a dedicated data directory for a new workspace. Configure provider credentials in the local process environment. The planning service also reads its OpenAI key from `.env.local` in the data directory. Keep this file owner-only (`chmod 600 .env.local` from the data directory). The loader skips symbolic links, files writable by other users, and files owned by another account.

An override must fit the existing approved request and run budgets. Verify the model’s rates before configuring them.

## Upgrading from Afterhours

From the renamed repository, run `./setup` and launch with `./start-hyphy-engine`. New integrations can import `hyphy_engine` and invoke `hyphy-engine`. The `start-afterhours` launcher and installed `afterhours` command remain available for existing scripts.

Music and performance use the same HTTP routes and ports. The services identify themselves as `hyphy-engine-music` and `hyphy-engine-performance`. Upgrade clients that check those identifiers before starting the new services. Paired MCP clients may still call the three former `afterhours_*` tool names.

Existing `AFTERHOURS_*` runtime settings remain readable. An explicit `HYPHY_ENGINE_*` value wins. With no data override, the engine reopens the old `afterhours` data directory if it exists and no `hyphy-engine` directory exists. If both are present, it opens `hyphy-engine`; use `HYPHY_ENGINE_DATA_ROOT` to select the other directory. Existing browser drafts, guest sessions and version 1 track, cue and tempo metadata keep their storage identifiers. The engine recognizes the installed Afterhours Analysis bundle until you install Hyphy Engine Analysis and restart VirtualDJ.

## Upgrading from Crategent

Clones of the historical Afterhours repository that includes the native Cue app should use the [Cue repository](https://github.com/robertschultz/cue) as their remote.

- Point `HYPHY_ENGINE_DATA_ROOT` at your previous data directory to reuse local catalogs, preferences, saved sets, and run history. The previous default was `${XDG_DATA_HOME:-$HOME/.local/share}/crategent`. Older checkouts could use their `engine/` directory.
- Switch launch scripts to `./start-hyphy-engine` and update any `CRATEGENT_*` environment variables to `HYPHY_ENGINE_*`. Update clients that check the service identity or call the optional MCP tools. The new service names are `hyphy-engine-music` and `hyphy-engine-performance`, and the MCP tools are `hyphy_engine_state`, `hyphy_engine_direct`, and `hyphy_engine_receipt`.
- Recompute cue and tempo previews created before the rename. Browser drafts and guest invite sessions use a new storage namespace.
- Rebuild and install the **Hyphy Engine Analysis** VirtualDJ bundle before using native scans. Set `HYPHY_ENGINE_ANALYSIS_REPORTS_DIR` before building if you use a separate report directory.

## Optional integrations

- [VirtualDJ OSC](VDJ-BRIDGE.md) provides native playback and mixer controls.
- [Native analysis](../native/analysis-bridge/README.md) measures decoded audio features on supported VirtualDJ hosts.
- [Hyphy Curator](https://github.com/robertschultz/hyphy-curator) proposes recordings when the rolling queue runs low. It weighs recording-level genre evidence and measured mix quality, and can use a release-level tag when stronger evidence is scarce. Run `HYPHY_ENGINE_HYPHY_CURATOR=1 ./setup` once, then launch with `HYPHY_ENGINE_HYPHY_CURATOR=1 ./start-hyphy-engine`. Hyphy Engine resolves and verifies the proposed recordings through the native catalog before adding them to the queue. With opening recommendations enabled, a fresh Talk set gets up to three ranked recording leads from Curator. Engine checks each title, credit and known edition at the provider roots in ranked order. It starts the first confirmed match, then prepares the queue behind it.

An optional contributor evidence file can come from verified provider credits or a manually checked list of exact track and profile links. Supply an absolute path to a regular JSON file owned by your user, up to 512 KiB, with group and public writes disabled. Hyphy Engine reads it in the background and keeps contributor credits separate from performing-artist credits. Populate the file from verified Beatport credits. The current public iTunes and ListenBrainz lookups supply catalog leads through their usual metadata paths.
- To build browser provider assets, run `pnpm install --frozen-lockfile && pnpm build` from the repository root. The default music and performance servers start without this optional bundle.
- For video continuation, run `.venv/bin/python -m hyphy_engine.performance_server` with a positive `--approved-h3-jobs` and a user-provided `--h3-seed-url`. The URL must refer to media on the configured provider that the operator is entitled to use. Live performer sessions require approved references supplied by the operator.

The bundled posters and silent clips are synthetic fixtures. They do not supply performer identity or consent.


### Trusted Hyphy Engine clients

A client can have its own bounded music allowance or be trusted with paid music selection and mix review until revoked. Pair only an agent you control with `--unmetered-music`. Its directions can incur provider charges without a cumulative Hyphy Engine dollar cap, call cap, or pairing expiry. The provider's own limits still apply.

```sh
python scripts/mcp-client.py --session-file /path/to/session.json pair \
  --name "Trusted DJ agent" --output /private/path/agent.json --unmetered-music
```

Configure the agent with the resulting owner-only credential. Existing clients keep their current permissions. Local playback and receipts use the same authorization, request identity and per-direction execution controls as other pairings. Use the management command's `list` and `revoke` actions to review and remove trusted access.

# Mixing controller

The deterministic mixing worker uses native deck state, exact recording identity, and measured timing. Model proposals and catalog metadata inform planning, while the worker owns the actual handoff.

1. Verify the outgoing deck, a usable incoming cue, and the intended tempo and overlap.
2. Prepare the incoming deck while it is paused and confirm its recording.
3. Apply the selected crossfade and, where supported, bounded EQ and channel-level ramps.
4. Verify the handoff before releasing the outgoing deck. Restore only mixer values owned by the current transition.

Tempo, key, phrasing, and energy are different signals. An unavailable reading narrows what the engine can plan. A successful handoff establishes execution. Listen separately to judge the musical result.

See [VirtualDJ's native control reference](https://virtualdj.com/manuals/virtualdj/appendix/vdjscriptverbs.html).

## Preview the handoff

A cue preview starts with the selected incoming window. A two-track preview adds the outgoing window on the same clock so a DJ can hear kick alignment, low-end overlap, and vocal competition before the handoff. A local player can use a headphone cue or another isolated output for this preview. [VirtualDJ master and headphones](https://virtualdj.com/manuals/virtualdj/settings/audiosetup/masterheadphones.html)

Use any model feedback during preparation to choose between candidate windows, shorten the blend, or ask for another recording. Hyphy Engine still checks exact recording identity, observed deck phase, and incoming signal at execution. The deck clock controls when the handoff starts and when a loop releases.

## Change the cadence during a set

In a running timed phrase set, ask in Talk for the new order of entry intervals, such as “Make it a minute first, then thirty.” The worker completes the committed handoff first. It checks the following pair and its verified cue before applying the new order. The pending receipt names the first eligible queue index. The confirmed receipt gives the measured interval and handoff beat.

Local clients can send the authenticated `/api/set-session` action `cadence` with `requestId`, `intervalsSeconds`, and `expected` from the current `cadenceContext`. Choose one to eight whole-second intervals from 30 to 180. Read the matching `cadenceControl` receipt from set status. An HTTP `202` response means the worker is still checking the change.

## Run the benchmark

Run from the checkout with Hyphy Engine installed in a virtual environment.

```sh
.venv/bin/python scripts/benchmark-transitions.py /tmp/hyphy-engine-transition-trial
```

Choose a new output directory for each run. The benchmark replays Hyphy Engine mixer commands into simulated decks and renders original house and short-intro audio. The report includes the action trace, fixture cue timing, signal gaps, low-end continuity, and estimated alignment. The WAVs are matched by integrated RMS. The cue preview plays four labeled sections in order. It gives the outgoing reference, incoming cue, aligned overlap, and the same overlap with the incoming cue delayed by one-eighth beat.

Add `--level-staging` to also render a baseline and a prepared mix with the same master gain. The incoming source is 6.33 dB louder. The prepared render measures both decoded sources before the cue and lowers the incoming deck by up to 6 dB. The report gives the solo level step, overlap levels, quiet windows, and samples that reach the digital rail before WAV conversion. Both renders use the same simulated handoff.

Use the rendered files to compare how the techniques sound at similar levels. The simulated clock measures the timing logic with known source grids. A live rehearsal also needs native clock, routing, and listening checks. The benchmark uses original audio fixtures and does not route or analyze a live headphone feed.

## Try the incoming loop

Start an analyzed phrase set with `loopStrategy: "incoming"` in the set-session start request. Existing callers can continue to use `loopHandoffs: true` for the outgoing loop. An incoming loop needs a measured intro, a verified paused deck and a loop phase that can land at the chosen point. Hyphy Engine holds more of the outgoing mix during the loop and checks that the incoming bass can take over before completing the fade. The handoff report includes observed wraps, release and landing error when the loop completes.

For a controlled native rehearsal, start the music service with `HYPHY_ENGINE_MEASURED_TRANSITIONS=1 ./start-dj`. The bundled VirtualDJ adapter otherwise leaves the new source-meter-dependent path off. The rehearsal script accepts the same loop strategy.

```sh
.venv/bin/python scripts/verify-timed-set.py --start --prepare --loop-strategy incoming --seconds 120
```

The rehearsal uses the selected live queue. Start it with the intended recordings selected and both decks paused. See the [transition research guide](dj-technique-research.md) for examples and listening criteria.

## Measure the bass swap

An analyzed phrase mix can place the bass swap at a sustained incoming bass entrance when the outgoing bass can support the overlap. Hyphy Engine checks the exact pair, phase, and incoming signal before it fades or cuts the outgoing lows. The playback adapter must provide the source signal reading. An older analyzed plan or insufficient arrangement evidence uses the existing fixed EQ timing. Verify the source meter while the incoming deck is playing and the crossfader is still on the outgoing side. If the meter or beat phase cannot be confirmed, Hyphy Engine holds the measured move.

The [cue audition work item](https://github.com/robertschultz/hyphy-engine/issues/61) tracks connecting the preview to a model and verifying isolated audio routing.

## Measure a recorded handoff

Use the capture manifest and WAV from the same run as the verified handoff.
The command reads those files locally and reports PCM measurements for that clip.

```sh
.venv/bin/python scripts/measure-native-handoff.py /path/to/captured-handoff
```

The run directory supplies `owned-handoff-private.json`,
`owned-handoff-private.wav`, and `transition-evidence.jsonl`. The report checks the
WAV digest, exact recording identities, run, and handoff timestamps. It compares
matched solo regions using median 100 ms RMS, reports handoff and whole-clip digital rail samples and
quiet windows, and leaves the level step unknown if a solo is silent. The input
manifest can report packet discontinuities. The archived WAV alone leaves packet
continuity unverified. Reported poll lag does not narrow the legacy timing bound. Room sound and listening judgments are separate
measurements.

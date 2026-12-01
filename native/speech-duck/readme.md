# Live Talk master ducking

This optional VirtualDJ effect reduces program gain to 20% while DAWT reports audible Talk speech. It ramps over 80 ms on attack and 250 ms on release, with a 750 ms watchdog in the effect. The DJ mixer and deck faders retain normal control.

Build a local bundle with the official SDK headers.

```sh
python3 native/speech-duck/build.py --sdk /path/to/sdk --output /path/to/local/build
```

For hardware verification, add the bundle to VirtualDJ's sound effects and select and activate it in a known software Master slot. Set `HYPHY_ENGINE_VIRTUALDJ_TALK_DUCK_SLOT` to the same slot number (1–6). The Engine checks the slot name and active state when it dispatches a speech update.

Check the native speaker output, the browser route, a mid-speech route switch and recovery after closing the Talk tab. The WebGL receiver applies the route handoff fence before it grants browser audio.

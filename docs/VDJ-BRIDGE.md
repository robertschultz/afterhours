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

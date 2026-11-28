# Release checklist

- Validate an export of the current source in a fresh checkout.
- Review the diff and the files included in the distribution before tagging a release.
- Review the licenses and notices of optional dependencies and any new assets before distributing them. VirtualDJ SDK headers and prebuilt provider bundles are external to this source distribution.
- Keep credentials, local libraries, generated media, and runtime data out of the release.
- Report compatibility tests separately from physical playback, provider, and listening checks.

"""Build the local VirtualDJ master effect with the official SDK headers."""
import argparse
from pathlib import Path
import plistlib
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    sdk = args.sdk.expanduser().resolve()
    if not all((sdk / name).is_file() for name in ('VdjPlugin8.h', 'vdjDsp8.h')):
        parser.error('Pass the directory containing the official VirtualDJ SDK headers.')
    source = Path(__file__).with_name('HyphyEngineSpeechDuck.cpp')
    bundle = args.output / 'Hyphy Engine Speech Duck.bundle'
    executable = bundle / 'Contents/MacOS/HyphyEngineSpeechDuck'
    executable.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(['clang++', '-std=c++17', '-O2', '-bundle', '-framework', 'CoreFoundation',
                    '-I', str(sdk), str(source), '-o', str(executable)], check=True)
    (bundle / 'Contents/Info.plist').write_bytes(plistlib.dumps({
        'CFBundleExecutable': executable.name, 'CFBundleIdentifier': 'local.hyphy-engine.speech-duck',
        'CFBundleName': 'Hyphy Engine Speech Duck', 'CFBundlePackageType': 'BNDL',
        'CFBundleVersion': '1', 'CFBundleShortVersionString': '0.1.0',
    }))
    subprocess.run(['codesign', '--force', '--sign', '-', str(bundle)], check=True)
    print(bundle)


if __name__ == '__main__':
    main()

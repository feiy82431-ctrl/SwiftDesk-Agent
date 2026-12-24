"""Install a known, locally supplied Windows HCU build. Never download or execute it."""
from pathlib import Path
from hashlib import sha256
import argparse

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "bin/hcu"
EXPECTED = {
    "computer-use.exe": "cef7542d4e630ed783a5cfa56dfe0135a39de3fd888bbbcc85d36fe22a8e3441",
    "computer-use-windows-provider.exe": "83ed8e0ac259f859b759303953f5e2cb8d44a8b1e7dee735452891782f7b8fc9",
    "computer-use-input-ack.dll": "db60f08d4867e113339373be6ea222a68823d7ad75cc5541cfd17a2a5fa75ac3",
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path, help="Directory containing the three Windows HCU files")
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    if not source.is_dir() or DEST.resolve() != DEST:
        raise SystemExit("Expected a directory and an unlinked project bin/hcu folder.")
    items = {}
    for name, expected in EXPECTED.items():
        data = (source / name).read_bytes()
        if sha256(data).hexdigest() != expected:
            raise SystemExit(f"Unexpected build of {name}. Review its provenance and compatibility.")
        items[name] = data
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        if (source / name).is_file():
            items[name] = (source / name).read_bytes()
    for name, data in items.items():
        dest = DEST / name
        if dest.resolve() != dest or (dest.exists() and dest.read_bytes() != data):
            raise SystemExit(f"Refusing to replace {name}.")
    DEST.mkdir(parents=True, exist_ok=True)
    for name, data in items.items():
        dest = DEST / name
        if not dest.exists():
            with dest.open("xb") as file:
                file.write(data)
    print("Windows HCU matches the tested build.")


if __name__ == "__main__":
    main()

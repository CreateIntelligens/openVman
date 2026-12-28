"""python -m pipeline fetch | python -m pipeline make PHOTO OUT_DIR"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

from . import files


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pipeline", description="One front photo -> gnm_face.vman.gz")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("fetch", help="download the models once (3.6 GB)")
    make = commands.add_parser("make", help="make a character; needs no network")
    make.add_argument("photo", type=Path)
    make.add_argument("out", type=Path, help="folder for gnm_face.vman.gz")
    args = parser.parse_args(argv)
    if args.command == "fetch":
        for name, item in files.FILES.items():
            print(item.path, "downloaded" if files.fetch(name) else "is there", flush=True)
        return 0
    from .build import FILENAME, make as make_character
    from .photo import UnsuitablePhoto

    try:
        data = make_character(args.photo, lambda step, seconds: print(f"{step}: {seconds:.0f} s", flush=True))
    except UnsuitablePhoto as problem:
        print(f"unsuitable: {problem}", flush=True)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    # A half-written file must never be found under the name the site reads.
    with tempfile.NamedTemporaryFile(dir=args.out, prefix=".gnm.", delete=False) as part:
        part.write(data)
    Path(part.name).chmod(0o644)
    Path(part.name).replace(args.out / FILENAME)
    print(f"{args.out / FILENAME}: {len(data) / 1e6:.2f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

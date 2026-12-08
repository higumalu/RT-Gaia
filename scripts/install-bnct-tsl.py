#!/usr/bin/env python3
"""安裝 BNCT 病人計算用的熱散射資料（ENDF/B-VIII.0 的 S(α,β)，Geant4 格式）：從 CERN 的 Geant4 資料站下載
`ThermalScattering_XS_JEFF33_TSL_ENDFB80_HighPrecision`，只解出水的 H（BNCT 的假體只用到它），放到
`RTGAIA_DATA_DIR/bnct-tsl/`（或 `--dest`）。引擎找得到就自動用（`rtgaia_dosecalc.bnct.g4run.tsl_dir`）。

    uv run python scripts/install-bnct-tsl.py [--dest DIR] [--archive 已下載的.tar.gz]
"""

from __future__ import annotations

import argparse
import os
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

NAME = "ThermalScattering_XS_JEFF33_TSL_ENDFB80_HighPrecision"
VERSION = "1.0"
URL = f"https://geant4-data.web.cern.ch/datasets/Thermal/{NAME}.{VERSION}.tar.gz"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    data_dir = os.environ.get("RTGAIA_DATA_DIR", "").strip()
    ap.add_argument("--dest", default=str(Path(data_dir) / "bnct-tsl") if data_dir else None,
                    help="Destination directory (default: $RTGAIA_DATA_DIR/bnct-tsl)")
    ap.add_argument("--archive", default=None, help="Use an already downloaded archive instead of downloading")
    args = ap.parse_args()
    if not args.dest:
        print("Set RTGAIA_DATA_DIR or pass --dest", file=sys.stderr)
        return 2
    dest = Path(args.dest).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(args.archive) if args.archive else Path(tmp) / f"{NAME}.tar.gz"
        if not args.archive:
            print(f"downloading {URL}", file=sys.stderr)
            urllib.request.urlretrieve(URL, archive)  # noqa: S310 - fixed https URL
        with tarfile.open(archive) as tar:
            members = [m for m in tar.getmembers() if "h_water" in Path(m.name).name and m.isfile()]
            if not members:
                print("The archive has no h_water files", file=sys.stderr)
                return 1
            for m in members:
                parts = Path(m.name).parts
                if ".." in parts or Path(m.name).is_absolute():
                    print(f"unsafe path in archive: {m.name}", file=sys.stderr)
                    return 1
                rel = Path(*parts[parts.index(NAME) + 1:]) if NAME in parts else Path(*parts[1:])
                out = dest / NAME / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(m)
                assert src is not None
                out.write_bytes(src.read())
    probe = dest / NAME / "Inelastic" / "CrossSection" / "h_water.z"
    if not probe.is_file():
        print(f"installed, but {probe} is missing: check the archive layout", file=sys.stderr)
        return 1
    print(str(dest / NAME))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

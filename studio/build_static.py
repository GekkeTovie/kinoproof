#!/usr/bin/env python3
"""Build the read-only gallery data for static hosting (Vercel).

Writes web/data/runs/index.json and web/data/runs/<token>.json from the example
folders in examples/. Media stays in GitHub and is loaded from raw URLs, so no
large video is duplicated. Run this after changing the examples or the replay
builder, then commit the files in web/data/runs/.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from examples import build_static_runs  # noqa: E402

DEFAULT_MEDIA = "https://raw.githubusercontent.com/GekkeTovie/kinoproof/main/examples/{id}/"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo-root", default=str(ROOT))
    ap.add_argument("--out", default=str(ROOT / "web" / "data" / "runs"))
    ap.add_argument("--media-base", default=DEFAULT_MEDIA)
    args = ap.parse_args()
    rows = build_static_runs(Path(args.repo_root), Path(args.out), args.media_base)
    for row in rows:
        print(f"{row['id']}: /v/{row['token']} ({row['outcome']}, {row['duration_s']} s, ${row['cost_usd']})")


if __name__ == "__main__":
    main()

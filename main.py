"""Sandbox entrypoint for predicted-crypto-week-02 (Python 3.13, stdlib only).

Copies PREDICTED.json from the repository root (/bot) to
/output/PREDICTED.json. Live trading runs on the entrant's own
infrastructure via bot.py; this sandbox runs with no network and
env_secrets: false, and nothing else it writes is scored.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

# The bind_file gate accepts at most 16,384 bytes of valid JSON.
MAX_BIND_BYTES = 16384


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    try:
        raw = src.read_bytes()
        if len(raw) > MAX_BIND_BYTES:
            print(f"PREDICTED.json is {len(raw)} bytes, over the "
                  f"{MAX_BIND_BYTES}-byte bind limit", file=sys.stderr)
            return 1
        doc = json.loads(raw.decode("utf-8"))
        if not (isinstance(doc, dict) and doc.get("handle")
                and isinstance(doc.get("order"), dict)
                and isinstance(doc.get("receipt"), dict)):
            print("PREDICTED.json lacks handle/order/receipt",
                  file=sys.stderr)
            return 1
        shutil.copyfile(src, dst)
    except OSError as exc:
        print(f"PREDICTED.json could not be copied from {bot_dir}: {exc}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

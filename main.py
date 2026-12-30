from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    source = bot_dir / "PREDICTED.json"
    destination = output_dir / "PREDICTED.json"

    output_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    print(hashlib.sha256(destination.read_bytes()).hexdigest())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

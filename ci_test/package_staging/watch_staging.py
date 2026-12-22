"""Run as the attacker in the disposable concurrent regression test."""

import json
import os
from pathlib import Path
import sys
import time


trace = Path(sys.argv[1])
source = Path(sys.argv[2])
output = Path(sys.argv[3])
package_name = sys.argv[4]
output.write_text("ready")
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    if (trace / "download_complete").exists():
        for directory in Path("/tmp/uams").glob("package-*"):
            attempt = {"time": time.monotonic_ns()}
            try:
                os.replace(source, directory / package_name)
                attempt["replaced"] = True
            except OSError as error:
                attempt["errno"] = error.errno
            output.write_text(json.dumps(attempt))
            sys.exit(0)
    time.sleep(0.001)
sys.exit("No package staging directory observed after download")

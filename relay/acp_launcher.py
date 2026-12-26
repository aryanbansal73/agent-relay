"""Start `relay` from any folder without importing anything from that folder. See relay.acp.connect."""
import runpy
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    runpy.run_module("relay", run_name="__main__", alter_sys=True)

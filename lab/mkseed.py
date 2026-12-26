"""mkseed.py <tree> <seed dir>: one small real history from the offline Echo model; the copy source for mkheavy.py"""
import sys
from pathlib import Path
tree = Path(sys.argv[1]).resolve(); origin = Path(sys.argv[2])
sys.path.insert(0, str(tree))
from scripts.history_gate.gateway import isolate
from scripts.history_gate.seed import seed
isolate(tree, origin)
seed(origin)
print("seed ready", origin)

"""Project the classic renderer's status labels into the frontend at build time."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent / 'bin'))
from ltc_board import STATUS_LABELS

(ROOT / 'src/status.json').write_text(json.dumps(STATUS_LABELS, indent=2) + '\n')

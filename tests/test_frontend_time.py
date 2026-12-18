"""Relative times use the server clock (users' PC clocks drift) and past points never read "…后"."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "src/firstsignal/web/static/js"


def test_api_client_calibrates_from_date_header():
    src = (JS / "api.js").read_text()
    assert 'noteServerDate(res.headers.get("Date"))' in src


def test_no_client_clock_in_relative_time_views():
    # Elapsed timers (chat) may use Date.now(); anything compared with server timestamps must use now().
    for p in [JS / "hero.js", JS / "views/detail.js"]:
        assert "Date.now()" not in p.read_text(), p


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed (CI runs it in node:22-alpine)")
def test_reltime_node():
    r = subprocess.run(["node", "--test", str(ROOT / "tests/js/reltime.test.mjs")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr

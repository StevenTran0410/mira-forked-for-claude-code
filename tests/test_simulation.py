"""The whole product against a fake GitHub and a fake ``claude``; takes minutes.

Run with ``pytest -m simulation -s``, or ``python scripts/simulate.py``.
"""

from __future__ import annotations

import pytest
from scripts import simulate


@pytest.mark.simulation
def test_simulated_end_to_end_run(tmp_path):
    protocol = simulate.run(tmp_path)

    assert "All facts hold" in protocol[-1]

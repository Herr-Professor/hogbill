from __future__ import annotations

import pytest

from scripts.chaos import SCENARIOS, run_scenario


@pytest.mark.parametrize("scenario_name", sorted(SCENARIOS))
def test_chaos_scenario(scenario_name, db_session):
    result = run_scenario(scenario_name, org_count=5, reset=True)
    assert result["orgs_affected"] >= 1

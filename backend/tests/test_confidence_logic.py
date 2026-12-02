"""Pure decision-logic tests for ConfidenceService.

No DB, no network: ``ConfidenceService(None)`` only stores the session and
nothing here touches ``self.db``. Guards the weights and band thresholds the
dashboard would otherwise only show as a drifting number.
"""

from app.services.confidence_service import (
    _W_BLOCKERS,
    _W_SCOPE,
    _W_UNTESTED,
    _W_VELOCITY,
    ConfidenceService,
)

svc = ConfidenceService(None)
KEYS = ("scope_remaining", "velocity_vs_plan", "open_blockers", "untested_surface")


def factors(value):
    return {k: value for k in KEYS}


def test_weights_sum_to_one_so_uniform_inputs_pass_through():
    assert (_W_SCOPE, _W_VELOCITY, _W_BLOCKERS, _W_UNTESTED) == (0.35, 0.30, 0.20, 0.15)
    assert sum((_W_SCOPE, _W_VELOCITY, _W_BLOCKERS, _W_UNTESTED)) == 1.0
    assert svc.compute_confidence_value(factors(50)) == 50.0


def test_confidence_value_extremes_and_one_decimal():
    assert svc.compute_confidence_value(factors(100)) == 100.0
    assert svc.compute_confidence_value(factors(0)) == 0.0
    value = svc.compute_confidence_value(dict(zip(KEYS, (100, 80, 60, 40))))
    assert value == 77.0 and round(value, 1) == value


def test_value_to_band_thresholds():
    assert svc.value_to_band(None) == "No data"
    assert svc.value_to_band(75) == "On track"
    assert svc.value_to_band(75, schedule_ahead=True) == "Ahead"
    assert svc.value_to_band(74.9) == "At risk"
    assert svc.value_to_band(60) == "At risk"
    assert svc.value_to_band(59.9) == "Behind"


def test_worst_band_rollup():
    assert svc._worst_band(["On track", "Behind", "No data"]) == "Behind"
    assert svc._worst_band(["Ahead"]) == "Ahead"
    assert svc._worst_band([]) == "No data"
    assert svc._worst_band(["No data"]) == "No data"

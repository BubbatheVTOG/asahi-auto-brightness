#!/usr/bin/env python3
"""Deterministic tests for the pure control core of auto-brightness.

Run directly (no framework required):
  python3 tests/test_auto_brightness.py
Also works under pytest.
"""

import importlib.machinery
import importlib.util
import os

_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       os.pardir, "auto-brightness")
_loader = importlib.machinery.SourceFileLoader("auto_brightness", _SCRIPT)
_spec = importlib.util.spec_from_file_location("auto_brightness", _SCRIPT,
                                               loader=_loader)
ab = importlib.util.module_from_spec(_spec)
_loader.exec_module(ab)

CFG = ab.Config()
NORM = ab.NORM_MAX


def test_curve_endpoints():
    assert ab.lux_to_brightness(0) == 200          # 0 lux -> 2% floor
    assert ab.lux_to_brightness(1000) == NORM      # >=1000 lux -> full
    assert ab.lux_to_brightness(99999) == NORM     # clamps above the curve

def test_curve_is_monotonic():
    samples = range(0, 1500, 7)
    values = [ab.lux_to_brightness(x) for x in samples]
    assert all(b <= a for a, b in zip(values[1:], values))

def test_curve_knots_and_midpoint():
    for lux, pct in ab.LUX_CURVE:
        assert ab.lux_to_brightness(lux) == int(round(pct / 100.0 * NORM))
    assert ab.lux_to_brightness(450) == int(round(82.0 / 100.0 * NORM))

def test_ema_initializes_to_first_sample():
    assert ab.ema(None, 450, 0.35) == 450.0
    assert ab.ema(400, 500, 0.35) == 435.0

def test_step_toward_in_deadband_does_not_move():
    assert ab.step_toward(5000, 5005, CFG) == 5000

def test_step_toward_clamps_large_errors():
    assert ab.step_toward(0, NORM, CFG) == CFG.max_step
    assert ab.step_toward(NORM, 0, CFG) == NORM - CFG.max_step

def test_step_toward_respects_floor():
    assert ab.step_toward(CFG.floor, 0, CFG) == CFG.floor

def test_step_toward_converges_without_overshoot():
    current, target = 200, 9000
    for _ in range(500):
        current = ab.step_toward(current, target, CFG)
        assert CFG.floor <= current <= target  # never overshoots upward target
    assert abs(current - target) <= CFG.deadband  # parks inside the deadband

def test_override_changed_enough():
    assert not ab.override_changed_enough(100, 100, CFG)
    assert not ab.override_changed_enough(103, 100, CFG)   # below min lux
    assert ab.override_changed_enough(200, 100, CFG)       # +100% >= 75%
    assert not ab.override_changed_enough(170, 100, CFG)   # +70% < 75%
    assert ab.override_changed_enough(5, 0, CFG)           # from zero, any min delta

def test_config_from_env_defaults():
    config = ab.Config.from_env()
    assert config.poll == 0.1 and config.gain == 0.35 and config.ema == 0.35
    assert config.debug is False


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for test in _TESTS:
        test()
        print(f"ok {test.__name__}")
    print(f"{len(_TESTS)} passed")

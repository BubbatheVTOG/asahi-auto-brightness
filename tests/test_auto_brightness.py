#!/usr/bin/env python3
"""Deterministic tests for the pure control core of auto-brightness.

Covers:
  - the piecewise lux->brightness curve (endpoints, monotonicity, knots)
  - EWMA smoothing
  - the proportional step_toward controller
  - monotone interpolation, recency conflicts, and storage of learned points
  - abrupt-sensor settling and raw-step limits independent of manual detection
  - 0 lux as a valid dark reading (mapped to the floor, not rejected),
    including tracking at 0 lux with a preference
  - startup starts from the current backlight and fades to the default target
  - quantization-aware manual detection: a single raw step is not flagged
    as user input (no false detection from our own writes), a multi-raw-step
    change is; manual input during a ramp is recorded
  - persistence- and grace-aware manual detection: a divergence must persist
    for manual_divergence_ticks consecutive ticks (outside the post-write
    settle grace) before being accepted; a transient divergence that resets
    before the third tick is dropped; same-raw writes skip IO without
    re-arming grace; ramp writes are deferred during grace/pending divergence
    so a real manual input is not clobbered; manual is only accepted on a
    usable sensor read
  - failed writes do not advance the controller's notion of current
    brightness and do not update last_raw

Run directly (no framework required):
  python3 tests/test_auto_brightness.py
Also works under pytest.
"""

import importlib.machinery
import importlib.util
import json
import os
import tempfile
from pathlib import Path

_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       os.pardir, "auto-brightness")
_loader = importlib.machinery.SourceFileLoader("auto_brightness", _SCRIPT)
_spec = importlib.util.spec_from_file_location("auto_brightness", _SCRIPT,
                                               loader=_loader)
assert _spec is not None
ab = importlib.util.module_from_spec(_spec)
_loader.exec_module(ab)

CFG = ab.Config()
NORM = ab.NORM_MAX


def clamp(value, lo, hi):
    return max(lo, min(hi, value))


# ---------------------------------------------------------------------------
# Curve, EWMA, proportional step
# ---------------------------------------------------------------------------

def test_curve_endpoints():
    assert ab.lux_to_brightness(0) == 200          # 0 lux -> 2% floor
    assert ab.lux_to_brightness(1000) == NORM      # >=1000 lux -> full
    assert ab.lux_to_brightness(99999) == NORM    # clamps above the curve

def test_curve_zero_lux_is_valid_dark_reading():
    # 0 lux is not rejected: the curve maps it to the floor, never to black.
    assert ab.lux_to_brightness(0) == CFG.floor
    assert ab.lux_to_brightness(0) > 0

def test_curve_is_monotonic():
    samples = range(0, 1500, 7)
    values = [ab.lux_to_brightness(x) for x in samples]
    assert all(b >= a for a, b in zip(values, values[1:]))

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
    # Near mode (|error| <= bulk_threshold): rounded proportional step. At
    # the default gain (0.35) and threshold (1500) the step stays well below
    # max_step (round(1500*0.35)=525), so max_step is a safety clamp, not the
    # binding constraint at defaults.
    assert ab.step_toward(0, CFG.bulk_threshold, CFG) == round(CFG.bulk_threshold * CFG.gain)
    # Bulk mode (|error| > bulk_threshold): the step is min(bulk_step,|error|),
    # capped at bulk_step for very large errors.
    assert ab.step_toward(0, NORM, CFG) == CFG.bulk_step
    assert ab.step_toward(NORM, 0, CFG) == NORM - CFG.bulk_step

def test_step_toward_respects_floor():
    assert ab.step_toward(CFG.floor, 0, CFG) == CFG.floor

def test_step_toward_converges_without_overshoot():
    current, target = 200, 9000
    for _ in range(500):
        current = ab.step_toward(current, target, CFG)
        assert CFG.floor <= current <= target  # never overshoots upward target
    assert abs(current - target) <= CFG.deadband  # parks inside the deadband


# ---------------------------------------------------------------------------
# Two-mode controller (bulk / near)
# ---------------------------------------------------------------------------

def test_bulk_mode_caps_step_at_bulk_step():
    # |error| > bulk_threshold uses signed min(bulk_step, |error|); for a very
    # large error the step is exactly bulk_step.
    assert ab.step_toward(0, NORM, CFG) - 0 == CFG.bulk_step
    assert ab.step_toward(NORM, 0, CFG) == NORM - CFG.bulk_step
    # An error just above the threshold but below bulk_step snaps the whole
    # remaining error in one tick (min(bulk_step, |error|) == |error|).
    err = CFG.bulk_threshold + 1
    low, high = CFG.floor, CFG.floor + err
    assert ab.step_toward(low, high, CFG) == high
    assert ab.step_toward(high, low, CFG) == low

def test_near_mode_matches_proportional():
    # |error| <= bulk_threshold uses the existing rounded proportional step
    # clamped to max_step — equivalence to the old single-mode controller.
    for err in (11, 50, 200, 1000, CFG.bulk_threshold):
        cur, tgt = 4000, 4000 + err
        expected_step = clamp(round(err * CFG.gain), -CFG.max_step, CFG.max_step)
        assert ab.step_toward(cur, tgt, CFG) == clamp(cur + expected_step,
                                                      CFG.floor, NORM)
        # and the other direction
        cur, tgt = 4000 + err, 4000
        assert ab.step_toward(cur, tgt, CFG) == clamp(cur - expected_step,
                                                      CFG.floor, NORM)

def test_step_magnitude_monotone_across_boundary():
    # The step magnitude is non-decreasing as |error| grows across the
    # near/bulk boundary (no dip at the threshold).
    base = CFG.floor
    prev_step = 0
    for err in range(NORM - base + 1):
        step_up = ab.step_toward(base, base + err, CFG) - base
        assert step_up >= prev_step, (err, prev_step, step_up)
        prev_step = step_up

def test_no_overshoot_exhaustive_default_range():
    # Exercise every in-range error magnitude in both directions.
    low, high = CFG.floor, NORM
    for err in range(high - low + 1):
        up = ab.step_toward(low, low + err, CFG)
        down = ab.step_toward(high, high - err, CFG)
        if err <= CFG.deadband:
            assert up == low and down == high
        else:
            assert low < up <= low + err, (err, up)
            assert high - err <= down < high, (err, down)

def test_tuned_near_gain_cannot_cross_target():
    cfg = ab.replace(CFG, gain=2.0)
    assert ab.step_toward(5000, 5050, cfg) == 5050
    assert ab.step_toward(5000, 4950, cfg) == 4950

def test_full_scale_settle_within_eight_ticks():
    # Pure control (step_toward only) settles a full-scale swing in <= 8 ticks;
    # the default config lands in 5.
    up_ticks = 0
    cur = CFG.floor
    while abs(cur - NORM) > CFG.deadband:
        cur = ab.step_toward(cur, NORM, CFG)
        up_ticks += 1
        assert up_ticks <= 8
    assert up_ticks == 5                                  # default lands in 5
    down_ticks = 0
    cur = NORM
    while abs(cur - CFG.floor) > CFG.deadband:
        cur = ab.step_toward(cur, CFG.floor, CFG)
        down_ticks += 1
        assert down_ticks <= 8
    assert down_ticks == 5

def test_env_overrides_bulk_step_and_threshold():
    # AB_BULK_STEP / AB_BULK_THRESHOLD override the defaults and are parsed
    # safely (invalid values fall back to the default with a warning).
    import os as _os
    saved = {}
    for k in ("AB_BULK_STEP", "AB_BULK_THRESHOLD"):
        if k in _os.environ:
            saved[k] = _os.environ[k]
    try:
        _os.environ["AB_BULK_STEP"] = "500"
        _os.environ["AB_BULK_THRESHOLD"] = "100"
        cfg = ab.Config.from_env()
        assert cfg.bulk_step == 500
        assert cfg.bulk_threshold == 100
        # With these overrides, an error of 500 (>100) steps exactly 500.
        assert ab.step_toward(0, 500, cfg) == 500
        # An error of 50 (<=100) uses near-mode proportional.
        assert ab.step_toward(4000, 4050, cfg) == 4000 + clamp(round(50 * cfg.gain),
                                                               -cfg.max_step, cfg.max_step)
        # Invalid (non-integer) and negative values fall back to defaults.
        _os.environ["AB_BULK_STEP"] = "notanint"
        _os.environ["AB_BULK_THRESHOLD"] = "-5"
        cfg2 = ab.Config.from_env()
        assert cfg2.bulk_step == ab.Config.bulk_step
        assert cfg2.bulk_threshold == ab.Config.bulk_threshold
        # Missing env uses defaults.
        del _os.environ["AB_BULK_STEP"]
        del _os.environ["AB_BULK_THRESHOLD"]
        cfg3 = ab.Config.from_env()
        assert cfg3.bulk_step == ab.Config.bulk_step
        assert cfg3.bulk_threshold == ab.Config.bulk_threshold
    finally:
        for k in ("AB_BULK_STEP", "AB_BULK_THRESHOLD"):
            if k in _os.environ:
                del _os.environ[k]
        for k, v in saved.items():
            _os.environ[k] = v

def test_bulk_disabled_falls_back_to_near():
    # bulk_step <= 0 disables bulk mode entirely (falls back to near-mode
    # proportional for all errors), so the controller behaves like the old
    # single-mode proportional loop.
    cfg = ab.replace(CFG, bulk_step=0)
    assert ab.step_toward(0, NORM, cfg) == clamp(round(NORM * cfg.gain),
                                                 -cfg.max_step, cfg.max_step)
    assert ab.step_toward(NORM, 0, cfg) == NORM - clamp(round(NORM * cfg.gain),
                                                       -cfg.max_step, cfg.max_step)

def test_convergence_tracks_curve_end_to_end():
    # End-to-end (step_once with fake hardware): a full-scale swing settles,
    # with intentional extra latency from the raw-step limit and sensor gate.
    bl = FakeBacklight(max_raw=509, initial_raw=10)   # ~197 norm ~ floor
    sensor = FakeSensor(lux=0)                        # curve floor
    hw = FakeHardware(bl, sensor)
    state = ab.ControlState(current=bl.get(), pref_offset=0, anchored=False,
                            lux_s=None, last_raw=None)
    state = _anchor(state, hw, CFG)
    sensor.lux = 1000
    target = clamp(NORM + state.pref_offset, CFG.floor, NORM)
    for _ in range(70):
        state, _ = ab.step_once(state, hw, CFG)
    assert abs(state.current - target) <= CFG.deadband
    assert abs(bl.brightness - bl.raw_for(target, CFG)) <= 1


# ---------------------------------------------------------------------------
# Learned brightness points and monotone interpolation
# ---------------------------------------------------------------------------

def test_manual_adjustment_records_preference():
    state = ab.ControlState(current=2000, pref_offset=0, anchored=True,
                            lux_s=100.0, last_raw=102)
    state, write = ab.tick(state, raw_lux=100, actual=6000, manual=6000, config=CFG)
    assert write is None and state.current == 6000
    assert state.preferences == ((100, 6000),)
    assert state.pref_offset == 0


def test_similar_lux_merges_at_the_new_observation():
    points = ((500, 5100), (0, 700))
    assert ab.learn_preference(points, 600, 5600, CFG) == ((0, 700), (600, 5600))
    assert ab.learn_preference(points, 601, 5600, CFG) == (*points, (601, 5600))
    # Darkness is its own lesson: neither 0 nor 1 lux overwrites the other.
    assert ab.learn_preference(points, 1, 800, CFG) == (*points, (1, 800))
    assert ab.learn_preference(((1, 800),), 0, 400, CFG) == ((1, 800), (0, 400))
    assert ab.learn_preference(((0, 700),), 0, 400, CFG) == ((0, 400),)
    # Both observations qualify around 595 lux; replace only the nearest.
    points = ((680, 6000), (500, 4000))
    assert ab.learn_preference(points, 595, 5000, CFG) == ((500, 4000), (595, 5000))


def test_distinct_points_blend_without_flat_bands():
    points = ab.learn_preference(((0, 1500), (500, 5100)), 610, 6500, CFG)
    state = ab.ControlState(1500, 0, True, 0, 76, preferences=points)
    targets = [ab.brightness_target(lux, state, CFG) for lux in range(1001)]
    assert targets[0] == 1500 < targets[1]
    assert targets[499] < targets[500] == 5100 < targets[501]
    assert targets[609] < targets[610] == 6500 < targets[611]
    assert 5100 < targets[555] < 6500
    assert all(0 <= b - a < 100 for a, b in zip(targets, targets[1:]))


def test_conflicting_teachings_favor_latest_without_rewriting_old_points():
    initial = ((10, 1000), (600, 6500), (100, 3500))
    points = ab.learn_preference(initial, 350, 2500, CFG)
    state = ab.ControlState(2500, 0, True, 350, 127, preferences=points)
    assert state.preferences == (*initial, (350, 2500))
    assert [ab.brightness_target(lux, state, CFG) for lux in (10, 100, 350, 600)] == [
        1000, 2500, 2500, 6500,
    ]
    targets = [ab.brightness_target(lux / 4, state, CFG) for lux in range(4001)]
    assert all(b >= a for a, b in zip(targets, targets[1:]))
    # Re-teaching the middle setting un-flattens the fit; the other records
    # still hold their original values rather than the effective clamps.
    state = ab.replace(state, preferences=ab.learn_preference(points, 350, 4500, CFG))
    assert [ab.brightness_target(lux, state, CFG) for lux in (10, 100, 350, 600)] == [
        1000, 3500, 4500, 6500,
    ]


def test_learned_endpoints_are_monotone_and_high_is_not_forced_to_full():
    points = ((700, 5100), (2, 800))
    state = ab.ControlState(800, 3000, True, 2, 41, preferences=points)
    targets = [ab.brightness_target(lux, state, CFG) for lux in range(1501)]
    assert targets[0] == CFG.floor < targets[2] == 800
    assert 5100 == targets[700] < targets[1000] == targets[1500] < 6000
    assert all(b >= a for a, b in zip(targets, targets[1:]))
    points = ab.learn_preference(points, 1700, 5700, CFG)
    state = ab.replace(state, preferences=points)
    assert points[-1] == (1700, 5700)
    assert 5100 < ab.brightness_target(1000, state, CFG) < 5700
    assert ab.brightness_target(2000, state, CFG) == 5700


def test_learned_brightness_respects_floor_and_maximum():
    preferences = ab.learn_preference((), 5, 0, CFG)
    preferences = ab.learn_preference(preferences, 700, NORM + 1, CFG)
    assert preferences == ((5, CFG.floor), (700, NORM))


# ---------------------------------------------------------------------------
# 0 lux as a valid dark reading (including during tracking)
# ---------------------------------------------------------------------------

def test_zero_lux_tracking_targets_floor():
    state = ab.ControlState(current=4000, pref_offset=0, anchored=True,
                            lux_s=100.0, last_raw=204)
    for _ in range(5):
        state, write = ab.tick(state, raw_lux=0, actual=state.current,
                               manual=None, config=CFG)
        assert write is None
    state, write = ab.tick(state, raw_lux=0, actual=state.current,
                           manual=None, config=CFG)
    assert write is not None
    assert write < 4000                        # ramping down toward the floor
    # Converge to the floor.
    for _ in range(200):
        state, write = ab.tick(state, raw_lux=0, actual=state.current,
                               manual=None, config=CFG)
        if write is None:
            break
    assert state.current <= CFG.floor + CFG.deadband

def test_zero_lux_with_preference_keeps_relative_preference():
    # User prefers +500 over the curve. At 0 lux curve == floor (200);
    # auto target = clamp(200 + 500, floor, NORM) = 700.
    state = ab.ControlState(current=1000, pref_offset=500, anchored=True,
                            lux_s=0.0, last_raw=51)
    state, write = ab.tick(state, raw_lux=0, actual=state.current,
                           manual=None, config=CFG)
    assert write is not None and write < 1000
    for _ in range(200):
        state, write = ab.tick(state, raw_lux=0, actual=state.current,
                               manual=None, config=CFG)
        if write is None:
            break
    assert abs(state.current - 700) <= CFG.deadband

def test_zero_lux_then_lit_resumes_tracking():
    # 0 lux brings us to the floor; lighting the room resumes upward tracking
    # relative to the (still zero) preference.
    state = ab.ControlState(current=CFG.floor, pref_offset=0, anchored=True,
                            lux_s=0.0, last_raw=10)
    write = None
    for _ in range(3):
        state, write = ab.tick(state, raw_lux=200, actual=state.current,
                               manual=None, config=CFG)
    assert write is not None and write > CFG.floor


# ---------------------------------------------------------------------------
# Startup anchoring: restart does not immediately change user brightness
# ---------------------------------------------------------------------------

def test_startup_fades_to_unshifted_default_curve():
    # A fresh profile leaves the first tick untouched, then approaches the
    # actual default rather than shifting it to the boot brightness.
    current = 5000
    state = ab.ControlState(current=current, pref_offset=0, anchored=False,
                            lux_s=None, last_raw=255)
    state, write = ab.tick(state, raw_lux=0, actual=current,
                           manual=None, config=CFG)
    assert write is None and state.current == current
    assert state.pref_offset == 0
    for _ in range(100):
        state, _ = ab.tick(state, raw_lux=0, actual=state.current,
                           manual=None, config=CFG)
    assert abs(state.current - CFG.floor) <= CFG.deadband

def test_startup_anchor_then_ambient_change_updates_brightness():
    # After anchoring at a low-lux user brightness, raising ambient light
    # must move brightness up along the curve (relative to the anchored pref).
    state = ab.ControlState(current=1670, pref_offset=0, anchored=False,
                            lux_s=None, last_raw=85)
    state, _ = ab.tick(state, raw_lux=2, actual=1670,
                       manual=None, config=CFG)   # anchor
    pref = state.pref_offset
    assert state.anchored
    # Room brightens to 200 lux (curve 6000). Wait for the abrupt rise to settle.
    write = None
    for _ in range(3):
        state, write = ab.tick(state, raw_lux=200, actual=state.current,
                               manual=None, config=CFG)
    assert write is not None and write > 1670
    target = clamp(6000 + pref, CFG.floor, NORM)
    for _ in range(200):
        state, write = ab.tick(state, raw_lux=200, actual=state.current,
                               manual=None, config=CFG)
        if write is None:
            break
    assert abs(state.current - target) <= CFG.deadband
    assert state.current > 1670                 # ambient change updated it


# ---------------------------------------------------------------------------
# Quantization-aware manual detection (runner-based, exercises step_once)
# ---------------------------------------------------------------------------

class FakeBacklight:
    """In-memory backlight sysfs stand-in with controllable write success."""
    def __init__(self, max_raw=509, initial_raw=85):
        self.max_raw = max_raw
        self.brightness = initial_raw
        self.writes = 0
        self.fail_writes = False

    def get(self):
        return round(self.brightness * NORM / self.max_raw)

    def get_raw(self):
        return self.brightness

    def raw_for(self, value, config):
        norm = ab.clamp(int(value), config.floor, NORM)
        raw = round(norm * self.max_raw / NORM)
        if norm > 0:
            raw = max(1, raw)
        return ab.clamp(raw, 0, self.max_raw)

    def set_raw(self, raw):
        if self.fail_writes:
            return None
        self.brightness = raw
        self.writes += 1
        return raw

class FakeSensor:
    def __init__(self, lux=100):
        self.lux = lux
        self.fail_reads = False

    def read_lux(self):
        return None if self.fail_reads else self.lux

class FakeHardware:
    def __init__(self, bl, sensor):
        self._bl = bl
        self._sensor = sensor
        self.device_name = "fake-bl"
        self.sensor_name = "fake"
        self.max_raw = bl.max_raw

    def read_lux(self):
        return self._sensor.read_lux()

    def get(self):
        return self._bl.get()

    def get_raw(self):
        return self._bl.get_raw()

    def raw_for(self, value, config):
        return self._bl.raw_for(value, config)

    def set_raw(self, raw):
        return self._bl.set_raw(raw)

def _anchor(state, hw, cfg, ticks=3):
    for _ in range(ticks):
        state, _ = ab.step_once(state, hw, cfg)
    assert state.anchored
    return state

def test_short_flashlight_or_shadow_causes_no_dip_or_rebound():
    bl = FakeBacklight(initial_raw=140)
    sensor = FakeSensor(lux=100)
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=100)
    # Two bright samples span 100ms; five dark samples span 400ms. Neither
    # interval is long enough to move the display, even after returning.
    for lux in [1500] * 2 + [100] * 6 + [2] * 5 + [100] * 10:
        sensor.lux = lux
        state, write = ab.step_once(state, hw, CFG)
        assert write is None and bl.brightness == 140
    assert bl.writes == 0 and state.candidate_lux is None


def test_sustained_jump_skips_intermediate_targets_at_configured_cadence():
    points = ((0, 600), (20, 1300), (100, 3000), (600, 5100))
    for poll, dim_holds, bright_holds in ((0.1, 5, 2), (0.05, 10, 4)):
        cfg = ab.replace(CFG, poll=poll)
        bl = FakeBacklight(initial_raw=260)
        sensor = FakeSensor(lux=600)
        hw = FakeHardware(bl, sensor)
        state = ab.replace(_anchored_state(bl, lux=600), preferences=points)
        for sensor.lux, holds, baseline in ((0, dim_holds, 600), (100, bright_holds, 0)):
            initial_raw = bl.brightness
            for _ in range(holds):
                state, write = ab.step_once(state, hw, cfg)
                assert write is None and bl.brightness == initial_raw
                assert state.lux_s == baseline
            state, write = ab.step_once(state, hw, cfg)
            assert write is not None and state.lux_s == sensor.lux
            assert state.candidate_lux is None
            for _ in range(100):
                state, _ = ab.step_once(state, hw, cfg)


def test_settle_restarts_on_moving_candidate_and_failed_read():
    bl = FakeBacklight(initial_raw=220)
    sensor = FakeSensor(lux=500)
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=500)
    for lux in [250] * 4 + [40] * 4 + [2] * 4:
        sensor.lux = lux
        state, write = ab.step_once(state, hw, CFG)
        assert write is None and state.lux_s == 500
    sensor.fail_reads = True
    state, write = ab.step_once(state, hw, CFG)
    assert write is None and state.candidate_lux is None
    sensor.fail_reads = False
    # Modest noise within the candidate window still counts as settled.
    for sensor.lux in (2, 3, 2, 1, 2):
        state, write = ab.step_once(state, hw, CFG)
        assert write is None
    state, write = ab.step_once(state, hw, CFG)
    assert write is not None and state.lux_s == 2


def test_low_light_noise_does_not_block_a_sustained_drop():
    bl = FakeBacklight(initial_raw=204)
    sensor = FakeSensor(lux=100)
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=100)
    for i in range(60):
        sensor.lux = (0, 2)[i % 2]
        state, _ = ab.step_once(state, hw, CFG)
    assert state.lux_raw in (0, 2)
    assert bl.brightness < 204


def test_gradual_light_changes_follow_ewma_without_waiting():
    bl = FakeBacklight(initial_raw=204)
    sensor = FakeSensor(lux=100)
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=100)
    for sensor.lux in (115, 130, 150, 170):
        prev_raw = bl.brightness
        state, write = ab.step_once(state, hw, CFG)
        assert write is not None and bl.brightness > prev_raw
        assert state.candidate_lux is None and state.lux_s < sensor.lux


def test_dark_ramps_write_exactly_one_raw_step_in_both_directions():
    bl = FakeBacklight(initial_raw=11)
    sensor = FakeSensor(lux=0)
    hw = FakeHardware(bl, sensor)
    points = ((0, bl.get()), (25, round(24 * NORM / bl.max_raw)))
    state = ab.replace(_anchored_state(bl, lux=0), preferences=points)
    for sensor.lux, destination in ((25, 24), (0, 11)):
        observed = []
        start = bl.brightness
        for _ in range(150):  # includes the dark-entry delay
            state, write = ab.step_once(state, hw, CFG)
            if write is not None:
                observed.append(bl.brightness)
                assert state.last_raw == bl.brightness and state.ticks_since_write == 0
            assert state.preferences == points and not state.divergence_count
        direction = 1 if start < destination else -1
        assert observed == list(range(start + direction, destination + direction, direction))
        assert bl.brightness == destination


def test_relative_step_cap_uses_lower_raw_value_and_never_overshoots():
    for current in range(510):
        for desired in (0, current, 509):
            step = ab.limit_raw_step(current, desired, 509)
            assert min(current, desired) <= step <= max(current, desired)
            assert abs(step - current) <= max(1, min(step, current) // 10)
            if min(step, current) <= 25:
                assert abs(step - current) <= 1


def test_single_raw_step_not_flagged_as_manual():
    # A one-raw-step change in the live backlight (readback jitter or our own
    # write's rounding) must NOT be flagged as manual: no preference recorded,
    # auto loop continues normally. Start anchored exactly at the curve so the
    # preference offset is 0 and any change is clearly observable.
    bl = FakeBacklight(max_raw=509, initial_raw=204)  # ~4008 normalized ~ curve(100)=4000
    sensor = FakeSensor(lux=100)                     # curve 4000
    hw = FakeHardware(bl, sensor)
    state = ab.ControlState(current=bl.get(), pref_offset=0, anchored=False,
                            lux_s=None, last_raw=bl.brightness)
    state = _anchor(state, hw, CFG)
    pref_before = state.preferences
    # The live raw drifts by one step, below the manual threshold.
    bl.brightness = bl.brightness + 1
    state, w = ab.step_once(state, hw, CFG)
    # Not flagged as manual -> no preference change.
    assert state.preferences == pref_before
    # current tracks the curve target (curve ~4000), not the drifted raw.
    target = clamp(ab.lux_to_brightness(state.lux_s) + state.pref_offset, CFG.floor, NORM)
    assert abs(state.current - target) <= CFG.deadband

def test_multi_raw_step_flagged_as_manual():
    # A change of >= manual_raw_delta (4) raw steps, persisting for
    # manual_divergence_ticks (3) consecutive ticks, IS flagged as manual.
    bl = FakeBacklight(max_raw=509, initial_raw=200)
    sensor = FakeSensor(lux=100)                     # curve 4000
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=100)
    pref_before = state.preferences
    last_raw_before = state.last_raw
    # User raises brightness by 50 raw steps (~982 normalized) and holds it.
    bl.brightness = bl.brightness + 50
    # One diverging tick is not enough (persistence filter).
    state, w = ab.step_once(state, hw, CFG)
    assert state.preferences == pref_before          # not yet accepted
    assert state.last_raw == last_raw_before         # baseline not consumed
    # Second diverging tick still not enough.
    state, w = ab.step_once(state, hw, CFG)
    assert state.preferences == pref_before
    assert state.last_raw == last_raw_before
    # Third consecutive diverging tick qualifies and accepts the manual input.
    state, w = ab.step_once(state, hw, CFG)
    assert w is None                                # accepted manual, no write
    assert state.preferences != pref_before         # recorded a preference
    assert state.current == bl.get()
    assert state.last_raw == bl.brightness           # baseline updated to user's raw
    assert state.divergence_count == 0               # reset after acceptance

def test_manual_during_ramp_quantization_aware():
    # Anchor near the curve at low lux, then raise ambient to start an upward
    # ramp. User drops brightness by many raw steps mid-ramp: the ramp is
    # deferred (not clobbered) while the divergence qualifies, then the drop
    # is recorded as a preference and auto resumes toward curve + preference.
    bl = FakeBacklight(max_raw=509, initial_raw=19)   # ~374 normalized ~ curve(2)=375
    sensor = FakeSensor(lux=2)                        # curve ~375; anchor here
    hw = FakeHardware(bl, sensor)
    state = ab.ControlState(current=bl.get(), pref_offset=0, anchored=False,
                            lux_s=None, last_raw=bl.brightness,
                            divergence_count=0, ticks_since_write=0)
    state = _anchor(state, hw, CFG)
    assert abs(state.pref_offset) <= CFG.deadband     # anchored ~on the curve
    # Raise ambient to start an upward ramp toward curve(700)=9200.
    sensor.lux = 700
    for _ in range(3):
        state, _ = ab.step_once(state, hw, CFG)
    assert state.current > 374                       # ramping up
    # User drops brightness sharply (many raw steps) and holds it.
    bl.brightness = 50
    # The ramp's last write re-armed the settle grace, so for the next
    # manual_settle_grace ticks the divergence is presumed settling and not
    # counted; during this time the ramp is deferred (not clobbering the
    # user's input). After grace, manual_divergence_ticks consecutive
    # diverging ticks qualify and accept the manual input. Throughout, no
    # write should land on the hardware.
    for _ in range(CFG.manual_settle_grace + CFG.manual_divergence_ticks):
        state, w = ab.step_once(state, hw, CFG)
        assert bl.brightness == 50                   # hardware untouched
        assert w is None                              # write deferred, not issued
    # The next tick (first after qualification) has accepted the manual input.
    state, w = ab.step_once(state, hw, CFG)
    assert w is None                                 # accepted manual, no write
    assert state.preferences == ((700, bl.get()),)
    assert state.current == bl.get()
    assert state.last_raw == bl.brightness
    for _ in range(30):
        state, write = ab.step_once(state, hw, CFG)
        assert write is None and bl.brightness == 50


# ---------------------------------------------------------------------------
# Failed writes do not advance the controller (runner-based)
# ---------------------------------------------------------------------------

def test_failed_write_does_not_advance_current():
    # Anchor at a low curve point, then raise lux so there is a clear gap to
    # ramp into. Make writes fail; current must not advance.
    bl = FakeBacklight(max_raw=509, initial_raw=400)  # ~7860 normalized
    sensor = FakeSensor(lux=2)                       # curve ~375; anchor here
    hw = FakeHardware(bl, sensor)
    state = ab.ControlState(current=bl.get(), pref_offset=0, anchored=False,
                            lux_s=None, last_raw=bl.brightness)
    state = _anchor(state, hw, CFG)
    anchored_current = state.current
    anchored_last_raw = state.last_raw
    raw_before = bl.brightness
    writes_before = bl.writes
    # Raise ambient so the curve target jumps well above current.
    sensor.lux = 700
    # Make writes fail and run several ticks.
    bl.fail_writes = True
    for _ in range(20):
        state, _ = ab.step_once(state, hw, CFG)
    assert bl.writes == writes_before                # no write succeeded
    # current did not advance toward the curve target (write was rejected)
    assert state.current == anchored_current
    assert state.last_raw == anchored_last_raw        # last_raw unchanged
    # The live hardware is unchanged.
    assert bl.brightness == raw_before

def test_failed_then_succeeded_write_resumes():
    # Anchor at low lux, raise ambient, fail writes (current holds), then
    # allow writes — brightness must ramp up toward the curve + preference.
    bl = FakeBacklight(max_raw=509, initial_raw=400)
    sensor = FakeSensor(lux=2)
    hw = FakeHardware(bl, sensor)
    state = ab.ControlState(current=bl.get(), pref_offset=0, anchored=False,
                            lux_s=None, last_raw=bl.brightness)
    state = _anchor(state, hw, CFG)
    anchored_current = state.current
    sensor.lux = 700                                 # curve target 9200
    bl.fail_writes = True
    for _ in range(10):
        state, _ = ab.step_once(state, hw, CFG)
    assert state.current == anchored_current         # held while writes failed
    bl.fail_writes = False
    # Writes succeed again; brightness should ramp up toward the target.
    moved = False
    for _ in range(200):
        prev = state.current
        state, w = ab.step_once(state, hw, CFG)
        if w is not None and state.current != prev:
            moved = True
        target = clamp(9200 + state.pref_offset, CFG.floor, NORM)
        if w is None and abs(state.current - target) <= CFG.deadband:
            break
    assert moved
    target = clamp(9200 + state.pref_offset, CFG.floor, NORM)
    assert abs(state.current - target) <= CFG.deadband
    assert state.current > anchored_current


# ---------------------------------------------------------------------------
# Manual detection: persistence, settle grace, deferral, failed reads
# ---------------------------------------------------------------------------

def _anchored_state(bl, lux, pref_offset=None, ticks_since_write=None):
    """A ControlState already anchored at the given backlight/lux, out of any
    post-write grace by default (so manual detection is immediately eligible).

    By default pref_offset is chosen to park the controller at the current
    backlight (curve + offset == current, so no ramp writes occur and last_raw
    stays stable); pass an explicit pref_offset to override.
    """
    norm = round(bl.brightness * NORM / bl.max_raw)
    curve = ab.lux_to_brightness(lux)
    if pref_offset is None:
        pref_offset = norm - curve
    tsw = CFG.manual_settle_grace if ticks_since_write is None else ticks_since_write
    return ab.ControlState(current=norm, pref_offset=pref_offset,
                           anchored=True, lux_s=float(lux),
                           last_raw=bl.brightness, divergence_count=0,
                           ticks_since_write=tsw)

def test_jitter_below_delta_not_flagged_near_threshold():
    # Raw drift of 2-3 steps (below manual_raw_delta=4) is not flagged, even
    # sustained. Observe behavior right at the threshold boundary: 3 steps
    # never qualifies, 4 steps starts counting.
    bl = FakeBacklight(max_raw=509, initial_raw=200)
    sensor = FakeSensor(lux=100)                     # curve 4000
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=100)
    pref0 = state.preferences
    # Repeated ±2-raw jitter and sustained 3-raw drift never qualify.
    for jitter in [0, 1, 2, 1, 0, -1, -2, -1] * 16 + [3] * 20:
        bl.brightness = 200 + jitter
        state, write = ab.step_once(state, hw, CFG)
        assert write is None
        assert state.preferences == pref0            # never recorded as manual
        assert state.last_raw == 200                 # baseline never consumed
        assert state.divergence_count == 0           # not even counted
    # 4-raw-step drift (at delta) starts counting toward the 3-tick threshold.
    bl.brightness = 200 + 4
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 1              # counted, not yet accepted

def test_exact_three_persistent_threshold_samples():
    # Divergence qualifies at exactly manual_divergence_ticks (3) consecutive
    # qualifying ticks; the 3rd is the accepting tick.
    bl = FakeBacklight(max_raw=509, initial_raw=200)
    sensor = FakeSensor(lux=100)
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=100)
    pref0 = state.preferences
    bl.brightness = 200 + CFG.manual_raw_delta        # exactly at the threshold
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 1
    assert state.preferences == pref0 and state.last_raw == 200
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 2
    assert state.preferences == pref0 and state.last_raw == 200
    state, w = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 0               # reset on acceptance
    assert w is None                                  # accepted, no write
    assert state.preferences != pref0
    assert state.current == bl.get()
    assert state.last_raw == bl.brightness

def test_reset_before_third_not_accepted():
    # "three then recovery" is NOT how it works: if the divergence resets
    # before the third qualifying tick, divergence_count resets to 0 and
    # nothing is ever accepted. The two earlier qualifying ticks do not
    # carry over after a reset.
    bl = FakeBacklight(max_raw=509, initial_raw=200)
    sensor = FakeSensor(lux=100)
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=100)
    pref0 = state.preferences
    # Two qualifying ticks.
    bl.brightness = 260
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 1
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 2
    # Recovery: live raw returns to baseline before the third tick.
    bl.brightness = 200
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 0               # reset, not accepted
    assert state.preferences == pref0
    assert state.last_raw == 200
    # A subsequent single qualifying tick starts over from 1, not 3.
    bl.brightness = 260
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 1
    assert state.preferences == pref0

def test_grace_blocks_detection_then_persistent_divergence_qualifies():
    # After a successful changed-raw write, settle grace suppresses manual
    # detection: divergence during grace is not counted. After grace
    # expires, manual_divergence_ticks persistent qualifying ticks accept it.
    bl = FakeBacklight(max_raw=509, initial_raw=200)
    sensor = FakeSensor(lux=100)
    hw = FakeHardware(bl, sensor)
    # Start in grace (right after a write).
    state = _anchored_state(bl, lux=100, ticks_since_write=0)
    pref0 = state.preferences
    # Force a real changed-raw write first to establish grace cleanly.
    sensor.lux = 200                                  # curve 6000; ramp up
    wrote = False
    for _ in range(5):
        state, w = ab.step_once(state, hw, CFG)
        if w is not None:
            wrote = True
            break
    assert wrote
    assert state.ticks_since_write == 0              # grace (re)armed
    # Now a divergence appears during grace. It must NOT be counted.
    bl.brightness = bl.brightness + 60
    for _ in range(CFG.manual_settle_grace):
        state, _ = ab.step_once(state, hw, CFG)
        assert state.divergence_count == 0           # held at 0 during grace
        assert state.preferences == pref0            # never accepted during grace
    # Grace has now expired. Persistent divergence qualifies over 3 ticks.
    for _ in range(CFG.manual_divergence_ticks):
        state, _ = ab.step_once(state, hw, CFG)
        # not yet accepted until the third
    # The accepting tick:
    accepted = False
    w = None
    for _ in range(2):
        state, w = ab.step_once(state, hw, CFG)
        if state.preferences != pref0 and state.last_raw == bl.brightness:
            accepted = True
            break
    assert accepted
    assert w is None

def test_flashlight_removal_during_confirmation_keeps_both_preferences():
    bl = FakeBacklight(max_raw=509, initial_raw=76)
    sensor = FakeSensor(lux=0)
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=0, pref_offset=0)

    # Teach a low setting in the dark, then turn on a bright flashlight.
    bl.brightness = 34
    for _ in range(CFG.manual_divergence_ticks):
        state, _ = ab.step_once(state, hw, CFG)
    low = bl.get()
    assert state.preferences == ((0, low),)
    sensor.lux = 1500
    write = None
    for _ in range(60):
        state, write = ab.step_once(state, hw, CFG)
        if write is not None and bl.brightness >= 450:
            break
    assert write is not None and bl.brightness >= 450 and state.ticks_since_write == 0

    # Set 51% while the light is on. Remove it before the grace period ends.
    bl.brightness = 260
    high = bl.get()
    state, write = ab.step_once(state, hw, CFG)
    assert write is None and state.pending_lux == 1500
    sensor.lux = 0
    for _ in range(CFG.manual_settle_grace + CFG.manual_divergence_ticks - 1):
        state, write = ab.step_once(state, hw, CFG)
        assert write is None and bl.brightness == 260
    assert state.preferences == ((0, low), (1500, high))
    for _ in range(200):  # includes the dark-entry delay
        state, _ = ab.step_once(state, hw, CFG)
    assert bl.brightness == 34

    # Adjacent readings follow the curve, not a band at exactly 51%.
    sensor.lux = 950
    for _ in range(60):
        state, _ = ab.step_once(state, hw, CFG)
        assert bl.brightness < 260
    expected = hw.raw_for(ab.brightness_target(950, state, CFG), CFG)
    assert abs(bl.brightness - expected) <= 1
    sensor.lux = 1500
    for _ in range(25):
        state, _ = ab.step_once(state, hw, CFG)
    assert bl.brightness == 260


def test_saved_preferences_reload_and_override_boot_brightness():
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
        path = Path(directory) / 'auto-brightness' / 'preferences.json'
        assert ab.load_preferences(path) == ()
        ab.save_preferences(path, ((0, 700), (1500, 5100), (500, 6400)))
        points = ab.load_preferences(path)
        assert points == ((0, 700), (1500, 5100), (500, 6400))
        assert json.loads(path.read_text())["version"] == 2
        state = ab.ControlState(NORM, 0, False, None, None, preferences=points)
        state, write = ab.tick(state, 1500, NORM, None, CFG)
        assert write is None
        for _ in range(60):
            state, _ = ab.tick(state, 1500, None, None, CFG)
        assert abs(state.current - 6400) <= CFG.deadband  # newest 500-lux point held exact
        assert state.preferences == points                # persisted observation unchanged
        path.write_text('{"version": 1, "preferences": [[0, 700], [500, 5100]]}')
        assert ab.load_preferences(path) == ((0, 700), (500, 5100))
        path.write_text('{not json')
        assert ab.load_preferences(path) == ()


def test_failed_read_does_not_consume_baseline():
    # A divergence observed while the sensor read failed must not be counted
    # toward manual and must never consume the raw baseline, even if it would
    # otherwise be the third qualifying tick.
    bl = FakeBacklight(max_raw=509, initial_raw=200)
    sensor = FakeSensor(lux=100)
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=100)
    pref0 = state.preferences
    # Two qualifying ticks establish a pending divergence.
    bl.brightness = 260
    state, _ = ab.step_once(state, hw, CFG)
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 2
    # The third tick would qualify — but the sensor read fails.
    sensor.fail_reads = True
    state, w = ab.step_once(state, hw, CFG)
    assert w is None
    assert state.preferences == pref0               # NOT accepted
    assert state.last_raw == 200                     # baseline NOT consumed
    assert state.divergence_count == 0               # reset on the bad read
    # Even running many bad-read ticks never accepts:
    bl.brightness = 260
    for _ in range(20):
        state, _ = ab.step_once(state, hw, CFG)
        assert state.preferences == pref0
        assert state.last_raw == 200
    # Once reads recover, the divergence must qualify afresh (3 ticks).
    sensor.fail_reads = False
    for _ in range(CFG.manual_divergence_ticks):
        state, _ = ab.step_once(state, hw, CFG)
    state, _ = ab.step_once(state, hw, CFG)
    assert state.preferences != pref0
    assert state.last_raw == bl.brightness

def test_failed_write_preserves_grace_and_last_raw():
    # A failed write does not advance current, does not update last_raw, and
    # does not reset the grace counter (no settling occurs). Existing offset /
    # curve / anchoring semantics are preserved.
    bl = FakeBacklight(max_raw=509, initial_raw=200)
    sensor = FakeSensor(lux=2)                        # curve 375
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=2)                 # parked at the floor
    pref0 = state.preferences
    sensor.lux = 700                                  # ramp target 9200
    # Run a couple of ticks to climb ticks_since_write out of grace.
    for _ in range(CFG.manual_settle_grace + 2):
        state, _ = ab.step_once(state, hw, CFG)
    tsw_before = state.ticks_since_write
    last_raw_before = state.last_raw
    current_before = state.current
    # Now writes fail; the ramp cannot advance.
    bl.fail_writes = True
    for _ in range(15):
        state, _ = ab.step_once(state, hw, CFG)
    assert state.current == current_before            # held
    assert state.last_raw == last_raw_before          # unchanged
    assert state.preferences == pref0                 # offset preserved
    # Grace counter keeps advancing (time passes, no successful write).
    assert state.ticks_since_write == tsw_before + 15

def test_same_raw_write_skips_io_and_preserves_progress():
    # A write whose raw output equals the last written raw is skipped (no IO),
    # does not re-arm grace, but preserves normalized controller progress
    # (current advances). Use a tiny max_raw so a normalized step quantizes to
    # the same raw, forcing the redundant-IO path.
    bl = FakeBacklight(max_raw=3, initial_raw=1)
    sensor = FakeSensor(lux=100)
    hw = FakeHardware(bl, sensor)
    # curve(100)=4000 normalized -> raw round(4000*3/10000)=round(1.2)=1.
    state = _anchored_state(bl, lux=100, ticks_since_write=CFG.manual_settle_grace)
    # With max_raw=3, raw 1 covers normalized ~833..1666 (round(x*3/10000)=1),
    # so a current in that band ramps up toward the 3333 target but the rounded
    # raw stays 1 (== last_raw): the redundant-IO path triggers.
    state = ab.replace(state, current=1000)
    writes_before = bl.writes
    tsw_before = state.ticks_since_write
    state, w = ab.step_once(state, hw, CFG)
    # Normalized current advanced toward the target...
    assert state.current > 1000
    # ...but no hardware write happened (redundant raw)...
    assert bl.writes == writes_before
    assert w is None                                  # nothing written
    # ...and grace was NOT re-armed (counter advanced, not reset to 0).
    assert state.ticks_since_write == tsw_before + 1
    assert state.last_raw == 1                        # unchanged

def test_deferred_write_does_not_clobber_real_manual_input():
    # During a ramp, if the user sets a manual brightness that diverges from
    # our last write, the daemon's next ramp write is deferred (not issued)
    # so the user's value is preserved while detection qualifies. The
    # hardware must not be overwritten until manual is accepted.
    bl = FakeBacklight(max_raw=509, initial_raw=19)   # ~374 norm ~ curve(2)
    sensor = FakeSensor(lux=2)
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=2)
    sensor.lux = 700                                  # start an upward ramp
    # Ramp a few ticks (writes land, grace re-arms each time).
    for _ in range(3):
        state, _ = ab.step_once(state, hw, CFG)
    assert state.current > 374
    user_raw = 400                                    # user raises brightness
    bl.brightness = user_raw
    # Run through grace + divergence qualification. The hardware must stay
    # at the user's raw the whole time (ramp deferred on mismatch).
    for _ in range(CFG.manual_settle_grace + CFG.manual_divergence_ticks):
        state, w = ab.step_once(state, hw, CFG)
        assert bl.brightness == user_raw              # never clobbered
    # Acceptance tick:
    state, w = ab.step_once(state, hw, CFG)
    assert w is None
    assert state.last_raw == user_raw                 # user's raw accepted
    assert state.current == bl.get()

def test_ramp_proceeds_during_grace_when_live_matches_last_write():
    # During grace, if the live raw matches our last write (no manual input),
    # the ramp must proceed normally — grace must not stall the ramp when
    # there is nothing to protect. (Regression: an earlier condition deferred
    # any mismatch-with-intended write during grace, freezing the ramp.)
    bl = FakeBacklight(max_raw=509, initial_raw=85)
    sensor = FakeSensor(lux=2)                         # curve 375; anchor low
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=2, ticks_since_write=0)  # in grace
    sensor.lux = 700                                   # ramp target 9200
    wrote_count = 0
    for _ in range(10):
        state, w = ab.step_once(state, hw, CFG)
        if w is not None:
            wrote_count += 1
    # The ramp must have advanced brightness despite starting in grace.
    assert wrote_count > 0
    assert state.current > round(85 * NORM / 509)

def test_no_initial_grace_before_first_write():
    bl = FakeBacklight(max_raw=509, initial_raw=85)
    sensor = FakeSensor(lux=2)
    hw = FakeHardware(bl, sensor)
    state = ab.ControlState(current=bl.get(), pref_offset=0, anchored=False,
                            lux_s=None, last_raw=None)
    # The first valid sample anchors to the actual raw, not the startup read.
    bl.brightness = 90
    state, _ = ab.step_once(state, hw, CFG)
    assert state.last_raw == 90
    assert state.ticks_since_write is None
    # A change right after anchoring can qualify without any settle grace.
    bl.brightness = 100
    for count in (1, 2, 0):
        state, write = ab.step_once(state, hw, CFG)
        assert state.divergence_count == count
        assert write is None
    assert state.last_raw == 100
    assert bl.writes == 0




def test_raw_for_positive_floor_never_zero():
    bl = FakeBacklight(max_raw=509, initial_raw=0)
    # floor 200 normalized -> raw round(200*509/10000)=round(10.18)=10
    assert bl.raw_for(CFG.floor, CFG) >= 1
    assert bl.raw_for(CFG.floor, CFG) == 10
    # Tiny max_raw where floor would round to 0: ensure at least 1.
    bl_tiny = FakeBacklight(max_raw=1, initial_raw=0)
    # 200 * 1 / 10000 = 0.02 -> round = 0, but floor is positive -> max(1, 0) = 1
    assert bl_tiny.raw_for(CFG.floor, CFG) == 1
    # A value of 0 (below floor clamps to floor, which is positive) -> still >= 1.
    assert bl_tiny.raw_for(0, CFG) == 1

def test_raw_for_clamps_to_max():
    bl = FakeBacklight(max_raw=509, initial_raw=0)
    assert bl.raw_for(NORM, CFG) == 509
    assert bl.raw_for(NORM + 5000, CFG) == 509


# ---------------------------------------------------------------------------
# Dark latch: 0 lux must persist before it counts
# ---------------------------------------------------------------------------

def _dark_rig(lux):
    points = ((0, 400), (1, 1300))
    bl = FakeBacklight(initial_raw=round(dict(points)[lux] * 509 / NORM))
    sensor = FakeSensor(lux=lux)
    state = ab.ControlState(bl.get(), 0, False, None, None, preferences=points)
    hw = FakeHardware(bl, sensor)
    return bl, sensor, hw, _anchor(state, hw, CFG)

def _run(state, hw, ticks):
    for _ in range(ticks):
        state, _ = ab.step_once(state, hw, CFG)
    return state

def test_zero_one_flicker_does_not_move_the_backlight():
    for held in (3, 30, 90):
        bl, sensor, hw, state = _dark_rig(1)
        for i in range(10):
            sensor.lux = i % 2
            state = _run(state, hw, held)
        assert bl.writes == 0, held

def test_sustained_dark_dims_and_brief_blips_do_not_wake():
    bl, sensor, hw, state = _dark_rig(1)
    sensor.lux = 0
    state = _run(state, hw, 99)
    assert bl.writes == 0
    state = _run(state, hw, 60)
    assert abs(bl.brightness - hw.raw_for(400, CFG)) <= 1  # deadband
    writes = bl.writes
    for _ in range(10):
        for sensor.lux, ticks in ((1, 4), (0, 20)):
            state = _run(state, hw, ticks)
    assert bl.writes == writes

def test_sustained_one_lux_leaves_dark():
    bl, sensor, hw, state = _dark_rig(0)
    sensor.lux = 1
    state = _run(state, hw, 100)
    assert abs(bl.brightness - hw.raw_for(1300, CFG)) <= 1

def test_light_leaves_dark_without_the_exit_delay():
    bl, sensor, hw, state = _dark_rig(0)
    sensor.lux = 100
    state = _run(state, hw, 4)
    assert bl.writes > 0

def test_manual_lesson_during_flicker_is_stored_at_one_lux():
    bl, sensor, hw, state = _dark_rig(1)
    sensor.lux = 0
    state = _run(state, hw, 2)
    bl.brightness = 120
    state = _run(state, hw, CFG.manual_divergence_ticks)
    assert state.preferences == ((0, 400), (1, bl.get()))


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    failures = 0
    for test in _TESTS:
        try:
            test()
            print(f"ok {test.__name__}")
        except AssertionError as e:
            failures += 1
            print(f"FAIL {test.__name__}: {e}")
    if failures:
        print(f"{failures} failed")
        raise SystemExit(1)
    print(f"{len(_TESTS)} passed")

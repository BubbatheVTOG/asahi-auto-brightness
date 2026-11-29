#!/usr/bin/env python3
"""Deterministic tests for the pure control core of auto-brightness.

Covers:
  - the piecewise lux->brightness curve (endpoints, monotonicity, knots)
  - EWMA smoothing
  - the proportional step_toward controller
  - preference offset semantics (manual adjustments set an additive offset
    bounded only to ±NORM_MAX; auto-tracking continues relative to it,
    including during active ramps and for extreme manual settings)
  - 0 lux as a valid dark reading (mapped to the floor, not rejected),
    including tracking at 0 lux with a preference
  - startup anchoring: a restart does not immediately change the user's
    current brightness; subsequent ambient changes update it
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
    # End-to-end (step_once with fake hardware): a full-scale ambient swing
    # settles within the pure-control bound once the EWMA catches up. The
    # pure-control 5-tick target is a fixed-target bound; the EWMA adds lag,
    # so allow generous headroom here (this is not the pure-control bound).
    bl = FakeBacklight(max_raw=509, initial_raw=10)   # ~197 norm ~ floor
    sensor = FakeSensor(lux=0)                        # curve floor
    hw = FakeHardware(bl, sensor)
    state = ab.ControlState(current=bl.get(), pref_offset=0, anchored=False,
                            lux_s=None, last_raw=None)
    state = _anchor(state, hw, CFG)
    sensor.lux = 1000
    target = clamp(NORM + state.pref_offset, CFG.floor, NORM)
    for _ in range(60):
        state, _ = ab.step_once(state, hw, CFG)
    assert abs(state.current - target) <= CFG.deadband
    assert abs(bl.brightness - bl.raw_for(target, CFG)) <= 1


# ---------------------------------------------------------------------------
# Preference offset (manual adjustments set a preference, not a pause)
# ---------------------------------------------------------------------------

def test_manual_adjustment_records_preference():
    # Auto-tracking at the curve; user bumps brightness up.
    state = ab.ControlState(current=2000, pref_offset=0, anchored=True,
                            lux_s=100.0, last_raw=102)
    # curve(100 lux) == 4000; user sets to 6000 (manual flag from shell).
    state, write = ab.tick(state, raw_lux=100, actual=6000, manual=6000, config=CFG)
    assert write is None                      # no write — user already set it
    assert state.pref_offset == 6000 - 4000
    assert state.current == 6000

def test_preference_offset_clamped_to_full_range():
    # A huge user bump clamps to +NORM_MAX (full range, not an artificial 20%).
    state = ab.ControlState(current=2000, pref_offset=0, anchored=True,
                            lux_s=100.0, last_raw=102)
    state, _ = ab.tick(state, raw_lux=100, actual=NORM, manual=NORM, config=CFG)
    assert state.pref_offset == NORM - 4000    # actual - curve_target, within ±NORM_MAX

def test_preference_offset_clamped_to_full_range_below():
    state = ab.ControlState(current=8000, pref_offset=0, anchored=True,
                            lux_s=100.0, last_raw=400)
    state, _ = ab.tick(state, raw_lux=100, actual=0, manual=0, config=CFG)
    assert state.pref_offset == 0 - 4000       # actual - curve_target, within ±NORM_MAX

def test_auto_tracking_keeps_relative_preference():
    # User prefers +1000 over the curve at 100 lux (curve 4000 -> target 5000).
    state = ab.ControlState(current=5000, pref_offset=1000, anchored=True,
                            lux_s=100.0, last_raw=255)
    # Ambient rises to 200 lux (curve 6000); auto target should be 6000+1000=7000.
    state, write = ab.tick(state, raw_lux=200, actual=state.current,
                           manual=None, config=CFG)
    assert write is not None
    assert CFG.floor < write <= 7000
    # A few more ticks converge to 7000.
    for _ in range(50):
        state, write = ab.tick(state, raw_lux=200, actual=state.current,
                               manual=None, config=CFG)
        if write is None:
            break
    assert abs(state.current - clamp(6000 + 1000, CFG.floor, NORM)) <= CFG.deadband

def test_manual_adjustment_during_active_ramp():
    # Ramp in progress: curve target 9000, currently at 4000.
    state = ab.ControlState(current=4000, pref_offset=0, anchored=True,
                            lux_s=700.0, last_raw=204)
    state, write = ab.tick(state, raw_lux=700, actual=4000,
                           manual=None, config=CFG)
    assert write is not None and write > 4000   # ramping up
    state = ab.replace(state, current=write)    # shell wrote it
    # Mid-ramp the user drops brightness to 2000 (well below curve 9200).
    state, write = ab.tick(state, raw_lux=700, actual=2000,
                           manual=2000, config=CFG)
    assert write is None                       # accepted user value, no write
    assert state.current == 2000
    assert state.pref_offset == clamp(2000 - 9200, -NORM, NORM)
    # Auto-tracking resumes toward curve + preference from the user's value,
    # not back up toward the bare curve (would reverse the manual adjustment).
    # The pref-shifted target equals the user's value, so the controller holds
    # there (no write) — the manual adjustment is preserved, not reversed.
    state, write = ab.tick(state, raw_lux=700, actual=state.current,
                           manual=None, config=CFG)
    target_with_pref = clamp(9200 + state.pref_offset, CFG.floor, NORM)
    assert target_with_pref == 2000           # pref shifts the target to user's value
    assert write is None                       # held at the user's value
    assert state.current == 2000
    # The bare-curve target (9200) is far above; we are well below it.
    assert state.current < 9200 - CFG.deadband

def test_preference_does_not_silently_reverse_manual_adjustment():
    # User set brightness to the floor in a lit room. Auto must not
    # immediately yank it back up to the bare curve.
    state = ab.ControlState(current=200, pref_offset=200 - 4000,
                            anchored=True, lux_s=100.0, last_raw=10)
    state, write = ab.tick(state, raw_lux=100, actual=200,
                           manual=None, config=CFG)
    bare_curve = ab.lux_to_brightness(100)
    assert bare_curve > 200                    # sanity: curve is above the floor
    if write is None:
        assert state.current == 200            # held at the user's value
    else:
        assert write <= state.current + CFG.max_step
        # Should be moving toward curve + pref (near the floor), not the bare curve.
        assert write < bare_curve - CFG.deadband


# ---------------------------------------------------------------------------
# Extreme manual adjustments are respected (no artificial cap)
# ---------------------------------------------------------------------------

def test_extreme_manual_high_is_respected_next_stable_ticks():
    # User sets brightness to NORM_MAX in a dim room (curve ~375 at 2 lux).
    # The offset is large and positive; the auto target is clamped to NORM_MAX,
    # so subsequent stable-ambient ticks hold at NORM_MAX — the user's choice
    # is not gradually undone.
    state = ab.ControlState(current=4000, pref_offset=0, anchored=True,
                            lux_s=2.0, last_raw=204)
    state, write = ab.tick(state, raw_lux=2, actual=NORM, manual=NORM, config=CFG)
    assert write is None and state.current == NORM
    curve_target = ab.lux_to_brightness(2.0)
    assert state.pref_offset == NORM - curve_target
    # Stable ambient: several ticks should not move brightness down.
    for _ in range(5):
        state, write = ab.tick(state, raw_lux=2, actual=state.current,
                               manual=None, config=CFG)
        assert write is None                    # target == current == NORM_MAX
        assert state.current == NORM

def test_extreme_manual_low_is_respected_next_stable_ticks():
    # User sets brightness to the floor in a bright room (curve ~9200 at 700 lux).
    # The offset is large and negative; the auto target clamps to the floor,
    # so subsequent stable-ambient ticks hold at the floor.
    state = ab.ControlState(current=9000, pref_offset=0, anchored=True,
                            lux_s=700.0, last_raw=458)
    state, write = ab.tick(state, raw_lux=700, actual=CFG.floor,
                           manual=CFG.floor, config=CFG)
    assert write is None and state.current == CFG.floor
    curve_target = ab.lux_to_brightness(700.0)
    assert state.pref_offset == CFG.floor - curve_target
    for _ in range(5):
        state, write = ab.tick(state, raw_lux=700, actual=state.current,
                               manual=None, config=CFG)
        assert write is None                    # target == current == floor
        assert state.current == CFG.floor

def test_extreme_manual_then_ambient_change_tracks_relative():
    # User sets brightness to 7000 in a dim room (curve ~375 at 2 lux),
    # giving offset = 7000 - 375 = 6625. When ambient rises to 200 lux
    # (curve 6000), target = clamp(6000 + 6625, floor, NORM) = NORM (saturated).
    # When ambient falls back to 2 lux, target = clamp(375 + 6625) = 7000,
    # below NORM — so brightness falls with the curve, preserving the relative
    # preference rather than snapping back to the bare curve.
    state = ab.ControlState(current=4000, pref_offset=0, anchored=True,
                            lux_s=2.0, last_raw=204)
    state, _ = ab.tick(state, raw_lux=2, actual=7000, manual=7000, config=CFG)
    offset = state.pref_offset
    assert offset == 7000 - 375
    # Ambient rises to 200 lux; target saturates at NORM.
    state, write = ab.tick(state, raw_lux=200, actual=state.current,
                           manual=None, config=CFG)
    target_high = clamp(6000 + offset, CFG.floor, NORM)
    assert target_high == NORM                  # extreme offset saturates here
    for _ in range(200):
        state, write = ab.tick(state, raw_lux=200, actual=state.current,
                               manual=None, config=CFG)
        if write is None:
            break
    assert abs(state.current - NORM) <= CFG.deadband
    # Ambient falls back to 2 lux; the EWMA takes time to drop, so the target
    # stays saturated at NORM for a while, then falls below NORM and the
    # controller ramps brightness down toward curve(2) + offset = 7000.
    target_low = clamp(ab.lux_to_brightness(2.0) + offset, CFG.floor, NORM)
    assert target_low == 7000                  # no longer saturated at low lux
    saw_downward = False
    for _ in range(400):
        prev = state.current
        state, write = ab.tick(state, raw_lux=2, actual=state.current,
                               manual=None, config=CFG)
        if write is not None and state.current < prev:
            saw_downward = True
        if write is None and abs(state.current - target_low) <= CFG.deadband:
            break
    assert saw_downward                        # brightness fell with the curve
    assert abs(state.current - target_low) <= CFG.deadband


# ---------------------------------------------------------------------------
# 0 lux as a valid dark reading (including during tracking)
# ---------------------------------------------------------------------------

def test_zero_lux_tracking_targets_floor():
    state = ab.ControlState(current=4000, pref_offset=0, anchored=True,
                            lux_s=100.0, last_raw=204)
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
    state, write = ab.tick(state, raw_lux=200, actual=state.current,
                           manual=None, config=CFG)
    assert write is not None and write > CFG.floor


# ---------------------------------------------------------------------------
# Startup anchoring: restart does not immediately change user brightness
# ---------------------------------------------------------------------------

def test_startup_anchor_preserves_current_brightness():
    # On the very first valid lux sample, the daemon anchors the preference
    # offset to the user's current brightness and writes nothing.
    current = 1670  # ~85/509 scaled to NORM_MAX, the live scenario
    state = ab.ControlState(current=current, pref_offset=0, anchored=False,
                            lux_s=None, last_raw=85)
    lux = 2
    curve_target = ab.lux_to_brightness(lux)
    state, write = ab.tick(state, raw_lux=lux, actual=current,
                           manual=None, config=CFG)
    assert write is None                        # no write on the anchor tick
    assert state.anchored is True
    assert state.current == current             # user's brightness preserved
    assert state.pref_offset == current - curve_target  # unbounded on startup
    # The auto target on the *next* tick is curve + anchored pref == current,
    # so the controller does not move away from the user's value.
    state2, write2 = ab.tick(state, raw_lux=lux, actual=state.current,
                             manual=None, config=CFG)
    target = clamp(curve_target + state.pref_offset, CFG.floor, NORM)
    if write2 is not None:
        assert abs(write2 - current) <= CFG.max_step
    # The auto target equals (or is very near) the anchored current, so no jump.
    assert abs(target - current) <= CFG.deadband + 1

def test_startup_anchor_then_ambient_change_updates_brightness():
    # After anchoring at a low-lux user brightness, raising ambient light
    # must move brightness up along the curve (relative to the anchored pref).
    state = ab.ControlState(current=1670, pref_offset=0, anchored=False,
                            lux_s=None, last_raw=85)
    state, _ = ab.tick(state, raw_lux=2, actual=1670,
                       manual=None, config=CFG)   # anchor
    pref = state.pref_offset
    assert state.anchored
    # Room brightens to 200 lux (curve 6000).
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

    def set(self, value, config):
        if self.fail_writes:
            return None
        raw = self.raw_for(value, config)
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

    def set(self, value, config):
        return self._bl.set(value, config)

def _anchor(state, hw, cfg, ticks=3):
    for _ in range(ticks):
        state, _ = ab.step_once(state, hw, cfg)
    assert state.anchored
    return state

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
    pref_before = state.pref_offset
    # The live raw drifts by one step, below the manual threshold.
    bl.brightness = bl.brightness + 1
    state, w = ab.step_once(state, hw, CFG)
    # Not flagged as manual -> no preference change.
    assert state.pref_offset == pref_before
    # current tracks the curve target (curve ~4000), not the drifted raw.
    target = clamp(ab.lux_to_brightness(state.lux_s) + state.pref_offset, CFG.floor, NORM)
    assert abs(state.current - target) <= CFG.deadband

def test_multi_raw_step_flagged_as_manual():
    # A change of >= manual_raw_delta (4) raw steps, persisting for
    # manual_divergence_ticks (3) consecutive ticks, IS flagged as manual.
    bl = FakeBacklight(max_raw=509, initial_raw=200)
    sensor = FakeSensor(lux=100)                     # curve 4000
    hw = FakeHardware(bl, sensor)
    state = ab.ControlState(current=bl.get(), pref_offset=0, anchored=False,
                            lux_s=None, last_raw=None)
    state = _anchor(state, hw, CFG)
    assert state.ticks_since_write is None           # no changed-raw write yet
    pref_before = state.pref_offset
    last_raw_before = state.last_raw
    # User raises brightness by 50 raw steps (~982 normalized) and holds it.
    bl.brightness = bl.brightness + 50
    # One diverging tick is not enough (persistence filter).
    state, w = ab.step_once(state, hw, CFG)
    assert state.pref_offset == pref_before          # not yet accepted
    assert state.last_raw == last_raw_before         # baseline not consumed
    # Second diverging tick still not enough.
    state, w = ab.step_once(state, hw, CFG)
    assert state.pref_offset == pref_before
    assert state.last_raw == last_raw_before
    # Third consecutive diverging tick qualifies and accepts the manual input.
    state, w = ab.step_once(state, hw, CFG)
    assert w is None                                # accepted manual, no write
    assert state.pref_offset != pref_before         # recorded a preference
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
    ramp_current = state.current
    ramp_last_raw = state.last_raw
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
    assert state.pref_offset < 0
    assert state.current == bl.get()
    assert state.last_raw == bl.brightness            # baseline consumed
    # Auto resumes toward curve + pref (well below bare curve), not reversing.
    bare = ab.lux_to_brightness(700)
    for _ in range(120):
        state, w = ab.step_once(state, hw, CFG)
        if w is None and abs(state.current - (bare + state.pref_offset)) <= CFG.deadband:
            break
    target = clamp(bare + state.pref_offset, CFG.floor, NORM)
    assert abs(state.current - target) <= CFG.deadband
    assert state.current < bare - CFG.deadband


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
    assert bl.brightness == 400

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
    pref0 = state.pref_offset
    # Repeated ±2-raw jitter and sustained 3-raw drift never qualify.
    for jitter in [0, 1, 2, 1, 0, -1, -2, -1] * 16 + [3] * 20:
        bl.brightness = 200 + jitter
        state, write = ab.step_once(state, hw, CFG)
        assert write is None
        assert state.pref_offset == pref0            # never recorded as manual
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
    pref0 = state.pref_offset
    bl.brightness = 200 + CFG.manual_raw_delta        # exactly at the threshold
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 1
    assert state.pref_offset == pref0 and state.last_raw == 200
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 2
    assert state.pref_offset == pref0 and state.last_raw == 200
    state, w = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 0               # reset on acceptance
    assert w is None                                  # accepted, no write
    assert state.pref_offset != pref0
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
    pref0 = state.pref_offset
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
    assert state.pref_offset == pref0
    assert state.last_raw == 200
    # A subsequent single qualifying tick starts over from 1, not 3.
    bl.brightness = 260
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 1
    assert state.pref_offset == pref0

def test_grace_blocks_detection_then_persistent_divergence_qualifies():
    # After a successful changed-raw write, settle grace suppresses manual
    # detection: divergence during grace is not counted. After grace
    # expires, manual_divergence_ticks persistent qualifying ticks accept it.
    bl = FakeBacklight(max_raw=509, initial_raw=200)
    sensor = FakeSensor(lux=100)
    hw = FakeHardware(bl, sensor)
    # Start in grace (right after a write).
    state = _anchored_state(bl, lux=100, ticks_since_write=0)
    pref0 = state.pref_offset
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
        assert state.pref_offset == pref0            # never accepted during grace
    # Grace has now expired. Persistent divergence qualifies over 3 ticks.
    for _ in range(CFG.manual_divergence_ticks):
        state, _ = ab.step_once(state, hw, CFG)
        # not yet accepted until the third
    # The accepting tick:
    accepted = False
    for _ in range(2):
        prev = state.pref_offset
        state, w = ab.step_once(state, hw, CFG)
        if state.pref_offset != pref0 and state.last_raw == bl.brightness:
            accepted = True
            break
    assert accepted
    assert w is None

def test_failed_read_does_not_consume_baseline():
    # A divergence observed while the sensor read failed must not be counted
    # toward manual and must never consume the raw baseline, even if it would
    # otherwise be the third qualifying tick.
    bl = FakeBacklight(max_raw=509, initial_raw=200)
    sensor = FakeSensor(lux=100)
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=100)
    pref0 = state.pref_offset
    # Two qualifying ticks establish a pending divergence.
    bl.brightness = 260
    state, _ = ab.step_once(state, hw, CFG)
    state, _ = ab.step_once(state, hw, CFG)
    assert state.divergence_count == 2
    # The third tick would qualify — but the sensor read fails.
    sensor.fail_reads = True
    state, w = ab.step_once(state, hw, CFG)
    assert w is None
    assert state.pref_offset == pref0               # NOT accepted
    assert state.last_raw == 200                     # baseline NOT consumed
    assert state.divergence_count == 0               # reset on the bad read
    # Even running many bad-read ticks never accepts:
    bl.brightness = 260
    for _ in range(20):
        state, _ = ab.step_once(state, hw, CFG)
        assert state.pref_offset == pref0
        assert state.last_raw == 200
    # Once reads recover, the divergence must qualify afresh (3 ticks).
    sensor.fail_reads = False
    for _ in range(CFG.manual_divergence_ticks):
        state, _ = ab.step_once(state, hw, CFG)
    state, _ = ab.step_once(state, hw, CFG)
    assert state.pref_offset != pref0
    assert state.last_raw == bl.brightness

def test_failed_write_preserves_grace_and_last_raw():
    # A failed write does not advance current, does not update last_raw, and
    # does not reset the grace counter (no settling occurs). Existing offset /
    # curve / anchoring semantics are preserved.
    bl = FakeBacklight(max_raw=509, initial_raw=200)
    sensor = FakeSensor(lux=2)                        # curve 375
    hw = FakeHardware(bl, sensor)
    state = _anchored_state(bl, lux=2)                 # parked at the floor
    pref0 = state.pref_offset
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
    assert state.pref_offset == pref0                 # offset preserved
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

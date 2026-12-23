#!/usr/bin/env python3
"""Deterministic tests for auto-brightness. No hardware, no services.

Every controller test drives the real step_once() against SimHardware, the same
stand-in `auto-brightness simulate` uses.

Run directly (no framework required):
  python3 tests/test_auto_brightness.py
Also works under pytest.
"""

import contextlib
import importlib.machinery
import importlib.util
import json
import os
import random
import tempfile
import time
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       os.pardir, "auto-brightness")
_loader = importlib.machinery.SourceFileLoader("auto_brightness", _SCRIPT)
_spec = importlib.util.spec_from_file_location("auto_brightness", _SCRIPT,
                                               loader=_loader)
assert _spec is not None
ab = importlib.util.module_from_spec(_spec)
_loader.exec_module(ab)
vars(ab)["ECHO"] = False

CFG = ab.Config()
NORM = ab.NORM_MAX
MAX_RAW = 509
# A steep low end, like a user who likes a bright screen in a dim room.
STEEP = ((1, 1300), (5, 3400))


def norm(raw):
    return round(raw * NORM / MAX_RAW)


def raw(brightness):
    return round(brightness * MAX_RAW / NORM)


def target(lux, preferences=()):
    return ab.brightness_target(lux, preferences, CFG)


def rig(lux=100, at_raw=None, preferences=(), since_write=None):
    """Hardware plus a started controller at rest for `lux`.

    If `at_raw` is off the curve, a lesson is added so the controller stays put.
    """
    at_raw = raw(target(lux, preferences)) if at_raw is None else at_raw
    current = norm(at_raw)
    if abs(target(lux, preferences) - current) > CFG.deadband:
        preferences = ab.learn_preference(preferences, lux, current, CFG)
    hardware = ab.SimHardware(lux=lux, raw=at_raw)
    state = ab.ControlState(current, preferences,
                            ab.Light(level=lux, reading=lux),
                            last_raw=at_raw, ticks_since_write=since_write)
    return hardware, state


def run(state, hardware, ticks, dim=False, config=CFG):
    for _ in range(ticks):
        state, _ = ab.step_once(state, hardware, config, dim=dim)
    return state


def feed(state, hardware, readings, config=CFG):
    for hardware.lux in readings:
        state, _ = ab.step_once(state, hardware, config)
    return state


def samples_until_level_moves(light, lux, config=CFG):
    for count in range(1, 1000):
        light, reason = ab.track_light(light, lux, config)
        if reason:
            return count, light
    raise AssertionError(f"level never moved for {lux} lux")


def events_containing(text):
    return [message for _, message in ab.EVENTS if text in message]


@contextlib.contextmanager
def isolated_env():
    """Point lessons and runtime files at a throwaway directory."""
    names = ("XDG_RUNTIME_DIR", "XDG_STATE_HOME")
    saved = {name: os.environ.get(name) for name in names}
    with tempfile.TemporaryDirectory() as directory:
        os.environ.update(dict.fromkeys(names, directory))
        try:
            yield Path(directory)
        finally:
            for name, value in saved.items():
                if value is None:
                    del os.environ[name]
                else:
                    os.environ[name] = value


# ---------------------------------------------------------------------------
# Default curve and fading
# ---------------------------------------------------------------------------

def test_default_curve_knots_and_limits():
    for lux, pct in ab.LUX_CURVE:
        assert ab.lux_to_brightness(lux) == pct * 100
    assert ab.lux_to_brightness(0) == CFG.floor
    assert ab.lux_to_brightness(99999) == NORM
    assert ab.lux_to_brightness(450) == 8200


def test_default_curve_is_monotonic():
    values = [ab.lux_to_brightness(lux) for lux in range(1500)]
    assert all(b >= a for a, b in pairwise(values))


def test_readme_table_matches_the_default_curve():
    readme = Path(__file__).parent.parent / "README.md"
    lux, screen = (
        [int(cell.strip().rstrip("+%")) for cell in line.split("|")[2:-1]]
        for line in readme.read_text().splitlines()
        if line.startswith(("| Lux |", "| Screen |")))
    assert tuple(zip(lux, screen, strict=True)) == ab.LUX_CURVE


def test_numbers_shown_in_the_brightness_curve_picture():
    # docs/brightness-curve.png prints these; regenerate it if this fails.
    taught = ((50, 4500),)
    assert [round(target(lux, taught) / 100) for lux, _ in ab.LUX_CURVE] == [
        2, 3, 6, 19, 45, 55, 68, 80, 92, 100]


def test_step_toward_deadband_floor_and_bulk():
    assert ab.step_toward(5000, 5005, CFG) == 5000
    assert ab.step_toward(CFG.floor, 0, CFG) == CFG.floor
    assert ab.step_toward(0, NORM, CFG) == CFG.bulk_step
    assert ab.step_toward(NORM, 0, CFG) == NORM - CFG.bulk_step
    assert (ab.step_toward(0, CFG.bulk_threshold, CFG)
            == round(CFG.bulk_threshold * CFG.gain))
    assert ab.step_toward(5000, 5050, ab.replace(CFG, gain=2.0)) == 5050


def test_step_toward_never_overshoots_and_grows_with_distance():
    low, previous = CFG.floor, 0
    for distance in range(NORM - low + 1):
        up = ab.step_toward(low, low + distance, CFG)
        down = ab.step_toward(NORM, NORM - distance, CFG)
        if distance <= CFG.deadband:
            assert up == low and down == NORM
        else:
            assert low < up <= low + distance
            assert NORM - distance <= down < NORM
        assert up - low >= previous
        previous = up - low


def test_full_scale_swing_takes_five_ticks():
    for current, goal in ((CFG.floor, NORM), (NORM, CFG.floor)):
        ticks = 0
        while abs(goal - current) > CFG.deadband:
            current = ab.step_toward(current, goal, CFG)
            ticks += 1
        assert ticks == 5


def test_bulk_mode_can_be_disabled():
    config = ab.replace(CFG, bulk_step=0)
    assert ab.step_toward(0, NORM, config) == config.max_step


def test_env_overrides_and_invalid_values():
    names = ("AB_BULK_STEP", "AB_BULK_THRESHOLD")
    saved = {name: os.environ.pop(name) for name in names if name in os.environ}
    try:
        os.environ.update(AB_BULK_STEP="500", AB_BULK_THRESHOLD="100")
        config = ab.Config.from_env()
        assert (config.bulk_step, config.bulk_threshold) == (500, 100)
        os.environ.update(AB_BULK_STEP="nope", AB_BULK_THRESHOLD="-5")
        config = ab.Config.from_env()
        assert (config.bulk_step, config.bulk_threshold) == (2000, 1500)
    finally:
        for name in names:
            os.environ.pop(name, None)
        os.environ.update(saved)


def test_raw_for_keeps_a_positive_floor_and_clamps():
    assert ab.SimHardware().raw_for(0, CFG) == 10
    assert ab.SimHardware(max_raw=1).raw_for(0, CFG) == 1
    assert ab.SimHardware().raw_for(NORM + 5000, CFG) == MAX_RAW


def test_raw_step_cap_uses_the_lower_value_and_never_overshoots():
    for current in range(MAX_RAW + 1):
        for desired in (0, current, MAX_RAW):
            step = ab.limit_raw_step(current, desired, MAX_RAW)
            assert min(current, desired) <= step <= max(current, desired)
            assert abs(step - current) <= max(1, min(step, current) // 10)
            if min(step, current) <= 25:
                assert abs(step - current) <= 1


def test_dark_fade_writes_one_raw_step_at_a_time():
    hardware, state = rig(lux=25, preferences=((25, norm(24)), (0, norm(11))))
    written = []
    for hardware.lux in [0] * 200:
        before = hardware.raw
        state, _ = ab.step_once(state, hardware, CFG)
        if hardware.raw != before:
            written.append(hardware.raw)
    assert written == list(range(23, 10, -1))


# ---------------------------------------------------------------------------
# Light tracking
# ---------------------------------------------------------------------------

def test_flicker_between_nearby_readings_never_moves_the_screen():
    for start, other in ((1, 0), (1, 2), (1, 3), (2, 4), (3, 1)):
        for held in (1, 3, 30, 90):
            hardware, state = rig(lux=start, preferences=STEEP)
            for turn in range(20):
                state = feed(state, hardware, [(other, start)[turn % 2]] * held)
            assert hardware.writes == 0, (start, other, held)


def test_flicker_around_the_level_never_moves_the_screen():
    hardware, state = rig(lux=1, preferences=STEEP)
    state = feed(state, hardware, [0, 0, 0, 2, 2, 2] * 100)
    assert hardware.writes == 0 and state.light.level == 1


def test_small_change_counts_only_once_it_holds_still():
    light = ab.Light(level=1, reading=1)
    count, light = samples_until_level_moves(light, 0)
    assert count == 101 and light.level == 0  # ten seconds after the first 0
    count, light = samples_until_level_moves(light, 1)
    assert count == 101 and light.level == 1


def test_large_change_settles_quickly_at_any_poll_rate():
    for poll, rise, fall in ((0.1, 3, 6), (0.05, 5, 11)):
        config = ab.replace(CFG, poll=poll)
        count, light = samples_until_level_moves(ab.Light(100, 100), 500, config)
        assert (count, light.level) == (rise, 500)
        count, light = samples_until_level_moves(light, 100, config)
        assert (count, light.level) == (fall, 100)


def test_darkness_is_reached_only_by_holding_still():
    count, light = samples_until_level_moves(ab.Light(100, 100), 0)
    assert (count, light.level) == (6, 1)
    count, light = samples_until_level_moves(light, 0)
    assert (count, light.level) == (95, 0)
    light, _ = ab.track_light(ab.Light(), 0, CFG)  # starting up in the dark
    assert light.level == 1


def test_short_flash_or_shadow_moves_nothing():
    hardware, state = rig(lux=100)
    feed(state, hardware, [1500] * 2 + [100] * 6 + [2] * 5 + [100] * 10)
    assert hardware.writes == 0


def test_light_that_never_settles_is_not_ignored_forever():
    hardware, state = rig(lux=100)
    state = feed(state, hardware, [300, 500] * 25)
    assert state.light.level in (300, 500)
    assert hardware.raw > raw(target(100))


def test_failed_read_restarts_settling():
    hardware, state = rig(lux=500)
    state = feed(state, hardware, [2] * 4 + [None] + [2] * 5)
    assert state.light.level == 500 and hardware.writes == 0
    state = feed(state, hardware, [2])
    assert state.light.level == 2


def test_gradual_change_is_followed():
    hardware, state = rig(lux=100)
    for lux in range(100, 301, 4):
        state = feed(state, hardware, [lux] * 5)
    assert 270 <= state.light.level <= 300
    assert hardware.raw > raw(target(100))


# ---------------------------------------------------------------------------
# Lessons
# ---------------------------------------------------------------------------

def test_no_lessons_is_exactly_the_default_curve():
    for half in range(3000):
        assert target(half / 2) == ab.lux_to_brightness(half / 2)


def test_a_lesson_that_agrees_with_the_default_changes_nothing():
    for taught in (0, 1, 5, 100, 700):
        preferences = ((taught, ab.lux_to_brightness(taught)),)
        for lux in range(1500):
            assert target(lux, preferences) == ab.lux_to_brightness(lux), (taught, lux)


def test_a_lesson_bends_the_curve_only_nearby():
    preferences = ((100, 6000),)
    assert target(100, preferences) == 6000
    assert target(50, preferences) > ab.lux_to_brightness(50)
    for lux in (0, 1, 5, 11, 808, 1000, 5000):
        assert target(lux, preferences) == ab.lux_to_brightness(lux), lux
    dim_bright_light = ((457, 5000),)
    for lux in (0, 5, 20, 50):
        assert target(lux, dim_bright_light) == ab.lux_to_brightness(lux)
    assert target(1000, dim_bright_light) == NORM  # sunlight still reaches full


def test_even_a_drastic_lesson_stays_local():
    # Out of a lesson's reach: the default, clipped only to stay non-decreasing.
    chance = random.Random(2)
    cases = [(457, 2000), (0, 1500), (5, 3400), (200, CFG.floor), (1, NORM)]
    cases += [(chance.randint(0, 1200), chance.randint(CFG.floor, NORM))
              for _ in range(300)]
    for taught, level in cases:
        preferences = ((taught, level),)
        for lux in range(0, 1500, 3):
            default = ab.lux_to_brightness(lux)
            if (lux + 1) * 8 <= taught + 1:
                expected = min(default, level)
            elif lux + 1 >= (taught + 1) * 8:
                expected = max(default, level)
            else:
                continue
            assert abs(target(lux, preferences) - expected) <= 1, (taught, level, lux)


def test_curve_never_decreases_and_newest_lesson_is_exact():
    chance = random.Random(1)
    for _ in range(300):
        preferences: tuple = ()
        for _ in range(chance.randint(1, 8)):
            lux = chance.choice((chance.randint(0, 20), chance.randint(0, 1500)))
            preferences = ab.learn_preference(
                preferences, lux, chance.randint(0, NORM), CFG)
        samples = sorted({*range(40), *range(40, 1700, 13),
                          *(lux for lux, _ in preferences)})
        values = [target(lux, preferences) for lux in samples]
        assert all(b >= a for a, b in pairwise(values)), preferences
        newest_lux, newest = preferences[-1]
        assert target(newest_lux, preferences) == newest, preferences


def test_an_anchor_never_overrides_a_lesson_at_the_same_lux():
    # The default reaches 85% at exactly 525 lux, where another lesson sits.
    assert target(525, ((525, 9500), (5, 8500))) == 9500


def test_newest_lesson_wins_without_rewriting_older_ones():
    older = ((10, 1000), (600, 6500), (100, 3500))
    preferences = ab.learn_preference(older, 350, 2500, CFG)
    assert preferences == (*older, (350, 2500))
    assert [target(lux, preferences) for lux in (10, 100, 350, 600)] == [
        1000, 2500, 2500, 6500]


def test_lessons_the_daemon_cannot_tell_apart_merge():
    points = ((500, 5100), (0, 700))
    assert ab.learn_preference(points, 600, 5600, CFG) == ((0, 700), (600, 5600))
    assert ab.learn_preference(points, 601, 5600, CFG) == (*points, (601, 5600))
    assert ab.learn_preference(((1, 800),), 3, 900, CFG) == ((3, 900),)
    # Darkness is its own lesson.
    assert ab.learn_preference(((1, 800),), 0, 400, CFG) == ((1, 800), (0, 400))
    assert ab.learn_preference(((0, 700),), 0, 400, CFG) == ((0, 400),)


def test_lessons_respect_floor_and_maximum():
    preferences = ab.learn_preference((), 5, 0, CFG)
    preferences = ab.learn_preference(preferences, 700, NORM + 1, CFG)
    assert preferences == ((5, CFG.floor), (700, NORM))


# ---------------------------------------------------------------------------
# Manual adjustments
# ---------------------------------------------------------------------------

def test_drift_below_the_threshold_is_not_an_adjustment():
    hardware, state = rig(lux=100, at_raw=200)
    preferences = state.preferences
    for drift in [0, 1, 2, 1, 0, -1, -2, -1] * 16 + [3] * 20:
        hardware.raw = 200 + drift
        state = run(state, hardware, 1)
        assert state.divergence_count == 0 and state.last_raw == 200
    assert state.preferences == preferences and hardware.writes == 0


def test_an_adjustment_needs_three_consecutive_samples():
    hardware, state = rig(lux=100, at_raw=200)
    preferences = state.preferences
    hardware.raw = 260
    state = run(state, hardware, 2)
    assert state.divergence_count == 2 and state.preferences == preferences
    hardware.raw = 200  # recovered: start over
    state = run(state, hardware, 1)
    assert state.divergence_count == 0
    hardware.raw = 200 + CFG.manual_raw_delta
    state = run(state, hardware, 2)
    assert state.preferences == preferences and state.last_raw == 200
    state = run(state, hardware, 1)
    assert state.preferences == ((100, norm(204)),)
    assert (state.current, state.last_raw) == (norm(204), 204)
    assert state.light.pinned and hardware.writes == 0


def test_settle_grace_defers_counting():
    hardware, state = rig(lux=100, at_raw=200, since_write=0)
    preferences = state.preferences
    hardware.raw = 260
    state = run(state, hardware, CFG.manual_settle_grace)
    assert state.divergence_count == 0 and state.preferences == preferences
    state = run(state, hardware, CFG.manual_divergence_ticks)
    assert state.preferences != preferences and state.last_raw == 260


def test_adjustment_during_a_fade_is_not_overwritten():
    hardware, state = rig(lux=2)
    state = feed(state, hardware, [700] * 8)
    assert hardware.writes > 0
    hardware.raw = 50
    for _ in range(CFG.manual_settle_grace + CFG.manual_divergence_ticks + 30):
        state = run(state, hardware, 1)
        assert hardware.raw == 50
    assert state.preferences == ((700, norm(50)),)


def test_fade_proceeds_during_grace_when_nothing_changed():
    hardware, state = rig(lux=2, since_write=0)
    feed(state, hardware, [700] * 10)
    assert hardware.writes > 0


def test_first_tick_adopts_without_writing_and_has_no_grace():
    hardware = ab.SimHardware(lux=2, raw=90)
    state = run(ab.ControlState(norm(85)), hardware, 1)
    assert (state.last_raw, state.current) == (90, norm(90))
    assert state.ticks_since_write is None and hardware.writes == 0
    hardware.lux, hardware.raw = 2, 100
    state = run(state, hardware, CFG.manual_divergence_ticks)
    assert state.last_raw == 100


def test_failed_sensor_read_never_accepts_an_adjustment():
    hardware, state = rig(lux=100, at_raw=200)
    preferences = state.preferences
    hardware.raw = 260
    state = run(state, hardware, 2)
    hardware.lux = None
    state = run(state, hardware, 20)
    assert state.preferences == preferences and state.last_raw == 200
    hardware.lux = 100
    state = run(state, hardware, CFG.manual_divergence_ticks)
    assert state.preferences != preferences and state.last_raw == 260


def test_same_raw_value_is_not_rewritten():
    hardware = ab.SimHardware(lux=100, raw=1, max_raw=3)
    state = ab.ControlState(1000, light=ab.Light(100, 100), last_raw=1,
                            ticks_since_write=99)
    state = run(state, hardware, 1)
    assert state.current > 1000 and hardware.writes == 0
    assert state.ticks_since_write == 100


def test_removing_a_flashlight_during_confirmation_keeps_both_lessons():
    hardware, state = rig(lux=0, at_raw=76)
    hardware.raw = 34
    state = run(state, hardware, CFG.manual_divergence_ticks)
    low = norm(34)
    assert state.preferences[-1] == (0, low)
    state = feed(state, hardware, [1500] * 60)
    assert hardware.raw > 450
    state = feed(state, hardware, [1500])
    hardware.raw = 260
    state = feed(state, hardware, [1500])
    state = feed(state, hardware, [0] * 40)
    assert state.preferences[-1] == (1500, norm(260))
    state = feed(state, hardware, [0] * 200)  # includes the ten second dark wait
    assert abs(hardware.raw - 34) <= 1        # the deadband is half a raw step


def test_adjustment_after_lights_off_is_not_undone():
    for wait in (3, 15, 50, 90):
        hardware, state = rig(lux=100)
        state = feed(state, hardware, [0] * wait)
        hardware.raw = 150
        state = feed(state, hardware, [0] * 300)
        assert hardware.raw == 150, wait


def test_adjustment_in_a_settled_dark_room_is_filed_under_darkness():
    hardware, state = rig(lux=100)
    state = feed(state, hardware, [0] * 50)
    hardware.raw = 150
    state = feed(state, hardware, [0] * 60)
    assert state.preferences == ((0, norm(150)),)


def test_a_single_dark_sample_does_not_file_a_lesson_under_darkness():
    hardware, state = rig(lux=100)
    hardware.raw = 150
    state = feed(state, hardware, [0] * 60)
    assert state.preferences == ((1, norm(150)),)


def test_held_setting_ignores_small_changes_and_yields_to_large_ones():
    hardware, state = rig(lux=1)
    hardware.raw = 120
    state = run(state, hardware, CFG.manual_divergence_ticks)
    assert state.preferences == ((1, norm(120)),)
    state = feed(state, hardware, [0, 1, 2] * 50 + [0] * 300)
    assert hardware.raw == 120 and hardware.writes == 0
    state = feed(state, hardware, [1000] * 100)
    assert hardware.raw == MAX_RAW and not state.light.pinned


# ---------------------------------------------------------------------------
# Failing writes
# ---------------------------------------------------------------------------

def test_failed_write_advances_nothing():
    hardware, state = rig(lux=2)
    hardware.fail_writes = True
    after = feed(state, hardware, [700] * 20)
    assert (after.current, after.last_raw) == (state.current, state.last_raw)
    assert after.preferences == state.preferences and hardware.writes == 0


def test_failing_writes_back_off_and_log_sparingly():
    hardware, state = rig(lux=2)
    hardware.fail_writes = True
    ab.EVENTS.clear()
    state = feed(state, hardware, [700] * 4000)  # 400 seconds
    assert 8 <= hardware.attempts <= 14
    assert len(events_containing("write failed")) == 2
    hardware.fail_writes = False
    state = feed(state, hardware, [700] * 900)
    assert state.write_failures == 0 and hardware.raw == raw(target(700))
    assert len(events_containing("works again")) == 1


def test_huge_failure_count_does_not_overflow():
    hardware, state = rig(lux=2)
    hardware.fail_writes = True
    state = ab.replace(state, write_failures=100_000)
    state, _ = ab.write(state, hardware, CFG, 100, 2000)
    assert state.retry_ticks == 600


def test_sysfs_is_tried_every_time_with_brightnessctl_as_fallback():
    calls = []

    def refuse(command, **_):
        calls.append(command)
        return ab.subprocess.CompletedProcess(command, 1, "", "not permitted")

    real_run, ab.subprocess.run = ab.subprocess.run, refuse
    try:
        with tempfile.TemporaryDirectory() as directory:
            hardware = ab.Hardware("", "fake", directory + "/missing", MAX_RAW, False)
            assert hardware.set_raw(20) is None and hardware.error == "not permitted"
            hardware.backlight_dir = directory  # sysfs becomes writable
            assert hardware.set_raw(20) == 20 and hardware.sysfs_write
            assert len(calls) == 1
    finally:
        ab.subprocess.run = real_run


# ---------------------------------------------------------------------------
# Idle dim
# ---------------------------------------------------------------------------

def test_idle_dim_fades_to_ten_percent_and_restores_in_one_write():
    hardware, state = rig(lux=100)
    before = hardware.raw
    state = run(state, hardware, 1, dim=True)
    assert before > hardware.raw > raw(1000)  # a fade, not a jump
    state = run(state, hardware, 100, dim=True)
    assert hardware.raw == raw(1000) and state.preferences == ()
    writes = hardware.writes
    state = run(state, hardware, 1)
    assert hardware.raw == before and hardware.writes == writes + 1
    assert not state.dimmed


def test_idle_dim_never_brightens():
    hardware, state = rig(lux=1)
    run(state, hardware, 100, dim=True)
    assert hardware.writes == 0


def test_touching_brightness_while_dimmed_wakes_without_teaching():
    hardware, state = rig(lux=100)
    before = hardware.raw
    state = run(state, hardware, 100, dim=True)
    hardware.raw = 80
    state = run(state, hardware, 1, dim=True)
    assert state.woke and hardware.raw == before and state.preferences == ()


def test_waking_in_different_light_uses_the_new_light():
    hardware, state = rig(lux=100)
    state = run(state, hardware, 100, dim=True)
    hardware.lux = 1000
    state = run(state, hardware, 20, dim=True)
    assert hardware.raw == raw(1000)
    run(state, hardware, 1)
    assert hardware.raw == MAX_RAW


def test_dead_sensor_does_not_leave_the_screen_dimmed():
    hardware, state = rig(lux=100)
    before = hardware.raw
    state = run(state, hardware, 100, dim=True)
    hardware.lux = None
    run(state, hardware, 1)
    assert hardware.raw == before


# ---------------------------------------------------------------------------
# Files, status, simulate
# ---------------------------------------------------------------------------

def test_lessons_round_trip_and_bad_files_load_empty():
    with isolated_env():
        path = ab.preference_path()
        assert ab.load_preferences(path) == ()
        points = ((0, 700), (1500, 5100), (500, 6400))
        ab.save_preferences(path, points)
        assert ab.load_preferences(path) == points
        assert json.loads(path.read_text())["version"] == 2
        path.write_text('{"version": 1, "preferences": [[0, 700], [500, 5100]]}')
        assert ab.load_preferences(path) == ((0, 700), (500, 5100))
        path.write_text("{not json")
        assert ab.load_preferences(path) == ()


def test_commands_toggle_runtime_flags():
    with isolated_env():
        for command, name, present in ((["dim"], "dim", True),
                                       (["undim"], "dim", False),
                                       (["debug", "on"], "debug", True),
                                       (["debug", "off"], "debug", False)):
            assert ab.main(command) == 0
            assert (ab.runtime_dir() / name).exists() is present


def test_status_reads_the_daemon_snapshot():
    with isolated_env():
        hardware, state = rig(lux=100)
        data = ab.snapshot(state, hardware, CFG, False)
        ab.write_json(ab.runtime_dir() / "status.json", data)
        report = ab.status_report(CFG)
        assert report["running"] and report["daemon"]["level"] == 100
        text = ab.render_status(report)
        assert "following the light" in text and "screen set for 100 lux" in text
        data["time"] -= 60
        ab.write_json(ab.runtime_dir() / "status.json", data)
        report = ab.status_report(CFG)
        assert not report["running"]
        assert "NOT RUNNING" in ab.render_status(report)


def test_unwritable_status_is_logged_once_not_every_tick():
    ticks = []

    def sleep(_):
        ticks.append(None)
        if len(ticks) > 100:
            raise StopIteration

    def refuse(path, data):
        raise OSError("disk full")

    real = {name: vars(ab)[name] for name in ("time", "signal", "write_json")}
    vars(ab).update(
        time=SimpleNamespace(sleep=sleep, time=time.time, monotonic=time.monotonic),
        signal=SimpleNamespace(signal=lambda *_: None, SIGTERM=0, SIGINT=0),
        write_json=refuse)
    ab.EVENTS.clear()
    try:
        with isolated_env(), contextlib.suppress(StopIteration):
            ab.run(ab.SimHardware(lux=100, raw=204), CFG)
    finally:
        vars(ab).update(real)
    assert len(events_containing("cannot write status")) == 1


def test_simulate_drives_the_real_controller():
    lines = []
    steps = ab.parse_scenario("100:5,set=80,100:5,0/1@1:20,dim,0:5,undim,0:1")
    state, hardware = ab.simulate(steps, (), CFG, out=lines.append)
    assert state.preferences == ((100, norm(raw(8000))),)
    assert any("manual brightness change" in line for line in lines)
    assert any("idle dim on" in line for line in lines)
    # The 100 lux lesson does not reach down to 1 lux.
    assert abs(hardware.raw - raw(target(1))) <= 1


def test_simulate_rejects_bad_scenarios():
    for text in ("100", "0/1:5", "100@1:5", "0/1@0:5", "100:0", "set=40", "x:1"):
        try:
            ab.parse_scenario(text)
        except ValueError:
            continue
        raise AssertionError(f"accepted {text!r}")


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

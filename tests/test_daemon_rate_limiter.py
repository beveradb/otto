"""Tests for the rolling-hour Pushbullet rate limiter."""
from otto.daemon import rate_limiter


def test_under_limit_allows():
    rl = rate_limiter.RollingHourLimiter(limit=3, now_fn=lambda: 1000.0)
    assert rl.try_consume()
    assert rl.try_consume()
    assert rl.try_consume()


def test_at_limit_rejects():
    rl = rate_limiter.RollingHourLimiter(limit=3, now_fn=lambda: 1000.0)
    rl.try_consume(); rl.try_consume(); rl.try_consume()
    assert not rl.try_consume()


def test_after_one_hour_window_clears():
    clock = [1000.0]
    rl = rate_limiter.RollingHourLimiter(limit=3, now_fn=lambda: clock[0])
    rl.try_consume(); rl.try_consume(); rl.try_consume()
    assert not rl.try_consume()
    clock[0] = 1000.0 + 3601  # 1 hr + 1 sec later
    assert rl.try_consume()


def test_state_persists_via_load_dump():
    clock = [1000.0]
    rl = rate_limiter.RollingHourLimiter(limit=3, now_fn=lambda: clock[0])
    rl.try_consume(); rl.try_consume()
    timestamps = rl.dump()
    rl2 = rate_limiter.RollingHourLimiter(limit=3, now_fn=lambda: clock[0], load=timestamps)
    assert rl2.try_consume()  # 3rd one allowed
    assert not rl2.try_consume()  # 4th rejected


def test_dump_prunes_old_entries():
    clock = [4500.0]
    rl = rate_limiter.RollingHourLimiter(
        limit=10, now_fn=lambda: clock[0], load=[100.0, 200.0, 4400.0],
    )
    # cutoff = 4500 - 3600 = 900; 100/200 stale, 4400 fresh
    timestamps = rl.dump()
    assert len(timestamps) == 1
    assert timestamps[0] == 4400.0

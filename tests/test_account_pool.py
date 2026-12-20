"""Unit tests for AccountPool configuration, selection, and persistence."""
import threading
import time

import pytest

from account_pool import AccountPool


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """Use an isolated store and clear account-related environment values."""
    monkeypatch.setenv("ACCOUNT_STORE_PATH", str(tmp_path / "accounts.json"))
    for name in [
        "DEEPSEEK_TOKEN", "DEEPSEEK_COOKIES", "DEEPSEEK_EMAIL", "DEEPSEEK_PROXY",
        "DEEPSEEK_JITTER_SECS", "DEEPSEEK_RATE_LIMIT_RETRY_DELAYS",
    ]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ACCOUNT_RECOVERY_DELAY_SECONDS", "0")
    for i in range(1, 6):
        for suffix in ["TOKEN", "COOKIES", "EMAIL", "PROXY"]:
            monkeypatch.delenv(f"DEEPSEEK_{suffix}_{i}", raising=False)
    return monkeypatch


def _pool():
    return AccountPool()


def test_env_credentials_are_ignored(clean_env):
    """Only the account store and account management API configure accounts."""
    clean_env.setenv("DEEPSEEK_TOKEN", "legacy-token")
    clean_env.setenv("DEEPSEEK_COOKIES", "legacy-cookie")
    clean_env.setenv("DEEPSEEK_EMAIL", "legacy-account")
    clean_env.setenv("DEEPSEEK_TOKEN_1", "numbered-token")
    clean_env.setenv("DEEPSEEK_COOKIES_1", "numbered-cookie")
    clean_env.setenv("DEEPSEEK_EMAIL_1", "numbered-account")

    pool = _pool()

    assert pool.get_all() == []
    assert pool.stats() == {"total": 0, "idle": 0, "busy": 0, "error": 0}
    assert pool.acquire() is None


def test_acquire_uses_configured_accounts_in_round_robin_order(clean_env):
    pool = _pool()
    first = pool.add(token="first-token", cookies="first-cookie", email="first")
    second = pool.add(token="second-token", cookies="second-cookie", email="second")

    acquired_first = pool.acquire()
    acquired_second = pool.acquire()

    assert acquired_first.id == first.id
    assert acquired_second.id == second.id
    assert pool.acquire() is None
    pool.release(acquired_first)
    pool.release(acquired_second)


def test_acquire_by_id_only_returns_configured_account(clean_env):
    pool = _pool()
    account = pool.add(token="pool-token", cookies="pool-cookie", email="pool")

    acquired = pool.acquire_by_id(account.id)

    assert acquired is account
    assert pool.acquire_by_id("missing-account") is None
    pool.release(acquired)


def test_accounts_are_editable_and_removable(clean_env):
    pool = _pool()
    account = pool.add(token="old-token", cookies="old-cookie", email="before")

    updated = pool.update(account.id, token="new-token", cookies="new-cookie", email="after")
    assert updated.token == "new-token"
    assert updated.cookies == "new-cookie"
    assert updated.email == "after"
    assert "read_only" not in updated.to_dict()

    assert pool.remove_by_id(account.id) is True
    assert pool.get_all() == []


def test_account_persists_across_pool_reload(clean_env):
    pool = _pool()
    account = pool.add(token="persist-token", cookies="persist-cookie", email="persisted")

    pool2 = _pool()
    assert [item["id"] for item in pool2.get_all()] == [account.id]
    assert pool2.remove_by_id(account.id) is True

    pool3 = _pool()
    assert pool3.get_all() == []


def _wait_until(predicate, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_background_recover_restores_healthy_account_to_idle(clean_env, monkeypatch):
    pool = _pool()
    account = pool.add(token="recover-token", cookies="recover-cookie", email="recover")
    monkeypatch.setattr(pool, "check_health", lambda acct: True)

    pool.mark_error(account, "fail-0")

    assert _wait_until(lambda: account.state == "idle")
    assert account.error_count == 0
    assert account.last_error == ""
    acquired = pool.acquire()
    assert acquired is account
    pool.release(acquired)


def test_background_recover_does_not_spawn_duplicate_threads(clean_env, monkeypatch):
    pool = _pool()
    account = pool.add(token="dup-token", cookies="dup-cookie", email="dup")
    started = []
    release = threading.Event()

    def blocked_health(acct):
        started.append(acct.id)
        release.wait(2)
        return False

    monkeypatch.setattr(pool, "check_health", blocked_health)

    pool.mark_error(account, "fail-0")
    for i in range(1, 5):
        pool.mark_error(account, f"fail-{i}")

    assert _wait_until(lambda: len(started) == 1)
    time.sleep(0.05)
    assert started == [account.id]
    release.set()
    # Failed probes keep the account in `_recovering` across backoff so a
    # concurrent mark_error() cannot start a second short-delay probe.
    time.sleep(0.05)
    assert started == [account.id]
    assert account.id in pool._recovering
    pool.remove_by_id(account.id)
    assert _wait_until(lambda: account.id not in pool._recovering)


class _GapLock:
    """Release hook used to open the post-health recovery window."""

    def __init__(self, inner, on_release):
        self._inner = inner
        self._on_release = on_release

    def acquire(self, *args, **kwargs):
        return self._inner.acquire(*args, **kwargs)

    def release(self):
        self._inner.release()
        self._on_release()

    def locked(self):
        return self._inner.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def test_background_recover_does_not_clobber_concurrent_acquire(clean_env, monkeypatch):
    pool = _pool()
    account = pool.add(token="race-token", cookies="race-cookie", email="toctou")
    original_fp = account.fingerprint
    health_returned = threading.Event()
    raced = {"done": False}

    def healthy(_acct):
        health_returned.set()
        return True

    def on_release():
        if raced["done"] or not health_returned.is_set():
            return
        if account.state == "error" and account.fingerprint == original_fp:
            raced["done"] = True
            pool.update(account.id, token="new-token", cookies="new-cookie")
            acquired = pool.acquire()
            assert acquired is account
            assert account.state == "busy"

    monkeypatch.setattr(pool, "check_health", healthy)
    pool._lock = _GapLock(pool._lock, on_release)

    pool.mark_error(account, "fail-0")

    assert _wait_until(lambda: account.id not in pool._recovering)
    # The recovery reset now happens under the same lock as the state check,
    # so the unlocked error window must not appear.
    assert raced["done"] is False
    assert account.state == "idle"
    pool.update(account.id, token="new-token", cookies="new-cookie")
    acquired = pool.acquire()
    assert acquired is account
    assert account.state == "busy"
    pool.release(acquired)


def test_background_recover_reset_holds_pool_lock(clean_env, monkeypatch):
    pool = _pool()
    account = pool.add(token="lock-token", cookies="lock-cookie", email="lock")
    held = []
    original = pool._mark_recovered_locked

    def wrapped(acct):
        held.append(pool._lock.locked())
        original(acct)

    monkeypatch.setattr(pool, "check_health", lambda acct: True)
    monkeypatch.setattr(pool, "_mark_recovered_locked", wrapped)
    pool.mark_error(account, "fail-0")
    assert _wait_until(lambda: account.state == "idle")
    assert held == [True]


def test_failed_recover_thread_start_clears_recovering(clean_env, monkeypatch):
    pool = _pool()
    account = pool.add(token="start-token", cookies="start-cookie", email="start")

    real_start = threading.Thread.start

    def boom(self):
        if getattr(self, "_target", None) == pool._background_recover:
            raise RuntimeError("thread start failed")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", boom)
    with pytest.raises(RuntimeError, match="thread start failed"):
        pool.mark_error(account, "fail-0")
    assert account.id not in pool._recovering


def test_credential_update_during_recovery_is_respected(clean_env, monkeypatch):
    pool = _pool()
    account = pool.add(token="old-token", cookies="old-cookie", email="race")
    entered = threading.Event()
    release = threading.Event()

    def stale_health(acct):
        entered.set()
        release.wait(2)
        return False

    monkeypatch.setattr(pool, "check_health", stale_health)
    pool.mark_error(account, "fail-0")
    assert entered.wait(2)

    pool.update(account.id, token="new-token", cookies="new-cookie")
    assert account.state == "idle"
    release.set()
    assert _wait_until(lambda: account.id not in pool._recovering)
    assert account.state == "idle"
    assert account.token == "new-token"
    assert account.error_count == 0


def test_health_check_closes_temporary_adapter(clean_env, monkeypatch):
    closed = []

    class _Probe:
        def __init__(self, token, cookies, proxy=None, impersonate=None):
            self.token = token

        def create_session(self):
            return "probe-close"

        def delete_chat_sessions(self, session_ids, account_id=None):
            return None

        def forget_created_sessions(self, session_ids):
            return None

        def close(self):
            closed.append(self.token)

    monkeypatch.setattr("account_pool.DeepSeekAdapter", _Probe)
    pool = _pool()
    account = pool.add(token="health-token", cookies="health-cookie", email="health")
    assert pool.check_health(account) is True
    assert closed == ["health-token"]


def test_single_mark_error_schedules_recovery(clean_env, monkeypatch):
    pool = _pool()
    account = pool.add(token="once-token", cookies="once-cookie", email="once")
    probe_started = threading.Event()
    allow_probe = threading.Event()

    def blocked_health(acct):
        probe_started.set()
        allow_probe.wait(2)
        return True

    monkeypatch.setattr(pool, "check_health", blocked_health)

    pool.mark_error(account, "transient challenge")

    assert account.state == "error"
    assert account.error_count == 1
    assert probe_started.wait(2)
    allow_probe.set()
    assert _wait_until(lambda: account.state == "idle")
    assert account.error_count == 0
    acquired = pool.acquire()
    assert acquired is account
    pool.release(acquired)


def test_acquire_wait_succeeds_after_release(clean_env):
    pool = _pool()
    account = pool.add(token="wait-token", cookies="wait-cookie", email="wait")
    held = pool.acquire()
    assert held is account

    released = threading.Event()

    def releaser():
        time.sleep(0.05)
        pool.release(held)
        released.set()

    worker = threading.Thread(target=releaser)
    worker.start()
    acquired = pool.acquire_wait(timeout=1.0)
    worker.join(1)
    assert released.is_set()
    assert acquired is account
    pool.release(acquired)


def test_acquire_wait_honors_cancel(clean_env):
    pool = _pool()
    account = pool.add(token="cancel-token", cookies="cancel-cookie", email="cancel")
    held = pool.acquire()
    assert held is account
    cancel = threading.Event()

    def cancel_soon():
        time.sleep(0.05)
        cancel.set()

    threading.Thread(target=cancel_soon).start()
    started = time.time()
    assert pool.acquire_wait(timeout=2.0, cancel_event=cancel) is None
    assert time.time() - started < 0.5
    assert account.state == "busy"
    pool.release(held)


def test_acquire_wait_returns_immediately_when_empty_or_error(clean_env):
    pool = _pool()
    started = time.time()
    assert pool.acquire_wait(timeout=1.0) is None
    assert time.time() - started < 0.3

    account = pool.add(token="err-token", cookies="err-cookie", email="err")
    account.state = "error"
    started = time.time()
    assert pool.acquire_wait(timeout=1.0) is None
    assert time.time() - started < 0.3


def test_stale_release_does_not_free_later_holder(clean_env, monkeypatch):
    pool = _pool()
    account = pool.add(token="lease-token", cookies="lease-cookie", email="lease")
    monkeypatch.setattr(pool, "check_health", lambda acct: True)

    first = pool.acquire()
    first_lease = first.lease_id
    pool.mark_error(first, "request-1 failed", lease=first_lease)
    assert _wait_until(lambda: account.state == "idle")

    second = pool.acquire()
    assert second is account
    assert account.state == "busy"
    second_lease = second.lease_id
    assert second_lease != first_lease

    pool.release(first, lease=first_lease)
    assert account.state == "busy"
    assert pool.acquire() is None

    pool.mark_error(first, "stale mark", lease=first_lease)
    assert account.state == "busy"

    pool.release(second, lease=second_lease)
    assert account.state == "idle"
    third = pool.acquire()
    assert third is account
    pool.release(third, lease=third.lease_id)


def test_release_without_lease_keeps_legacy_direct_call(clean_env):
    pool = _pool()
    account = pool.add(token="legacy-token", cookies="legacy-cookie", email="legacy")
    acquired = pool.acquire()
    assert acquired is account
    pool.release(acquired)
    assert account.state == "idle"


def test_remove_stops_scheduled_background_recovery(clean_env, monkeypatch):
    clean_env.setenv("ACCOUNT_RECOVERY_DELAY_SECONDS", "0.4")
    pool = _pool()
    account = pool.add(token="remove-token", cookies="remove-cookie", email="remove")
    probes = []

    def record_probe(acct):
        probes.append(acct.id)
        return False

    monkeypatch.setattr(pool, "check_health", record_probe)
    pool.mark_error(account, "fail-0")
    assert account.id in pool._recovering
    assert pool.remove_by_id(account.id) is True
    assert account.id not in pool._recovering
    time.sleep(0.6)
    assert probes == []
    assert account.id not in pool._recovering
    assert pool.get_all() == []


def test_remove_stops_active_background_recovery(clean_env, monkeypatch):
    pool = _pool()
    account = pool.add(token="active-token", cookies="active-cookie", email="active")
    probes = []
    entered = threading.Event()
    release = threading.Event()

    def blocked_health(acct):
        probes.append(acct.id)
        entered.set()
        release.wait(2)
        return False

    monkeypatch.setattr(pool, "check_health", blocked_health)
    pool.mark_error(account, "fail-0")
    assert entered.wait(2)
    assert account.id in pool._recovering
    assert pool.remove_by_id(account.id) is True
    assert account.id not in pool._recovering
    release.set()
    time.sleep(0.2)
    assert probes == [account.id]
    assert account.id not in pool._recovering


def test_mark_error_during_recovery_backoff_does_not_spawn_duplicate(clean_env, monkeypatch):
    pool = _pool()
    account = pool.add(token="backoff-token", cookies="backoff-cookie", email="backoff")
    started = []
    first_done = threading.Event()

    def failing_health(acct):
        started.append(acct.id)
        first_done.set()
        return False

    monkeypatch.setattr(pool, "check_health", failing_health)
    monkeypatch.setattr("account_pool._recovery_retry_delay_seconds", lambda error_count: 0.4)

    pool.mark_error(account, "fail-0")
    assert first_done.wait(2)
    assert _wait_until(lambda: len(started) == 1)
    assert account.id in pool._recovering
    pool.mark_error(account, "fail-during-backoff")
    time.sleep(0.1)
    assert started == [account.id]
    pool.remove_by_id(account.id)
    assert _wait_until(lambda: account.id not in pool._recovering)


@pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "Inf", "+Infinity"])
def test_nonfinite_recovery_delay_falls_back_to_default(monkeypatch, raw):
    from account_pool import _recovery_delay_seconds

    monkeypatch.setenv("ACCOUNT_RECOVERY_DELAY_SECONDS", raw)
    assert _recovery_delay_seconds() == 0.5

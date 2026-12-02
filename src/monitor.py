"""PeripheralHub Background Monitoring Engine & Cache Manager.

Periodically queries all adapters, caches state atomically to disk,
and triggers notifications when battery thresholds are crossed.
"""

from __future__ import annotations
import os
import json
import time
import fcntl
import inspect
import signal
import logging
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple

from .battery import DeviceState
from .devices.base import BasePeripheralAdapter
from .devices.attack_shark import AttackSharkAdapter
from .devices.aula_f75 import AulaF75Adapter
from .devices.razer_barracuda import RazerBarracudaAdapter
from .notifications import NotificationManager

logger = logging.getLogger("peripheralhub")


def get_cache_dir() -> Path:
    """Return user cache directory for PeripheralHub state."""
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    cache_dir = base / "peripheralhub"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def get_cache_file() -> Path:
    return get_cache_dir() / "state.json"


def get_pid_file() -> Path:
    return get_cache_dir() / "daemon.pid"


def get_lock_file() -> Path:
    return get_cache_dir() / "poll.lock"


@contextmanager
def _poll_lock():
    """Serialize hardware polling across daemon and CLI invocations."""
    lock_path = get_lock_file()
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def get_running_daemon_pid() -> Optional[int]:
    """Return the PID of the running daemon if alive, else None."""
    pid_file = get_pid_file()
    if not pid_file.exists():
        return None
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        if pid <= 0:
            return None
        os.kill(pid, 0)
        return pid
    except (ValueError, ProcessLookupError, OSError):
        return None


def trigger_daemon_poll(timeout: float = 4.0) -> bool:
    """Ask the running daemon via SIGUSR1 to perform an immediate poll.

    Returns True if the daemon acknowledged and updated the cache within timeout.
    """
    pid = get_running_daemon_pid()
    if pid is None:
        return False

    _, prev_ts = PeripheralMonitor.load_cache_with_meta()
    prev_ts = prev_ts or 0.0

    try:
        os.kill(pid, signal.SIGUSR1)
    except OSError:
        return False

    deadline = time.time() + timeout
    while time.time() < deadline:
        _, new_ts = PeripheralMonitor.load_cache_with_meta()
        if new_ts is not None and new_ts > prev_ts:
            return True
        time.sleep(0.05)

    return False


class PeripheralMonitor:
    """Orchestrates hardware adapters, caching, and notification triggers."""

    def __init__(self, adapters: Optional[List[BasePeripheralAdapter]] = None, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}
        if adapters is None:
            kb_interval = self.config.get("keyboard_query_interval", 600)
            kb_idle = self.config.get("keyboard_idle_threshold", 45)
            kb_sleep = self.config.get("keyboard_sleep_threshold", 90)
            self.adapters: List[BasePeripheralAdapter] = [
                AttackSharkAdapter(),
                AulaF75Adapter(query_interval=kb_interval, idle_threshold=kb_idle, sleep_threshold=kb_sleep),
                RazerBarracudaAdapter(),
            ]
        else:
            self.adapters = adapters

        self.notifications = NotificationManager(config=self.config)
        self._running = False
        self._wake_event = threading.Event()
        self._seed_adapters_from_cache()

    def _seed_adapters_from_cache(self) -> None:
        """Seed in-memory adapter cache from disk so one-shot polls keep sleeping battery levels."""
        cached, _ = self.load_cache_with_meta()
        if not cached:
            return
        for adapter in self.adapters:
            state = cached.get(adapter.device_id)
            if not state:
                continue
            if getattr(adapter, "_cached_battery", None) is None and state.battery_percentage is not None:
                adapter._cached_battery = state.battery_percentage
            if getattr(adapter, "_last_reading", None) is None and state.last_reading_time is not None:
                adapter._last_reading = state.last_reading_time

    @staticmethod
    def _call_adapter_poll(adapter: BasePeripheralAdapter, force: bool) -> DeviceState:
        sig = inspect.signature(adapter.poll)
        if "force" in sig.parameters:
            return adapter.poll(force=force)
        return adapter.poll()

    def poll_all(self, force: bool = False) -> Dict[str, DeviceState]:
        """Poll all configured peripheral adapters and update cache."""
        states: Dict[str, DeviceState] = {}
        with _poll_lock():
            for adapter in self.adapters:
                try:
                    state = self._call_adapter_poll(adapter, force=force)
                    states[adapter.device_id] = state
                    self.notifications.check_and_notify(state)
                except Exception as e:
                    logger.error(f"Error polling adapter {adapter.device_id}: {e}")
                    states[adapter.device_id] = adapter.get_fallback_state(error=str(e))

            self.save_cache(states)
        return states

    def save_cache(self, states: Dict[str, DeviceState]):
        """Write current states to disk atomically as JSON."""
        cache_file = get_cache_file()
        temp_file = cache_file.with_suffix(".tmp")
        data = {
            "timestamp": time.time(),
            "devices": {dev_id: state.to_dict() for dev_id, state in states.items()},
        }
        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(temp_file, cache_file)
        except Exception as e:
            logger.error(f"Error saving state cache to {cache_file}: {e}")

    @classmethod
    def load_cache_with_meta(cls) -> Tuple[Optional[Dict[str, DeviceState]], Optional[float]]:
        """Load state and cache timestamp from disk. Returns (None, None) if missing/invalid."""
        cache_file = get_cache_file()
        if not cache_file.exists():
            return None, None
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            devices_raw = data.get("devices", {})
            states = {dev_id: DeviceState.from_dict(d) for dev_id, d in devices_raw.items()}
            ts = data.get("timestamp")
            return states, float(ts) if ts is not None else None
        except Exception as e:
            logger.debug(f"Error reading cache file {cache_file}: {e}")
            return None, None

    @classmethod
    def load_cached_states(cls) -> Optional[Dict[str, DeviceState]]:
        """Load state from disk cache. Returns None if cache does not exist or is invalid."""
        states, _ = cls.load_cache_with_meta()
        return states

    def run_daemon(self, interval: int = 30):
        """Run continuous monitoring daemon loop."""
        interval = max(1, int(interval))
        self._running = True
        self._wake_event.clear()
        pid_file = get_pid_file()
        force_next_poll = False

        logger.info(f"PeripheralHub daemon starting with {interval}s polling interval...")

        def _handle_stop(signum, frame):
            logger.info("Termination signal received. Exiting daemon...")
            self._running = False
            self._wake_event.set()

        def _handle_usr1(signum, frame):
            nonlocal force_next_poll
            logger.info("SIGUSR1 received. Scheduling immediate hardware poll...")
            force_next_poll = True
            self._wake_event.set()

        signal.signal(signal.SIGINT, _handle_stop)
        signal.signal(signal.SIGTERM, _handle_stop)
        if hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1, _handle_usr1)

        try:
            pid_file.write_text(str(os.getpid()), encoding="utf-8")
        except Exception as e:
            logger.warning(f"Could not write daemon PID file {pid_file}: {e}")

        try:
            while self._running:
                self._wake_event.clear()
                force = force_next_poll
                force_next_poll = False

                start_time = time.time()
                try:
                    self.poll_all(force=force)
                except Exception as e:
                    logger.error(f"Daemon polling loop error: {e}")

                if not self._running:
                    break

                elapsed = time.time() - start_time
                sleep_time = max(1.0, interval - elapsed)
                self._wake_event.wait(timeout=sleep_time)
        finally:
            try:
                if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    pid_file.unlink()
            except Exception:
                pass
            logger.info("PeripheralHub daemon stopped.")

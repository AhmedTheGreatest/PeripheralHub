"""Unit tests for PeripheralMonitor cache, locking, and adapter wiring."""

import time
import pytest
from src.battery import DeviceState, DeviceType, ChargingStatus
from src.devices.base import BasePeripheralAdapter
from src.monitor import PeripheralMonitor


def test_monitor_passes_keyboard_sleep_threshold(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monitor = PeripheralMonitor(
        config={
            "keyboard_query_interval": 300,
            "keyboard_idle_threshold": 20,
            "keyboard_sleep_threshold": 120,
        }
    )
    kb = next(a for a in monitor.adapters if a.device_id == "aula_f75")
    assert kb.query_interval == 300
    assert kb.idle_threshold == 20
    assert kb.sleep_threshold == 120


def test_monitor_cache_roundtrip_and_adapter_seeding(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    class CachingAdapter(BasePeripheralAdapter):
        def __init__(self):
            super().__init__("test_mouse", "Test Mouse", "M", DeviceType.MOUSE)
            self._cached_battery = None
            self._last_reading = None

        def is_receiver_present(self) -> bool:
            return True

        def poll(self, force: bool = False) -> DeviceState:
            return DeviceState(
                device_id=self.device_id,
                name=self.name,
                model=self.model,
                device_type=self.device_type,
                receiver_connected=True,
                device_connected=False,
                battery_percentage=self._cached_battery,
                last_reading_time=self._last_reading,
            )

    initial_state = DeviceState(
        device_id="test_mouse",
        name="Test Mouse",
        model="M",
        device_type=DeviceType.MOUSE,
        receiver_connected=True,
        device_connected=True,
        battery_percentage=77,
        charging_status=ChargingStatus.DISCHARGING,
        last_reading_time=1700000000.0,
    )
    # Save initial cache
    m1 = PeripheralMonitor(adapters=[CachingAdapter()])
    m1.save_cache({"test_mouse": initial_state})

    states, ts = PeripheralMonitor.load_cache_with_meta()
    assert states is not None and ts is not None
    assert states["test_mouse"].battery_percentage == 77

    # New monitor instance should seed _cached_battery from disk cache
    adapter = CachingAdapter()
    m2 = PeripheralMonitor(adapters=[adapter])
    assert adapter._cached_battery == 77
    assert adapter._last_reading == 1700000000.0

    polled = m2.poll_all()
    assert polled["test_mouse"].battery_percentage == 77


def test_monitor_does_not_swallow_internal_typeerror(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    class BrokenAdapter(BasePeripheralAdapter):
        def __init__(self):
            super().__init__("broken", "Broken", "B", DeviceType.MOUSE)
            self.calls = 0

        def is_receiver_present(self) -> bool:
            return True

        def poll(self, force: bool = False) -> DeviceState:
            self.calls += 1
            raise TypeError("internal bug")

    adapter = BrokenAdapter()
    monitor = PeripheralMonitor(adapters=[adapter])
    states = monitor.poll_all(force=True)
    assert adapter.calls == 1
    assert "internal bug" in (states["broken"].error_message or "")

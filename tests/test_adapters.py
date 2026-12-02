"""Unit tests for device adapters."""

from src.battery import DeviceState, DeviceType, ChargingStatus
from src.devices.base import BasePeripheralAdapter
from src.devices.attack_shark import AttackSharkAdapter
from src.devices.aula_f75 import AulaF75Adapter
from src.devices.razer_barracuda import RazerBarracudaAdapter


def test_base_adapter_fallback():
    class DummyAdapter(BasePeripheralAdapter):
        def is_receiver_present(self) -> bool:
            return False

        def poll(self) -> DeviceState:
            return self.get_fallback_state(receiver_present=False)

    adapter = DummyAdapter("dummy", "Dummy Device", "Model D", DeviceType.MOUSE)
    state = adapter.poll()
    assert state.device_id == "dummy"
    assert not state.receiver_connected
    assert not state.device_connected
    assert state.battery_percentage is None
    assert state.charging_status == ChargingStatus.UNKNOWN


def test_adapter_instantiation():
    mouse = AttackSharkAdapter()
    assert mouse.device_id == "attack_shark_x11"
    assert mouse.device_type == DeviceType.MOUSE

    kb = AulaF75Adapter()
    assert kb.device_id == "aula_f75"
    assert kb.device_type == DeviceType.KEYBOARD

    headset = RazerBarracudaAdapter()
    assert headset.device_id == "razer_barracuda_x"
    assert headset.device_type == DeviceType.HEADSET


def test_aula_f75_init_parameters():
    kb = AulaF75Adapter(query_interval=300, idle_threshold=30, sleep_threshold=60)
    assert kb.query_interval == 300
    assert kb.idle_threshold == 30
    assert kb.sleep_threshold == 60


def test_aula_f75_idle_skips_rf_query(monkeypatch):
    kb = AulaF75Adapter(query_interval=600, idle_threshold=45)
    kb._cached_battery = 85
    kb._last_reading = 1000.0

    # Mock receiver present
    monkeypatch.setattr(kb, "_find_hidraw_path", lambda interface="INPUT1": ("/dev/dummy", True))
    # Mock activity: not active, not asleep (idle between 45s and 90s)
    monkeypatch.setattr(kb, "_check_activity", lambda: (False, False))

    query_called = False
    def mock_send_query(path):
        nonlocal query_called
        query_called = True
        return 90, True

    monkeypatch.setattr(kb, "_send_query", mock_send_query)

    state = kb.poll(force=False)
    assert not query_called, "RF query should be skipped when keyboard is idle"
    assert state.device_connected is True
    assert state.battery_percentage == 85


def test_aula_f75_sleep_state(monkeypatch):
    kb = AulaF75Adapter(query_interval=600, idle_threshold=45, sleep_threshold=90)
    kb._cached_battery = 85
    kb._last_reading = 1000.0

    monkeypatch.setattr(kb, "_find_hidraw_path", lambda interface="INPUT1": ("/dev/dummy", True))
    # Mock activity: asleep (idle >= 90s)
    monkeypatch.setattr(kb, "_check_activity", lambda: (False, True))

    query_called = False
    monkeypatch.setattr(kb, "_send_query", lambda path: (90, True))

    state = kb.poll(force=False)
    assert state.device_connected is False
    assert state.battery_percentage == 85
    assert "sleeping" in (state.error_message or "").lower()


def test_aula_f75_force_triggers_query(monkeypatch):
    kb = AulaF75Adapter(query_interval=600, idle_threshold=45)
    kb._cached_battery = 85
    kb._last_reading = 1000.0

    monkeypatch.setattr(kb, "_find_hidraw_path", lambda interface="INPUT1": ("/dev/dummy", True))
    # Even if idle:
    monkeypatch.setattr(kb, "_check_activity", lambda: (False, False))

    query_called = False
    def mock_send_query(path):
        nonlocal query_called
        query_called = True
        return 95, True

    monkeypatch.setattr(kb, "_send_query", mock_send_query)

    state = kb.poll(force=True)
    assert query_called, "Force=True must trigger query"
    assert state.battery_percentage == 95
    assert state.device_connected is True


def test_aula_f75_prefers_wired_over_wireless(monkeypatch, tmp_path):
    sysfs = tmp_path / "hidraw"
    for name, vid, pid in [("hidraw0", "3554", "FA09"), ("hidraw1", "258A", "010C")]:
        uevent = sysfs / name / "device" / "uevent"
        uevent.parent.mkdir(parents=True)
        uevent.write_text(f"HID_ID=0003:0000{vid}:0000{pid}\nHID_PHYS=usb/input1\n")

    import os as _os
    real_exists = _os.path.exists
    kb = AulaF75Adapter()
    monkeypatch.setattr("src.devices.aula_f75.Path", lambda p: sysfs if p == "/sys/class/hidraw" else tmp_path / p)
    monkeypatch.setattr(
        "src.devices.aula_f75.os.path.exists",
        lambda p: True if isinstance(p, str) and p.startswith("/dev/hidraw") else real_exists(p),
    )

    path, is_wireless = kb._find_hidraw_path("INPUT1")
    assert path == "/dev/hidraw1"
    assert is_wireless is False


def test_razer_barracuda_updates_across_multiple_polls(monkeypatch):
    headset = RazerBarracudaAdapter()
    monkeypatch.setattr(headset, "_find_hidraw_path", lambda: "/dev/hidraw9")

    # Build helper for PI response frames
    def pi_frame(payload: bytes) -> bytes:
        return b"\x01\x80\x00PI" + payload.ljust(59, b"\x00")

    # Poll 1: Link=1, Bat=70%, Cable=0 (discharging)
    # Poll 2: Link=1, unrelated ack frame before Bat=65%, Cable=1 (charging)
    poll_responses = [
        [
            pi_frame(bytes([0x0E, 0x01, 0x02, 0x00, 0xE3, 0x01])),
            pi_frame(bytes([0x08, 0x02, 0x21, 0x01, 0x01, 70])),
            pi_frame(bytes([0x08, 0x03, 0x2A, 0x01, 0x01, 0x00])),
        ],
        [
            pi_frame(bytes([0x0E, 0x04, 0x02, 0x00, 0xE3, 0x01])),
            pi_frame(bytes([0x0E, 0x05, 0x02, 0x00, 0xE1, 0x00])),  # unrelated route ack first
            pi_frame(bytes([0x08, 0x06, 0x21, 0x01, 0x01, 65])),
            pi_frame(bytes([0x0E, 0x07, 0x02, 0x00, 0xE1, 0x00])),  # unrelated frame before cable
            pi_frame(bytes([0x08, 0x08, 0x2A, 0x01, 0x01, 0x01])),
        ],
    ]

    for resp_queue in poll_responses:
        queue = list(resp_queue)
        monkeypatch.setattr("src.devices.razer_barracuda.os.open", lambda p, f: 42)
        monkeypatch.setattr("src.devices.razer_barracuda.os.close", lambda fd: None)
        monkeypatch.setattr("src.devices.razer_barracuda.os.write", lambda fd, data: len(data))
        monkeypatch.setattr("src.devices.razer_barracuda.time.sleep", lambda s: None)

        drained = {"done": False}
        def fake_select(r, w, x, timeout=0):
            if not drained["done"]:
                drained["done"] = True
                return ([], [], [])
            return ([42], [], []) if queue else ([], [], [])

        monkeypatch.setattr("src.devices.razer_barracuda.select.select", fake_select)
        monkeypatch.setattr("src.devices.razer_barracuda.os.read", lambda fd, n: queue.pop(0))

        state = headset.poll()
        if resp_queue is poll_responses[0]:
            assert state.battery_percentage == 70
            assert state.charging_status == ChargingStatus.DISCHARGING
        else:
            assert state.battery_percentage == 65
            assert state.charging_status == ChargingStatus.CHARGING


def test_attack_shark_prefers_wired_and_disposes_usb(monkeypatch):
    mouse = AttackSharkAdapter()
    disposed = []

    class FakeDev:
        def __init__(self, pid):
            self.pid = pid

        def is_kernel_driver_active(self, intf):
            return False

        def read(self, ep, size, timeout=300):
            return bytes([0x03, 0x55, 0x40, 0x01, 88])

    # Case 1: Both wired and wireless present -> wired wins
    monkeypatch.setattr(
        "src.devices.attack_shark.usb.core.find",
        lambda idVendor, idProduct: FakeDev(idProduct),
    )
    monkeypatch.setattr("src.devices.attack_shark.usb.util.dispose_resources", lambda d: disposed.append(d.pid))

    state = mouse.poll()
    assert state.charging_status == ChargingStatus.CHARGING
    assert state.device_connected is True
    assert 0xFA55 in disposed

    # Case 2: Only wireless present -> reads battery and disposes dev
    disposed.clear()
    monkeypatch.setattr(
        "src.devices.attack_shark.usb.core.find",
        lambda idVendor, idProduct: FakeDev(idProduct) if idProduct == 0xFA60 else None,
    )
    monkeypatch.setattr("src.devices.attack_shark.usb.util.claim_interface", lambda d, i: None)
    monkeypatch.setattr("src.devices.attack_shark.usb.util.release_interface", lambda d, i: None)

    state2 = mouse.poll()
    assert state2.battery_percentage == 88
    assert state2.charging_status == ChargingStatus.DISCHARGING
    assert 0xFA60 in disposed


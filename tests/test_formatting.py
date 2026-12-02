"""Unit tests for Polybar output formatting."""

import pytest
from src.battery import DeviceState, DeviceType, ChargingStatus
from src.cli import (
    DEFAULT_CONFIG,
    _deep_merge,
    _ordered_states,
    format_device_polybar,
    format_waybar_payload,
    get_user_config,
)


def test_format_polybar_connected_normal():
    state = DeviceState(
        device_id="mouse",
        name="Mouse",
        model="M",
        device_type=DeviceType.MOUSE,
        receiver_connected=True,
        device_connected=True,
        battery_percentage=85,
        charging_status=ChargingStatus.DISCHARGING,
    )

    out = format_device_polybar(state, DEFAULT_CONFIG, plain=False)
    assert "%{F#a6e3a1}󰍽 85%%{F-}" in out

    plain_out = format_device_polybar(state, DEFAULT_CONFIG, plain=True)
    assert plain_out == "󰍽 85%"


def test_format_polybar_low_and_critical():
    low_state = DeviceState(
        device_id="kb",
        name="Keyboard",
        model="K",
        device_type=DeviceType.KEYBOARD,
        receiver_connected=True,
        device_connected=True,
        battery_percentage=15,
        charging_status=ChargingStatus.DISCHARGING,
    )
    out_low = format_device_polybar(low_state, DEFAULT_CONFIG, plain=False)
    assert "%{F#fab387}󰌌 15%%{F-}" in out_low

    crit_state = DeviceState(
        device_id="headset",
        name="Headset",
        model="H",
        device_type=DeviceType.HEADSET,
        receiver_connected=True,
        device_connected=True,
        battery_percentage=8,
        charging_status=ChargingStatus.DISCHARGING,
    )
    out_crit = format_device_polybar(crit_state, DEFAULT_CONFIG, plain=False)
    assert "%{F#f38ba8}󰋋 8%%{F-}" in out_crit


def test_format_polybar_charging():
    charge_state = DeviceState(
        device_id="mouse",
        name="Mouse",
        model="M",
        device_type=DeviceType.MOUSE,
        receiver_connected=True,
        device_connected=True,
        battery_percentage=50,
        charging_status=ChargingStatus.CHARGING,
    )
    out_charge = format_device_polybar(charge_state, DEFAULT_CONFIG, plain=False)
    assert "%{F#89b4fa}󰍽 50%󱐋%{F-}" in out_charge


def test_format_polybar_disconnected():
    disc_state = DeviceState(
        device_id="headset",
        name="Headset",
        model="H",
        device_type=DeviceType.HEADSET,
        receiver_connected=True,
        device_connected=False,
    )
    out_disc = format_device_polybar(disc_state, DEFAULT_CONFIG, plain=False)
    assert "%{F#9399b2}󰋋 off%{F-}" in out_disc


def test_partial_config_deep_merge_preserves_defaults(tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text('{"colors": {"normal": "#00ff00"}, "low_threshold": 30}')

    merged = get_user_config(config_path=cfg_file)
    assert merged["colors"]["normal"] == "#00ff00"
    assert merged["colors"]["disconnected"] == DEFAULT_CONFIG["colors"]["disconnected"]
    assert DEFAULT_CONFIG["colors"]["normal"] == "#a6e3a1"

    disc_state = DeviceState(
        device_id="headset",
        name="Headset",
        model="H",
        device_type=DeviceType.HEADSET,
        receiver_connected=True,
        device_connected=False,
    )
    assert "%{F#9399b2}󰋋 off%{F-}" == format_device_polybar(disc_state, merged, plain=False)

    low_state = DeviceState(
        device_id="mouse",
        name="Mouse",
        model="M",
        device_type=DeviceType.MOUSE,
        receiver_connected=True,
        device_connected=True,
        battery_percentage=28,
        charging_status=ChargingStatus.DISCHARGING,
    )
    assert "%{F#fab387}󰍽 28%%{F-}" == format_device_polybar(low_state, merged, plain=False)


def test_waybar_payload_and_ordering():
    s_mouse = DeviceState("attack_shark_x11", "Mouse", "M", DeviceType.MOUSE, True, True, 80, ChargingStatus.DISCHARGING)
    s_extra = DeviceState("custom_pad", "Pad", "P", DeviceType.MOUSE, True, True, 9, ChargingStatus.DISCHARGING)

    ordered = _ordered_states({"custom_pad": s_extra, "attack_shark_x11": s_mouse}, DEFAULT_CONFIG)
    assert [s.device_id for s in ordered] == ["attack_shark_x11", "custom_pad"]

    payload = format_waybar_payload(ordered, DEFAULT_CONFIG, stale=False)
    assert payload["class"] == "critical"
    assert "󰍽 80% | 󰍽 9%" == payload["text"]
    assert "Mouse: 80%" in payload["tooltip"]

    stale_payload = format_waybar_payload(ordered, DEFAULT_CONFIG, stale=True)
    assert stale_payload["class"] == "stale"

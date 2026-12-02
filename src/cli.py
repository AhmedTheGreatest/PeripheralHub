"""PeripheralHub Command-Line Interface.

Provides subcommands for Polybar integration, desktop notifications,
status inspection, JSON exports, and background daemon execution.
"""

from __future__ import annotations
import sys
import os
import copy
import json
import argparse
import time
import datetime
import logging
from pathlib import Path
from typing import Dict, Any, List, Optional

from .battery import DeviceState, ChargingStatus, DeviceType
from .monitor import (
    PeripheralMonitor,
    get_cache_file,
    trigger_daemon_poll,
)
from .notifications import NotificationManager

logger = logging.getLogger("peripheralhub")

DEFAULT_CONFIG: Dict[str, Any] = {
    "poll_interval": 30,
    "keyboard_query_interval": 600,
    "keyboard_idle_threshold": 45,
    "keyboard_sleep_threshold": 90,
    "low_threshold": 20,
    "critical_threshold": 10,
    "notify_on_low": True,
    "notify_on_critical": True,
    "notify_on_full": True,
    "hide_missing_dongles": False,
    "max_cache_age": 300,
    "devices": ["attack_shark_x11", "aula_f75", "razer_barracuda_x"],
    "separator": " | ",
    "use_colors": True,
    "colors": {
        "normal": "#a6e3a1",      # Green (Catppuccin Mocha)
        "low": "#fab387",         # Peach/Orange (<= low_threshold)
        "critical": "#f38ba8",    # Red (<= critical_threshold)
        "charging": "#89b4fa",    # Blue
        "disconnected": "#9399b2" # Muted gray
    },
    "icons": {
        "mouse": "󰍽",
        "keyboard": "󰌌",
        "headset": "󰋋",
        "charging": "󱐋",
        "disconnected": "off"
    }
}


def _deep_merge(base: Dict[str, Any], overrides: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge user overrides into a copy of base config."""
    result = copy.deepcopy(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def get_user_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load configuration from ~/.config/peripheralhub/config.json with deep-merged defaults."""
    cfg_path = config_path or (
        Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "peripheralhub" / "config.json"
    )
    config = copy.deepcopy(DEFAULT_CONFIG)
    if cfg_path.exists():
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            if isinstance(user_cfg, dict):
                config = _deep_merge(config, user_cfg)
            else:
                logger.warning(f"Ignoring invalid config at {cfg_path}: expected JSON object")
        except Exception as e:
            logger.warning(f"Failed to load config from {cfg_path}: {e}")
    return config


def configure_logging(command: Optional[str], verbose: bool = False) -> None:
    """Configure logger for daemon and CLI execution."""
    if verbose:
        level = logging.DEBUG
    elif command == "daemon":
        level = logging.INFO
    else:
        level = logging.WARNING

    root_pkg_logger = logging.getLogger("peripheralhub")
    root_pkg_logger.setLevel(level)
    if not root_pkg_logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
        root_pkg_logger.addHandler(handler)


def _ordered_states(
    states: Dict[str, DeviceState],
    config: Dict[str, Any],
    device_filter: Optional[str] = None,
) -> List[DeviceState]:
    """Return device states in configured order, preserving any newly discovered devices."""
    configured_order = config.get("devices") or DEFAULT_CONFIG["devices"]
    ordered: List[DeviceState] = []
    seen = set()

    for dev_id in configured_order:
        if dev_id in states and dev_id not in seen:
            ordered.append(states[dev_id])
            seen.add(dev_id)

    for dev_id, state in states.items():
        if dev_id not in seen:
            ordered.append(state)
            seen.add(dev_id)

    if device_filter:
        ordered = [s for s in ordered if s.device_id == device_filter]

    return ordered


def _is_cache_stale(cache_ts: Optional[float], config: Dict[str, Any]) -> bool:
    max_age = config.get("max_cache_age", 300)
    if cache_ts is None or not max_age or max_age <= 0:
        return False
    return (time.time() - cache_ts) > max_age


def format_device_polybar(state: DeviceState, config: Dict[str, Any], plain: bool = False) -> str:
    """Format single device status for Polybar using colors and Nerd Font icons."""
    default_icons = DEFAULT_CONFIG["icons"]
    default_colors = DEFAULT_CONFIG["colors"]
    icons = config.get("icons") or default_icons
    colors = config.get("colors") or default_colors

    low_threshold = int(config.get("low_threshold", 20))
    critical_threshold = int(config.get("critical_threshold", 10))

    dev_icon = icons.get(state.device_type.value, default_icons.get(state.device_type.value, "󰋋"))
    charging_icon = icons.get("charging", default_icons["charging"])
    disc_color = colors.get("disconnected", default_colors["disconnected"])

    if not state.receiver_connected:
        text = f"{dev_icon} -"
        return text if plain else f"%{{F{disc_color}}}{text}%{{F-}}"

    if not state.device_connected:
        off_text = icons.get("disconnected", default_icons["disconnected"])
        text = f"{dev_icon} {off_text}"
        return text if plain else f"%{{F{disc_color}}}{text}%{{F-}}"

    bat = state.battery_percentage
    if bat is None:
        text = f"{dev_icon} ?"
        return text if plain else f"%{{F{disc_color}}}{text}%{{F-}}"

    is_charging = state.charging_status in (ChargingStatus.CHARGING, ChargingStatus.FULL)
    charge_suffix = f"{charging_icon}" if is_charging else ""
    text = f"{dev_icon} {bat}%{charge_suffix}"

    if plain:
        return text

    if is_charging:
        color = colors.get("charging", default_colors["charging"])
    elif bat <= critical_threshold:
        color = colors.get("critical", default_colors["critical"])
    elif bat <= low_threshold:
        color = colors.get("low", default_colors["low"])
    else:
        color = colors.get("normal", default_colors["normal"])

    return f"%{{F{color}}}{text}%{{F-}}"


def format_waybar_payload(
    ordered: List[DeviceState],
    config: Dict[str, Any],
    stale: bool = False,
) -> Dict[str, str]:
    """Build Waybar custom module JSON payload."""
    sep = config.get("separator", " | ")
    parts = [format_device_polybar(st, config, plain=True) for st in ordered]
    text = sep.join(parts)

    low_threshold = int(config.get("low_threshold", 20))
    critical_threshold = int(config.get("critical_threshold", 10))

    tooltip_lines = []
    worst_class = "disconnected"
    rank = {"disconnected": 0, "normal": 1, "charging": 2, "low": 3, "critical": 4}

    for st in ordered:
        tooltip_lines.append(f"{st.name}: {st.formatted_battery} ({st.charging_status.value})")
        if not st.device_connected:
            dev_class = "disconnected"
        elif st.charging_status in (ChargingStatus.CHARGING, ChargingStatus.FULL):
            dev_class = "charging"
        elif st.battery_percentage is not None and st.battery_percentage <= critical_threshold:
            dev_class = "critical"
        elif st.battery_percentage is not None and st.battery_percentage <= low_threshold:
            dev_class = "low"
        else:
            dev_class = "normal"

        if rank[dev_class] > rank[worst_class]:
            worst_class = dev_class

    if stale:
        worst_class = "stale"
        tooltip_lines.append("(cached data is stale; daemon may not be running)")

    return {
        "text": text,
        "tooltip": "\n".join(tooltip_lines),
        "class": worst_class,
    }


def _load_or_poll_states(config: Dict[str, Any]) -> tuple[Dict[str, DeviceState], Optional[float]]:
    states, cache_ts = PeripheralMonitor.load_cache_with_meta()
    if states is None:
        monitor = PeripheralMonitor(config=config)
        states = monitor.poll_all()
        cache_ts = time.time()
    return states, cache_ts


def cmd_status(args, config: Dict[str, Any]):
    """Output single-line status string for Polybar or Waybar."""
    states, cache_ts = _load_or_poll_states(config)
    ordered = _ordered_states(states, config, device_filter=getattr(args, "device", None))

    if config.get("hide_missing_dongles", False):
        ordered = [s for s in ordered if s.receiver_connected]

    fmt = getattr(args, "format", None)
    if fmt is None:
        fmt = "plain" if (args.plain or not config.get("use_colors", True)) else "polybar"
    elif args.plain and fmt == "polybar":
        fmt = "plain"

    if fmt == "waybar":
        payload = format_waybar_payload(ordered, config, stale=_is_cache_stale(cache_ts, config))
        print(json.dumps(payload))
        return

    plain = fmt == "plain"
    parts = [format_device_polybar(state, config, plain=plain) for state in ordered]
    sep = args.separator if args.separator is not None else config.get("separator", " | ")
    print(sep.join(parts))


def cmd_details(args, config: Dict[str, Any]):
    """Display detailed peripheral information in terminal and/or desktop notification."""
    states, cache_ts = _load_or_poll_states(config)
    ordered = _ordered_states(states, config, device_filter=getattr(args, "device", None))
    stale = _is_cache_stale(cache_ts, config)

    lines = []
    lines.append("PeripheralHub — Device Status")
    if cache_ts is not None:
        age_s = max(0, int(time.time() - cache_ts))
        stale_tag = " [STALE - daemon may be stopped]" if stale else ""
        lines.append(f"Cache Age: {age_s}s{stale_tag}")
    lines.append("=" * 45)

    for st in ordered:
        lines.append(f"Device: {st.name} ({st.model})")
        lines.append(f"  Type:          {st.device_type.value.capitalize()}")
        lines.append(f"  Dongle:        {'Connected' if st.receiver_connected else 'Missing'}")
        lines.append(f"  Device Link:   {'Connected' if st.device_connected else 'Disconnected / Asleep'}")
        lines.append(f"  Battery:       {st.formatted_battery}")
        lines.append(f"  Charging:      {st.charging_status.value.capitalize()}")
        if st.last_reading_time:
            dt = datetime.datetime.fromtimestamp(st.last_reading_time).strftime('%Y-%m-%d %H:%M:%S')
            lines.append(f"  Last Reading:  {dt}")
        if st.error_message:
            lines.append(f"  Note:          {st.error_message}")
        lines.append("-" * 45)

    output = "\n".join(lines)
    print(output)

    should_notify = (
        not getattr(args, "no_notify", False)
        and (args.notify or not sys.stdout.isatty())
    )
    if should_notify:
        default_icons = DEFAULT_CONFIG["icons"]
        icons = config.get("icons") or default_icons
        notif_lines = []
        for st in ordered:
            icon = icons.get(st.device_type.value, default_icons.get(st.device_type.value, "󰋋"))
            notif_lines.append(f"{icon} {st.name}: {st.formatted_battery} ({st.charging_status.value})")
        if stale:
            notif_lines.append("(Warning: cached data is stale)")

        notif_msg = "\n".join(notif_lines)
        notif = NotificationManager(config=config)
        notif.send_notification("PeripheralHub Status", notif_msg, urgency="normal", icon="battery")


def cmd_json(args, config: Dict[str, Any]):
    """Output machine-readable JSON."""
    if args.fresh:
        monitor = PeripheralMonitor(config=config)
        states = monitor.poll_all(force=True)
        cache_ts = time.time()
    else:
        states, cache_ts = _load_or_poll_states(config)

    ordered = _ordered_states(states, config)
    devices_dict = {st.device_id: st.to_dict() for st in ordered}

    if getattr(args, "with_meta", False):
        out = {
            "timestamp": cache_ts,
            "stale": _is_cache_stale(cache_ts, config),
            "devices": devices_dict,
        }
    else:
        out = devices_dict

    print(json.dumps(out, indent=2 if args.pretty else None))


def cmd_poll_once(args, config: Dict[str, Any]):
    """Perform immediate hardware poll and update cache."""
    if trigger_daemon_poll():
        states = PeripheralMonitor.load_cached_states() or {}
    else:
        monitor = PeripheralMonitor(config=config)
        states = monitor.poll_all(force=True)

    print(f"Polled {len(states)} devices. Cache updated at {get_cache_file()}")
    for st in _ordered_states(states, config):
        print(f"  - {st.name}: {st.formatted_battery} ({st.charging_status.value})")


def cmd_daemon(args, config: Dict[str, Any]):
    """Run monitoring daemon process."""
    interval = args.interval if args.interval is not None else config.get("poll_interval", 30)
    if interval < 1:
        raise ValueError("--interval must be at least 1 second")
    monitor = PeripheralMonitor(config=config)
    monitor.run_daemon(interval=interval)


def main():
    parser = argparse.ArgumentParser(
        prog="peripheralhub",
        description="Unified Linux Peripheral Battery Monitor for Polybar & i3",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    subparsers = parser.add_subparsers(dest="command", help="Subcommand to execute")

    # status
    p_status = subparsers.add_parser("status", help="Output single-line string for Polybar/Waybar")
    p_status.add_argument("--plain", action="store_true", help="Omit Polybar formatting color tags")
    p_status.add_argument(
        "--format",
        choices=["polybar", "plain", "waybar"],
        default=None,
        help="Output format (default: polybar, or plain if use_colors=false)",
    )
    p_status.add_argument("--separator", type=str, default=None, help="Custom delimiter between devices")
    p_status.add_argument("--device", type=str, default=None, help="Filter to a single device_id")

    # details
    p_details = subparsers.add_parser("details", help="Show detailed status of all devices")
    p_details.add_argument("--notify", action="store_true", help="Send desktop notification with details")
    p_details.add_argument("--no-notify", action="store_true", help="Suppress automatic notification when non-interactive")
    p_details.add_argument("--device", type=str, default=None, help="Filter to a single device_id")

    # json
    p_json = subparsers.add_parser("json", help="Export full device states as JSON")
    p_json.add_argument("--pretty", action="store_true", help="Pretty print JSON output")
    p_json.add_argument("--fresh", action="store_true", help="Poll hardware directly instead of reading cache")
    p_json.add_argument("--with-meta", action="store_true", help="Include cache timestamp and staleness metadata")

    # poll-once
    subparsers.add_parser("poll-once", help="Poll devices once and update cache")

    # daemon
    p_daemon = subparsers.add_parser("daemon", help="Run background monitoring service")
    p_daemon.add_argument("--interval", type=int, default=None, help="Polling interval in seconds (default: 30)")

    args = parser.parse_args()
    configure_logging(args.command, verbose=args.verbose)
    config = get_user_config()

    if args.command == "status":
        cmd_status(args, config)
    elif args.command == "details":
        cmd_details(args, config)
    elif args.command == "json":
        cmd_json(args, config)
    elif args.command == "poll-once":
        cmd_poll_once(args, config)
    elif args.command == "daemon":
        cmd_daemon(args, config)
    else:
        # Default action when run without arguments is status
        cmd_status(
            argparse.Namespace(plain=False, format=None, separator=None, device=None),
            config,
        )


if __name__ == "__main__":
    main()

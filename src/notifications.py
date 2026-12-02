"""Desktop Notification Service for PeripheralHub.

Handles battery warning notifications via notify-send with deduplication
to prevent repeated notifications for the same battery event.
"""

from __future__ import annotations
import subprocess
import shutil
import logging
from typing import Any, Dict, Optional
from .battery import DeviceState, ChargingStatus

logger = logging.getLogger("peripheralhub")


class NotificationManager:
    """Manages desktop notifications for battery thresholds with deduplication."""

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self._notify_send_bin: Optional[str] = shutil.which("notify-send")
        cfg = config or {}
        self.low_threshold: int = int(cfg.get("low_threshold", 20))
        self.critical_threshold: int = int(cfg.get("critical_threshold", 10))
        self.notify_on_low: bool = bool(cfg.get("notify_on_low", True))
        self.notify_on_critical: bool = bool(cfg.get("notify_on_critical", True))
        self.notify_on_full: bool = bool(cfg.get("notify_on_full", True))
        # Stores last notified threshold per device: None, "low", "critical", "full"
        self._last_alert_state: Dict[str, Optional[str]] = {}

    def send_notification(self, title: str, message: str, urgency: str = "normal", icon: str = "battery"):
        """Dispatch desktop notification via notify-send."""
        if not self._notify_send_bin:
            logger.debug(f"notify-send not found on system: {title} - {message}")
            return

        cmd = [
            self._notify_send_bin,
            "-a", "PeripheralHub",
            "-u", urgency,
            "-i", icon,
            title,
            message,
        ]
        try:
            subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            logger.debug(f"Error executing notify-send: {e}")

    def check_and_notify(self, state: DeviceState):
        """Evaluate device state and trigger notification if threshold crossed."""
        # Preserve alert state across temporary sleep/disconnects so waking a
        # low-battery wireless peripheral does not re-trigger duplicate alerts.
        if not state.device_connected or state.battery_percentage is None:
            return

        bat = state.battery_percentage
        last_state = self._last_alert_state.get(state.device_id)

        # While charging or full, suppress low-battery warnings and notify at 100% / FULL
        if state.charging_status in (ChargingStatus.CHARGING, ChargingStatus.FULL):
            if bat == 100 or state.charging_status == ChargingStatus.FULL:
                if self.notify_on_full and last_state != "full":
                    self.send_notification(
                        title=f"Fully Charged: {state.name}",
                        message=f"{state.name} is fully charged ({bat}%).",
                        urgency="normal",
                        icon="battery-full-charging",
                    )
                    self._last_alert_state[state.device_id] = "full"
            return

        # Critical battery
        if bat <= self.critical_threshold:
            if self.notify_on_critical and last_state != "critical":
                self.send_notification(
                    title=f"Critical Battery: {state.name}",
                    message=f"Battery is at {bat}%! Please connect the charger immediately.",
                    urgency="critical",
                    icon="battery-caution",
                )
                self._last_alert_state[state.device_id] = "critical"
            return

        # Low battery
        if bat <= self.low_threshold:
            if self.notify_on_low and last_state not in ("low", "critical"):
                self.send_notification(
                    title=f"Low Battery: {state.name}",
                    message=f"Battery is at {bat}%. Consider charging soon.",
                    urgency="normal",
                    icon="battery-low",
                )
                self._last_alert_state[state.device_id] = "low"
            return

        # Normal battery above hysteresis deadband - reset alert state
        if bat > self.low_threshold + 5:
            self._last_alert_state[state.device_id] = None

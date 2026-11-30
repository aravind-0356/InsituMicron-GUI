# machine_config.py
"""
Machine hardware limits — single source of truth.

All physical hardware constraints (max RPM, load cell capacity, travel limits,
max ramp rates) live in config/machine_config.json. This module loads that file
and exposes typed, validated accessors.

Usage:
    from machine_config import MCfg
    max_rpm = MCfg.motor_max_rpm()
    capacity = MCfg.load_cell_capacity_n()
"""

import json
import os
from logging_config import get_logger, get_app_dir

logger = get_logger(__name__)

_CONFIG_PATH = os.path.join(get_app_dir(), "config", "machine_config.json")

# Hard-coded fallback defaults — used only if the JSON file cannot be read.
# These must match the defaults in config/machine_config.json.
_DEFAULTS = {
    "motor": {"max_rpm": 3000, "min_rpm": -3000},
    "load_cell": {"capacity_n": 10000, "min_n": -10000},
    "ramp": {
        "max_force_rate_n_per_min": 60000,
        "default_return_rate_n_per_min": 6000,
    },
    "displacement": {"upper_limit_mm": 10.0, "lower_limit_mm": 0.0},
    "crosshead": {
        "max_speed_mm_per_min": 11.25,
        "default_return_speed_mm_per_min": 2.0,
    },
}

_cfg: dict | None = None


def _load() -> dict:
    """Load (or return cached) machine config."""
    global _cfg
    if _cfg is not None:
        return _cfg
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            _cfg = json.load(f)
        logger.info("machine_config loaded from %s", _CONFIG_PATH)
    except Exception as e:
        logger.warning(
            "Cannot read machine_config.json (%s) — using built-in defaults.", e
        )
        _cfg = _DEFAULTS.copy()
    return _cfg


class MCfg:
    """Typed accessors for machine hardware limits."""

    # --- Motor ---
    @staticmethod
    def motor_max_rpm() -> int:
        return int(_load()["motor"]["max_rpm"])

    @staticmethod
    def motor_min_rpm() -> int:
        return int(_load()["motor"]["min_rpm"])

    # --- Load Cell ---
    @staticmethod
    def load_cell_capacity_n() -> float:
        return float(_load()["load_cell"]["capacity_n"])

    @staticmethod
    def load_cell_min_n() -> float:
        return float(_load()["load_cell"]["min_n"])

    # --- Ramp rates ---
    @staticmethod
    def max_force_rate_n_per_min() -> float:
        return float(_load()["ramp"]["max_force_rate_n_per_min"])

    @staticmethod
    def default_return_rate_n_per_min() -> float:
        return float(_load()["ramp"]["default_return_rate_n_per_min"])

    # --- Displacement travel ---
    @staticmethod
    def disp_upper_limit_mm() -> float:
        return float(_load()["displacement"]["upper_limit_mm"])

    @staticmethod
    def disp_lower_limit_mm() -> float:
        return float(_load()["displacement"]["lower_limit_mm"])

    # --- Crosshead speed ---
    @staticmethod
    def max_crosshead_speed_mm_per_min() -> float:
        """Maximum physical crosshead speed in mm/min (derived from max RPM × mechanics)."""
        return float(_load()["crosshead"]["max_speed_mm_per_min"])

    @staticmethod
    def default_return_speed_mm_per_min() -> float:
        """Default crosshead return-to-zero speed in mm/min."""
        return float(_load()["crosshead"]["default_return_speed_mm_per_min"])

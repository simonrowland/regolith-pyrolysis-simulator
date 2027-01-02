"""Shared skip probes for live MAGEMin and ThermoEngine tests."""

from __future__ import annotations


def magemin_binary_available() -> bool:
    try:
        from simulator.engine_local_config import configured_magemin_binary_path
        from simulator.melt_backend.magemin import MAGEMinBackend

        if configured_magemin_binary_path() is not None:
            return True
        return MAGEMinBackend._locate_binary(None) is not None
    except Exception:
        return False


def thermoengine_registration():
    from openvapour.engines._python import registered_python
    from openvapour.install.verify import selected_lock

    try:
        return registered_python("thermoengine", selected_lock("thermoengine"), None)
    except (OSError, ValueError):
        return None

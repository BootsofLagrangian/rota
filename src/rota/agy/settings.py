"""Read the lifecycle settings shared with aswap, without changing its preferences."""

from . import paths
from .fsutil import read_json

DEFAULTS = {
    "switch.verify": True,
    "usage.max_age_seconds": 300.0,
    "usage.renew": True,
    "usage.renew_inactive": True,
    "agy.path": "",
}


class Settings:
    def __init__(self, values=None):
        self.values = values if isinstance(values, dict) else {}

    @classmethod
    def load(cls):
        return cls(read_json(paths.settings_file()))

    def get(self, name):
        default = DEFAULTS[name]
        value = self.values.get(name, default)
        if isinstance(default, bool):
            if isinstance(value, bool):
                return value
            parsed = str(value).strip().lower()
            if parsed in {"1", "true", "yes", "on"}:
                return True
            if parsed in {"0", "false", "no", "off"}:
                return False
            return default
        if isinstance(default, float):
            try:
                value = float(value)
                return value if 0 <= value < float("inf") else default
            except (TypeError, ValueError):
                return default
        return str(value)

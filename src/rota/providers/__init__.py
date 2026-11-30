"""Backend layer: built-in Provider adapters and the per-CLI credential lifecycles.

Import-light on purpose: this is the plugin-facing name and re-exports only the Provider protocol, so
``from rota.providers import Provider`` never loads a backend.
"""

from rota.domain.contract import Provider

__all__ = ["Provider"]

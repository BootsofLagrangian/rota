"""Provider discovery: the built-in adapters plus plugins from the "rota.providers" entry-point group."""

from __future__ import annotations

from importlib.metadata import entry_points

from ..domain.contract import Provider


def registry() -> dict[str, Provider]:
    from ..providers.builtin import AgyProvider, CodingProvider

    providers = [CodingProvider("claude"), CodingProvider("codex"), AgyProvider()]
    for plugin in entry_points(group="rota.providers"):
        providers.append(plugin.load()())
    result = {}
    for provider in providers:
        if provider.id in result:
            raise ValueError(f"Duplicate provider: {provider.id}")
        result[provider.id] = provider
    return result

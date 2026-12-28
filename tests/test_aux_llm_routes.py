from backend.runtime import aux_llm


def test_cli_requires_opt_in():
    args = dict(available={"codex": ["m"], "unknown": ["m"], "ollama": ["local"]},
                selection=("codex", "m"), settings={})
    assert aux_llm.routes(**args) == [("ollama", "local")]
    assert aux_llm.routes(**args, allow_cli=True)[0] == ("codex", "m")


def test_profile_needs_both_permissions(monkeypatch):
    from backend.plugins.sdk import (
        ModelDescriptor,
        ProviderCapabilities,
        ProviderDescriptor,
        ProviderHealth,
    )
    from backend.runtime.provider_registry import RegisteredProvider, registry

    def entry(name, allowed, kind):
        caps = ProviderCapabilities(execution_kind=kind, supports_auxiliary=allowed)
        return RegisteredProvider("example", ProviderDescriptor(name, name, capabilities=caps), None, None,
                                  (ModelDescriptor("m"),), ProviderHealth(True, "ready"))

    entries = {"api": entry("api", True, "api"), "off": entry("off", False, "api"),
               "native": entry("native", True, "codex_profile")}
    monkeypatch.setattr(registry, "snapshot", lambda: entries)
    args = dict(available={k: ["m"] for k in entries}, selection=("off", ""), settings={})
    assert aux_llm.routes(**args) == [("api", "m")]
    assert aux_llm.routes(**args, allow_cli=True) == [("api", "m"), ("native", "m")]


def test_new_transport_is_selected_by_capability(monkeypatch):
    from types import SimpleNamespace

    from backend.runtime.adapters.registry import _ADAPTERS

    monkeypatch.setitem(_ADAPTERS, 'example-transport', SimpleNamespace(supports_auxiliary=True))
    assert aux_llm.routes(available={'example-transport': ['sample']}, selection=('auto', ''), settings={}) == [
        ('example-transport', 'sample')
    ]

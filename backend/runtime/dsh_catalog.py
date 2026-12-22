"""Model routes exposed by the local DeepSeek Harness."""

from backend.core import config

OFFICIAL_MODELS = (
    "deepseek-v4-flash",
    "deepseek-v4-pro",
    "deepseek-flash",
    "deepseek-chat",
    "deepseek-reasoner",
)


def options() -> dict:
    runtimes = config.read_toml_config().get("runtimes")
    dsh = runtimes.get("dsh") if isinstance(runtimes, dict) else None
    return dsh if isinstance(dsh, dict) else {}


def choices() -> list[str]:
    settings = options()
    default = str(settings.get("model") or config.DSH_DEFAULT_MODEL).strip()
    models = settings.get("models")
    if not isinstance(models, list):
        models = (
            []
            if settings.get("provider_type") == "openai-compat"
            else list(OFFICIAL_MODELS)
        )
    return list(
        dict.fromkeys(
            [default, *[m for m in models if isinstance(m, str) and m.strip()]]
        )
    )


def efforts(model: str) -> tuple[str, ...]:
    if options().get("provider_type") != "openai-compat" and model in (
        "default",
        "deepseek-v4-flash",
        "deepseek-v4-pro",
        "deepseek-reasoner",
    ):
        return ("low", "high", "max")
    return ()

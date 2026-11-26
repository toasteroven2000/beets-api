"""Which Plugins beets' config lists, and which of them beets actually started."""

from importlib import import_module

from beets import config, plugins


def plugin_status() -> dict[str, dict]:
    """Each configured Plugin, by name. Call once, after beets has loaded them.

    beets only logs why a Plugin failed, so a failed one is imported again to
    find out.
    """
    disabled = set(config["disabled_plugins"].get(list) if "disabled_plugins" in config else [])
    loaded = {p.name for p in plugins.find_plugins()}
    status = {}
    for name in config["plugins"].as_str_seq():
        if name in disabled:
            continue
        error = None if name in loaded else _why_not_loaded(name)
        status[name] = {"configured": True, "loaded": name in loaded, "error": error}
    return status


def _why_not_loaded(name: str) -> str:
    try:
        import_module(f"{plugins.PLUGIN_NAMESPACE}.{name}")
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return "it failed to start: see the server log"

# nite-pebbles/testing/mocks/locales/__init__.py
# --- MOCK LOCALES ---
# This loads translations from the REAL nite-pebbles/locales/*.json files.

import json
from pathlib import Path

def get_string(key, lang="en", **kwargs):
    # Path to nite-pebbles/locales/
    locales_dir = Path(__file__).parent.parent.parent.parent / "locales"
    path = locales_dir / f"{lang}.json"
    
    # Fallback to English
    if not path.exists():
        path = locales_dir / "en.json"
    
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        
        # Traverse key (e.g., "ui.buttons.accept")
        parts = key.split(".")
        val = data
        for part in parts:
            val = val.get(part, {})
        
        if not isinstance(val, str):
            # If not found, try English fallback within the dictionary
            if lang != "en":
                return get_string(key, "en", **kwargs)
            return key
            
        return val.format(**kwargs)
    except Exception as e:
        return f"[{key}]"
def get_list(key, lang="en", **kwargs):
    locales_dir = Path(__file__).parent.parent.parent.parent / "locales"
    for candidate in dict.fromkeys((lang, "en")):
        path = locales_dir / f"{candidate}.json"
        if not path.exists():
            continue
        with path.open(encoding="utf-8") as handle:
            value = json.load(handle)
        for part in key.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if isinstance(value, list):
            return value
    return []

class _AwaitableStr(str):
    def __await__(self):
        async def _coro():
            return str(self)
        return _coro().__await__()

def resolve_locale(interaction):
    return _AwaitableStr("en")

def get_localized(interaction, key, **kwargs):
    return get_string(key, "en", **kwargs)

_command_translations_cache = {}

def load_command_translations(command_name, lang="en"):
    return {}


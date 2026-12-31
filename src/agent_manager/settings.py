"""Change config.yaml from the app, keeping the user's comments and anything we don't know about."""

from __future__ import annotations

import io
from collections.abc import MutableMapping
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from agent_manager import config as config_mod
from agent_manager import paths, store
from agent_manager.config import Config

# What the app may change. Everything else in the file is only edited by hand.
SECTIONS = {
    "week": {"reserve_pct", "excluded_pct", "pacing"},
    "alerts": {"quiet_from", "quiet_to"},
}
NAMED = {
    "providers": {"enabled", "share_pct", "models", "monthly_budget_usd"},
    "projects": {"cap_pct", "priority_boost", "paused", "preferred_agents"},
}


def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 120
    return y


def _child(parent: MutableMapping, key: str) -> MutableMapping:
    if not isinstance(parent.get(key), MutableMapping):
        parent[key] = {}
    return parent[key]


def _set(target: MutableMapping, allowed: set[str], values: Any, where: str) -> None:
    if not isinstance(values, dict):
        raise ValueError(f"{where}: expected settings")
    for key, value in values.items():
        if key not in allowed:
            raise ValueError(f"{where}.{key} can't be changed here")
        if value is None:
            target.pop(key, None)  # back to the default
        else:
            target[key] = value


def _load() -> MutableMapping:
    path = paths.config_file()
    text = path.read_text(encoding="utf-8") if path.exists() else config_mod.DEFAULT_CONFIG_YAML
    try:
        doc = _yaml().load(text)
    except YAMLError as exc:
        raise ValueError(f"config.yaml has a mistake in it: {exc}") from exc
    return doc if isinstance(doc, MutableMapping) else _yaml().load("version: 1\n")


def set_agent(name: str, fields: dict[str, Any] | None) -> Config:
    """Write an added agent, or remove it with None. `agents.py` checks the fields first."""
    with store.locked():
        doc = _load()
        providers = _child(doc, "providers")
        if fields is None:
            providers.pop(name, None)
            for project in (doc.get("projects") or {}).values():
                if isinstance(project, MutableMapping) and name in (
                    project.get("preferred_agents") or []
                ):
                    project["preferred_agents"].remove(name)
        else:
            _set(_child(providers, name), set(fields), fields, name)
        out = io.StringIO()
        _yaml().dump(doc, out)
        config_mod.parse(out.getvalue())
        store.write_text(paths.config_file(), out.getvalue())
    return config_mod.load()


def update(changes: dict[str, Any]) -> Config:
    """Apply `{"week": {...}, "providers": {"claude": {...}}, "projects": {"app": {...}}}`.

    A value of None removes that setting; a project of None is removed as a whole. Nothing is
    written unless the result is a valid config.
    """
    with store.locked():
        path = paths.config_file()
        doc = _load()
        removed: list[str] = []
        for section, values in changes.items():
            if section in SECTIONS:
                _set(_child(doc, section), SECTIONS[section], values, section)
            elif section in NAMED and isinstance(values, dict):
                for name, fields in values.items():
                    if not isinstance(name, str) or not name.strip():
                        raise ValueError("a name is required")
                    if section == "projects" and fields is None:
                        _child(doc, section).pop(name, None)
                        removed.append(name)
                    else:
                        entry = _child(_child(doc, section), name)
                        _set(entry, NAMED[section], fields, f"{section}.{name}")
            else:
                raise ValueError(f"{section} can't be changed here")
        out = io.StringIO()
        _yaml().dump(doc, out)
        result = config_mod.parse(out.getvalue())
        for name in changes.get("projects") or {}:
            if name not in removed and name not in result.projects:
                raise ValueError(f"'{name}' can't be used as a project name")
        if removed:
            links = store.read_json(paths.links_file(), {}) or {}
            store.write_json(
                paths.links_file(), {k: v for k, v in links.items() if k not in removed}
            )
        store.write_text(path, out.getvalue())
    return config_mod.load()

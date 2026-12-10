# shellcheck shell=python
"""Env profiles for the management web UI (standard library only).

A profile is a named set of environment variables and MCP servers. A task whose environment has
AGENT_ENV_PROFILE=<name>[,<name>...] (an agent's custom env in Multica) gets them from
/usr/local/bin/agent-env-profile, which the daemon starts in front of every agent CLI (see
env-profile.sh). The profile wins over a variable or MCP server the task already has; that, an
unknown profile name and MCP servers a CLI cannot take are recorded as events, which this module
reads back as warnings.

Two sources, merged entry by entry (../agent_profiles.py):
  - this UI's file, $AGENT_ENV_PROFILES_FILE (default $WEBUI_STATE_DIR/env-profiles.json, on the home
    volume, mode 0600): editable here
  - declarative files in $AGENT_PROFILES_DIR (ConfigMap / Secret): shown read-only ("locked"); a
    declarative entry wins over the UI's entry of the same name ("shadowed")

Values are listed masked like the Environment view (env_vars.classify); revealing one is a separate
POST. MCP servers are edited as JSON; a masked value comes back as KEEP and keeps the stored one.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import agent_profiles as ap  # noqa: E402
import env_vars  # noqa: E402
import system_stats  # noqa: E402
import workspace_store as store  # noqa: E402

ProfileError = ap.ProfileError
PROFILE_NAME = ap.PROFILE_NAME
VAR_NAME = ap.VAR_NAME
RESERVED = ap.RESERVED
MAX_VARS = ap.MAX_VARS
MAX_VALUE = ap.MAX_VALUE
MAX_DESCRIPTION = ap.MAX_DESCRIPTION
MAX_WARNINGS = 100
# a masked value in the MCP editor: sent back unchanged, it keeps the stored value
KEEP = "<unchanged>"
WARNING_KINDS = ("missing", "override", "mcp-override", "mcp-unsupported", "mcp-unresolved")
HEADER_SECRET = re.compile(r"(AUTHORIZATION|(^|_)SECRET|_SIGNATURE$)", re.IGNORECASE)
_lock = threading.Lock()


def _state_dir() -> str:
    default = os.path.join(os.environ.get("HOME") or "/tmp", ".local", "state", "multica-webui")
    return store._env("WEBUI_STATE_DIR") or default


def profiles_file() -> str:
    return store._env("AGENT_ENV_PROFILES_FILE") or os.path.join(_state_dir(), "env-profiles.json")


def events_file() -> str:
    return store._env("AGENT_ENV_PROFILE_EVENTS") or os.path.join(_state_dir(), "env-profile-events.jsonl")


def declarative_dir() -> str:
    return store._env("AGENT_PROFILES_DIR") or ap.DEFAULT_DIR


# --- storage ---------------------------------------------------------------------------------


def _load() -> dict[str, Any]:
    try:
        return ap.load_ui(profiles_file())
    except (OSError, ValueError) as exc:
        raise ProfileError(f"cannot read {profiles_file()}: {exc}", status=500) from exc


def _declarative() -> tuple[dict[str, Any], list[dict[str, str]]]:
    return ap.load_declarative(declarative_dir())


def _save(data: dict[str, Any]) -> None:
    path = profiles_file()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- validation ------------------------------------------------------------------------------


def validate_name(name: Any) -> str:
    if not isinstance(name, str) or not PROFILE_NAME.match(name):
        raise ProfileError("profile name: 1-64 characters of A-Z a-z 0-9 _ . -")
    return name


def validate_var_name(name: Any) -> str:
    ap.check_var(name, "")
    return name


def _locked_hint(kind: str, key: str, profile: str, files: dict[str, str]) -> str:
    where = os.path.join(declarative_dir(), files.get(key, "")) if files.get(key) else declarative_dir()
    return (
        f"{kind} {key} of profile {profile} is defined declaratively in {where} (ConfigMap / Secret): "
        "change or remove it there, the web UI cannot edit it"
    )


def _clean_vars(raw: Any, previous: dict[str, str]) -> dict[str, str]:
    """[{"name":..., "value": str|None}] -> {name: value}; a value of None keeps the stored one."""
    if not isinstance(raw, list):
        raise ProfileError("vars must be a list")
    if len(raw) > MAX_VARS:
        raise ProfileError(f"at most {MAX_VARS} variables per profile")
    out: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise ProfileError("each variable must be an object")
        name = validate_var_name(str(item.get("name") or "").strip())
        if name in out:
            raise ProfileError(f"{name} is listed twice")
        value = item.get("value")
        if value is None:
            if name not in previous:
                raise ProfileError(f"{name}: a value is required")
            value = previous[name]
        ap.check_var(name, value)
        out[name] = value
    return out


def _keep_masked(new: Any, old: Any, where: str) -> Any:
    """Replace KEEP in the editor's JSON with the stored value at the same place."""
    if new == KEEP:
        if not isinstance(old, str):
            raise ProfileError(f"{where}: {KEEP} stands for a stored value, but there is none; type the value")
        return old
    if isinstance(new, dict):
        return {k: _keep_masked(v, old.get(k) if isinstance(old, dict) else None, f"{where}.{k}") for k, v in new.items()}
    if isinstance(new, list):
        return [_keep_masked(v, old[i] if isinstance(old, list) and i < len(old) else None, f"{where}[{i}]") for i, v in enumerate(new)]
    return new


def _clean_mcp(raw: Any, previous: dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ProfileError(f"MCP servers: not valid JSON ({exc})") from exc
    servers = ap.server_map(raw)
    servers = {name: _keep_masked(cfg, previous.get(name), f"MCP server {name}") for name, cfg in servers.items()}
    return ap.clean_servers(servers)


# --- listing ---------------------------------------------------------------------------------


def _display(name: str, value: str) -> tuple[bool, str]:
    """classify(), but a value made of ${VAR} placeholders (+ a short prefix like "Bearer ") is shown."""
    stripped = ap.PLACEHOLDER.sub("", value)
    if stripped != value and len(stripped.strip()) <= 10:
        return False, value
    # header names: X-Api-Key -> X_API_KEY for the variable rules; Authorization is always secret
    normalized = name.replace("-", "_")
    if value and HEADER_SECRET.search(normalized):
        return True, env_vars.MASK
    return env_vars.classify(normalized, value)


def _masked_map(values: dict[str, str]) -> list[dict[str, Any]]:
    out = []
    for key in sorted(values, key=str.upper):
        secret, display = _display(key, str(values[key]))
        out.append({"name": key, "value": display, "secret": secret, "length": len(str(values[key]))})
    return out


def _editable_server(cfg: dict[str, Any]) -> dict[str, Any]:
    """A server for the JSON editor: secret values replaced by KEEP."""
    out = json.loads(json.dumps(cfg))
    for field in ap.SECRET_FIELDS:
        for key, value in (out.get(field) or {}).items():
            if _display(key, value)[0]:
                out[field][key] = KEEP
    oauth = out.get("oauth") or {}
    if oauth.get("clientSecret") and _display("clientSecret", oauth["clientSecret"])[0]:
        oauth["clientSecret"] = KEEP
    return out


def _public_server(name: str, cfg: dict[str, Any], origin: str, shadowed: bool) -> dict[str, Any]:
    target = cfg.get("url") or " ".join([cfg.get("command", ""), *cfg.get("args", [])]).strip()
    return {
        "name": name,
        "type": cfg.get("type"),
        "target": target,
        "description": cfg.get("description", ""),
        "harnesses": cfg.get("harnesses") or [],
        "enabled": cfg.get("enabled", True),
        "oauth": bool(cfg.get("oauth")),
        "overrides": sorted((cfg.get("overrides") or {}).keys()),
        "env": _masked_map(cfg.get("env") or {}),
        "headers": _masked_map(cfg.get("headers") or {}),
        "source": "ui" if origin == ap.UI else "declarative",
        "file": "" if origin == ap.UI else origin,
        "locked": origin != ap.UI,
        "shadowed": shadowed,
    }


def _public(name: str, entry: dict[str, Any], own: dict[str, Any] | None) -> dict[str, Any]:
    """A merged profile for the page; `own` is the UI file's entry (the editable part)."""
    own = own or {}
    own_vars = own.get("vars") if isinstance(own.get("vars"), dict) else {}
    own_mcp = own.get("mcp") if isinstance(own.get("mcp"), dict) else {}
    listed = []
    for var in sorted(entry["vars"], key=str.upper):
        value = str(entry["vars"][var])
        origin = entry["origin"]["vars"][var]
        secret, display = env_vars.classify(var, value)
        listed.append(
            {
                "name": var,
                "value": display,
                "secret": secret,
                "length": len(value),
                "source": "ui" if origin == ap.UI else "declarative",
                "file": "" if origin == ap.UI else origin,
                "locked": origin != ap.UI,
                "shadowed": var in entry["shadowed"]["vars"],
            }
        )
    servers = [
        _public_server(server, entry["mcp"][server], entry["origin"]["mcp"][server], server in entry["shadowed"]["mcp"])
        for server in sorted(entry["mcp"], key=str.lower)
    ]
    # the UI's own entries, for the editor (a shadowed one is listed there too, to remove it)
    ui_vars = []
    for var in sorted(own_vars, key=str.upper):
        secret, display = env_vars.classify(var, str(own_vars[var]))
        ui_vars.append({"name": var, "value": display, "secret": secret, "length": len(str(own_vars[var])), "shadowed": var in entry["shadowed"]["vars"]})
    return {
        "name": name,
        "description": entry["description"],
        "updated_at": entry.get("updated_at"),
        "vars": listed,
        "mcp": servers,
        "ui": entry["ui"],
        "declarative": entry["declarative"],
        "files": entry["files"],
        "editable": {
            "description": str(own.get("description") or ""),
            "vars": ui_vars,
            "mcp": {server: _editable_server(cfg) for server, cfg in sorted(own_mcp.items())},
            "locked_vars": sorted(k for k, o in entry["origin"]["vars"].items() if o != ap.UI),
            "locked_mcp": sorted(k for k, o in entry["origin"]["mcp"].items() if o != ap.UI),
        },
    }


def warnings(acknowledged_at: float = 0.0) -> list[dict[str, Any]]:
    """Recorded events (WARNING_KINDS) newer than acknowledged_at, newest first."""
    try:
        with open(events_file(), encoding="utf-8") as handle:
            lines = handle.readlines()[-2000:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("kind") not in WARNING_KINDS:
            continue
        if float(event.get("ts") or 0) <= acknowledged_at:
            break
        out.append(event)
        if len(out) >= MAX_WARNINGS:
            break
    return out


def running_tasks() -> list[dict[str, Any]]:
    """Running agent tasks and the profiles they got (from their environment)."""
    try:
        _latest, _history, processes = system_stats.sampler().snapshot()
        tasks = system_stats.agent_tasks(processes)
    except Exception:  # noqa: BLE001 - the process view is optional here
        return []
    out = []
    for task in tasks:
        env = env_vars._read_environ(task["pid"]) or {}
        requested = env.get("AGENT_ENV_PROFILE", "")
        if not requested:
            continue

        def split(name: str) -> list[str]:
            return [item for item in env.get(name, "").split(",") if item]

        out.append(
            {
                "pid": task["pid"],
                "cli": task["cli"],
                "task_dir": task["task_dir"],
                "issue_id": task["issue_id"],
                "task_id": task["task_id"],
                "agent_id": task["agent_id"],
                "requested": requested,
                "applied": split("AGENT_ENV_PROFILE_APPLIED"),
                "missing": split("AGENT_ENV_PROFILE_MISSING"),
                "overridden": split("AGENT_ENV_PROFILE_OVERRIDDEN"),
                "mcp": split("AGENT_ENV_PROFILE_MCP"),
                "mcp_skipped": split("AGENT_ENV_PROFILE_MCP_SKIPPED"),
                # no APPLIED marker: started before the profile shim was in place (the runner was not restarted after the update)
                "unhandled": "AGENT_ENV_PROFILE_APPLIED" not in env,
            }
        )
    return out


def payload() -> dict[str, Any]:
    data = _load()
    acknowledged = float(data.get("warnings_acknowledged_at") or 0)
    declarative, errors = _declarative()
    merged = ap.merge(data["profiles"], declarative)
    recent = warnings(acknowledged)
    return {
        "generated_at": time.time(),
        "file": profiles_file(),
        "declarative_dir": declarative_dir(),
        "declarative_present": os.path.isdir(declarative_dir()),
        "declarative_errors": errors,
        "profiles": [_public(name, merged[name], data["profiles"].get(name)) for name in merged],
        "warnings": recent,
        "warnings_acknowledged_at": acknowledged or None,
        "tasks": running_tasks(),
        "keep": KEEP,
    }


# --- changes ---------------------------------------------------------------------------------


def save(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ProfileError("invalid request body")
    name = validate_name(str(body.get("name") or "").strip())
    original = body.get("original")
    original = validate_name(original) if original else None
    description = str(body.get("description") or "").strip()
    if len(description) > MAX_DESCRIPTION:
        raise ProfileError(f"description: at most {MAX_DESCRIPTION} characters")
    with _lock:
        data = _load()
        profiles = data["profiles"]
        declarative, _errors = _declarative()
        if original and original not in profiles and original not in declarative:
            raise ProfileError(f"profile {original} no longer exists", status=404)
        if original and original != name and original in declarative:
            raise ProfileError(
                f"profile {original} is defined declaratively in {declarative_dir()} and cannot be renamed here", status=409
            )
        if name != original and name in profiles:
            raise ProfileError(f"a profile named {name} already exists", status=409)
        if name != original and name in declarative:
            raise ProfileError(
                f"profile {name} is defined declaratively in {declarative_dir()}: edit it to add entries of the web UI",
                status=409,
            )
        stored = profiles.get(original or "", {}) if isinstance(profiles.get(original or ""), dict) else {}
        previous_vars = stored.get("vars") if isinstance(stored.get("vars"), dict) else {}
        previous_mcp = stored.get("mcp") if isinstance(stored.get("mcp"), dict) else {}
        variables = _clean_vars(body.get("vars", []), previous_vars)
        servers = _clean_mcp(body["mcp"], previous_mcp) if "mcp" in body else dict(previous_mcp)
        if len(servers) > ap.MAX_SERVERS:
            raise ProfileError(f"at most {ap.MAX_SERVERS} MCP servers per profile")
        decl = declarative.get(name)
        if decl:
            # a declarative entry is locked; one the UI already had (now shadowed) may stay or go
            for var in variables:
                if var in decl["vars"] and var not in previous_vars:
                    raise ProfileError(_locked_hint("variable", var, name, decl["files"]["vars"]), status=409)
            for server in servers:
                if server in decl["mcp"] and server not in previous_mcp:
                    raise ProfileError(_locked_hint("MCP server", server, name, decl["files"]["mcp"]), status=409)
        if original and original != name:
            profiles.pop(original, None)
        if decl and not variables and not servers and not description:
            profiles.pop(name, None)  # nothing of the UI's own left: the declarative profile alone
        else:
            profiles[name] = {"description": description, "vars": variables, "mcp": servers, "updated_at": time.time()}
        _save(data)
        merged = ap.merge(profiles, declarative)
        return _public(name, merged[name], profiles.get(name))


def delete(name: Any) -> dict[str, Any]:
    name = validate_name(name)
    with _lock:
        data = _load()
        declarative, _errors = _declarative()
        if name not in data["profiles"]:
            if name in declarative:
                raise ProfileError(
                    f"profile {name} is defined declaratively in {declarative_dir()} "
                    f"({', '.join(declarative[name].get('source_files', []))}): remove it there",
                    status=409,
                )
            raise ProfileError("no such profile", status=404)
        del data["profiles"][name]
        _save(data)
    return {"deleted": name, "declarative": name in declarative}


def reveal(profile: Any, name: Any, server: Any = None, field: Any = None) -> dict[str, Any]:
    """One unmasked value: a variable, or (server + field) an MCP server's env/header value."""
    profile = validate_name(profile)
    if not isinstance(name, str) or not name:
        raise ProfileError("variable name is required")
    declarative, _errors = _declarative()
    merged = ap.merge(_load()["profiles"], declarative)
    entry = merged.get(profile)
    if entry is None:
        raise ProfileError("no such profile", status=404)
    if server:
        cfg = entry["mcp"].get(server)
        if field not in ap.SECRET_FIELDS or not isinstance(cfg, dict) or name not in (cfg.get(field) or {}):
            raise ProfileError("no such value", status=404)
        return {"profile": profile, "server": server, "field": field, "name": name, "value": str(cfg[field][name])}
    if name not in entry["vars"]:
        raise ProfileError("no such variable", status=404)
    return {"profile": profile, "name": name, "value": str(entry["vars"][name])}


def acknowledge() -> dict[str, Any]:
    with _lock:
        data = _load()
        data["warnings_acknowledged_at"] = time.time()
        _save(data)
    return {"warnings_acknowledged_at": data["warnings_acknowledged_at"]}


def warning_count() -> int:
    """Unacknowledged warnings, running tasks with a problem and broken declarative files (tab badge)."""
    try:
        data = _load()
    except ProfileError:
        return 0
    live = sum(
        1 for task in running_tasks() if task["missing"] or task["overridden"] or task["unhandled"] or task["mcp_skipped"]
    )
    _declarative_profiles, errors = _declarative()
    return len(warnings(float(data.get("warnings_acknowledged_at") or 0))) + live + len(errors)

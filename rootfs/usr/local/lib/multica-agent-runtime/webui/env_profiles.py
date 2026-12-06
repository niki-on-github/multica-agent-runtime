# shellcheck shell=python
"""Env profiles for the management web UI (standard library only).

A profile is a named set of environment variables. A task whose environment has
AGENT_ENV_PROFILE=<name>[,<name>...] (an agent's custom env in Multica) gets them from
/usr/local/bin/agent-env-profile, which the daemon starts in front of every agent CLI (see
env-profile.sh). The profile wins over a variable the task already has; that and an unknown profile
name are recorded as events, which this module reads back as warnings.

Stored in $AGENT_ENV_PROFILES_FILE (default $WEBUI_STATE_DIR/env-profiles.json, i.e. on the home
volume, mode 0600). Values are listed masked like the Environment view (env_vars.classify);
revealing one is a separate POST.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any

import env_vars
import system_stats
import workspace_store as store

PROFILE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
VAR_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
# the same list as agent-env-profile: these are skipped there, so they are refused here
RESERVED = re.compile(
    r"^(MULTICA_.*|AGENT_ENV_PROFILE.*|ENV_PROFILE_NEXT_.*|AGENT_SANDBOX_.*|COLD_RESUME_NEXT|WEBUI_AUTH.*|"
    r"HOME|PATH|PWD|OLDPWD|SHLVL|_|LD_PRELOAD|LD_AUDIT)$"
)
MAX_VARS = 200
MAX_VALUE = 32 * 1024
MAX_DESCRIPTION = 500
MAX_WARNINGS = 100
_lock = threading.Lock()


class ProfileError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def enabled() -> bool:
    return store._env("WEBUI_ENV_PROFILES", "1").strip().lower() not in ("0", "false", "no", "off")


def _state_dir() -> str:
    default = os.path.join(os.environ.get("HOME") or "/tmp", ".local", "state", "multica-webui")
    return store._env("WEBUI_STATE_DIR") or default


def profiles_file() -> str:
    return store._env("AGENT_ENV_PROFILES_FILE") or os.path.join(_state_dir(), "env-profiles.json")


def events_file() -> str:
    return store._env("AGENT_ENV_PROFILE_EVENTS") or os.path.join(_state_dir(), "env-profile-events.jsonl")


# --- storage ---------------------------------------------------------------------------------


def _load() -> dict[str, Any]:
    try:
        with open(profiles_file(), encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {"profiles": {}}
    except (OSError, ValueError) as exc:
        raise ProfileError(f"cannot read {profiles_file()}: {exc}", status=500) from exc
    if not isinstance(data, dict):
        return {"profiles": {}}
    if not isinstance(data.get("profiles"), dict):
        data["profiles"] = {}
    return data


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
    if not isinstance(name, str) or not VAR_NAME.match(name):
        raise ProfileError(f"invalid variable name {name!r}: letters, digits and _, not starting with a digit")
    if RESERVED.match(name):
        raise ProfileError(f"{name} cannot be set by a profile (reserved for the daemon, the sandbox or the web UI)")
    return name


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
        if not isinstance(value, str):
            raise ProfileError(f"{name}: the value must be a string")
        if "\0" in value:
            raise ProfileError(f"{name}: NUL characters are not allowed")
        if len(value) > MAX_VALUE:
            raise ProfileError(f"{name}: the value is longer than {MAX_VALUE} characters")
        out[name] = value
    return out


# --- API ---------------------------------------------------------------------------------------


def _public(name: str, entry: dict[str, Any]) -> dict[str, Any]:
    variables = entry.get("vars") if isinstance(entry.get("vars"), dict) else {}
    listed = []
    for var in sorted(variables, key=str.upper):
        value = str(variables[var])
        secret, display = env_vars.classify(var, value)
        listed.append({"name": var, "value": display, "secret": secret, "length": len(value)})
    return {
        "name": name,
        "description": str(entry.get("description") or ""),
        "updated_at": entry.get("updated_at"),
        "vars": listed,
    }


def warnings(acknowledged_at: float = 0.0) -> list[dict[str, Any]]:
    """Recorded `missing` / `override` events newer than acknowledged_at, newest first."""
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
        if not isinstance(event, dict) or event.get("kind") not in ("missing", "override"):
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
                # no APPLIED marker: started before the profile shim was in place (or AGENT_ENV_PROFILES=off)
                "unhandled": "AGENT_ENV_PROFILE_APPLIED" not in env,
            }
        )
    return out


def payload() -> dict[str, Any]:
    data = _load()
    acknowledged = float(data.get("warnings_acknowledged_at") or 0)
    profiles = data["profiles"]
    recent = warnings(acknowledged)
    return {
        "generated_at": time.time(),
        "file": profiles_file(),
        "injection": store._env("AGENT_ENV_PROFILES", "on"),
        "profiles": [_public(name, profiles[name]) for name in sorted(profiles, key=str.lower) if isinstance(profiles[name], dict)],
        "warnings": recent,
        "warnings_acknowledged_at": acknowledged or None,
        "tasks": running_tasks(),
    }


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
        if original and original not in profiles:
            raise ProfileError(f"profile {original} no longer exists", status=404)
        if name != original and name in profiles:
            raise ProfileError(f"a profile named {name} already exists", status=409)
        previous = profiles.get(original or "", {}).get("vars") or {}
        variables = _clean_vars(body.get("vars"), previous if isinstance(previous, dict) else {})
        if original and original != name:
            profiles.pop(original, None)
        profiles[name] = {"description": description, "vars": variables, "updated_at": time.time()}
        _save(data)
        return _public(name, profiles[name])


def delete(name: Any) -> dict[str, Any]:
    name = validate_name(name)
    with _lock:
        data = _load()
        if name not in data["profiles"]:
            raise ProfileError("no such profile", status=404)
        del data["profiles"][name]
        _save(data)
    return {"deleted": name}


def reveal(profile: Any, name: Any) -> dict[str, Any]:
    profile = validate_name(profile)
    if not isinstance(name, str) or not name:
        raise ProfileError("variable name is required")
    entry = _load()["profiles"].get(profile)
    variables = entry.get("vars") if isinstance(entry, dict) else None
    if not isinstance(variables, dict) or name not in variables:
        raise ProfileError("no such variable", status=404)
    return {"profile": profile, "name": name, "value": str(variables[name])}


def acknowledge() -> dict[str, Any]:
    with _lock:
        data = _load()
        data["warnings_acknowledged_at"] = time.time()
        _save(data)
    return {"warnings_acknowledged_at": data["warnings_acknowledged_at"]}


def warning_count() -> int:
    """Unacknowledged warnings plus running tasks with a missing profile or an override (tab badge)."""
    try:
        data = _load()
    except ProfileError:
        return 0
    live = sum(1 for task in running_tasks() if task["missing"] or task["overridden"] or task["unhandled"])
    return len(warnings(float(data.get("warnings_acknowledged_at") or 0))) + live

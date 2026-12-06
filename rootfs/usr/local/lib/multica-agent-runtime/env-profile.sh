# shellcheck shell=bash
# Env profiles: sets of variables managed in the web UI (Profiles view) and applied to a task when its
# environment names them in AGENT_ENV_PROFILE (an agent's custom env in Multica; not MULTICA_*, Multica
# drops such keys). AGENT_ENV_PROFILES (default on, `off` disables) wraps every CLI's MULTICA_<CLI>_PATH
# with the profile-bin shim, which execs what MULTICA_<CLI>_PATH was before (the cold-resume guard, the
# sandbox shim, a custom path or the real CLI). Runs last, after setup_sandbox and setup_cold_resume,
# so the profile variables reach both.
PROFILE_SHIMS=/usr/local/lib/multica-agent-runtime/profile-bin

setup_env_profiles() {
  case "${AGENT_ENV_PROFILES:-on}" in
    off | 0 | false | no)
      agent_env AGENT_ENV_PROFILES off
      return 0
      ;;
  esac
  local state=${WEBUI_STATE_DIR:-$HOME/.local/state/multica-webui} cli var next wrapped=()
  # absolute paths: the web UI (also in another container of the pod) writes them, the shim reads them
  agent_env AGENT_ENV_PROFILES_FILE "${AGENT_ENV_PROFILES_FILE:-$state/env-profiles.json}"
  agent_env AGENT_ENV_PROFILE_EVENTS "${AGENT_ENV_PROFILE_EVENTS:-$state/env-profile-events.jsonl}"
  for cli in claude codex opencode pi omp; do
    command -v "$cli" >/dev/null || continue
    var=MULTICA_${cli^^}_PATH
    next=${!var:-}
    [ "$next" = "$PROFILE_SHIMS/$cli" ] && continue # already wrapped (the entrypoint ran twice)
    [ -n "$next" ] || next=$(command -v "$cli")
    export "ENV_PROFILE_NEXT_${cli^^}=$next" "$var=$PROFILE_SHIMS/$cli"
    wrapped+=("$cli")
  done
  agent_env AGENT_ENV_PROFILES on
  log "env profiles: ${wrapped[*]:-no CLI} (AGENT_ENV_PROFILE=<name> in an agent's custom env; profiles in $AGENT_ENV_PROFILES_FILE)"
}

# shellcheck shell=bash
# =============================================================================
# load_env FILE — read a docker-style .env into the environment. Source this.
#
# .env is written for `docker compose`, where KEY=some value is a whole line
# and needs no quotes. Sourcing it as a shell script is a different language:
# ROUTING_BASE_POSTCODE=AB1 2CD means "run the command 2CD", and under `set -e`
# that ended backup-db.sh on its first line of work, every night from
# 2026-11-11 to 2026-12-23, with nothing backed up. So the file is parsed here,
# never executed: nothing in it can run, whatever it holds.
#
# One pair of matching quotes round a value is removed, as compose does.
# A variable already in the environment wins over the file.
# =============================================================================
load_env() {
    local line key value
    [ -f "$1" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] || continue
        key="${BASH_REMATCH[2]}"
        value="${BASH_REMATCH[3]}"
        if [[ "$value" =~ ^\"(.*)\"[[:space:]]*$ ]] || [[ "$value" =~ ^\'(.*)\'[[:space:]]*$ ]]; then
            value="${BASH_REMATCH[1]}"
        else
            value="${value%%[[:space:]]#*}"
            value="${value%"${value##*[![:space:]]}"}"
        fi
        [ -n "${!key+set}" ] || export "$key=$value"
    done < "$1"
}

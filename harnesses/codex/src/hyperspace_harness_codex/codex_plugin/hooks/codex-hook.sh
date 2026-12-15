#!/bin/sh
# The entry point of each Hyperspace hook in Codex, with the hook's JSON on
# stdin. The CLI (`hyperspace hook --harness codex`) does the work. See
# "Hooks" in "The Codex plugin" of the harness plugins spec.
#
# A hook must never fail the turn: the script always exits 0, and prints
# nothing if the CLI does not run.
input="$(cat)"

# The CLI: $HYPERSPACE_CLI (a command line), else `hyperspace` on the PATH,
# else the absolute path that the install wrote next to this script. The
# script finds that file from its own path, not from the working directory:
# the hook runs in the workspace, which can be a repository that is not
# trusted.
here="$(dirname "$0")"
if [ -n "${HYPERSPACE_CLI:-}" ]; then
    # Word splitting is intended: HYPERSPACE_CLI can hold arguments.
    # shellcheck disable=SC2086
    set -- $HYPERSPACE_CLI
elif cli="$(command -v hyperspace 2>/dev/null)"; then
    set -- "$cli"
elif [ -r "$here/cli-path" ]; then
    IFS= read -r cli <"$here/cli-path" || true
    case "$cli" in
    /*) ;;
    *) exit 0 ;;
    esac
    [ -x "$cli" ] || exit 0
    set -- "$cli"
else
    exit 0
fi

out="$(printf '%s' "$input" | "$@" hook --harness codex 2>/dev/null)"
[ -n "$out" ] && printf '%s\n' "$out"
exit 0

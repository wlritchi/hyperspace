#!/bin/sh
# The entry point of each Hyperspace hook in agy: `agy-hook.sh <event>`, with
# the hook's JSON on stdin. The CLI (`hyperspace hook --harness agy`) does the
# work. See "The hook script" in the agy plugin spec.
#
# agy runs each hook synchronously, and runs PreInvocation before each model
# call. Thus at a PreInvocation that does not start a turn, the script starts
# no CLI unless the client left a notice flag for the conversation.
event="${1:-}"
input="$(cat)"

# The output when the CLI does not run or prints nothing. A PreToolUse hook
# prints nothing: agy reads `{}` as a deny of the tool call.
fallback='{}'
[ "$event" = PreToolUse ] && fallback=''

finish() {
    [ -n "$fallback" ] && printf '%s\n' "$fallback"
    exit 0
}

if [ "$event" = PreInvocation ]; then
    case "$input" in
        # Not the first model call of a turn. The JSON can have a space
        # after the colon.
        *'"invocationNum":'[1-9]* | *'"invocationNum": '[1-9]*)
            dir="${XDG_STATE_HOME:-$HOME/.local/state}/hyperspace/notify"
            sid="${ANTIGRAVITY_CONVERSATION_ID:-}"
            case "$sid" in
                "" | */* | .*) finish ;;
            esac
            [ -e "$dir/$sid" ] || finish
            ;;
    esac
fi

# The CLI: $HYPERSPACE_CLI (a command line), else `hyperspace` on the PATH,
# else the absolute path that the install wrote next to this script. The
# script finds that file from its own path, not from the working directory:
# a file in the working directory could name a program that is not trusted.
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
        *) finish ;;
    esac
    [ -x "$cli" ] || finish
    set -- "$cli"
else
    finish
fi

out="$(printf '%s' "$input" | "$@" hook --harness agy 2>/dev/null)"
[ "$event" = PreToolUse ] && exit 0
[ -n "$out" ] || finish
printf '%s\n' "$out"
exit 0

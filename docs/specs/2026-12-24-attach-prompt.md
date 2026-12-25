# Hyperspace prompt editor for a new session

Status: prototype. Date: 2026-12-24. This changes the questions of
[attach new session](2026-12-03-attach-new-session.md) and
[attach new harness](2026-12-11-attach-new-harness.md).

## Editor

`n` and `hyperspace attach --new` open the same editor. See
[Start a session](../deploy.md#start-a-session) for the keys. The editor uses
prompt_toolkit for multiline input, cursor movement, scrolling, undo and
bracketed paste. It loads only for the editor.

The editor grows with the text up to 12 rows, then scrolls. The completion
menu and notices appear directly below the text. Recent drafts appear above
the editor on terminals with at least 11 rows. The newest draft is at the
bottom. The selector adds **New prompt** below it. Each press of ↑ from there
selects the next older draft. The selector also works on smaller terminals.

The user selects a host, a harness, a model, a workspace or a project at the
cursor. The menu uses the fuzzy match of the attach selectors. An exact name
comes first. Plugins supply the harness aliases and model names. The editor
offers them when at least one host has that harness. The user can select a
harness or model before the host. A host change can change the default
harness. It keeps an explicit harness choice. The editor checks the
combination before submission, also for saved drafts. The path choices come
from the workspaces of the attach list and from local directory completion. A
remote host can give its home directory for `~`. The header shows the resolved
path.

The drafts use separate keys in the state database, each with the cache
identity of the API and a random id. A draft holds the text, cursor,
destination, project and last save time. A new editor always starts blank. The
client saves a nonempty prompt before a start. No draft goes to the Hyperspace
server. A failed start keeps the draft. There is no automatic retry.

## Start and attach

An empty message uses the idle start and cleanup of the previous specs. With a
message, the client uses a [direct launch](2026-11-30-direct-launch.md) with
the selected model and the [workspace trust](2026-12-24-workspace-trust.md)
check. It needs no launch record or origin. The session id from the driver
identifies the session to attach to. The client removes the draft when it has
this id, gives the session its project and attaches as for a running session.
An attach error after this point leaves the session running.

For a remote start, the confirmation of the way still applies. A start with a
message adds `--read-prompt` and an optional `--model` to the remote command.
The receiving client needs `--new --no-remote`, a workspace and a harness. It
does not open a second editor. The client sends the prompt over the terminal
so that the remote command line and the Kubernetes exec URL contain no prompt.
This does not change how each harness gets the first message. A harness can
take the message as a command argument.

1. The receiver sets raw mode and sends the ready marker. An older client
   refuses the option before this step.
2. The sender writes one line of base64 of the UTF-8 prompt. This keeps
   control keys and SSH escapes out of the terminal input.
3. The receiver restores the terminal and checks the launch request. When the
   driver reports a session id, the receiver sends the started marker. The
   sender then removes the draft. The same connection carries the attach until
   the user leaves the session.

A lost connection can leave a draft for a message that did start. Check the
session list before a retry. The protocol of the Hyperspace server does not
change.

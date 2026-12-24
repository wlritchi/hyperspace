---
name: done
description:
  Only the user calls this skill, with an optional outcome note. It marks this
  session done in Hyperspace.
---

The user marks this session done. Their note is the text after the name of
this skill in the user's request. It can be empty.

Run this command alone with default permissions first. Omit
`sandbox_permissions` so an existing `hyperspace` allow rule can match even
outside a project. Pass the note as one shell-quoted argument. Leave out
`--note` if the note is empty.

```
hyperspace done --by-user --note '<note>'
```

Only if the sandbox blocks access to configuration, state or the network and
Codex permits escalation, retry with
`sandbox_permissions: "require_escalated"`. Respect Hyperspace permission
errors. Mark the session done only once.

Then report the result in one line. Do not start new work. The session stays
open: the user can keep talking to you, and their next prompt reopens the
session.

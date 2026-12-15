---
name: done
description:
  Only the user calls this skill, with an optional outcome note. It marks this
  session done in Hyperspace.
---

The user marks this session done. Their note is the text after the name of
this skill in the user's request. It can be empty.

Run this command once with `sandbox_permissions: "require_escalated"`, and
pass the note as one shell-quoted argument (leave out `--note` if the note is
empty):

```
hyperspace done --by-user --note '<note>'
```

The CLI needs the Hyperspace configuration, local state, and network access,
which the sandbox of Codex blocks.

Then report the result in one line. Do not start new work. The session stays
open: the user can keep talking to you, and their next prompt reopens the
session.

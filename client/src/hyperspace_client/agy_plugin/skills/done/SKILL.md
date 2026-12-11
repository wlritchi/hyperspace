---
name: done
description:
  Only the user calls this skill, as /hyperspace:done with an optional outcome
  note. It marks this session done in Hyperspace.
disable-model-invocation: true
---

The user marks this session done. Their note is the text after
`/hyperspace:done` in the user's request. It can be empty.

Run this command once, with the note as one shell-quoted argument (leave out
`--note` if the note is empty):

```
hyperspace done --by-user --note '<note>'
```

Then report the result in one line. Do not start new work. The session stays
open: the user can keep talking to you, and their next prompt reopens the
session.

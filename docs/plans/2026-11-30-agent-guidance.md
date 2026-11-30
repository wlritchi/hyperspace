# Plan: agent guidance for follow-up sessions

Spec: [2026-11-30-followups](../specs/2026-11-30-followups.md), section "Agent
guidance". The origin link and the idle stop are separate tracks.

## Steps

1. Config: the setting `brief` (config.toml, default `true`, a boolean). The
   check for `exclude_cwd` moves to `Config.excludes(workspace)`, so that the
   CLI and the hooks use the same rule.
2. Adapter: `ClaudeCode.session_brief()` gives the text of the brief from the
   spec. Each bullet is one line, so the text does not depend on the wrap of
   the spec.
3. Hooks: at SessionStart, for each `source`, `handle` puts the brief before
   the notices. There is no brief if `brief` is `false`, if the workspace (the
   `cwd` of the payload, else the workspace in local state) is excluded, or in
   a backfill turn (`HYPERSPACE_STATUS_SELF_ONLY=1`).
4. Plugin: the new skill `followups`, and the changes to the skills
   `session-status` and `session-overview`. The skill starts a follow-up with
   `hyperspace launch --wait`: without `--wait`, a launch through the server
   prints the launch id, not the session id. The spec gets the same change.
5. Tests: the brief for each source and before the notices; no brief for each
   of the three conditions; the brief text is the text in the spec; the skill
   files have the rules and descriptions that the spec gives.
6. Docs: the status spec (the SessionStart transition and the plugin skills),
   `docs/deploy.md` (the setting `brief`), and the setting tables in
   `config.py` and `hooks.py`.

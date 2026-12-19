# system_prompts/ — Agent Role & Directive Files (Browser Agent)

These are the actual "system" role messages used when invoking a model for each sub-agent role. They define **identity, objective, and hard rules** — paired at runtime with the relevant files from `../context/`.

| File | Used By |
|---|---|
| `01_BROWSER_CONTROL_AGENT_SYSTEM_PROMPT.md` | The main browser-driving agent (any session mode) |
| `03_VISION_FALLBACK_SYSTEM_PROMPT.md` | Invoked only at Tier-3 of the Action Execution Ladder |
| `04_COPILOT_PROPOSAL_SYSTEM_PROMPT.md` | Active only when a session's mode = co-pilot |

`02_VIDEO_ASSET_SOURCING_SYSTEM_PROMPT.md` lives with its owning skill:
`../../video-studio/system_prompts/02_VIDEO_ASSET_SOURCING_SYSTEM_PROMPT.md`.

See the master plan (`ARTGEN_VIDEO_BROWSER_COPILOT_PLAN.md`) in the ops repo (`ARTGEN25/artgen-ops`) for full architecture and reasoning.

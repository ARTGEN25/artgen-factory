# context/ — Environment & World-Info Files (Browser Agent)

These files are loaded into an agent's context window alongside its system prompt. They describe **facts about the environment, rules, and current state** — not behavioral persona/directives (those live in `../system_prompts/`).

| File | Purpose |
|---|---|
| `01_BROWSER_AGENT_ENVIRONMENT_CONTEXT.md` | What the Browser Agent can/cannot do, available Control-Plane actions |
| `03_SITE_GUIDANCE_FILE_TEMPLATE.md` | Template to create one guidance file per external site used for asset sourcing |
| `04_ACTION_EXECUTION_LADDER_CONTEXT.md` | Tier-1/2/3 escalation rule for browser actions |
| `05_INTERRUPT_TIER_POLICY_CONTEXT.md` | When to pause for a human vs continue silently |
| `06_CREDIT_LEDGER_SCHEMA_CONTEXT.md` | Schema/fields for tracking free-tier quota per external site |

`02_VIDEO_ASSET_SOURCING_CONTEXT.md` lives with its owning skill:
`../../video-studio/context/02_VIDEO_ASSET_SOURCING_CONTEXT.md`.

See the master plan (`ARTGEN_VIDEO_BROWSER_COPILOT_PLAN.md`) in the ops repo (`ARTGEN25/artgen-ops`) for full architecture and reasoning.

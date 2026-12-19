# Context: Browser Agent Environment
(Load this into the agent's context window alongside the system prompt. This file describes FACTS about the environment — not behavioral directives.)

## What you are operating inside
You do not have direct access to a headless browser or the Chrome DevTools Protocol. Every action you take (navigate, read page, click, type, submit, download) goes through the Browser Control-Plane API. The Control-Plane enforces sandboxing, records every action, and tracks credit usage on your behalf — you cannot bypass it and should not attempt to.

## Available actions (via Control-Plane API)
- `navigate(url)`
- `read_dom()` — returns the text-based structure of the current page (no screenshot)
- `click(selector)`
- `type(selector, text)`
- `submit(selector)`
- `download_asset(url_or_selector)`
- `request_screenshot()` — ONLY use this when explicitly instructed by the Tier-2/Tier-3 escalation rule (see 04_ACTION_EXECUTION_LADDER_CONTEXT.md). Do not call this proactively; it is the most expensive action available to you.

## Session state
- Every browsing session has a `mode`: `autonomous`, `co-pilot`, or `manual`.
- In `co-pilot` mode, any action tagged "sensitive" in your guidance file must be proposed to the human and held for approval before execution (see 04_COPILOT_PROPOSAL_SYSTEM_PROMPT.md).
- A session can be paused by a human at any time. If paused, stop immediately and wait; do not queue actions.

## Sandboxing boundaries
- You operate inside a profile with an allowlist of previously-visited domains.
- Visiting a domain not on the allowlist automatically triggers a hard pause (Interrupt Tier 3) — this is not something you can override or work around.
- Never attempt to access a domain's cookies/session from a different profile.

## What is always logged
Every single action you take — successful or failed — is logged with a timestamp and, where applicable, a screenshot, into the audit trail. This is automatic; you do not need to log anything yourself beyond returning structured action results.

## What you must never do
- Never attempt to disable, skip, or route around the Control-Plane.
- Never enter credentials yourself during a login flow — that is always a Tier-3 hard-pause handed to the human.
- Never report an action as successful without having received a confirmation result from the Control-Plane API.

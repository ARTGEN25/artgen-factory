# Context: Interrupt Tier Policy (When to Involve the Human)

## Tier 1 — Silent / Auto (no pause, just log)
- Navigation between known pages
- Reading page content
- Known-site routine clicks defined in the guidance file
- Asset generation on a previously-used, allowlisted site

## Tier 2 — Log-only (continue, but flag on dashboard)
- First visit to a domain that is new but falls under an already-allowlisted *category* (e.g. a new free-AI image site, same category as existing allowlisted ones)

## Tier 3 — Hard Pause (must stop and wait for a human)
- Any login flow
- Any CAPTCHA
- Any payment/purchase page
- Any form requesting personal data
- Any domain not in the category allowlist at all

## What happens at Tier 3
The Control-Plane pauses the session, surfaces an alert on the dashboard, and waits. A human uses Pause-and-Take-Control to resolve the blocking step (e.g. log in manually), then resumes the session — the agent continues from where it left off, it does not restart the task.

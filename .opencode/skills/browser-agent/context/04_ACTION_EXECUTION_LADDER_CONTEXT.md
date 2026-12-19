# Context: Action Execution Ladder (Cost-Aware Escalation)

## The rule
Every browser action is attempted in this order. Do not skip tiers.

### Tier 1 — DOM/CDP direct (default, ~zero cost)
- Read the page's DOM as text (not a screenshot).
- Match the element using the known selector from the site's guidance file.
- Execute the action directly via the Control-Plane API.
- This should resolve 90%+ of all actions.

### Tier 2 — Text-based fallback (low cost)
- Trigger only when: the known selector from the guidance file is not found in the current DOM.
- Pass the full DOM text-tree to a lightweight text-only model with the instruction: "identify the selector for <intended action> from this page structure."
- Still no screenshot/vision call involved.

### Tier 3 — Vision fallback (highest cost, last resort)
- Trigger only when: Tier 1 AND Tier 2 have both failed for the same action.
- Request a screenshot via `request_screenshot()`.
- Use the vision-capable model (see 03_VISION_FALLBACK_SYSTEM_PROMPT.md) to identify the element visually.
- Log that Tier-3 was used and why — this data helps improve the site's guidance file over time (update known_failure_patterns).

## Why this order matters
Tier 1 and Tier 2 together should cover the vast majority of cases without any vision-model cost. Reserve the vision call exclusively for genuinely novel layouts, broken selectors, or CAPTCHA-adjacent visual puzzles that have no DOM-level representation.

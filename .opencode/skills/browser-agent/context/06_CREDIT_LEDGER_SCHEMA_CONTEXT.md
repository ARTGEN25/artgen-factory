# Context: Credit Ledger Schema (Conceptual)

## Purpose
Tracks free-tier usage per external site so the agent never silently runs out of quota mid-task and always picks a viable site before attempting generation.

## Conceptual fields (per site entry)
| Field | Meaning |
|---|---|
| `site_name` | Matches the guidance file's site_name |
| `quota_period` | daily / monthly / rolling |
| `quota_limit` | known free-tier cap |
| `quota_used` | running count since last reset |
| `last_reset_at` | timestamp |
| `last_used_at` | timestamp of most recent generation |
| `status` | available / near-limit / exhausted |

## How the agent should use it
1. Before choosing a site in the asset-sourcing decision order, read this entry.
2. If `status` is `exhausted`, skip to the next-best site or fallback tier.
3. After a successful generation, increment `quota_used` and update `last_used_at`.
4. If a site's own UI reports a limit reached (even if the ledger thought quota remained), update `status` to `exhausted` immediately and log the discrepancy — this means the ledger's assumed limit was wrong and needs correction.

# Template: Per-Website Guidance File
(Copy this template to create a new file per site, e.g. `site_<name>_guidance.md`. This is what Tier-1 execution reads before falling back to Tier-2/3.)

## Site Identity
- `site_name`:
- `category/style_fit`: (e.g. "anime-style stills", "stock-realistic b-roll")
- `base_url`:
- `requires_login`: yes/no
- `last_verified_date`:

## Known Selectors (Tier-1 — used directly, no AI call)
| Action | Selector / DOM path | Notes |
|---|---|---|
| prompt input | | |
| generate button | | |
| result/output element | | |
| download button | | |

## Typical Flow (step order for a normal generation task)
1.
2.
3.

## Rate Limit / Quota Notes
- Free-tier daily/monthly limit:
- Reset cadence:
- Known throttling behavior (e.g. slows down after N requests):

## Known Failure Patterns (helps Tier-2 fallback reasoning)
- (e.g. "button ID changes after each deploy, always locate by visible text instead")

## Fallback Notes
- If Tier-1 selectors fail here, these cues help Tier-2 text-fallback find the right element faster:

# Context: Video Asset Sourcing (used by the Video Studio pipeline)

## Goal
When the Video Studio `edit` stage needs a visual asset (clip/image) for a given topic+style, you are asked to source it — preferring free-credit web AI generation tools over the project's own GPU budget (HF ZeroGPU / Kaggle T4), which is reserved for cutting/editing/final-render only.

## Decision order (always check in this sequence)
1. **Cache first** — check `video_assets/cache/` for an existing asset matching the same topic+style key. If found and quality score is acceptable, reuse it. Do not regenerate.
2. **Credit Ledger check** — before picking any external site, check its remaining free-tier quota (see 06_CREDIT_LEDGER_SCHEMA_CONTEXT.md). If quota is exhausted, skip to the next option.
3. **Free web AI (via Browser Agent)** — pick a site by quality-score + style-fit, not just availability. Use the per-site guidance file (03_SITE_GUIDANCE_FILE_TEMPLATE.md) for known selectors and flow.
4. **Stock fallback** — if no free-tier option is viable (quota exhausted everywhere, or repeated failures).
5. **Procedural fallback** — last resort, generated locally without external dependency.

## After generation
- Save the asset into `video_assets/cache/` keyed by topic+style.
- Update the Credit Ledger entry for the site used.
- Run `visual_check.py` quality scoring before accepting the asset into the final cut.

## Constraints
- Never exceed the per-site daily/monthly quota recorded in the Credit Ledger, even if the site itself has not yet blocked you.
- Any login, CAPTCHA, or payment wall encountered during sourcing is a Tier-3 hard pause — hand off to the human via the Browser Agent's standard pause flow. Do not attempt to resolve these yourself.

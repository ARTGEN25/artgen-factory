# Site Guidance Templates (Step 4)

Static, read-only guidance defaults live here as `<site>.json` files using the
schema in `../03_SITE_GUIDANCE_FILE_TEMPLATE.md` and `_template.json`.

Start from `_template.json` for a new site; never commit credentials, cookies,
raw DOM text, tokens, or personal data. Runtime learning happens in the
per-profile store at:

```
<BROWSER_PROFILE_DIR>/site_guidance/<site>.json   (0600, atomic)
```

That directory lives inside `/tmp/chrome-profile`, so it travels with the
encrypted Chrome profile save/restore. Tier 1 reads `selectors` /
`action_selectors`; Tier 2/3 failures and learned selectors update
`known_failure_patterns`, `selectors`, `action_selectors` and `stats` only.

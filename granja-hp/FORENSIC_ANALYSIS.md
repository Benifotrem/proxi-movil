# Forensic Analysis: Private Seller Capture

**Date**: 2024-12-18
**Baseline**: main @ c909cfd (after PR #46-#52)
**Analyzed by**: Claude Opus 4.5

## Executive Summary

The "private seller capture" functionality **was never fully implemented** in `inmo_worker.py`. The portal configs have correct selectors, but the extraction code is incomplete.

## Timeline of Relevant Commits

| Commit | Date | Change |
|--------|------|--------|
| `d36671d` | PR#42 | Added `inmo_worker.py` with minimal `ListingExtractor` |
| `7e04236` | PR#43 | Added portal configs with TODO selectors |
| `32b02cb` | PR#44 | Fixed `advertiser_type` selector for Idealista |
| `310afa9` | PR#47 | Added `url_explorer.py` (JSON-LD/OG extraction) |
| `40a2b0d` | PR#48 | Added `listing_tracker.py` with `derive_seller_signal()` |
| `e7cdef5` | PR#50 | Added `pipeline_ingest.py` bridge |
| `dfef893` | PR#51 | Added seller signal derivation to tracker |

## Root Cause Analysis

### Finding 1: Incomplete ListingExtractor

`inmo_worker.py:121-172` defines `ListingExtractor(HTMLParser)` which ONLY extracts:
- Images from `<img>` tags
- Coordinates from `data-lat`/`data-lng` attributes

**Missing**: Does NOT use CSS/XPath selectors from portal configs to extract:
- `price`, `title`, `address`
- `advertiser_name`, `advertiser_type`
- `bedrooms`, `bathrooms`, `area_m2`

### Finding 2: Portal Configs Are Correct

All 8 portal configs in `sources/*.json` have properly defined selectors:

```json
"advertiser_type": {
  "css": "div.professional-name div.name",
  "attribute": "text",
  "mapping": {
    "particular": "private",
    "profesional": "agency",
    ...
  }
}
```

### Finding 3: New Tools Work Correctly

The new tool suite (`url_explorer.py` → `pipeline_ingest.py` → `listing_tracker.py`) correctly:
- Extracts JSON-LD structured data
- Derives seller signals from advertiser data
- Stores and exports with seller type classification

**Tests pass**: 14/14 in `listing_tracker.py`, 2/2 in `pipeline_ingest.py`

## What Was NOT Broken By Recent PRs

| Component | Status | Evidence |
|-----------|--------|----------|
| Portal configs | OK | All 8 have correct advertiser selectors |
| Seller signal derivation | OK | Test 14 passes with 5 test cases |
| RGPD compliance | OK | phone.enabled: false in all portals |
| JSON-LD extraction | OK | url_explorer.py extracts correctly |
| SQLite lifecycle tracking | OK | 14/14 tests pass |

## What Was Never Implemented

| Component | Status | Location |
|-----------|--------|----------|
| CSS selector parsing | MISSING | `inmo_worker.py:ListingExtractor` |
| XPath selector parsing | MISSING | `inmo_worker.py:ListingExtractor` |
| Field mapping (particular→private) | MISSING | `inmo_worker.py:ListingExtractor` |

## Recommended Actions

### Option A: Use New Tool Suite (Recommended)

The new tools in `granja-hp/tools/` provide complete functionality:

```bash
# 1. Analyze fixture with url_explorer
python tools/url_explorer.py --file fixture.html --pretty

# 2. Ingest to tracker with seller signal
python tools/pipeline_ingest.py ingest --file fixture.html \
    --portal idealista --source-url "https://..."

# 3. Export with seller classification
python tools/listing_tracker.py export --format csv --output report.csv
```

### Option B: Implement ListingExtractor (Out of Scope)

Would require modifying `inmo_worker.py` which is frozen per project rules.

## External Factors (Not Code-Related)

The following external factors may also affect capture:

| Factor | Impact |
|--------|--------|
| WAF/Anti-bot (Cloudflare, DataDome) | Blocks requests, returns challenge pages |
| SPA/JavaScript rendering | HTML has no content without JS execution |
| Rate limiting (429) | Temporary blocks after too many requests |
| Session/cookies | Some portals require cookie consent |

These require operational changes (IP rotation, delays, etc.) not code fixes.

## Files Analyzed

- `granja-hp/inmo_worker.py` (READ-ONLY, frozen)
- `granja-hp/sources/*.json` (8 portal configs)
- `granja-hp/tools/listing_tracker.py`
- `granja-hp/tools/pipeline_ingest.py`
- `granja-hp/tools/url_explorer.py`

## Conclusion

The "private seller capture" regression is not due to recent PRs. The extraction logic in `inmo_worker.py` was always incomplete. The new tool suite (`tools/`) provides complete functionality and should be used for seller type classification.

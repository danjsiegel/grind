---
name: findings
description: Show checker findings for a grind run, grouped by adjudicated disposition, with the surface evidence each rests on.
argument-hint: "[run_id]"
---

# /grind:findings

Show checker findings for the current or specified run.

## Usage

`/grind:findings [run_id]`

## Steps

1. Run:
   ```
   grind findings [--run-id <run_id>] --json
   ```

2. If no findings: say "No findings recorded for this run."

3. Group findings by disposition:
   - **Actionable (open, adjudicated)** — show in a table: severity | category | title | rationale
   - **Closed (fixed, rejected, deferred)** — show count only unless user asks for detail

4. For any CRITICAL or HIGH open findings:
   - Show `exact_fix_action` so the user knows what the adjudicator wants
   - Mention that `grind resume <run_id>` will invoke the act stage to address them

5. If `open_finding_count == 0` and run is still held: suggest running `/grind:status` to understand the hold type.

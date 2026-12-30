# AI SAST Context Rule Impact Report

Shows which AI SAST findings went away, appeared or stayed after an AI Context Rule was added.
It can also compare any project between two dates. The output is a self-contained HTML report and a CSV.
The tool only reads from Endor Labs. It uses the `endorctl` login on your machine and the Python standard library.

```bash
# Every enabled rule that names projects (by UUID or tag)
python3 main.py -n <namespace>

# Any project, between two times
python3 main.py -n <namespace> --project <project-uuid> --from 2026-01-01 --to 2026-01-31T18:00Z
```

| Flag | Use |
|---|---|
| `-o` | Output folder. Default `generated_reports/ai_sast_rule_impact` (ignored by git) |
| `--notes` | JSON with the narrative and a reading of each finding. See below |
| `--title` | Report title |

Output: `report.html`, `findings.csv`, and `raw.json` (the finding logs and findings used).
Treat all three as customer data.

## How it works

- **Source:** finding logs record each create and delete, so the open set at any time can be rebuilt. The tool warns if the rebuilt set does not match the live findings.
- **Before:** the moment the rule was created. **After:** the end of the first full AI SAST rescan after the last rule edit, or the first AI SAST scan if there was no full rescan.
- **Re-reported:** same file, line and CWE under a new finding ID. Not counted as removed or added.

## Limits

- **A difference is not proof that the rule caused it.** A full rescan drops every finding that it does not detect again, and AI results vary between full rescans. Check the scan table for commit, scanner version and rescan changes.
- The platform does not record why each finding was removed. Use `--notes` to add your reading.
- Finding logs do not record severity changes. The report shows today's severity when it differs.
- Scan results are kept for about 21 days, so run the report soon after a rule change.
- Rules that apply to all projects are skipped. Use `--project` for those.

## Notes file

```json
{
  "summary": ["Paragraph at the top"],
  "actions": ["Next step"],
  "footer": "Signature line",
  "projects": {
    "<project-uuid>": {
      "story": ["Paragraph for this project"],
      "groups": {"in": "Named by the rule", "out": "Not covered by the rule"},
      "findings": {"<finding-uuid>": {"group": "in", "note": "Why"}}
    }
  }
}
```

Tests: run `python3 -m pytest -q` in this folder.

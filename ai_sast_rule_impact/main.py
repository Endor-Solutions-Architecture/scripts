#!/usr/bin/env python3
"""AI SAST before/after report: which findings appeared or went away between two points in time.

Rule mode (default): finds enabled AI Context Rules that name projects and compares each
project just before the rule was created with the first full AI SAST scan after its last edit.
Date mode: --project UUID --from T --to T compares any project between two times.

Read-only. Uses the endorctl login on this machine. Standard library only.
"""
import argparse, base64, csv, json, re, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import escape as esc
from pathlib import Path

UI = "https://app.endorlabs.com"
AI = "spec.method==SYSTEM_EVALUATION_METHOD_DEFINITION_AI_SAST"
LOGO = Path(__file__).resolve().parent.parent / "block_mode_readiness" / "endor-logo.svg"
GRACE = timedelta(minutes=2)  # finding logs land a few seconds after a scan ends
SEV = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}


def ts(s):
    s = re.sub(r"(\.\d{6})\d+", r"\1", s.replace("Z", "+00:00"))
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def fmt(d):
    return d.strftime("%Y-%m-%d %H:%M UTC")


def api(ns, api_url, resource, filt):
    cmd = ["endorctl", "api", "list", "-n", ns, "-a", api_url, "-r", resource,
           "--traverse", "--list-all", "-t", "120s"] + (["-f", filt] if filt else [])
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"endorctl failed for {resource}: {r.stderr.strip()[-400:]}")
    return (json.loads(r.stdout).get("list") or {}).get("objects") or []


def collect(ns, api_url, uuid):
    q = {"project": ("Project", f"uuid=={uuid}"),
         "logs": ("FindingLog", f"meta.parent_uuid=={uuid} and context.type==CONTEXT_TYPE_MAIN and {AI}"),
         "findings": ("Finding", f"spec.project_uuid=={uuid} and context.type==CONTEXT_TYPE_MAIN and {AI}"),
         "scans": ("ScanResult", f"meta.parent_uuid=={uuid} and context.type==CONTEXT_TYPE_MAIN")}
    with ThreadPoolExecutor(4) as ex:
        out = dict(zip(q, ex.map(lambda v: api(ns, api_url, *v), q.values())))
    if not out["project"]:
        sys.exit(f"project {uuid} not found in {ns}")
    out["project"] = out["project"][0]
    return out


def has_key(o, k):
    if isinstance(o, dict):
        if k in o:
            return o[k]
        o = list(o.values())
    if isinstance(o, list):
        for v in o:
            r = has_key(v, k)
            if r is not None:
                return r
    return None


def slim_scans(raw):
    rows = []
    for o in raw:
        s = o["spec"]
        if not s.get("end_time") or s.get("type") != "TYPE_ALL_SCANS":
            continue
        env = s.get("environment") or {}
        rows.append({"uuid": o["uuid"], "ns": o["tenant_meta"]["namespace"],
                     "start": ts(o["meta"]["create_time"]), "end": ts(s["end_time"]),
                     "sha": sorted((v.get("ref", ""), v.get("sha", "")) for v in s.get("versions") or []),
                     "version": env.get("endorctl_version", ""),
                     "ai": "SCAN_COMPONENT_AI_SAST" in (s.get("components_executed") or []),
                     "full": bool(has_key(env.get("config"), "AISastRescan"))})
    return sorted(rows, key=lambda r: r["start"])


def build_findings(raw):
    """One record per finding, with its open and close time, from create/delete logs."""
    f = {}
    for o in sorted(raw["logs"], key=lambda o: ts(o["meta"]["create_time"])):
        s, when = o["spec"], ts(o["meta"]["create_time"])
        loc = (s.get("location") or [""])[0]
        m = re.search(r"/blob/([0-9a-f]+)/(.+?)(?:#L(\d+).*)?$", loc)
        r = f.setdefault(s["finding_uuid"], {"uuid": s["finding_uuid"], "opened": None, "closed": None})
        r.update(ns=o["tenant_meta"]["namespace"], level=s["level"].replace("FINDING_LEVEL_", ""),
                 title=o["meta"].get("description", ""), cwe=(s.get("sast") or {}).get("rule_id", ""),
                 url=loc, file=m[2] if m else loc, line=m[3] if m and m[3] else "")
        if s["operation"] == "OPERATION_CREATE":
            r["opened"] = when
        elif s["operation"] == "OPERATION_DELETE":
            r["closed"] = when
            r["opened"] = r["opened"] or ts(s["introduced_at"])
    live = {o["uuid"]: o for o in raw["findings"]}
    for u, o in live.items():
        if u in f:
            f[u]["level_now"] = o["spec"]["level"].replace("FINDING_LEVEL_", "")
            text = o["spec"].get("explanation") or ""
            f[u]["why"] = re.sub(r"^\*\*Priority:\*\*\s*\S+\s*", "", text.split("\n\n")[0]).strip()
    opened = {u for u, r in f.items() if r["opened"] and not r["closed"]}
    return f, opened == set(live), (len(opened), len(live))


def open_at(f, t):
    return {u for u, r in f.items() if r["opened"] and r["opened"] <= t and not (r["closed"] and r["closed"] <= t)}


def compare(f, t0, t1):
    a, b = open_at(f, t0), open_at(f, t1)
    gone, new, again = a - b, b - a, []
    # Same file, line and weakness on both sides: the finding was re-reported under a new ID.
    key = lambda u: (f[u]["file"], f[u]["line"], f[u]["cwe"])
    for u in sorted(gone):
        for v in sorted(new):
            if key(u) == key(v):
                again.append((u, v)); new.discard(v); gone.discard(u)
                break
    brief = {u for u, r in f.items() if r["opened"] and r["closed"] and t0 < r["opened"] and r["closed"] <= t1}
    return {"before": a, "after": b, "gone": gone, "new": new, "again": again, "brief": brief, "kept": a & b}


def pick_window(rule, scans):
    created, edited = ts(rule["meta"]["create_time"]), ts(rule["meta"]["update_time"])
    after = [s for s in scans if s["ai"] and s["start"] >= edited]
    if not after:
        return created, None
    pick = next((s for s in after if s["full"]), after[0])
    return created, pick["end"] + GRACE


def rule_projects(rule, ns, api_url):
    sel = rule["spec"].get("project_selector") or []
    out = [s.split("=", 1)[1] for s in sel if s.startswith("$uuid=")]
    tags = [s for s in sel if not s.startswith("$")]
    if tags:
        out += [p["uuid"] for p in api(ns, api_url, "Project", f"meta.tags contains [{','.join(tags)}]")]
    skip = {s.split("=", 1)[1] for s in rule["spec"].get("project_exceptions") or [] if s.startswith("$uuid=")}
    return [u for u in dict.fromkeys(out) if u not in skip]


# ---------- output ----------
def link(url, text):
    return f'<a href="{esc(url, True)}" target="_blank" rel="noopener">{esc(text)}</a>' if url.startswith("https://") else esc(text)


def pill(level):
    return f'<span class="pill {level.lower()}">{level.title()}</span>'


def sevs(f, us):
    c = {}
    for u in us:
        c[f[u]["level"]] = c.get(f[u]["level"], 0) + 1
    return ", ".join(f"{c[k]} {k.title()}" for k in sorted(c, key=lambda k: SEV.get(k, 9))) or "none"


def table(f, us, live, notes, groups):
    if not us:
        return '<p class="muted">None.</p>'
    order = {g: i for i, g in enumerate(groups)}
    us = sorted(us, key=lambda u: (order.get(notes.get(u, {}).get("group"), 99), SEV.get(f[u]["level"], 9), f[u]["file"]))
    has = any(u in notes for u in us)
    h = "<div class=scroll><table><tr><th>Severity</th><th>Finding</th><th>Code</th>" + ("<th>Rule scope</th>" if has else "") + "<th>Status today</th></tr>"
    for u in us:
        r, n = f[u], notes.get(u, {})
        loc = r["file"] + (f":{r['line']}" if r["line"] else "")
        now = link(f"{UI}/t/{r['ns']}/findings/{u}", "Open finding") if u in live else f"Removed {fmt(r['closed'])}" if r["closed"] else ""
        why = f'<div class=why>{esc(r["why"])}</div>' if r.get("why") else ""
        lv = f"<div class=why>now {r['level_now'].title()}</div>" if r.get("level_now", r["level"]) != r["level"] else ""
        g = f'<td><b>{esc(groups.get(n.get("group"), n.get("group", "")))}</b><div class=why>{esc(n.get("note", ""))}</div></td>' if has else ""
        h += f'<tr><td>{pill(r["level"])}{lv}</td><td><b>{esc(r["title"])}</b> <span class=muted>{esc(r["cwe"])}</span>{why}<div class="muted id">{u}</div></td><td class=code>{link(r["url"], loc)}</td>{g}<td>{now}</td></tr>'
    return h + "</table></div>"


def section(c, i):
    f, d, notes, groups = c["f"], c["delta"], c["notes"].get("findings", {}), c["notes"].get("groups", {})
    live, p = c["live"], c["name"]
    h = f'<section id="p{i}"><h2>{esc(p)}</h2><p class=muted>{link(c["project_url"], "Project in Endor Labs")} · {link(c["repo"], "Repository")}</p>'
    for para in c["notes"].get("story", []):
        h += f"<p class=story>{esc(para)}</p>"
    h += (f'<div class=cards><div><span>Before</span><b>{len(d["before"])}</b><small>{esc(sevs(f, d["before"]))}<br>{fmt(c["t0"])}</small></div>'
          f'<div class=ok><span>Removed</span><b>−{len(d["gone"])}</b><small>{esc(sevs(f, d["gone"]))}</small></div>'
          f'<div class=warn><span>Added</span><b>+{len(d["new"])}</b><small>{esc(sevs(f, d["new"]))}</small></div>'
          f'<div><span>After</span><b>{len(d["after"])}</b><small>{esc(sevs(f, d["after"]))}<br>{fmt(c["t1"])}</small></div>'
          f'<div><span>Open today</span><b>{len(live)}</b><small>as of {fmt(c["now"])}</small></div></div>')
    if c["again"]:
        h += f'<p class=muted>{len(c["again"])} finding(s) were re-reported at the same file, line and weakness under a new ID. They are not counted as removed or added.</p>'
    if groups:
        h += "<h3>How the removed findings relate to the rule text</h3><div class=scroll><table><tr><th>Group</th><th>Removed</th><th>Severity</th></tr>"
        for g, label in groups.items():
            us = [u for u in d["gone"] if notes.get(u, {}).get("group") == g]
            if us:
                h += f"<tr><td>{esc(label)}</td><td>{len(us)}</td><td>{esc(sevs(f, us))}</td></tr>"
        h += "</table></div><p class=muted>This grouping is a manual reading of each file against the rule text. The platform does not record a removal reason per finding.</p>"
    h += "<h3>Scans around the change</h3><div class=scroll><table><tr><th>Main branch scan</th><th>Commit</th><th>Scanner</th><th>AI SAST</th><th>Added</th><th>Removed</th><th>Open after</th></tr>"
    marks = [(t, s) for t, s in c["marks"]]
    lo, prev = c["t0"] - timedelta(days=3), None
    for n, s in enumerate(c["scans"]):
        nxt = c["scans"][n + 1]["start"] if n + 1 < len(c["scans"]) else c["now"] + GRACE
        begin = s["start"]
        if begin >= lo:
            for t, label in list(marks):
                if t <= begin:
                    h += f'<tr class=mark><td colspan=7>{fmt(t)} · {esc(label)}</td></tr>'; marks.remove((t, label))
            add = sum(1 for r in f.values() if r["opened"] and begin <= r["opened"] < nxt)
            rem = sum(1 for r in f.values() if r["closed"] and begin <= r["closed"] < nxt)
            shas = " ".join(x[1][:7] for x in s["sha"])
            new = ' <span class="tag">new commit</span>' if prev is not None and s["sha"] != prev else ""
            mode = "Full rescan" if s["full"] else "Incremental" if s["ai"] else "Not run"
            h += (f'<tr><td>{link(f"{UI}/t/{s["ns"]}/scan-history/{s["uuid"]}", fmt(begin))}</td><td class=code>{esc(shas)}{new}</td><td>{esc(s["version"])}</td><td>{mode}</td>'
                  f'<td>{add or "–"}</td><td>{rem or "–"}</td><td>{len(open_at(f, nxt - timedelta(microseconds=1)))}</td></tr>')
        prev = s["sha"]
    h += "</table></div>"
    h += "<p class=muted>Added and removed include changes that a pull request scan made before the next main branch scan.</p>"
    for title, us in (("Removed findings", d["gone"]), ("Added findings", d["new"]), ("Re-reported under a new ID", {v for _, v in c["again"]}),
                      ("Appeared and went away inside the window", d["brief"]), ("Unchanged findings", d["kept"])):
        if us:
            h += f"<h3>{title} ({len(us)})</h3>" + table(f, us, live, notes, groups)
    if c["rule"]:
        r = c["rule"]
        h += f'<details><summary>Rule text: {esc(r["meta"]["name"])}</summary><pre>{esc(r["spec"]["context"])}</pre></details>'
    return h + "</section>"


CSS = """
:root{--green:#00D26A;--dark:#1A1A2E;--card:#F8F9FA;--border:#DEE2E6;--text:#1A1A2E;--muted:#5A6577}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--text);background:#fff}
header{background:var(--dark);color:#fff;border-bottom:4px solid var(--green)}header>div,main{max-width:1180px;margin:auto;padding:24px}
header img{height:40px;display:block;margin-bottom:18px;background:#fff;padding:9px 14px;border-radius:6px}h1{margin:0 0 4px;font-size:28px}header p{margin:0;color:#c9cedb}
h2{font-size:23px;margin:36px 0 4px;padding-top:20px;border-top:1px solid var(--border)}h3{font-size:16px;margin:28px 0 8px}
a{color:#0b6b43}.muted{color:var(--muted);font-size:13px}.story{max-width:78ch}.id{font-family:ui-monospace,monospace;font-size:11px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:18px 0}
.cards>div{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:14px}.cards span{font-size:13px;color:var(--muted)}
.cards b{display:block;font-size:30px;line-height:1.2}.cards small{color:var(--muted)}.cards .ok{border-top:3px solid var(--green)}.cards .warn{border-top:3px solid #E8963F}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13.5px}th{background:var(--dark);color:#fff;text-align:left}
th,td{padding:8px 10px;border-bottom:1px solid var(--border);vertical-align:top}.code{font-family:ui-monospace,monospace;font-size:12px;overflow-wrap:anywhere;min-width:190px}
.why{font-size:12.5px;color:var(--muted);max-width:62ch}.pill{border-radius:10px;padding:2px 9px;font-size:12px;font-weight:600;color:#fff;white-space:nowrap}
.critical{background:#7B2D26}.high{background:#B4431F}.medium{background:#E8963F;color:#1A1A2E}.low{background:#F0C75E;color:#1A1A2E}
.mark td{background:#e5faf0;font-weight:600}.tag{font:11px system-ui;background:#e8ecf0;border-radius:8px;padding:1px 6px;white-space:nowrap}
pre{white-space:pre-wrap;background:var(--card);border:1px solid var(--border);padding:14px;border-radius:8px;font-size:12.5px}details{margin:22px 0}summary{cursor:pointer;font-weight:600}
@media print{details,section,tr{break-inside:avoid}.scroll{overflow:visible}header{print-color-adjust:exact;-webkit-print-color-adjust:exact}}
"""


def render(cases, title, notes, now):
    logo = f'<img alt="Endor Labs" src="data:image/svg+xml;base64,{base64.b64encode(LOGO.read_bytes()).decode()}">' if LOGO.exists() else ""
    h = f'<!DOCTYPE html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>{esc(title)}</title><style>{CSS}</style>'
    h += f"<header><div>{logo}<h1>{esc(title)}</h1><p>AI SAST findings on the main branch context · data as of {fmt(now)}</p></div></header><main>"
    for para in notes.get("summary", []):
        h += f"<p class=story>{esc(para)}</p>"
    h += "<div class=scroll><table><tr><th>Project</th><th>Rule</th><th>Before</th><th>Removed</th><th>Added</th><th>After</th><th>Open today</th></tr>"
    for i, c in enumerate(cases):
        d = c["delta"]
        h += f'<tr><td><a href="#p{i}">{esc(c["name"])}</a></td><td>{esc(c["rule"]["meta"]["name"] if c["rule"] else "Date comparison")}</td><td>{len(d["before"])}</td><td>{len(d["gone"])}</td><td>{len(d["new"])}</td><td>{len(d["after"])}</td><td>{len(c["live"])}</td></tr>'
    h += "</table></div>"
    if notes.get("actions"):
        h += "<h3>Recommended next steps</h3><ol class=story>" + "".join(f"<li>{esc(a)}</li>" for a in notes["actions"]) + "</ol>"
    h += "".join(section(c, i) for i, c in enumerate(cases))
    h += ("<section><h2>How to read this</h2><ul class=story><li>Before and after are rebuilt from finding logs, which record when each finding was created and removed.</li>"
          "<li>A full rescan checks the whole repository again with AI. Results can differ between full rescans with no code or rule change, so a difference is not proof that a rule caused it.</li>"
          "<li>A removed finding no longer has a page in Endor Labs. Its link opens the code at the scanned commit.</li></ul></section>"
          + (f"<hr><p class=muted>{esc(notes['footer'])}</p>" if notes.get("footer") else "") + "</main></html>")
    return h


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-n", "--namespace", required=True)
    ap.add_argument("-a", "--api", default="https://api.endorlabs.com")
    ap.add_argument("--project", action="append", help="project UUID (repeatable); needs --from and --to")
    ap.add_argument("--from", dest="t0", help="before time, e.g. 2026-01-31 or 2026-01-31T18:00Z")
    ap.add_argument("--to", dest="t1", help="after time")
    ap.add_argument("--notes", help="JSON with narrative and per-finding notes (see README)")
    ap.add_argument("--title", default="AI Context Rules: before and after")
    ap.add_argument("-o", "--out", default="generated_reports/ai_sast_rule_impact")
    a = ap.parse_args()
    if a.project and not (a.t0 and a.t1):
        ap.error("--project needs --from and --to")
    notes = json.loads(Path(a.notes).read_text()) if a.notes else {}
    now, jobs = datetime.now(timezone.utc), []
    if a.project:
        jobs = [(None, p) for p in a.project]
    else:
        for r in api(a.namespace, a.api, "AISastCustomerContext", ""):
            if r["spec"].get("disable"):
                print(f"skip {r['meta']['name']}: disabled"); continue
            ps = rule_projects(r, a.namespace, a.api)
            if not ps:
                print(f"skip {r['meta']['name']}: applies to all projects, use --project")
            jobs += [(r, p) for p in ps]
    with ThreadPoolExecutor(3) as ex:
        raws = list(ex.map(lambda j: collect(a.namespace, a.api, j[1]), jobs))
    out = Path(a.out).expanduser(); out.mkdir(parents=True, exist_ok=True)
    cases = []
    for (rule, uuid), raw in zip(jobs, raws):
        f, ok, counts = build_findings(raw)
        scans, proj = slim_scans(raw["scans"]), raw["project"]
        name = re.sub(r"\.git$", "", proj["meta"]["name"]).rsplit("/", 1)[-1]
        if not ok:
            print(f"warning: {name}: log replay gives {counts[0]} open findings, live has {counts[1]}", file=sys.stderr)
        t0, t1 = pick_window(rule, scans) if rule else (ts(a.t0), ts(a.t1))
        if t1 is None:
            print(f"skip {name}: no AI SAST scan since the last edit of {rule['meta']['name']}"); continue
        d = compare(f, t0, t1)
        marks = [(ts(rule["meta"]["create_time"]), "Rule created"), (ts(rule["meta"]["update_time"]), "Rule last edited")] if rule else [(t0, "Before"), (t1, "After")]
        cases.append(dict(rule=rule, f=f, delta=d, again=d["again"], scans=scans, name=name, t0=t0, t1=t1, now=now, marks=marks,
                          live={o["uuid"] for o in raw["findings"]}, notes=notes.get("projects", {}).get(uuid, {}),
                          repo=re.sub(r"\.git$", "", proj["meta"]["name"]), project_url=f"{UI}/t/{proj['tenant_meta']['namespace']}/projects/{uuid}"))
        print(f"{name}: {fmt(t0)} -> {fmt(t1)}: before {len(d['before'])}, removed {len(d['gone'])}, added {len(d['new'])}, re-reported {len(d['again'])}, after {len(d['after'])}, today {len(raw['findings'])}, replay matches live: {ok}")
    if not cases:
        sys.exit("nothing to report")
    (out / "report.html").write_text(render(cases, a.title, notes, now))
    with open(out / "findings.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow("project change severity cwe title file line opened closed finding_uuid code_link finding_link scope_group scope_note".split())
        for c in cases:
            sets = [("removed", c["delta"]["gone"]), ("added", c["delta"]["new"]), ("re-reported", {v for _, v in c["again"]}),
                    ("appeared_and_removed", c["delta"]["brief"]), ("unchanged", c["delta"]["kept"])]
            for ch, us in sets:
                for u in sorted(us, key=lambda u: (SEV.get(c["f"][u]["level"], 9), c["f"][u]["file"])):
                    r, n = c["f"][u], c["notes"].get("findings", {}).get(u, {})
                    row = [c["name"], ch, r["level"], r["cwe"], r["title"], r["file"], r["line"], fmt(r["opened"]), fmt(r["closed"]) if r["closed"] else "", u, r["url"],
                           f"{UI}/t/{r['ns']}/findings/{u}" if u in c["live"] else "", n.get("group", ""), n.get("note", "")]
                    w.writerow(["'" + x if x[:1] in ("=", "+", "-", "@") else x for x in row])
    (out / "raw.json").write_text(json.dumps([{k: v for k, v in r.items() if k != "scans"} for r in raws]))
    print("wrote", out / "report.html")


if __name__ == "__main__":
    main()

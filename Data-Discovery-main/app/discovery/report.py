"""Writes the owner review page (report.html) from the classified inventory.

A static, self-contained page: no server, no external files. Agency owners confirm or override each
recommendation and download their decisions as CSV. At statewide scale the same view is an
Amazon QuickSight dashboard per agency.
"""
import html
import json
from collections import Counter, defaultdict

ORDER = ["Retire", "Move data", "Rebuild", "Replace", "Human review", "Manual review"]
KEY = {"Retire": "retire", "Move data": "move", "Rebuild": "rebuild", "Replace": "replace",
       "Human review": "review", "Manual review": "manual"}
ACTION = {
    "Retire": "Archive the original and a Parquet copy of every table to Amazon S3 with Object Lock; query with Amazon Athena when needed.",
    "Move data": "Load tables into Amazon Aurora PostgreSQL with an AWS Amplify web app, or into the S3 data lake with Amazon QuickSight if used mainly for reporting.",
    "Rebuild": "Rebuild as a cloud-native web app (Amplify, API Gateway, Lambda, Aurora PostgreSQL); start from the VBA analysis below.",
    "Replace": "Move users and data into the matching enterprise system.",
    "Human review": "A reviewer decides between Move data and Rebuild.",
    "Manual review": "Open the file by hand with the owner, then classify it.",
}

CSS = """
:root{--bg:#f3f5f8;--panel:#ffffff;--ink:#142033;--muted:#5a6678;--line:#dde2ea;--head:#142033;--headink:#f3f5f8;
--retire:#6b7686;--move:#2563c9;--rebuild:#c25e00;--replace:#0f7c70;--review:#6f45c9;--manual:#b3361f;color-scheme:light}
@media (prefers-color-scheme:dark){:root{--bg:#0f1622;--panel:#172131;--ink:#e8edf4;--muted:#9aa7b8;--line:#2a3648;
--head:#0b111b;--headink:#e8edf4;--retire:#97a2b2;--move:#6b9cf0;--rebuild:#f0a050;--replace:#3cc0ae;--review:#a688ee;
--manual:#ee7a63;color-scheme:dark}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.5 "Segoe UI",system-ui,-apple-system,Roboto,sans-serif}
header{background:var(--head);color:var(--headink);padding:32px 40px 28px}
header h1{margin:0 0 4px;font-size:28px;font-weight:650;letter-spacing:-.01em}
header p{margin:0;color:#aab6c8;font-size:15px}
main{max-width:1180px;margin:0 auto;padding:28px 40px 64px}
.bar{display:flex;height:44px;border-radius:8px;overflow:hidden;margin:4px 0 12px}
.bar span{display:flex;align-items:center;justify-content:center;color:#fff;font-weight:650;font-size:15px;min-width:36px}
.legend{display:flex;flex-wrap:wrap;gap:8px 22px;margin-bottom:28px;color:var(--muted);font-size:14px}
.legend b{color:var(--ink);font-weight:650}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px;vertical-align:0}
h2{font-size:19px;margin:32px 0 10px;font-weight:650}
.agency{background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden}
details{border-top:1px solid var(--line)}details:first-of-type{border-top:0}
summary{display:grid;grid-template-columns:minmax(220px,1.6fr) 150px 70px 90px 1fr;gap:14px;align-items:center;
padding:14px 18px;cursor:pointer;list-style:none}
summary::-webkit-details-marker{display:none}
summary:focus-visible{outline:2px solid var(--move);outline-offset:-2px}
.name{font-weight:600;word-break:break-word}.name small{display:block;color:var(--muted);font-weight:400;font-size:13px}
.pill{display:inline-block;padding:3px 10px;border-radius:999px;font-size:13px;font-weight:650;color:#fff;white-space:nowrap}
.num{color:var(--muted);font-size:14px}.num b{color:var(--ink);font-weight:600}
select{font:inherit;font-size:14px;padding:5px 8px;border-radius:6px;border:1px solid var(--line);background:var(--panel);color:var(--ink);max-width:220px}
.body{padding:4px 18px 20px 18px;display:grid;grid-template-columns:1.4fr 1fr;gap:28px}
.body h3{font-size:14px;margin:12px 0 6px;color:var(--muted);font-weight:600}
.body ul{margin:0;padding-left:20px}.body li{margin:3px 0}
table.score{border-collapse:collapse;width:100%;font-size:14px}
table.score td{padding:4px 0;border-bottom:1px solid var(--line)}table.score td:last-child{text-align:right;font-weight:600}
.facts{font-size:14px;color:var(--muted)}.facts b{color:var(--ink);font-weight:600}
.tools{display:flex;gap:12px;align-items:center;margin:24px 0 0}
button{font:inherit;font-weight:600;padding:9px 16px;border-radius:8px;border:0;background:var(--ink);color:var(--bg);cursor:pointer}
button:focus-visible{outline:2px solid var(--move);outline-offset:2px}
.note{color:var(--muted);font-size:14px}
@media (max-width:820px){main,header{padding-left:18px;padding-right:18px}
summary{grid-template-columns:1fr auto}summary .num,summary select{grid-column:1/-1}.body{grid-template-columns:1fr}}
"""

JS = """
function download(){
  const rows=[["path","recommended","owner_decision"]];
  document.querySelectorAll('select[data-path]').forEach(s=>rows.push([s.dataset.path,s.dataset.rec,s.value]));
  const csv=rows.map(r=>r.map(v=>'"'+String(v).replace(/"/g,'""')+'"').join(',')).join('\\n');
  const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([csv],{type:'text/csv'}));
  a.download='owner_decisions.csv';a.click();
}
async function saveDecision(select){
  const selected=select.value;
  const decision=selected.startsWith('Confirm: ')?selected.slice(9):selected.startsWith('Change to: ')?selected.slice(11):selected;
  if(decision==='Pending')return;
  try{
    const response=await fetch('/api/decisions',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({path:select.dataset.path,owner_decision:decision})});
    if(!response.ok)throw new Error(await response.text());
    select.dataset.saved='true';
  }catch(error){
    select.dataset.saved='false';
    console.warn('Decision was not saved to the review server. Use the CSV download when offline.',error);
  }
}
document.querySelectorAll('select[data-path]').forEach(s=>{
  s.addEventListener('click',e=>e.stopPropagation());
  s.addEventListener('change',()=>saveDecision(s));
});
async function watchReport(){
  try{
    const response=await fetch('/api/version',{cache:'no-store'});
    if(response.ok){
      const current=(await response.json()).version;
      if(window.__omesReportVersion&&current!==window.__omesReportVersion){location.reload();return;}
      window.__omesReportVersion=current;
    }
  }catch(error){ /* Static file use remains supported without a server. */ }
  setTimeout(watchReport,2500);
}
watchReport();
"""


def _e(s):
    return html.escape(str(s))


def _outcome(r):
  """Return the reviewed decision when present, otherwise the recommendation."""
  owner_decision = r.get("owner_decision")
  if owner_decision and owner_decision != "Pending":
    return owner_decision
  return r.get("recommendation") or r.get("outcome") or r.get("final_outcome") or "Manual review"


def write_report(inventory, path, now):
    counts = Counter(_outcome(r) for r in inventory)
    total = len(inventory)
    bar = "".join(
        f'<span style="background:var(--{KEY[o]});flex:{counts[o]}" title="{_e(o)}: {counts[o]}">{counts[o]}</span>'
        for o in ORDER if counts[o])
    legend = "".join(
        f'<div><span class="dot" style="background:var(--{KEY[o]})"></span><b>{_e(o)}</b> {counts[o]}</div>'
        for o in ORDER if counts[o])

    by_agency = defaultdict(list)
    for r in inventory:
        by_agency[r["agency"]].append(r)

    sections = []
    for agency in sorted(by_agency):
        items = []
        for r in sorted(by_agency[agency], key=lambda r: (ORDER.index(_outcome(r)), r["path"])):
            outcome = _outcome(r)
            k = KEY[outcome]
            decision = r.get("owner_decision", "Pending")
            options = ["Pending", f"Confirm: {outcome}"] + [
              f"Change to: {o}" for o in ORDER if o != outcome
            ]
            selected_option = "Pending" if decision == "Pending" else f"Confirm: {decision}"
            if selected_option not in options:
              options.append(selected_option)
            opts = "".join(
              f'<option value="{_e(o)}"{" selected" if o == selected_option else ""}>{_e(o)}</option>'
              for o in options
            )
            score = "" if r["score"] is None else f"<b>{r['score']}</b> score"
            breakdown = "".join(f"<tr><td>{_e(n)}</td><td>+{v}</td></tr>" for n, v in r.get("score_breakdown", {}).items())
            facts = []
            if "tables" in r:
                facts.append(f"<b>{r['tables']}</b> tables, <b>{r['rows']:,}</b> rows")
                if r.get("linked_tables"):
                    facts.append(f"<b>{r['linked_tables']}</b> linked tables to {_e(', '.join(r['linked_to']))}")
                facts.append(f"<b>{r['vba_lines']}</b> lines of VBA ({_e(r['vba_complexity'])} complexity)"
                             if r["vba_lines"] else "No VBA code")
            facts.append(f"Last activity <b>{_e(r['last_activity'])}</b>, <b>{r['users_90d']}</b> users in 90 days")
            facts.append(f"{r['size_kb']:,} KB, role: {_e(r['role'])}")
            vba = (f"<h3>What the code does</h3><p>{_e(r['vba_summary'])}</p>"
                   f"<p class='note'>Analysis: {_e(r['analysis_source'])}</p>") if r.get("vba_lines") else ""
            items.append(f"""
<details>
  <summary>
    <div class="name">{_e(r['file_name'])}<small>{_e(r['path'])}</small></div>
    <div><span class="pill" style="background:var(--{k})">{_e(outcome)}</span></div>
    <div class="num">{score}</div>
    <div class="num"><b>{r['users_90d']}</b> users</div>
    <div><select data-path="{_e(r['path'])}" data-rec="{_e(outcome)}" aria-label="Owner decision for {_e(r['file_name'])}">{opts}</select></div>
  </summary>
  <div class="body">
    <div>
      <h3>Recommended action</h3><p>{_e(ACTION[outcome])}</p>
      <h3>Why</h3><ul>{''.join(f'<li>{_e(x)}</li>' for x in r['reasons'])}</ul>
      {vba}
    </div>
    <div>
      <h3>Facts</h3><div class="facts">{'<br>'.join(facts)}</div>
      {'<h3>Score</h3><table class="score">' + breakdown + '</table>' if breakdown else ''}
    </div>
  </div>
</details>""")
        sections.append(f'<h2>{_e(agency.replace("agency_", "").upper())}</h2><div class="agency">{"".join(items)}</div>')

    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Access estate review</title><style>{CSS}</style></head><body>
<header><h1>Access estate review: {total} databases scanned</h1>
<p>Generated {now.strftime('%B %d, %Y %H:%M UTC')}. Recommendations are a starting point; each agency owner confirms or changes them.</p></header>
<main>
<div class="bar" role="img" aria-label="{', '.join(f'{o}: {counts[o]}' for o in ORDER if counts[o])}">{bar}</div>
<div class="legend">{legend}</div>
{''.join(sections)}
<div class="tools"><button type="button" onclick="download()">Download owner decisions (CSV)</button>
<span class="note">Select a row to see the reasons, score, and VBA analysis. Decisions save automatically when served locally.</span></div>
</main><script>{JS}</script></body></html>"""
    path.write_text(page, encoding="utf-8")

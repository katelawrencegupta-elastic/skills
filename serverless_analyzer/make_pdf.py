import json, html, subprocess
from pathlib import Path
d = Path("diag_artifacts/bcbsfl_2026-12-17")
res = {r["cluster"]: r for r in json.load(open(d/"estimator_sheet_results_spq.json"))}
est = {r["cluster"]: r for r in json.load(open(d/"estimates.json")) if r.get("spq") == 1.0}
spq = json.load(open(d/"shards_per_search.json"))
order = sorted(res, key=lambda c: -res[c]["monthly"])
tot = sum(r["monthly"] for r in res.values())
prod = sum(r["monthly"] for c, r in res.items() if c.endswith("-prod") and "non" not in c)
mx = max(r["monthly"] for r in res.values())
usd = lambda v: f"${v:,.0f}"
e = html.escape
rows = ""
for c in order:
    r, m = res[c], est[c]
    weak = " <span class='weak'>weak</span>" if (m["uptime_days"] or 99) < 7 else ""
    rows += (f"<tr><td><b>{c}</b>{weak}</td><td class=n>{m['stored_gb']:,.0f}</td><td class=n>{m['bulk_gb_day']:g}</td>"
             f"<td class=n>{r['spq']:g}</td><td class=n>{m['shard_qps_avg']:,.1f}</td><td class=n>{r['qps']:,.1f}</td>"
             f"<td class=n>{usd(r['monthly'])}</td><td class=n>{usd(r['annual'])}</td></tr>")
bars = "".join(f"<div class=brow><span class=bl>{c}</span><span class=bar style='width:{res[c]['monthly']/mx*62:.1f}%'></span>"
               f"<span class=bv>{usd(res[c]['monthly'])}</span></div>" for c in order)
split = "".join(f"<tr><td>{c}</td><td class=n>{usd(res[c]['search_mo'])}</td><td class=n>{usd(res[c]['ingest_mo'])}</td>"
                f"<td class=n>{usd(res[c]['storage_mo'])}</td><td class=n>{usd(res[c]['support_mo'])}</td><td class=n><b>{usd(res[c]['monthly'])}</b></td></tr>" for c in order)
sp = "".join(f"<tr><td>{c}</td><td class=n>{(v['spq'] or 1):g}</td><td class=n>{v['indices_queried']}</td>"
             f"<td>{e(', '.join(f'{k} ({p} shards, {s}%)' for k, p, s in v['top'][:2])) or 'no user-index queries'}</td></tr>" for c, v in spq.items())
doc = f"""<!doctype html><meta charset=utf-8><title>BCBSFL serverless Search estimate</title><style>
@page{{size:Letter;margin:.6in .65in}}
body{{font:10pt/1.4 -apple-system,Helvetica,Arial,sans-serif;color:#1a1a1a}}
h1{{font-size:20pt;margin:0 0 2pt}} h2{{font-size:13pt;margin:16pt 0 4pt;border-bottom:1.5px solid #0b64dd;padding-bottom:2pt}}
h3{{font-size:10.5pt;margin:10pt 0 2pt}} .sub{{color:#555;margin-bottom:10pt}}
table{{border-collapse:collapse;width:100%;margin:5pt 0;font-size:8.8pt;page-break-inside:avoid}}
th{{background:#eef3fb;text-align:left;padding:3pt 5pt;border-bottom:1px solid #9bb}} td{{padding:3pt 5pt;border-bottom:1px solid #e4e4e4}}
.n{{text-align:right;font-variant-numeric:tabular-nums}} .weak{{background:#fff1d6;color:#8a5a00;font-size:7.5pt;padding:0 3pt;border-radius:2pt}}
.kpi{{display:flex;gap:10pt;margin:8pt 0}} .kpi div{{flex:1;background:#f5f8fd;border-left:3px solid #0b64dd;padding:6pt 9pt}}
.kpi b{{display:block;font-size:16pt}} .kpi span{{color:#555;font-size:8.5pt}}
.brow{{display:flex;align-items:center;margin:2pt 0;font-size:8.8pt}} .bl{{width:92pt}} .bar{{background:#0b64dd;height:9pt;display:inline-block}} .bv{{margin-left:6pt}}
code,pre{{font:8.3pt Menlo,monospace;background:#f3f3f3}} pre{{padding:6pt 8pt;white-space:pre-wrap;margin:4pt 0}} code{{padding:0 2pt}}
.note{{background:#fff8e6;border-left:3px solid #e0a000;padding:5pt 9pt;margin:6pt 0}} ul{{margin:3pt 0 3pt 14pt;padding:0}} li{{margin:1.5pt 0}}
.pb{{page-break-before:always}}
</style>
<h1>BCBSFL: serverless Search estimate from diagnostic bundles</h1>
<div class=sub>Nine self-managed Elasticsearch clusters &middot; bundles captured 3 Dec 2026 &middot; estimates built 17 Dec 2026</div>
<div class=kpi><div><b>{usd(tot)}/mo</b><span>all nine clusters &middot; {usd(tot*12)} a year</span></div>
<div><b>{usd(prod)}/mo</b><span>four prod clusters only</span></div>
<div><b>9</b><span>serverless Search projects, one per cluster</span></div></div>
<p>Each cluster is priced as one serverless <b>Search</b> project on a copy of the <i>Search Serverless Ballpark Pricing Estimator v2.3</i>, performant profile (cell G110), Azure <code>eastus</code>, Enterprise support (15%). There is no Elastic Cloud billing for these clusters, so this is a serverless price only, with no savings comparison. Observability and Security are not quoted (see Limits).</p>
<h2>Results</h2>
<table><tr><th>Cluster</th><th class=n>Stored GB</th><th class=n>Bulk GB/day</th><th class=n>Shards / search</th><th class=n>Shard QPS</th><th class=n>Request QPS</th><th class=n>$ / month</th><th class=n>$ / year</th></tr>{rows}
<tr><td><b>Total</b></td><td colspan=5></td><td class=n><b>{usd(tot)}</b></td><td class=n><b>{usd(tot*12)}</b></td></tr></table>
<div style="margin:8pt 0">{bars}</div>
<div class=note><b>Read the two large prod numbers with care.</b> claims-prod and ewoc-prod are {usd(res['claims-prod']['monthly']+res['ewoc-prod']['monthly'])} of {usd(tot)} ({(res['claims-prod']['monthly']+res['ewoc-prod']['monthly'])/tot*100:.0f}%). Both rest on a QPS figure that is an upper bound, and ewoc-prod's is the less certain of the two. &ldquo;weak&rdquo; marks clusters whose nodes had been up under 7 days at capture, so their rates are short-window.</div>
<h3>Where each monthly figure comes from (estimator lines)</h3>
<table><tr><th>Cluster</th><th class=n>Search</th><th class=n>Ingest</th><th class=n>Storage</th><th class=n>Support</th><th class=n>Total</th></tr>{split}</table>

<h2 class=pb>How the numbers were calculated</h2>
<p>The pipeline has four steps. Steps 1 to 3 turn each diagnostic zip into estimator inputs. Step 4 writes them to the sheet and reads the price back. The estimator is never reimplemented: the dollar is whatever the sheet's own formulas return.</p>
<h3>1. Read the bundle (stored size, ingest)</h3>
<p>The zip is parsed with the parser from the diag-serverless-consolidation skill. These bundles are standard Elasticsearch API captures (<code>nodes_stats</code>, <code>indices_stats</code>, <code>shards</code>, <code>cluster_stats</code>), which hold cumulative counters since node start and no per-request records.</p>
<ul><li><b>Stored GB</b> = local primary store, summed over user indices (searchable-snapshot mounts and replicas excluded).</li>
<li><b>Bulk GB/day</b> = for each write index, <code>primaries.bulk.total_size_in_bytes &times; 86,400 &divide; seconds the index spent as the write index</code>, summed. Write indices are the latest backing index of each data stream and any alias marked <code>is_write_index</code>.</li>
<li><b>Average document</b> = <code>&Sigma; bulk bytes &divide; &Sigma; indexed docs</code> (lifetime counters). If a bundle has no bulk counter, stored bytes &divide; docs is used instead.</li>
<li><b>Docs/s</b> = <code>bulk GB/day &times; 10&#8313; &divide; 86,400 &divide; average document bytes</code>. Where a bundle shows no measurable ingest the value is floored at 0.001 docs/s.</li></ul>
<h3>2. Substitute for proxy logs: search QPS</h3>
<p>The usual method reads per-request proxy logs (the <code>esql.txt</code> query: per-minute peak QPS, hourly P90/P99, a weekday 13:00&ndash;23:00 UTC peak window). Self-managed clusters have no service proxy, so those inputs do not exist. The bundles give a lifetime average instead:</p>
<ul><li><b>Shard QPS</b> = for each node, <code>indices.search.query_total &divide; JVM uptime</code>, summed across nodes (so nodes with different uptimes weigh correctly). <code>query_total</code> counts one per shard searched, so this overstates request QPS.</li>
<li><b>Shards per search</b> = the primary-shard count of the indices that take queries, weighted by each index's share of queries (<code>shards.json</code> + <code>indices_stats</code>, dot-indices excluded). A search runs one query per primary shard of each index it hits.</li>
<li><b>Request QPS</b> = shard QPS &divide; shards per search.</li>
<li><b>Query time</b> = average query ms + average fetch ms per shard-level search, used to pick the sheet's complexity band (simple up to 250 ms; every cluster lands in <i>simple</i>).</li></ul>
<table><tr><th>Cluster</th><th class=n>Shards/search</th><th class=n>Indices queried</th><th>Heaviest queried indices</th></tr>{sp}</table>
<h3>3. Worked example: ppx-prod and claims-prod</h3>
<pre>ppx-prod     bulk 15.728 GB/day, 153,698,849,778 B / 96,377,614 docs = 1,595 B per doc
             docs/s = 15.728e9 / 86,400 / 1,595 = 114.1
             shard QPS 2.2, shards/search 1.0  -> request QPS 2.2
             stored 2,560 GB                   -> sheet G110 = {usd(res['ppx-prod']['monthly'])}/mo
claims-prod  shard QPS 4,999.5 (22 nodes, 19.4 d up), shards/search 41.66
             request QPS = 4,999.5 / 41.66 = 120.0
             stored 20,212 GB, docs/s 5.6      -> sheet G110 = {usd(res['claims-prod']['monthly'])}/mo</pre>
<h3>4. Write to the estimator and read back</h3>
<p>For each cluster a fresh copy of the v2.3 template is made and these cells on the <code>Estimator</code> tab are written (all other inputs are written as zero or No so no template default carries into a price):</p>
<table><tr><th>Cell</th><th>Input</th><th>Value used</th></tr>
<tr><td>C5, C6, C7, C8</td><td>Provider, region, support, workload</td><td>Azure, eastus, Enterprise, text</td></tr>
<tr><td>C12</td><td>Stored GB</td><td>from step 1</td></tr>
<tr><td>C19, C20, C21</td><td>Peak QPS, complexity, share of hours</td><td>request QPS, simple, 100% (one 730 h band)</td></tr>
<tr><td>C22, C24&ndash;C27, C30</td><td>Peak extras, non-peak band, other</td><td>0</td></tr>
<tr><td>C33, C34, C35</td><td>Docs/s, average doc bytes, active hours/month</td><td>from step 1, 730</td></tr>
<tr><td>C37, C40&ndash;C45, C48</td><td>Vector/other inputs, fast refresh</td><td>0, No</td></tr>
<tr><td>G110 (F, H)</td><td>Total $/month, performant (on-demand, high availability)</td><td><b>the quoted price</b> (read back)</td></tr></table>
<p>The sheet's own region check must return &ldquo;yes&rdquo; and the performant total must be numeric, or the run for that cluster fails. A summary sheet and the per-cluster sheets are in the Drive folder <b>BCBSFL</b>.</p>

<h2>Limits and assumptions</h2>
<ul><li><b>QPS is an average, not a peak.</b> It is a lifetime average since node start, with no peak or non-peak split and no latency percentiles, so it cannot reproduce the esql.txt calculation. It is priced as one band at 100% of hours.</li>
<li><b>QPS is an upper bound.</b> Shards per search is a floor wherever one search spans several indices (claims clusters, and possibly ewoc-prod, whose queries spread over 746 single-shard indices). Application or gateway logs would settle it.</li>
<li><b>Internal traffic is included.</b> Node counters include Kibana and monitoring queries; the shard-count weighting excludes dot-indices, but the QPS numerator does not.</li>
<li><b>Short uptime.</b> Non-prod, sandbox and one eps-prod node had been up 1 to 3 days at capture. Their rates are weak, and several have about 0 GB/day of ingest.</li>
<li><b>Cloud and region are assumed.</b> Azure <code>eastus</code> is inferred from an Azure snapshot repository in the bundles, not stated in them.</li>
<li><b>Observability and Security are not priced.</b> No bundle carries ILM delete phases or data-stream retention, and a retention month is required for those estimators. ewoc-prod (~86 GB/day) and ppx-prod (~16 GB/day) are mostly <code>*_audit_*</code> indices and may fit those solutions better than Search.</li>
<li><b>Parser workaround.</b> The claims bundles contain 403 error responses (for example <code>alias.json</code>, <code>ilm_explain.json</code>). These were treated as empty on sanitized copies; the source zips are unchanged.</li>
<li><b>Estimator list price.</b> Figures are the estimator's list-price ballpark, not a quote, and exclude data transfer and any EIS/inference.</li></ul>
"""
(d/"bcbsfl_summary.html").write_text(doc)
chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
subprocess.run([chrome, "--headless", "--disable-gpu", "--no-pdf-header-footer", f"--print-to-pdf={d/'BCBSFL_serverless_search_estimate_2026-12-17.pdf'}", (d/"bcbsfl_summary.html").resolve().as_uri()], check=True, capture_output=True, timeout=120)
print("ok")

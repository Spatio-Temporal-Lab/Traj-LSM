import json,statistics,time
from pathlib import Path
root=Path.home()/'worldtrace-fourway-leveled-20261124'
cases=('native','block','intra','full')
deadline=time.monotonic()+30*3600
while time.monotonic()<deadline:
 if all((root/'fast-cases'/name/'full-query/complete.json').exists() for name in cases):break
 time.sleep(30)
else:raise TimeoutError('Four query reports unavailable')
report={}
orders=[]
for name in cases:
 path=root/'fast-cases'/name/'full-query'
 receipt=json.loads((path/'complete.json').read_text())
 rows=[json.loads(line) for line in (path/'timings.jsonl').read_text().splitlines()]
 assert receipt['correct_answers'] and receipt['formal']==5000 and len(rows)==500
 assert all(len(row['samples_ms'])==10 for row in rows)
 orders.append([(r['label'],r['answer_count']) for r in rows])
 medians=[statistics.median(r['samples_ms']) for r in rows]
 report[name]=dict(mean_window_median_ms=statistics.mean(medians),p95_window_median_ms=statistics.quantiles(medians,n=100,method='inclusive')[94],windows=len(rows),formal=receipt['formal'],correct_answers=True)
assert all(order==orders[0] for order in orders)
for result in report.values():result['relative_to_native_pct']=(result['mean_window_median_ms']/report['native']['mean_window_median_ms']-1)*100
(root/'query-summary.json').write_text(json.dumps(report,indent=2)+'\n')

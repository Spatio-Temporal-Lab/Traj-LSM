import hashlib,json,statistics,time
from pathlib import Path
root=Path.home()/'worldtrace-fourway-leveled-20261124'
names=('native','block','intra','full')
report={}
orders=[]
for name in names:
 path=root/'fast-cases'/name/'full-query'
 deadline=time.monotonic()+4*3600
 while time.monotonic()<deadline:
  try:
   receipt=json.loads((path/'complete.json').read_text())
   if receipt.get('formal')==1500:break
  except (FileNotFoundError,ValueError):pass
  time.sleep(5)
 else:raise TimeoutError(name)
 rows=[json.loads(line) for line in (path/'timings.jsonl').read_text().splitlines()]
 assert receipt['correct_answers'] and len(rows)==500 and all(len(r['samples_ms'])==3 for r in rows)
 orders.append([(r['label'],r['answer_count']) for r in rows])
 medians=[statistics.median(r['samples_ms']) for r in rows]
 report[name]=dict(mean_window_median_ms=statistics.mean(medians),p95_window_median_ms=statistics.quantiles(medians,n=100,method='inclusive')[94],windows=500,formal=1500,correct_answers=True)
 print(name,report[name],flush=True)
assert all(order==orders[0] for order in orders)
for row in report.values():row['relative_to_native_pct']=100*(row['mean_window_median_ms']/report['native']['mean_window_median_ms']-1)
tmp=root/'query3-summary.tmp'
tmp.write_text(json.dumps(report,indent=2)+'\n')
tmp.replace(root/'query3-summary.json')

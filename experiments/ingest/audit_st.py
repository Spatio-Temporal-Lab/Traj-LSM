import json,re,sys
from pathlib import Path
base=Path.home()/'traj-lsm-universal-st-20261129/benchmark'
for case in sorted(base.glob(sys.argv[1] if len(sys.argv)>1 else '*')):
    p=case/'tikv'
    jobs={}; cf={}; counts=dict(universal_st_selections=0,completed_non_l0_same_level=0,completed=0)
    for f in sorted(p.glob('rocksdb.info*'),key=lambda x:x.stat().st_mtime_ns):
      with f.open(errors='replace') as log:
        for line in log:
            if '[default] Universal: ST-ranked' in line: counts['universal_st_selections']+=1
            m=re.search(r'\[([^\]]+)\] \[JOB (\d+)\] Compacting ',line)
            if m: cf[int(m[2])]=m[1]
            if 'EVENT_LOG_v1 {' not in line: continue
            try: e=json.loads(line.split('EVENT_LOG_v1 ',1)[1])
            except ValueError: continue
            event,j=e.get('event'),e.get('job')
            if event=='compaction_started' and e.get('cf_name',cf.get(j))=='default':
                ls=[int(k[7:]) for k in e if k.startswith('files_L')]
                if ls: jobs[j]=min(ls)
            elif event=='compaction_finished' and j in jobs:
                s=jobs.pop(j); counts['completed']+=1
                if s>0 and s==e['output_level']: counts['completed_non_l0_same_level']+=1
    print(case.name,json.dumps(counts))

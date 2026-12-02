import pathlib,sys,json,csv,struct,time,statistics,random,traceback
import argparse
import os

parser = argparse.ArgumentParser(description="Run matched trajectory queries")
parser.add_argument("--workload", type=pathlib.Path, required=True,
                    help="Directory with windows.json, query-order.json and oracle-ids.json")
parser.add_argument("--metadata", type=pathlib.Path, required=True)
parser.add_argument("--out", type=pathlib.Path, required=True)
parser.add_argument("--phase", choices=("check", "formal"), default="formal")
parser.add_argument("--index", choices=("none", "global", "local", "both"), default="both")
parser.add_argument("--repeats", type=int, default=3)
parser.add_argument("--pd", required=True)
args = parser.parse_args()
if args.repeats < 1:
    parser.error("--repeats must be positive")
os.environ["PD"] = args.pd
ROOT, META, OUT, PHASE = args.workload, args.metadata, args.out, args.phase
PADDING = 0.000011
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "common"))
import experiment_ablation as e
OUT.mkdir(parents=True,exist_ok=False)
def save(n,x):
 p=OUT/(n+'.tmp');p.write_text(json.dumps(x,indent=2));p.replace(OUT/(n+'.json'))
def query(rgs,w,bykey):
 q=w['window'];expanded=[q[0],q[1],q[2]-PADDING,q[3]-PADDING,q[4]+PADDING,q[5]+PADDING];start=time.perf_counter();kv,_=e.scan(rgs,expanded,args.index,limit=200000);ids=set()
 for k,v in kv:
  if k not in bykey:raise RuntimeError('unknown key')
  n=struct.unpack_from('<I',v,28)[0];off=32+12*n
  if v[off:off+4]!=b'XY64' or len(v)!=off+8+16*n or struct.unpack_from('<I',v,off+4)[0]!=n:raise RuntimeError('invalid XY64 value')
  if any(q[2]<=x<=q[4] and q[3]<=y<=q[5] for x,y in struct.iter_unpack('<dd',v[off+8:])):
   sid=bykey[k]
   if sid in ids:raise RuntimeError('duplicate ID '+sid)
   ids.add(sid)
 return ids,(time.perf_counter()-start)*1000
try:
 assert PHASE in ['check','formal'];bykey={}
 with META.open(newline='') as f:
  for m in csv.DictReader(f):
   k=b'\xe7'+struct.pack('>IQQIH',*(int(m[x]) for x in ['e7_bucket_id','e7_zorder','e7_vehicle_id','e7_segment_seq','e7_chunk_seq']))
   if k in bykey:raise RuntimeError('duplicate key')
   bykey[k]=m['segment_id']
 assert len(bykey)==2451298
 windows=json.loads((ROOT/'windows.json').read_text());oracle=json.loads((ROOT/'oracle-ids.json').read_text());assert windows and set(x['label'] for x in windows)==set(oracle);order=json.loads((ROOT/'query-order.json').read_text());assert len(set(order))==len(order)==len(windows) and set(order)==set(oracle);by_label={w['label']:w for w in windows};windows=[by_label[label] for label in order];rgs=e.regions();assert len(rgs)>0
 with (OUT/'timings.jsonl').open('x',buffering=1) as f:
  for i,w in enumerate(windows):
   expected=set(oracle[w['label']]);samples=[];mismatches=[]
   for rep in (range(args.repeats) if PHASE=='formal' else [0]):
    ids,ms=query(rgs,w,bykey)
    if ids!=expected:mismatches.append({'missing':len(expected-ids),'extra':len(ids-expected),'missing_examples':sorted(expected-ids)[:20],'extra_examples':sorted(ids-expected)[:20]})
    if PHASE=='formal' and rep>=0:samples.append(ms)
   if PHASE=='formal':assert len(samples)==args.repeats
   f.write(json.dumps({'label':w['label'],'span':w['span'],'space_km':w['space_km'],'samples_ms':samples,'median_ms':statistics.median(samples) if samples else None,'answer_count':len(expected),'first_timed_answer_matches':not mismatches,'answer_mismatches':mismatches})+'\n')
   save('progress',{'complete':False,'completed_windows':i+1,'phase':PHASE})
   if (i+1)%10==0:e.health();print('QUERY',PHASE,i+1,len(windows),flush=True)
 save('state',{'complete':True,'phase':PHASE,'windows':len(windows),'timed_samples':len(windows)*args.repeats if PHASE=='formal' else 0,'checks':len(windows),'answer_check_scope':'each formal repeat','candidate_margin_degrees':PADDING,'timer':'candidate transfer, exact XY64 point filter and ID mapping','time':time.time()});print('QUERY_COMPLETE',PHASE,flush=True)
except BaseException as ex:save('FAILED',{'error':repr(ex),'traceback':traceback.format_exc()});raise

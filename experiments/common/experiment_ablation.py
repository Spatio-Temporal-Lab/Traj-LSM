import os,sys,json,pathlib,time,hashlib,statistics,random,urllib.request,re,importlib.util,argparse
HERE=pathlib.Path(__file__).parent
spec=importlib.util.spec_from_file_location('qbase',HERE/'query_tikv3_combined.py');q=importlib.util.module_from_spec(spec);spec.loader.exec_module(q)
import fixed_transport
fixed_transport.install(q.e7)
HOSTS=q.METRIC_HOSTS
def health():
 s=q.e7.pd_json('/pd/api/v1/stores').get('stores',[])
 up=[x for x in s if x['store'].get('state_name')=='Up' and x['store'].get('last_heartbeat') and time.time()-x['store']['last_heartbeat']/1e9 < 40]
 if len(up)!=len(HOSTS):raise RuntimeError('unexpected number of Up stores '+repr(s))
 return s
def snap():
 result={}
 for host in HOSTS:
  text=urllib.request.urlopen('http://'+host+':'+os.environ.get('E7_STATUS_PORT','20180')+'/metrics',timeout=20).read().decode()
  vals={k:0.0 for k in q.PRUNE_METRICS};start=None;seen=set();layout={}
  for line in text.splitlines():
   if not line or line[0]=='#':continue
   name=line.split(' ',1)[0].split('{',1)[0]
   if name in vals:vals[name]+=float(line.rsplit(None,1)[-1]);seen.add(name)
   if name=='process_start_time_seconds':start=float(line.rsplit(None,1)[-1])
   if line.startswith('tikv_engine_size_bytes{db="kv",type="default"}'):layout['sst_bytes']=float(line.rsplit(None,1)[-1])
   for level in ['0','1']:
    if line.startswith('tikv_engine_num_files_at_level{cf="default",db="kv",level="'+level+'"}'):layout['l'+level]=float(line.rsplit(None,1)[-1])
  if start is None:raise RuntimeError('missing process start metric '+host)
  if seen and seen!=set(vals):raise RuntimeError('partial prune metrics '+host+' '+str(set(vals)-seen))
  if set(layout)!={'sst_bytes','l0','l1'}:raise RuntimeError('missing layout metrics '+host)
  result[host]={'start':start,'values':vals,'metrics_registered':bool(seen),'layout':layout}
 if not any(x['metrics_registered'] for x in result.values()):raise RuntimeError('no store exports prune metrics')
 return result
def regions():
 r=sorted(q.refresh_regions(),key=lambda x:q.region_bounds(x)[0]);prev=q.START
 for rg in r:
  lo,hi=q.region_bounds(rg)
  if lo!=prev or hi<=lo:raise RuntimeError('Region gaps/overlap '+repr(r))
  prev=hi
 if prev!=q.END:raise RuntimeError('Region coverage incomplete')
 fixed=HERE/'fixed-regions.json'
 if fixed.exists():
  bounds=[q.region_bounds(x)[0].hex() for x in r]+[q.END.hex()]
  if bounds!=json.loads(fixed.read_text())['bounds']:raise RuntimeError('fixed Region partition changed '+str(bounds))
 for rg in r:q.store_addr_cached(rg['leader']['store_id'])
 return r
def scan(rgs,window,mode,limit=200000):
 flags=q.INDEX_FLAGS[mode]
 src='st_prune:%d,%d,%s,%s,%s,%s,%d,%d,%d'%(*window,q.BUCKET,*flags)
 result=[];begin=time.perf_counter()
 for rg in rgs:
  lo,hi=q.region_bounds(rg);pos=lo
  while True:
   err,kvs=q.e7.raw_scan(rg,pos,hi,limit,source=src)
   if err:raise RuntimeError('region error '+repr(err))
   if any(not lo<=k<hi for k,v in kvs):raise RuntimeError('filtered scan escaped Region bounds')
   result.extend(kvs)
   if len(kvs)<limit:break
   if not kvs or kvs[-1][0]<pos:raise RuntimeError('pagination did not advance')
   pos=kvs[-1][0]+b'\x00'
   if pos>=hi:break
 ms=(time.perf_counter()-begin)*1000
 # Checking correctness happens after stopping the timer.
 for k,v in result:
  if len(k)!=27 or not q.START<=k<q.END:raise RuntimeError('unexpected query key '+k.hex())
 return result,ms
def verify(kvs,oracle):
 keys=[k for k,v in kvs];uniq=set(keys)
 if len(uniq)!=len(keys):raise RuntimeError('duplicate query keys '+oracle['label']+' '+str(len(keys)-len(uniq)))
 h=hashlib.sha256(b''.join(sorted(uniq))).hexdigest()
 if len(keys)!=oracle['count'] or h!=oracle['sha256']:
  (HERE/'mismatch.json').write_text(json.dumps({'oracle':oracle,'count':len(keys),'sha256':h,'keys':[k.hex() for k in keys]}))
  raise RuntimeError('oracle mismatch '+oracle['label']+' count '+str(len(keys))+' expected '+str(oracle['count']))
 return h
def summarize(rows):
 groups={}
 for r in rows:groups.setdefault((r['mode'],r['span']),[]).append(r)
 out=[]
 for (mode,span),rr in groups.items():
  meds=[statistics.median(r['samples_ms']) for r in rr]
  s={'mode':mode,'span':span,'windows':len(rr),'repeats':len(rr[0]['samples_ms']),'avg':statistics.mean(meds),'median':statistics.median(meds),'max':max(meds),'min':min(meds),'hit_avg':statistics.mean(r['count'] for r in rr)}
  for k in ['sst_read','sst_total','block_read','block_total']:s[k]=statistics.mean(r[k] for r in rr)
  out.append(s)
 return out
def main():
 ap=argparse.ArgumentParser();ap.add_argument('--out',required=True);ap.add_argument('--reps',type=int,default=10);ap.add_argument('--modes',default='both,global,local,none');ap.add_argument('--validate-only',action='store_true');ap.add_argument('--all-keys',action='store_true');ap.add_argument('--resume',action='store_true');args=ap.parse_args()
 if args.resume and (args.validate_only or not args.all_keys):raise RuntimeError('resume requires full key/value revalidation and timed mode')
 health();rgs=regions();print('regions',[(r['id'],r['leader']['store_id'],*[x.hex() for x in q.region_bounds(r)]) for r in rgs],flush=True)
 if args.all_keys:
  allkeys=[];allvalues=[];value_bytes=0
  for rg in rgs:
   lo,hi=q.region_bounds(rg);pos=lo
   while pos<hi:
    err,kvs=q.e7.raw_scan(rg,pos,hi,5000,source='')
    if err:raise RuntimeError(str(err))
    if any(not lo<=k<hi for k,v in kvs):raise RuntimeError('raw scan escaped region')
    allkeys.extend(k for k,v in kvs)
    allvalues.extend((k,hashlib.sha256(v).digest()) for k,v in kvs);value_bytes+=sum(len(v) for k,v in kvs)
    if len(kvs)<5000:break
    pos=kvs[-1][0]+b'\0'
  ref=json.loads((HERE/'all-keys-oracle.json').read_text());h=hashlib.sha256(b''.join(sorted(set(allkeys)))).hexdigest()
  if len(set(allkeys))!=len(allkeys) or len(allkeys)!=ref['count'] or h!=ref['sha256']:raise RuntimeError('full key verification failed '+str(len(allkeys)))
  print('ALL_KEYS_PASS',len(allkeys),h,flush=True)
  vh=hashlib.sha256()
  for k,v in sorted(allvalues):vh.update(k);vh.update(v)
  vr=json.loads((HERE/'all-values-oracle.json').read_text())
  if vh.hexdigest()!=vr['sha256'] or value_bytes!=vr['value_bytes']:raise RuntimeError('full value verification failed')
  print('ALL_VALUES_PASS',value_bytes,vh.hexdigest(),flush=True)
 oracle=json.loads((HERE/'mbr-oracle.json').read_text());modes=args.modes.split(',');rows=[];rng=random.Random(20261013)
 if args.validate_only:
  selected=[]
  for span in ['base_5m','base_10m','base_30m','base_1h','base_6h','base_12h','base_24h']:
   candidates=[r for r in oracle if r['label'].rsplit('_',1)[0]==span]
   selected.extend({r['label']:r for r in [candidates[0],candidates[49],candidates[-1],max(candidates,key=lambda x:x['count']),min(candidates,key=lambda x:x['count'])]}.values())
  oracle=selected
 raw=pathlib.Path(args.out+'.jsonl');raw.parent.mkdir(parents=True,exist_ok=True)
 baseline=None if args.validate_only else snap();config_hashes={}
 if baseline is not None:
  for host in HOSTS:
   config=json.load(urllib.request.urlopen('http://'+host+':20180/config',timeout=20))
   config_hashes[host]=hashlib.sha256(json.dumps(config,sort_keys=True).encode()).hexdigest()
  statepath=pathlib.Path(args.out+'.state.json')
  if args.resume:
   previous=json.loads(statepath.read_text())
   if previous.get('config_hashes')!=config_hashes or any(previous['before'][host]['layout']!=baseline[host]['layout'] for host in HOSTS):raise RuntimeError('resume configuration or SST layout changed')
  statepath.write_text(json.dumps({'before':baseline,'config_hashes':config_hashes},indent=2))
 completed=set()
 if args.resume:
  rows=[json.loads(x) for x in raw.read_text().splitlines()]
  reference={o['label']:o for o in oracle}
  for r in rows:
   key=(r['label'],r['mode']);o=reference[r['label']]
   if key in completed or r['mode'] not in modes or len(r['samples_ms'])!=args.reps or r['count']!=o['count'] or r['sha256']!=o['sha256']:raise RuntimeError('invalid resume record '+str(key))
   completed.add(key)
  print('RESUME_VALIDATED_RECORDS',len(rows),flush=True)
 with raw.open('a' if args.resume else 'w') as log:
  for i,o in enumerate(oracle):
   order=list(modes);rng.shuffle(order)
   for mode in order:
    if (o['label'],mode) in completed:continue
    kvs,ms=scan(rgs,o['window'],mode);verify(kvs,o)
    if args.validate_only:
     row={'label':o['label'],'mode':mode,'count':len(kvs),'sha256':o['sha256'],'ms':ms}
     log.write(json.dumps(row)+'\n');log.flush();continue
    for _ in range(1):scan(rgs,o['window'],mode) # two unmeasured warmups
    before=snap();samples=[]
    for j in range(args.reps):
     kvs,ms=scan(rgs,o['window'],mode);samples.append(ms)
     if len(kvs)!=o['count']:
      pathlib.Path(args.out+'.failure.json').write_text(json.dumps({'label':o['label'],'mode':mode,'repeat':j+1,'window':o['window'],'expected_count':o['count'],'actual_count':len(kvs),'keys':[k.hex() for k,v in kvs],'time':time.time()}))
      verify(kvs,o)
      raise RuntimeError('unstable query results '+o['label'])
    after=snap();diff={k:0.0 for k in q.PRUNE_METRICS}
    for host in HOSTS:
     if before[host]['start']!=after[host]['start']:raise RuntimeError('server restarted '+host)
     if before[host]['layout']!=after[host]['layout'] or after[host]['layout']!=baseline[host]['layout']:raise RuntimeError('SST layout changed '+host)
     for k in diff:
      delta=after[host]['values'][k]-before[host]['values'][k]
      if delta<0:raise RuntimeError('counter reset '+host)
      diff[k]+=delta/args.reps
    row={'label':o['label'],'span':q.SPAN[o['label'].rsplit('_',1)[0]],'mode':mode,'count':o['count'],'sha256':o['sha256'],'samples_ms':samples,'sst_total':diff[q.PRUNE_METRICS[0]],'sst_read':diff[q.PRUNE_METRICS[0]]-diff[q.PRUNE_METRICS[1]],'block_total':diff[q.PRUNE_METRICS[2]],'block_read':diff[q.PRUNE_METRICS[2]]-diff[q.PRUNE_METRICS[3]]}
    rows.append(row);log.write(json.dumps(row)+'\n');log.flush()
   if (i+1)%10==0 or i==0:print('windows',i+1,'/',len(oracle),'count',o['count'],'last_ms',round(ms,3),flush=True)
   if (i+1)%100==0:health();(pathlib.Path(args.out+'.json')).write_text(json.dumps(summarize(rows),indent=2))
 if not args.validate_only:pathlib.Path(args.out+'.json').write_text(json.dumps(summarize(rows),indent=2))
 if baseline is not None:pathlib.Path(args.out+'.state.json').write_text(json.dumps({'before':baseline,'after':snap(),'config_hashes':config_hashes},indent=2))
 print('QUERY_DONE',args.out,'windows',len(oracle),'modes',modes,flush=True)
if __name__=='__main__':main()

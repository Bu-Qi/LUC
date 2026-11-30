"""Read-only, resumable fee audit. Confirmed = source-matched call; possible = event pattern only."""
import argparse, collections, csv, datetime as dt, gzip, json, os, re, time
from pathlib import Path
from index_power import CONTRACT as C, ZERO, RPCS, select_rpc, save, address, word_address, uint

T = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'
SWAP = '0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822'
BURN_TOKEN = '0xadfc13326ccac637f37722fca23b35c37a522c56'
DEAD = '0x000000000000000000000000000000000000dead'
RATES = (50,20,10,9,8,7)
A = '0xa9059cbb'
F = '0x23b872dd'
B = '0x42966c68'
def utc(): return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
def tag(n): return hex(n)
def padded(a): return '0x'+a[2:].rjust(64,'0')
def logrow(l):
    if l.get('removed') or len(l['topics']) != 3 or l['topics'][0].lower()!=T: raise ValueError('invalid transfer log')
    a,b=map(word_address,l['topics'][1:3])
    if not a or not b: raise ValueError('invalid address topic')
    return (a,b,uint(l['data']))
def pair(x,y):
    return x[0]==y[0] and x[0]!=ZERO and x[1]!=ZERO and x[0]!=x[1] and x[2]>0 and y[2]>0 and any(x[2]*r//100==y[2] for r in RATES)
def transfer_args(tx):
    data=tx.get('input','').lower()
    if address(tx.get('to'))!=C: return None
    try:
        if data[:10]==A and len(data)>=138: return (address(tx.get('from')),word_address('0x'+data[10:74]),int(data[74:138],16))
        if data[:10]==F and len(data)>=202: return (word_address('0x'+data[10:74]),word_address('0x'+data[74:138]),int(data[138:202],16))
    except (ValueError,TypeError): pass
    return None
def classify_direct(tx, rows, adjacent):
    arg=transfer_args(tx or {})
    if arg is not None and rows and arg==rows[0]:
        if len(rows)==1: return []
        if len(rows)==2 and adjacent[0] and pair(*rows): return [1]
    return None
def trace_pairs(frame):
    """Return all LUC Transfer tuples and actual fee pairs in successful call frames."""
    if not isinstance(frame,dict): raise ValueError('invalid trace')
    if frame.get('error'): return [],[]
    allrows=[]; fees=[]
    own=[logrow(l) for l in frame.get('logs',[]) if address(l.get('address'))==C and l.get('topics') and l['topics'][0].lower()==T]
    allrows.extend(own)
    arg=transfer_args(frame)
    if arg is not None:
        if not own or own[0]!=arg or len(own)>2: raise ValueError('trace lacks transfer logs')
        if len(own)==2:
            if not pair(*own): raise ValueError('unexpected fee')
            fees.append(tuple(own))
    for child in frame.get('calls',[]):
        r,f=trace_pairs(child);allrows.extend(r);fees.extend(f)
    return allrows,fees
def classify_trace(frame,rows,adjacent):
    tr,fees=trace_pairs(frame)
    if collections.Counter(tr)!=collections.Counter(rows): return None
    wanted=collections.Counter(fees)
    inds=[]
    for i in range(1,len(rows)):
        key=(rows[i-1],rows[i])
        if adjacent[i-1] and wanted[key]:
            inds.append(i);wanted[key]-=1
    return inds if not any(wanted.values()) else None
def add(m,k,v): m[k]=m.get(k,0)+v
def load(path):
    if not path.exists(): return None
    with gzip.open(path,'rt',encoding='utf8') as f: return json.load(f)
def checkpoint(path,s):
    tmp=path.with_suffix('.tmp')
    with gzip.open(tmp,'wt',encoding='utf8') as f: json.dump(s,f,separators=(',',':'))
    tmp.replace(path)
def getblock(rpc,n):
    b=rpc.call('eth_getBlockByNumber',[tag(n),False])
    if not b or not b.get('hash') or int(b.get('number','-1'),16)!=n: raise ValueError('block unavailable or mismatched')
    return b
def read(rpc,selector,n,to=C): return rpc.call('eth_call',[{'to':to,'data':selector},tag(n)])
def find_start(rpc,head):
    # Verified archive binary search; use genesis if historical state is unavailable.
    try:
        lo,hi=-1,head
        if rpc.call('eth_getCode',[C,tag(head)]) in ('0x','0x0',None): raise ValueError('no code')
        while hi-lo>1:
            mid=(hi+lo)//2
            code=rpc.call('eth_getCode',[C,tag(mid)])
            if code is None: raise ValueError('missing code response')
            if code in ('0x','0x0'): lo=mid
            else: hi=mid
        return hi
    except Exception: return 0
def query(rpc,contract,topics,start,end):
    logs=rpc.call('eth_getLogs',[{'address':contract,'topics':topics,'fromBlock':tag(start),'toBlock':tag(end)}])
    if not isinstance(logs,list) or len(logs)>=1000: raise ValueError('possible RPC log cap')
    ids=set()
    for l in logs:
        b=int(l['blockNumber'],16); k=(b,int(l['logIndex'],16))
        if not start<=b<=end or address(l.get('address'))!=contract or k in ids: raise ValueError('invalid or duplicate log')
        ids.add(k)
    return sorted(logs,key=lambda l:(int(l['blockNumber'],16),int(l['logIndex'],16)))
def fetch_many(rpc,method,items):
    out={}
    for i in range(0,len(items),50):
        chunk=items[i:i+50]
        vals=rpc.many([(method,p) for _,p in chunk])
        if len(vals)!=len(chunk): raise ValueError('incomplete RPC batch')
        out.update((k,v) for (k,_),v in zip(chunk,vals))
    return out
def scan_chunk(rpc,s,logs,trace_ok):
    groups=collections.defaultdict(list)
    for l in logs: groups[l['transactionHash']].append(l)
    cand={}
    for tx,ls in groups.items():
        rows=[logrow(l) for l in ls]
        adj=[int(ls[i+1]['logIndex'],16)==int(ls[i]['logIndex'],16)+1 for i in range(len(ls)-1)]
        inds=[i for i in range(1,len(rows)) if adj[i-1] and pair(rows[i-1],rows[i])]
        if inds or any(b==ZERO and a!=ZERO for a,b,v in rows):
            cand[tx]=(ls,rows,adj,inds)
    txs=fetch_many(rpc,'eth_getTransactionByHash',[(t,[t]) for t in cand])
    blocks=sorted({int(ls[0]['blockNumber'],16) for ls,_,_,inds in cand.values() if inds})
    stamps=fetch_many(rpc,'eth_getBlockByNumber',[(b,[tag(b),False]) for b in blocks])
    # Commit a whole chunk only after every required read succeeds.
    events=[]; confirmed_burn=0; zero_out=0; mixed={}
    for tx,(ls,rows,adj,inds) in cand.items():
        obj=txs.get(tx)
        if not isinstance(obj,dict) or obj.get('hash','').lower()!=tx.lower(): raise ValueError('transaction missing')
        exact=classify_direct(obj,rows,adj)
        mode='direct'
        if inds and exact is None and trace_ok:
            try:
                frame=rpc.call('debug_traceTransaction',[tx,{'tracer':'callTracer','tracerConfig':{'withLog':True},'timeout':'8s'}])
                exact=classify_trace(frame,rows,adj)
                mode='trace'
            except Exception: trace_ok=False
        # A direct burn call may mint first; its one zero-destination event is the burn.
        zero=[v for a,b,v in rows if b==ZERO and a!=ZERO]
        zero_out+=sum(zero)
        if address(obj.get('to'))==C and obj.get('input','')[:10].lower()==B and len(zero)==1:
            amount=int(obj['input'][10:74],16)
            if zero[0]==amount:
                confirmed_burn+=amount
                receipt=rpc.call('eth_getTransactionReceipt',[tx])
                if not receipt: raise ValueError('burn receipt unavailable')
                for l in receipt.get('logs',[]):
                    if address(l.get('address'))==BURN_TOKEN and l.get('topics') and l['topics'][0].lower()==T and len(l['topics'])==3:
                        a,b,v=logrow(l)
                        if a==address(obj.get('from')) and b==DEAD: add(mixed,BURN_TOKEN,v)
        chosen=inds if exact is None else exact
        for i in chosen:
            a,b,v=rows[i]; block=int(ls[i]['blockNumber'],16)
            stamp=stamps.get(block)
            if not stamp or not stamp.get('timestamp'): raise ValueError('timestamp missing')
            day=dt.datetime.fromtimestamp(int(stamp['timestamp'],16),dt.timezone.utc).date().isoformat()
            events.append([block,tx,int(ls[i]['logIndex'],16),a,b,str(v),day,'possible' if exact is None else mode])
    for l in logs:
        a,b,v=logrow(l)
        if a!=ZERO: add(s['out'],a,v)
        if b!=ZERO: add(s['in'],b,v)
    s['events'].extend(events);s['burn_confirmed']+=confirmed_burn;s['zero_out']+=zero_out
    for k,v in mixed.items(): add(s['mixed'],k,v)
    return trace_ok
def dex_chunk(rpc,s,dao,logs):
    groups=collections.defaultdict(list)
    for l in logs: groups[l['transactionHash']].append(logrow(l))
    receipts=fetch_many(rpc,'eth_getTransactionReceipt',[(t,[t]) for t in groups])
    results=[]
    for tx,rows in groups.items():
        rc=receipts.get(tx)
        if not rc or rc.get('transactionHash','').lower()!=tx.lower(): raise ValueError('receipt missing')
        swaps=collections.defaultdict(list)
        for l in rc.get('logs',[]):
            if l.get('topics') and l['topics'][0].lower()==SWAP: swaps[address(l.get('address'))].append(l)
        for a,b,v in rows:
            if not b or len(swaps.get(b,[]))!=1 or sum(1 for x in rows if x[1]==b)!=1: continue
            l=swaps[b][0]; block=int(l['blockNumber'],16)
            # Verify pair tokens at historical block; do not infer QKI from a symbol.
            if b not in s['pairs']:
                try:
                    t0=word_address(read(rpc,'0x0dfe1681',block,b));t1=word_address(read(rpc,'0xd21220a7',block,b))
                    if not t0 or not t1 or C not in (t0,t1): continue
                    s['pairs'][b]=[t0,t1]
                except Exception: continue
            t0,t1=s['pairs'][b]; data=l['data'][2:]
            if len(data)!=256: continue
            i0,i1,o0,o1=[int(data[i:i+64],16) for i in range(0,256,64)]
            inp,out,quote=(i0,o1,t1) if t0==C else (i1,o0,t0)
            if inp==v and out>0:
                results.append([block,tx,dao,b,str(v),quote,str(out)])
    s['swaps'].extend(results)
def next_fee_range(s,head,step):
    """Non-overlapping latest-first interval plus the original historical prefix."""
    hi,lo=s['recent_high'],s['recent_low']
    if head<hi: raise ValueError('RPC head behind fee checkpoint')
    if hi<head: return hi+1,min(head,hi+step),'extend'
    if lo>s['next']: return max(s['next'],lo-step),lo-1,'backfill'
    return None
def coverage(s):
    lo,hi=s.get('recent_low',1),s.get('recent_high',0)
    return s['next']-s['start']+max(0,hi-lo+1)
def public(rpc,s,head,p,err):
    verified=[e for e in s['events'] if e[-1]!='possible']; possible=[e for e in s['events'] if e[-1]=='possible']
    dao={};rank={};daily={};monthly={}
    for group in (verified,possible):
        k='possible_raw' if group is possible else 'confirmed_raw'
        for e in group:
            _,_,_,a,b,v,day,_=e;v=int(v)
            for mapping,key in ((dao,b),(rank,a),(daily,day),(monthly,day[:7])):
                add(mapping.setdefault(key,{}),k,v)
    current={}
    if rpc is not None and head is not None:
        for key,sel,parser in [('dao','0x2131c68c',word_address),('owner','0x8da5cb5b',word_address),('burn_parameter','0xb6ab61a7',uint)]:
            try: current[key]=parser(read(rpc,sel,head))
            except Exception: current[key]=None
        if current.get('dao'): dao.setdefault(current['dao'],{})
    for a,d in dao.items():
        d.update(incoming_raw=s['in'].get(a,0),outgoing_raw=s['out'].get(a,0),flow_next=s['flow'].get(a))
        if rpc is not None and head is not None and a!=ZERO and (d.get('confirmed_raw') or a==current.get('dao')):
            try: d['balance_raw']=uint(read(rpc,'0x70a08231'+padded(a)[2:],head))
            except Exception: d['balance_raw']=None
    def strings(obj):
        if isinstance(obj,dict): return {k:strings(v) for k,v in obj.items()}
        if isinstance(obj,list): return [strings(v) for v in obj]
        return str(obj) if isinstance(obj,int) and not isinstance(obj,bool) else obj
    s['events'].sort(key=lambda e:(int(e[0]),int(e[2])))
    s['swaps'].sort(key=lambda e:(int(e[0]),e[1],e[2],e[3]))
    data=dict(updated_at=utc(),contract=C,start=s['start'],next=s['next'],target=head,error=err,
        recent_low=s.get('recent_low'),recent_high=s.get('recent_high'),scanned_blocks=coverage(s),
        history_complete=head is not None and coverage(s)==head-s['start']+1 and err is None,
        confirmed_raw=sum(int(e[5]) for e in verified),possible_raw=sum(int(e[5]) for e in possible),
        confirmed_count=len(verified),possible_count=len(possible),current=current,dao=dao,rank=rank,daily=daily,monthly=monthly,
        recent=s['events'][-100:],direct_burn_raw=s['burn_confirmed'],zero_out_raw=s['zero_out'],mixed_raw=s['mixed'],
        swaps=s['swaps'][-100:],swap_count=len(s['swaps']),swap_luc_raw=sum(int(x[4]) for x in s['swaps']))
    quote={}
    for x in s['swaps']: add(quote,x[5],int(x[6]))
    data['swap_quote_raw']=quote
    p.mkdir(parents=True,exist_ok=True)
    for name,header,rows in [('fee_events.csv',['block','tx','logIndex','payer','recipient','raw_LUC','UTC_day','evidence'],s['events']),('fee_swaps.csv',['block','tx','dao','pair','raw_LUC_in','quote_token','raw_quote_out'],s['swaps'])]:
        tmp=p/(name+'.tmp')
        with tmp.open('w',encoding='utf8',newline='') as f:
            w=csv.writer(f);w.writerow(header);w.writerows(rows)
        tmp.replace(p/name)
    save(p/'fee_summary.json',strings(data))
def main():
    ap=argparse.ArgumentParser();ap.add_argument('--state-dir',default='.luc-data');ap.add_argument('--seconds',type=int,default=240);args=ap.parse_args()
    root=Path(args.state_dir);root.mkdir(parents=True,exist_ok=True);path=root/'fee_state.json.gz'
    s=load(path);rpc=None;head=None;err=None;deadline=time.monotonic()+max(30,args.seconds)
    try:
        urls=[x for x in re.split(r'[\s,;]+',os.getenv('QKI_RPC_URLS','').strip()) if x] or RPCS
        selected=select_rpc(urls)
        rpc=selected[0] if isinstance(selected,tuple) else selected
        head=max(0,int(rpc.call('eth_blockNumber',[]),16)-12)
        if s is None:
            start=find_start(rpc,head)
            s=dict(start=start,next=start,hash=None,events=[],out={},**{'in':{}},burn_confirmed=0,zero_out=0,mixed={},flow={},flow_hash={},pairs={},swaps=[])
        if s['hash'] and getblock(rpc,s['next']-1)['hash']!=s['hash']: raise ValueError('checkpoint reorg: audit stopped; reset after review')
        if 'recent_low' not in s:
            # Existing prefix remains intact. Start at the most recent confirmed block.
            s.update(recent_low=head+1,recent_high=head,recent_hash=getblock(rpc,head)['hash'])
        if getblock(rpc,s['recent_high'])['hash']!=s['recent_hash']: raise ValueError('latest checkpoint reorg: audit stopped')
        step=5000; trace_ok=True
        while time.monotonic()<deadline-60:
            planned=next_fee_range(s,head,step)
            if planned is None: break
            lo,end,direction=planned
            try:
                logs=query(rpc,C,[T],lo,end)
                if len(logs)>250 and end>lo: raise ValueError('split dense log range')
            except Exception:
                if step==1 or end==lo: raise
                step=max(1,(end-lo+1)//2);continue
            endhash=getblock(rpc,end)['hash']
            trace_ok=scan_chunk(rpc,s,logs,trace_ok)
            if direction=='extend':
                s['recent_high']=end;s['recent_hash']=endhash
            else: s['recent_low']=lo
            checkpoint(path,s)
            step=min(100000,max(step*2,1))
            print('fee coverage',coverage(s),'/',head-s['start']+1,'recent',s['recent_low'],s['recent_high'],'events',len(s['events']),flush=True)
        # Independently backfill all known verified recipient outflows to V2-like pools.
        known={e[4] for e in s['events'] if e[-1]!='possible' and e[4]!=ZERO}
        try:
            a=word_address(read(rpc,'0x2131c68c',head))
            if a and a!=ZERO: known.add(a)
        except Exception: pass
        for dao in sorted(known,key=lambda a:s['flow'].get(a,s['start'])):
            n=s['flow'].get(dao,s['start']); step=10000
            if n>s['start'] and getblock(rpc,n-1)['hash']!=s['flow_hash'].get(dao): raise ValueError('flow checkpoint reorg')
            while n<=head and time.monotonic()<deadline:
                end=min(head,n+step-1)
                try: logs=query(rpc,C,[T,padded(dao)],n,end)
                except Exception:
                    if step==1: raise
                    step=max(1,step//2);continue
                h=getblock(rpc,end)['hash'];dex_chunk(rpc,s,dao,logs);n=end+1;s['flow'][dao]=n;s['flow_hash'][dao]=h;checkpoint(path,s);step=min(100000,step*2)
            if time.monotonic()>=deadline: break
    except Exception as e:
        err=type(e).__name__+': '+str(e)[:200] if not isinstance(e,OSError) else type(e).__name__
        # RPC helper sanitizes endpoints. Never publish configured URLs.
        err=re.sub(r'https?://[^\s]+','[RPC]',err);print(err,flush=True)
    if s is None:
        save(root/'public'/'fee_summary.json',dict(updated_at=utc(),error=err or 'No chain data yet',contract=C))
    else:
        public(rpc,s,head,root/'public',err)
if __name__=='__main__': main()

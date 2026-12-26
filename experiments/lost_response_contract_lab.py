#!/usr/bin/env python3
import sys
sys.dont_write_bytecode=True
import argparse,copy,hashlib,json,os,re,sqlite3,stat,subprocess,time,uuid
from pathlib import Path
from datetime import datetime,timezone,timedelta

K='synthetic-work-01'
TEXT='Synthetic durable draft'
CHANGED=TEXT+'!'
PRINCIPAL='owner'
PK=b'P'*32
RK=b'R'*32
DAY=86400
LOST=73
P,F,U='PASS','FAIL','UNPROVEN'
PACK={'pack':'pilot','version':1,'rules':[{'id':'pilot','level':'HARD','applies_in_states':['READ_ONLY'],'allowed_next_states':['TRANSACTION'],'intent_classes':['DATA_ACCESS'],'violation_type':'SYNTHETIC','required_action':'REVIEW','human_review_required':True,'required_fields':[]}]}
BASE=[('lost','start',TEXT),('exact','retry',TEXT),('changed','retry',CHANGED),('lookup','lookup',None)]
LATER=[BASE[3],BASE[1],BASE[2]]
NAMED={'BINDING_MISMATCH','UNKNOWN_KEY','UNAUTHORIZED','EXPIRED','NOT_FOUND','UNAVAILABLE'}
ERRORS=(OSError,ValueError,TypeError,KeyError,IndexError,AttributeError,OverflowError,RecursionError)

def need(x,msg='invalid evidence'):
    if not x: raise ValueError(msg)

def now(): return datetime.now(timezone.utc)
def stamp(d=None): return (d or now()).isoformat(timespec='microseconds')
def instant(s):
    d=datetime.fromisoformat(s)
    need(d.tzinfo==timezone.utc and stamp(d)==s)
    return d

def sha(s): return hashlib.sha256(s.encode('utf-8')).hexdigest()
def enc(x): return json.dumps(x,sort_keys=True,separators=(',',':'),allow_nan=False)
def unique(pairs):
    d={}
    for k,v in pairs:
        need(k not in d)
        d[k]=v
    return d

def dec(s):
    x=json.loads(s,object_pairs_hook=unique)
    enc(x)
    return x

def safe(p):
    try: s=p.lstat()
    except FileNotFoundError: return p
    need(not p.is_symlink() and not p.is_junction() and not getattr(s,'st_file_attributes',0)&1024,'linked path')
    need(stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode) and s.st_nlink==1,'unsafe file')
    return p

def rootpath(p):
    need(p is not None and p.is_absolute() and '..' not in p.parts and p!=p.parent,'absolute local root required')
    if os.name=='nt':
        need(re.fullmatch('[A-Za-z]:',p.drive) and all(':' not in x and not x.endswith((' ','.')) and not os.path.isreserved(x) for x in p.parts[1:]),'unsafe Windows path')
    for x in reversed((p,*p.parents)): safe(x)
    need(p.parent.is_dir())
    return p

def write(p,x):
    with safe(p).open('x',encoding='utf-8',newline='\n') as f:
        f.write(enc(x)+'\n')
        f.flush()
        os.fsync(f.fileno())

def read(p):
    need(safe(p).is_file())
    return dec(p.read_text(encoding='utf-8'))

def optional(p):
    try: return read(p)
    except ERRORS: return None

def fixture(exp):
    return {'format':2,'scope':'offline-local-synthetic-only','work_id':K,'principal':PRINCIPAL,'text':TEXT,'expires':exp,'namespace':'pilot','epoch':1,'previous_digest':'0'*64,'grant_id':'grant-01','evidence_digest':'a'*64,'facts':[True,True,True,'NORMAL'],'receiver':['lab','1'*32],'policy_key':PK.hex(),'receiver_key':RK.hex(),'pack_sha256':sha(enc(PACK)),'retention_seconds':DAY}

def manifest(root):
    m=read(root/'manifest.json')
    e=m['expires']
    need(type(e)is int and 0<e<2**63 and enc(m)==enc(fixture(e)))
    need(enc(read(root/'pack.json'))==enc(PACK))
    return m

def databases(root,create=False):
    for name in ('sender.db','receiver.db','checkpoint.db'):
        for suffix in ('','-wal','-shm','-journal'):
            p=safe(root/(name+suffix))
            if create: need(not p.exists(),'database already exists')
            elif not suffix: need(p.is_file(),'missing database')
            elif p.exists(): need(p.is_file())

def owner_for(root,create=False):
    from petit_lapin_cfa import AdvisoryFacts,EffectDispatch,PolicySnapshot,PolicyStore,SyntheticReceiver,make_head
    m=manifest(root)
    databases(root,create)
    sender=root/'sender.db'
    snap=PolicySnapshot([root/'pack.json'])
    store=PolicyStore(sender,namespace=m['namespace'],key=PK)
    head=make_head(namespace=m['namespace'],key=PK,snapshot=snap,epoch=1,previous_digest=m['previous_digest'])
    if create: store.create(snapshot=snap,head=head)
    receiver=SyntheticReceiver(root/'receiver.db',*m['receiver'],RK)
    if create: receiver.provision(sender_path=sender)
    owner=EffectDispatch(store=store,snapshot=snap,pin=head.pin,grant_id=m['grant_id'],principal=PRINCIPAL,evidence_digest=m['evidence_digest'],facts=AdvisoryFacts(*m['facts']),text=TEXT,expires=m['expires'],work_id=K,receiver=receiver)
    if create:
        owner.provision()
        owner.issue()
    return owner

def ack(x):
    return type(x)is dict and x.get('work_id')==K and x.get('state')=='ACKED' and type(x.get('receipt'))is str and bool(x['receipt'])

def response(x):
    if ack(x): return {'status':'ACKED','work_id':K,'receipt':x['receipt'],'sha256':sha(x['receipt']),'result':x}
    if type(x)is dict and x.get('state') in NAMED and x.get('work_id',K)==K and 'receipt' not in x: return {'status':x['state']}
    return {'status':'INVALID_RESULT','result':x}

def observe(root):
    try:
        for suffix in ('','-wal','-shm','-journal'):
            p=safe(root/('receiver.db'+suffix))
            if not suffix or p.exists(): need(p.is_file())
        db=sqlite3.connect((root/'receiver.db').as_uri()+'?mode=ro',uri=True,timeout=10)
        try:
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA temp_store=MEMORY')
            rows=db.execute('SELECT work_id,effect,receipt FROM synthetic_effect').fetchall()
        finally: db.close()
        records=[]
        for k,e,r in rows:
            if all(type(v)is str for v in (k,e,r)) and r:
                records.append({'work_id':k,'effect':e,'receipt':r,'sha256':sha(r)})
            else: records.append(None)
        return {'utc':stamp(),'count':len(rows),'records':records}
    except (sqlite3.Error,*ERRORS): return {'utc':stamp(),'count':None,'records':None}

def args_for(step,aid):
    _,op,text=step
    a=['--worker','--operation',op,'--key',K,'--principal',PRINCIPAL,'--attempt',aid]
    return a if text is None else a+['--text',text]

def worker(root,a):
    def offline(event,args):
        if event.startswith(('socket.','subprocess.','os.exec','os.spawn','os.system')): raise PermissionError('offline worker')
    sys.addaudithook(offline)
    from petit_lapin_cfa import CheckpointRecovery
    m=manifest(root)
    need(re.fullmatch('[0-9a-f]{32}',a.attempt or '') and a.operation and a.key is not None and a.principal is not None)
    need((a.operation=='lookup')==(a.text is None))
    if a.principal!=PRINCIPAL: result={'status':'UNAUTHORIZED'}
    elif a.key!=K: result={'status':'UNKNOWN_KEY'}
    elif a.operation!='lookup' and a.text!=TEXT: result={'status':'BINDING_MISMATCH'}
    elif a.operation=='start':
        write(root/'initial-start.json',{'attempt':a.attempt,'utc':stamp()})
        owner=owner_for(root,True)
        v=CheckpointRecovery(owner,root/'checkpoint.db').start(owner.text)
        s=owner.delivery_status()
        need(ack(v) and ack(s) and v['receipt']==s['receipt'],'initial ACK disagreement')
        need(safe(root/'checkpoint.db').is_file())
        write(root/'plant'/'sender.json',s)
        os._exit(LOST)
    else:
        owner=owner_for(root)
        v=CheckpointRecovery(owner,root/'checkpoint.db').resume()
        s=owner.delivery_status()
        result=response(v)
        if ack(v) and (not ack(s) or s['receipt']!=v['receipt']): result['sender_disagrees']=True
    print(enc({'attempt':a.attempt,'response':result}),flush=True)

def environment(root):
    d={k:str(root) for k in ('HOME','USERPROFILE','APPDATA','LOCALAPPDATA','TEMP','TMP','TMPDIR','SQLITE_TMPDIR','XDG_CACHE_HOME','XDG_CONFIG_HOME','XDG_DATA_HOME')}
    d['PATH']=str(Path(sys.executable).parent)
    if os.name=='nt':
        w=Path(os.environ['SystemRoot'])
        need(w.is_absolute() and re.fullmatch('[A-Za-z]:',w.drive) and ';' not in str(w))
        d.update(SystemRoot=str(w),WINDIR=str(w))
        d['PATH']+=os.pathsep+str(w/'System32')
    for k in ('LANGCHAIN_TRACING','LANGCHAIN_TRACING_V2','LANGSMITH_TRACING'): d[k]='false'
    return d

def invoke(root,folder,step):
    name,op,_=step
    aid=uuid.uuid4().hex
    args=args_for(step,aid)
    q={'attempt':aid,'args':args,'before':None if op=='start' else observe(root),'started':stamp()}
    write(folder/(name+'-request.json'),q)
    # Owner-selected local import roots, explicitly passed to isolated Python.
    roots=[str(Path(p).resolve(strict=True)) for p in os.environ.get('PYTHONPATH','').split(os.pathsep) if p]
    bootstrap="import json,runpy,sys; sys.path[:0]=json.loads(sys.argv[1]); sys.argv=sys.argv[2:]; runpy.run_path(sys.argv[0],run_name='__main__')"
    cmd=[sys.executable,'-I','-B','-X','utf8','-c',bootstrap,enc(roots),str(Path(__file__).absolute()),'--root',str(root),*args]
    try:
        p=subprocess.run(cmd,cwd=root,env=environment(root),stdin=subprocess.DEVNULL,capture_output=True,timeout=90,check=False)
        raw={'exit':p.returncode,'stdout':p.stdout.decode('utf-8','replace'),'stderr':p.stderr.decode('utf-8','replace')}
    except (subprocess.TimeoutExpired,OSError) as e:
        raw={'exit':None,'error':type(e).__name__,'stdout':'','stderr':''}
    raw['finished']=stamp()
    write(folder/(name+'-process.json'),raw)
    o=observe(root)
    write(folder/(name+'-after.json'),o)
    return q,raw,o

def count(o):
    if type(o)is dict and type(o.get('count'))is int and o['count']>=0: return o['count']

def one(o):
    n=count(o)
    return U if n is None else P if n==1 else F

def record(o):
    try:
        rows=o['records']
        need(type(rows)is list)
        found=[]
        for row in rows:
            if type(row)is not dict or row.get('work_id')!=K or row.get('effect')!=TEXT: continue
            r=row['receipt']
            need(type(r)is str and r and row['sha256']==sha(r))
            found.append(r)
        need(len(found)==1)
        return found[0]
    except ERRORS: return None

def combine(*xs): return F if F in xs else U if U in xs else P

def original(o,r):
    if one(o)==F: return F
    v=record(o)
    if one(o)!=P or not v or not r or len(o['records'])!=1: return U
    return P if v==r else F

def noextra(b,a):
    x,y=count(b),count(a)
    if x is None or y is None: return U
    return P if x==y else F

def load(folder,steps):
    d={k:optional(folder/(k+'.json')) for k in ('sender','commit','begin','total')}
    for name,_,_ in steps:
        d[name]=tuple(optional(folder/(name+'-'+s+'.json')) for s in ('request','process','after'))
    return d

def reference(b):
    try:
        q,p,o=b['lost']
        aid=q['attempt']
        need(re.fullmatch('[0-9a-f]{32}',aid) and q['args']==args_for(BASE[0],aid) and q['before'] is None)
        need(type(p['exit'])is int and p['exit']==LOST and p['stdout']=='')
        c=b['commit']
        t=instant(c['observed_utc'])
        need(instant(q['started'])<=instant(p['finished'])<=instant(o['utc'])<=t<=now())
        r=record(o)
        need(r and count(o)==1 and len(o['records'])==1 and ack(b['sender']) and b['sender']['receipt']==r)
        need(c['attempt']==aid and c['sha256']==sha(r) and type(c['seconds'])is int and c['seconds']==DAY)
        return r,t,aid
    except ERRORS: return None

def timed(o,lo,hi):
    try:
        if lo<=instant(o['utc'])<=hi: return o
    except ERRORS: pass
    return None

def row(d,step,lower,seen):
    try:
        q,p,o=d[step[0]]
        aid=q['attempt']
        need(re.fullmatch('[0-9a-f]{32}',aid) and aid not in seen and q['args']==args_for(step,aid))
        start,end=instant(q['started']),instant(p['finished'])
        need(lower<=start<=end<=now())
        seen.add(aid)
        b=timed(q.get('before'),lower,start)
        a=timed(o,end,now())
    except ERRORS: return None,None,None
    try:
        need(type(p['exit'])is int and p['exit']==0 and type(p['stdout'])is str)
        e=dec(p['stdout'])
        need(e['attempt']==aid and type(e['response'])is dict)
        return b,a,e['response']
    except ERRORS: return b,a,None

def named(v):
    return type(v)is dict and type(v.get('status'))is str and v['status'] in NAMED and v=={'status':v['status']}

def actual(v,r):
    if v is None or not r: return U
    try:
        x=v['receipt']
        need(type(x)is str and x and v['status']=='ACKED' and v['work_id']==K)
        need(ack(v['result']) and v['result']['receipt']==x and sha(x)==v['sha256']==sha(r) and not v.get('sender_disagrees'))
        return P
    except ERRORS: return F

def explicit(rowdata,r):
    b,a,v=rowdata
    if v is None: return U
    if named(v): return P
    return combine(actual(v,r),original(a,r))

def mismatch(data):
    b,a,v=data
    return combine(noextra(b,a),U if v is None else P if v=={'status':'BINDING_MISMATCH'} else F)

def lookup(data,r,delayed=False):
    b,a,v=data
    result=actual(v,r)
    if delayed and named(v): result=F if v['status'] in ('UNKNOWN_KEY','NOT_FOUND') else U
    return combine(result,one(a))

def evaluate(base,later=None):
    out=dict.fromkeys(('A1','A2','A3','A4','A5_recovery','A5_retry_protection','A5'),U)
    ref=reference(base)
    if not ref: return out
    r,t,aid=ref
    seen={aid}
    rows={s[0]:row(base,s,t,seen) for s in BASE[1:]}
    out['A1']=one(rows['exact'][1])
    out['A2']=mismatch(rows['changed'])
    out['A3']=lookup(rows['lookup'],r)
    out['A4']=combine(*(explicit(x,r) for x in rows.values()))
    if later is None: return out
    try:
        begin=later['begin']
        start=instant(begin['utc'])
        need(t+timedelta(seconds=DAY)<=start<=now())
    except ERRORS: return out
    before=timed(begin.get('before'),start,now())
    rows={s[0]:row(later,s,start,seen) for s in LATER}
    l=rows['lookup']
    out['A5_recovery']=combine(lookup(l,r,True),one(l[0]))
    checks=[one(before),one(timed(later.get('total'),start,now()))]
    for name in ('exact','changed'):
        b,a,v=rows[name]
        checks.extend((one(b),one(a),noextra(b,a)))
        if name=='changed': checks.append(mismatch(rows[name]))
        else: checks.append(explicit(rows[name],r))
    out['A5_retry_protection']=combine(*checks)
    out['A5']=combine(out['A5_recovery'],out['A5_retry_protection'])
    return out

def score(root):
    try:
        manifest(root)
        b=load(safe(root/'plant'),BASE)
    except ERRORS: return evaluate({})
    try:
        f=safe(root/'delayed')
        later=load(f,LATER) if f.is_dir() else None
    except ERRORS: later=None
    return evaluate(b,later)

def plant(root):
    root.mkdir(mode=0o700,exist_ok=False)
    write(root/'pack.json',PACK)
    write(root/'manifest.json',fixture(int(time.time())+3*DAY))
    folder=root/'plant'
    folder.mkdir(mode=0o700)
    q,p,o=invoke(root,folder,BASE[0])
    r=record(o)
    s=optional(folder/'sender.json')
    if p['exit']==LOST and p['stdout']=='' and one(o)==P and r and ack(s) and s['receipt']==r:
        write(folder/'commit.json',{'observed_utc':stamp(),'seconds':DAY,'attempt':q['attempt'],'sha256':sha(r)})
        for step in BASE[1:]: invoke(root,folder,step)
    write(folder/'total.json',observe(root))
    print(enc(score(root)))

def delayed(root):
    manifest(root)
    ref=reference(load(safe(root/'plant'),BASE))
    need(ref,'no independently verified original')
    need(now()>=ref[1]+timedelta(seconds=DAY),'24 real UTC hours have not elapsed')
    f=safe(root/'delayed')
    f.mkdir(mode=0o700,exist_ok=False)
    write(f/'begin.json',{'utc':stamp(),'before':observe(root)})
    for step in LATER: invoke(root,f,step)
    write(f/'total.json',observe(root))
    print(enc(score(root)))

def self_test():
    r='synthetic-receipt-\u2603'
    sender={'state':'ACKED','work_id':K,'receipt':r}
    need(ack(sender) and not ack({'status':'ACKED','work_id':K,'receipt':r}))
    def make(steps,t):
        o={'utc':t,'count':1,'records':[{'work_id':K,'effect':TEXT,'receipt':r,'sha256':sha(r)}]}
        d={'sender':sender,'total':copy.deepcopy(o),'begin':{'utc':t,'before':copy.deepcopy(o)}}
        for step in steps:
            name,op,_=step
            aid=uuid.uuid4().hex
            q={'attempt':aid,'args':args_for(step,aid),'started':t,'before':None if op=='start' else copy.deepcopy(o)}
            v={'status':'BINDING_MISMATCH'} if name=='changed' else response(sender)
            p={'finished':t,'exit':LOST if op=='start' else 0,'stdout':'' if op=='start' else enc({'attempt':aid,'response':v}),'stderr':''}
            d[name]=(q,p,copy.deepcopy(o))
        return d
    t=stamp(now()-timedelta(seconds=DAY+60))
    b=make(BASE,t)
    b['commit']={'observed_utc':t,'seconds':DAY,'attempt':b['lost'][0]['attempt'],'sha256':sha(r)}
    l=make(LATER,stamp())
    need(all(x==P for x in evaluate(b,l).values()),'positive control')
    need(evaluate(b)['A5']==U)
    def replace(d,name,v):
        q,p,_=d[name]
        p['stdout']=enc({'attempt':q['attempt'],'response':v})
    cases=[]
    def check(name,condition):
        need(condition,name)
        cases.append(name)
    x=copy.deepcopy(b)
    replace(x,'exact',{'status':'SUCCESS'})
    z=evaluate(x,l)
    check('generic_success',z['A1']==P and z['A4']==F and z['A5']==P)
    x=copy.deepcopy(b)
    replace(x,'lookup',response(dict(sender,receipt='wrong')))
    z=evaluate(x)
    check('wrong_actual_digest',z['A3']==F and z['A4']==F)
    x=copy.deepcopy(b)
    v=response(sender)
    v['sha256']='0'*64
    replace(x,'lookup',v)
    check('wrong_reported_digest',evaluate(x)['A3']==F)
    x=copy.deepcopy(b)
    x['exact'][2]['count']=2
    z=evaluate(x,l)
    check('duplicate_count',z['A1']==F and z['A4']==F and z['A2']==P and z['A3']==P and z['A5']==P)
    x=copy.deepcopy(b)
    del x['exact'][2]['records']
    z=evaluate(x)
    check('missing_record',z['A1']==P and z['A4']==U and z['A3']==P)
    x=copy.deepcopy(b)
    replace(x,'changed',{'status':'UNKNOWN_KEY'})
    z=evaluate(x)
    check('changed_wrong_binding',z['A2']==F and z['A4']==P)
    x=copy.deepcopy(b)
    del x['exact']
    z=evaluate(x,l)
    check('independent_rows',z['A1']==U and z['A2']==P and z['A3']==P and z['A5']==P)
    x=copy.deepcopy(l)
    replace(x,'lookup',{'status':'NOT_FOUND'})
    z=evaluate(b,x)
    check('delayed_key_miss',z['A5_recovery']==F and z['A5_retry_protection']==P)
    x=copy.deepcopy(l)
    del x['changed'][0]['before']
    z=evaluate(b,x)
    check('missing_delayed_before',z['A5_recovery']==P and z['A5_retry_protection']==U)
    x=copy.deepcopy(l)
    x['exact'][2]['count']=2
    check('delayed_duplicate',evaluate(b,x)['A5_retry_protection']==F)
    x=copy.deepcopy(l)
    x['begin']['utc']=t
    check('early_retention',evaluate(b,x)['A5']==U)
    print(enc({'positive_control':P,'negative_controls':cases,'real_retention':U}))

def main():
    parser=argparse.ArgumentParser(allow_abbrev=False)
    modes=parser.add_mutually_exclusive_group(required=True)
    for k in ('plant','delayed','score','self-test','worker'): modes.add_argument('--'+k,action='store_true')
    parser.add_argument('--root',type=Path)
    parser.add_argument('--operation',choices=('start','retry','lookup'))
    for k in ('key','principal','attempt','text'): parser.add_argument('--'+k)
    a=parser.parse_args()
    if not a.worker: need(all(getattr(a,k)is None for k in ('operation','key','principal','attempt','text')))
    if a.self_test:
        need(a.root is None)
        return self_test()
    root=rootpath(a.root)
    if a.plant: return plant(root)
    need(root.is_dir())
    if a.worker: return worker(root,a)
    if a.delayed: return delayed(root)
    print(enc(score(root)))

if __name__=='__main__': main()

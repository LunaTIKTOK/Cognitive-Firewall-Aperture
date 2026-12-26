"""Independent offline wire and persisted-state regression for the Astra adapter."""
import hashlib, json, os, sqlite3, subprocess, sys, time
from pathlib import Path
from contextlib import closing
from petit_lapin_cfa import AdvisoryFacts, EffectDispatch, PolicySnapshot, PolicyStore, SyntheticReceiver, make_head
from petit_lapin_cfa.policy_activation import ActivationError
HERE=Path(__file__).absolute().parent
from petit_lapin_cfa.cfa_mcp_effect_boundary import ApprovedWork, OwnerBoundary, ReceiverBoundary, REQUEST_SCHEMA, RESPONSE_SCHEMA, _text, _parse_request
PACK={'pack':'pilot','version':1,'rules':[{'id':'pilot','level':'HARD','applies_in_states':['READ_ONLY'],'allowed_next_states':['TRANSACTION'],'intent_classes':['DATA_ACCESS'],'violation_type':'SYNTHETIC','required_action':'REVIEW','human_review_required':True,'required_fields':[]}]}
TEXTS={'alice':'One deliberately synthetic draft','bob':'Another printable synthetic draft: 123'}
PK=b'P'*32
RK=b'R'*32
ROOT=Path(sys.argv[2]).absolute()
ACTION=sys.argv[1]
PRINCIPAL=sys.argv[3] if len(sys.argv)>3 else None
CONSUMER=Path(os.environ["CFA_FIXTURE_CONSUMER_PACKAGE"])
NODE=Path(os.environ["CFA_FIXTURE_NODE"])
assert CONSUMER.is_absolute() and CONSUMER.name=="package.json" and CONSUMER.is_file()
assert NODE.is_absolute() and NODE.is_file()
def owner(principal, create=False):
    meta=json.loads((ROOT/'manifest.json').read_text())
    snap=PolicySnapshot([ROOT/'pack.json'])
    store=PolicyStore(ROOT/(principal+'-sender.db'),namespace='pilot',key=PK)
    head=make_head(namespace='pilot',key=PK,snapshot=snap,epoch=1,previous_digest='0'*64)
    if create: store.create(snapshot=snap,head=head)
    receiver=SyntheticReceiver(ROOT/(principal+'-receiver.db'),'receiver-'+principal,('1' if principal=='alice' else '2')*32,RK)
    if create: receiver.provision(sender_path=store._path)
    dispatch=EffectDispatch(store=store,snapshot=snap,pin=head.pin,grant_id='grant-'+principal,principal=principal,evidence_digest='a'*64,facts=AdvisoryFacts(True,True,True,'NORMAL'),text=TEXTS[principal],expires=meta['expires'],work_id='work-'+principal,receiver=receiver)
    if create:
        dispatch.provision(); dispatch.issue(); dispatch.tool().invoke({'text':dispatch.text})
    return dispatch
def read_state(principal):
    with closing(sqlite3.connect((ROOT/(principal+'-sender.db')).as_uri()+'?mode=ro',uri=True)) as db:
        state=db.execute('select work_id, state, receipt from effect_outbox').fetchall()
    with closing(sqlite3.connect((ROOT/(principal+'-receiver.db')).as_uri()+'?mode=ro',uri=True)) as db:
        rows=db.execute('select work_id,envelope,tag,effect,receipt from synthetic_effect').fetchall()
    return state,rows
def assert_state(principal, state, count):
    sender,rows=read_state(principal)
    assert len(sender)==1 and sender[0][:2]==('work-'+principal,state), sender
    assert len(rows)==count
    if count:
        assert rows[0][0]=='work-'+principal and rows[0][3]==TEXTS[principal]
        assert (sender[0][2]==rows[0][4]) if state=='ACKED' else sender[0][2] is None
    return rows
def denied(fn):
    try: fn()
    except ActivationError: return
    raise AssertionError('expected rejection')
def wire(request,principal,drop=False):
    env={k:v for k,v in os.environ.items() if not any(s in k.upper() for s in ('API_KEY','TOKEN','SECRET','PASSWORD','OPENAI_BASE_URL','OPENAI_API_BASE'))}
    p=subprocess.run([str(NODE),str(HERE/'transport.mjs'),'client',str(ROOT),sys.executable,str(Path(__file__).absolute()),str(CONSUMER),principal,'yes' if drop else 'no'],input=json.dumps(request),text=True,encoding='utf8',capture_output=True,timeout=100,env=env)
    assert p.returncode==0,(p.stdout,p.stderr)
    result=json.loads(p.stdout)
    print(json.dumps({'wire':result['status'],'pid':result.get('pid'),'principal':principal}),flush=True)
    return result
def digest(rows): return hashlib.sha256(rows[0][4].encode()).hexdigest()
if ACTION=='schema':
    print(json.dumps({'request':REQUEST_SCHEMA,'response':RESPONSE_SCHEMA}))
elif ACTION=='receive':
    endpoint=ReceiverBoundary(ApprovedWork.from_dispatch(owner(p)) for p in TEXTS)
    try: result=endpoint.handle(json.load(sys.stdin),principal=PRINCIPAL)
    except (ActivationError,ValueError,TypeError): result={'error':'DENIED'}
    print(json.dumps(result))
elif ACTION=='boundary':
    assert REQUEST_SCHEMA['properties']['envelope']['maxLength']==16384
    assert RESPONSE_SCHEMA['properties']['receipt']['anyOf'][0]['maxLength']==16384
    assert _text('x'*16384)=='x'*16384
    denied(lambda:_text('x'*16385))
    denied(lambda:_text('é'))
    denied(lambda:_parse_request({'operation':'lookup','envelope':'x','tag':'a'*64,'proof':'b'*64,'principal':'alice'}))
    print('schema boundary and strict field controls PASS')
elif ACTION=='init':
    ROOT.mkdir(exist_ok=False)
    (ROOT/'manifest.json').write_text(json.dumps({'expires':int(time.time())+3600}))
    (ROOT/'pack.json').write_text(json.dumps(PACK))
    for principal in TEXTS:
        owner(principal,True); assert_state(principal,'PENDING',0)
    route=ApprovedWork.from_dispatch(owner('alice'))
    denied(lambda:ApprovedWork('bob',route.work_id,route.envelope,route.receiver))
    denied(lambda:ApprovedWork(route.principal,'other-work',route.envelope,route.receiver))
    denied(lambda:ApprovedWork(route.principal,route.work_id,route.envelope,owner('bob').receiver))
    assert ApprovedWork(route.principal,route.work_id,route.envelope,route.receiver)==route
    print('initialized two independent owner bindings; misconfigured route controls PASS')
elif ACTION=='lost':
    session=OwnerBoundary(owner('alice'))
    request=session.prepare_send()
    assert_state('alice','UNKNOWN',0)
    result=wire(request,'alice',True)
    assert result['status']=='CONNECTION_CLOSED'
    rows=assert_state('alice','UNKNOWN',1)
    (ROOT/'original.json').write_text(json.dumps({'sha256':digest(rows),'envelope':rows[0][1],'tag':rows[0][2].hex(),'effect':rows[0][3],'receipt':rows[0][4]}))
    print('LOST before sender ACK; receiver digest '+digest(rows))
elif ACTION=='resume':
    rows=assert_state('alice','UNKNOWN',1)
    original=json.loads((ROOT/'original.json').read_text())
    assert digest(rows)==original['sha256'] and rows[0][1]==original['envelope'] and rows[0][2].hex()==original['tag'] and rows[0][3]==original['effect'] and rows[0][4]==original['receipt']
    session=OwnerBoundary(owner('alice'))
    request=session.prepare_lookup()
    assert wire(dict(request,operation='deliver'),'alice')['status']=='DENIED'
    assert wire(request,'bob')['status']=='DENIED'
    assert wire(dict(request,envelope=request['envelope']+' '),'alice')['status']=='DENIED'
    result=wire(request,'alice')
    assert result['status']=='RETURNED' and result['response']['receipt']==original['receipt']
    assert session.complete_lookup(lookup_request=request,lookup_response=result['response'])==result['response']
    assert session.acknowledge(result['response'])['state']=='ACKED'
    assert assert_state('alice','ACKED',1)==rows
    print('RECONCILED exact original receipt after process restart '+digest(rows))
elif ACTION=='pre_send':
    session=OwnerBoundary(owner('bob'))
    request=session.prepare_send()
    assert_state('bob','UNKNOWN',0)
    print('interrupted before sending, no effect')
elif ACTION=='retry':
    session=OwnerBoundary(owner('bob'))
    denied(session.prepare_send)
    lookup=session.prepare_lookup()
    assert wire(dict(lookup,operation='deliver'),'bob')['status']=='DENIED'
    assert_state('bob','UNKNOWN',0)
    response=wire(lookup,'bob')
    assert response['status']=='RETURNED' and response['response']=={'receipt':None}
    assert session.complete_lookup(lookup_request=lookup,lookup_response=response['response'])=={'receipt':None}
    send=session.prepare_resend(lookup_request=lookup)
    denied(lambda:session.prepare_resend(lookup_request=lookup))
    result=wire(send,'bob')
    assert result['status']=='RETURNED'
    assert session.acknowledge(result['response'])['state']=='ACKED'
    rows=assert_state('bob','ACKED',1)
    assert wire(send,'bob')['response']==result['response']
    assert assert_state('bob','ACKED',1)==rows
    print('explicit single retry after verified missing lookup and duplicate receipt stable '+digest(rows))
else:
    raise ValueError(ACTION)

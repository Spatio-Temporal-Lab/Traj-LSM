"""Strict HTTP/2 unary transport for the ST-LSM experiment client."""
import socket,struct,threading,queue,time,sys,pathlib
for _wheel in pathlib.Path(__file__).parent.glob('wheels/*.whl'):
    sys.path.insert(0,str(_wheel))
from h2.connection import H2Connection
from h2.config import H2Configuration
from h2.settings import SettingCodes
from h2.events import DataReceived,ResponseReceived,TrailersReceived,StreamEnded,StreamReset,ConnectionTerminated

class H2Client:
    def __init__(self,addr):
        self.addr=addr;self.sock=None;self.h=None;self.sid=None;self.data=bytearray();self.headers={};self.ended=False
    def close(self):
        if self.sock:
            try:self.sock.close()
            except OSError:pass
        self.sock=None
    def flush(self):
        data=self.h.data_to_send()
        if data:self.sock.sendall(data)
    def receive(self,deadline):
        self.sock.settimeout(max(.1,deadline-time.monotonic()))
        raw=self.sock.recv(65536)
        if not raw:raise ConnectionError('HTTP/2 EOF '+self.addr)
        for e in self.h.receive_data(raw):
            if isinstance(e,DataReceived):
                self.h.acknowledge_received_data(e.flow_controlled_length,e.stream_id)
                if e.stream_id==self.sid:self.data.extend(e.data)
            elif isinstance(e,(ResponseReceived,TrailersReceived)) and e.stream_id==self.sid:
                self.headers.update(dict(e.headers))
            elif isinstance(e,StreamEnded) and e.stream_id==self.sid:self.ended=True
            elif isinstance(e,StreamReset) and e.stream_id==self.sid:raise RuntimeError('HTTP/2 reset '+str(e.error_code))
            elif isinstance(e,ConnectionTerminated):raise ConnectionError('HTTP/2 GOAWAY '+str(e.error_code))
        self.flush()
    def request(self,method,body,timeout=120):
        deadline=time.monotonic()+timeout
        if self.sock is None:
            host,port=self.addr.split(':');self.sock=socket.create_connection((host,int(port)),timeout=timeout)
            self.sock.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
            self.h=H2Connection(config=H2Configuration(client_side=True,header_encoding='utf-8'))
            self.h.initiate_connection()
            self.h.update_settings({SettingCodes.INITIAL_WINDOW_SIZE:16*1024*1024})
            self.h.increment_flow_control_window(16*1024*1024)
            self.flush();self.receive(deadline)
        self.sid=self.h.get_next_available_stream_id();self.data=bytearray();self.headers={};self.ended=False
        self.h.send_headers(self.sid,[(':method','POST'),(':scheme','http'),(':authority',self.addr),(':path',method),('content-type','application/grpc'),('te','trailers')])
        self.flush();payload=b'\0'+struct.pack('!I',len(body))+body;off=0
        while off<len(payload):
            n=min(self.h.local_flow_control_window(self.sid),self.h.max_outbound_frame_size,len(payload)-off)
            if n==0:self.receive(deadline);continue
            self.h.send_data(self.sid,payload[off:off+n],end_stream=off+n==len(payload));off+=n;self.flush()
        while not self.ended:
            if time.monotonic()>=deadline:raise TimeoutError(self.addr)
            self.receive(deadline)
        if self.headers.get(':status')!='200' or self.headers.get('grpc-status')!='0':
            raise RuntimeError('gRPC failure '+repr(self.headers))
        if len(self.data)<5 or self.data[0]!=0:raise RuntimeError('invalid/compressed gRPC response')
        ln=struct.unpack('!I',self.data[1:5])[0]
        if len(self.data)!=5+ln:raise RuntimeError('truncated/multiple gRPC messages')
        return bytes(memoryview(self.data)[5:])

_queues={};_qlock=threading.Lock()
def unary(addr,method,req,timeout=120):
    with _qlock:
        if addr not in _queues:
            q=queue.Queue()
            for _ in range(4):q.put(H2Client(addr))
            _queues[addr]=q
        q=_queues[addr]
    c=q.get()
    try:return c.request(method,req,timeout)
    except Exception:c.close();raise
    finally:q.put(c)

def fields(buf):
    def var(i):
        n=0;shift=0
        while True:
            if i>=len(buf) or shift>63:raise ValueError('bad protobuf varint')
            v=buf[i];i+=1;n|=(v&127)<<shift
            if not v&128:return n,i
            shift+=7
    i=0
    while i<len(buf):
        tag,i=var(i);fn,wt=tag>>3,tag&7
        if wt==2:
            n,i=var(i)
            if i+n>len(buf):raise ValueError('truncated protobuf field')
            yield fn,buf[i:i+n];i+=n
        elif wt==0:n,i=var(i);yield fn,n
        elif wt in (1,5):
            n=8 if wt==1 else 4
            if i+n>len(buf):raise ValueError('truncated fixed field')
            yield fn,buf[i:i+n];i+=n
        else:raise ValueError('unsupported protobuf wire type')

def parse_scan(resp):
    err=None;kvs=[]
    for fn,v in fields(resp):
        if fn==1:raise RuntimeError('RawScan Region error present '+repr(v))
        elif fn==2:
            item=dict(fields(v))
            if 1 in item:raise RuntimeError('RawScan key error '+repr(item[1]))
            if 2 not in item:raise RuntimeError('RawScan missing key')
            kvs.append((item[2],item.get(3,b'')))
    return err,kvs

def install(e7):
    e7.grpc_unary=unary;e7.grpc_pooled=unary;e7.parse_kv_pairs=parse_scan
    e7.drop_conns=lambda:None  # failed connection is closed by its own worker
    def put(region,pairs,cf='default'):
        fields_out = [e7.pb_msg(1, e7.build_context(region))]
        fields_out.extend(e7.pb_msg(2, e7.pb_bytes(2, key) + e7.pb_bytes(3, value))
                          for key, value in pairs)
        fields_out.append(e7.pb_str(3, cf))
        body = b"".join(fields_out)
        addr=e7.store_addr(e7.leader_peer(region).get('store_id'))
        resp=unary(addr,'/tikvpb.Tikv/RawBatchPut',body)
        for fn,v in fields(resp):
            if fn in (1,2) and v:raise RuntimeError('RawBatchPut error '+repr(v))
        return resp
    e7.raw_batch_put=put

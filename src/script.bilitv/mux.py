"""Virtual fragmented MP4 for Bilibili's two clear, indexed DASH tracks."""
from bisect import bisect_right
from struct import pack,unpack_from,pack_into
from xml.etree import ElementTree as ET
import threading
from concurrent.futures import ThreadPoolExecutor
from collections import OrderedDict
from api import u, HEAD, Issue, media_open

def require(ok):
    if not ok:raise Issue('该片源的分片结构暂不支持')

def num(b,i):return unpack_from('>I',b,i)[0]
def patch(b,i,value):return b[:i]+pack('>I',value)+b[i+4:]
def box(kind,payload):return pack('>I',8+len(payload))+kind+payload
def blocks(b):
    i=0
    while i<len(b):
        size=num(b,i)
        require(8<=size<=len(b)-i)
        yield bytes(b[i+4:i+8]),b[i:i+size]
        i+=size
def child(b,k):return next(v for t,v in blocks(b[8:]) if t==k)

def get(url,offset,size):
    require(0<size<=64*1024*1024)
    req=u.Request(url,headers=dict(HEAD,Range='bytes=%d-%d'%(offset,offset+size-1)))
    with media_open(req,timeout=10) as res:
        require(res.status==206 and res.headers.get('Content-Range','').startswith('bytes %d-'%offset))
        data=res.read(size)
        require(len(data)==size)
        return data

class Track:
    def __init__(self,rep,idx):
        self.urls=[node.text for node in rep.findall('{*}BaseURL')]
        a,b=map(int,rep.find('{*}SegmentBase').get('indexRange').split('-'))
        require(0<a<b<2**21)
        head=self.fetch(0,b+1)
        self.init=dict(blocks(head[:a]))
        moov=self.init[b'moov']
        tk=child(moov,b'trak')
        tkhd=child(tk,b'tkhd')
        pos=tk.index(tkhd)+(28 if tkhd[8] else 20)
        self.track=patch(tk,pos,idx)
        self.trex=patch(child(child(moov,b'mvex'),b'trex'),12,idx)
        self.id=idx
        s=head[a:]
        require(s[4:8]==b'sidx' and len(s)==num(s,0))
        self.scale=num(s,16)
        self.wide=s[8]==1
        pos=28 if self.wide else 24
        self.entries=pos+(8 if self.wide else 4)+4
        count=unpack_from('>H',s,self.entries-2)[0]
        require(count and len(s)==self.entries+count*12)
        self.index=patch(s,12,idx)
        off=b+1+int.from_bytes(s[pos:self.entries-4],'big')
        self.parts=[]
        for i in range(count):
            size,dur,sap=unpack_from('>III',s,self.entries+i*12)
            require(0<size<2**26 and dur>0)
            self.parts.append((off,size,dur,sap))
            off+=size

    def fetch(self,offset,size):
        urls=self.urls
        for url in urls[:3]:
            try:
                buf=get(url,offset,size)
                if url!=urls[0]:self.urls=[url]+[x for x in urls if x!=url]
                return buf
            except (OSError,Issue) as exc:
                error=exc
        raise error

    def read(self,n,seq):
        off,size,_,_=self.parts[n]
        raw=self.fetch(off,size)
        i=0
        for kind,piece in blocks(raw):
            if kind==b'moof':
                j=i+8
                data=bytearray(raw)
                for t,b in blocks(piece[8:]):
                    if t==b'mfhd':pack_into('>I',data,j+12,seq)
                    if t==b'traf':
                        tf=child(b,b'tfhd')
                        require(not num(tf,8)&1)
                        pack_into('>I',data,j+b.index(tf)+12,self.id)
                    j+=len(b)
                return data
            i+=len(piece)
        raise Issue('没有媒体分片')

def join(tracks):
    # Both tracks must be visible when Kodi parses one seek point.
    if len(tracks)==1:return tracks[0]
    total=sum(map(len,tracks))
    payloads=[]
    trafs=[]
    for raw in tracks:
        pieces=dict(blocks(raw))
        moof=pieces[b'moof']
        if not trafs:mfhd=child(moof,b'mfhd')
        traf=child(moof,b'traf')
        trun=child(traf,b'trun')
        require(num(trun,8)&1 and num(child(traf,b'tfhd'),8)&0x020000)
        require(num(trun,16)==len(moof)+8)
        trafs.append((traf,traf.index(trun)+16))
        payloads.append(memoryview(pieces[b'mdat'])[8:])
    data_start=total-sum(map(len,payloads))
    pos=data_start
    children=[mfhd]
    for (traf,offset),payload in zip(trafs,payloads):
        children.append(patch(traf,offset,pos))
        pos+=len(payload)
    head=box(b'moof',b''.join(children))
    pad=data_start-len(head)-8
    require(pad>=8)
    return b''.join([head,box(b'free',bytes(pad-8)),pack('>I4s',total-data_start+8,b'mdat'),*payloads])

class Movie:
    def __init__(self,mpd):
        reps=ET.fromstring(mpd).findall('.//{*}Representation')
        require(len(reps)==2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(Track,reps[1],2)
            v=Track(reps[0],1)
            a=a.result()
        moov=v.init[b'moov']
        mv=child(moov,b'mvhd')
        require(v.scale and a.scale)
        header=v.init[b'ftyp']+box(b'moov',mv[:-4]+pack('>I',3)+v.track+a.track+box(b'mvex',v.trex+a.trex))
        # Index each video random access point and its accompanying audio.
        self.order=[]
        self.offsets=[]
        a_head=a.index[:a.entries-2]+pack('>H',len(v.parts))
        a_idx=bytearray(a_head)
        a_idx[28 if a.wide else 24:a.entries-4]=bytes(8 if a.wide else 4)
        asize=len(a_head)+12*len(v.parts)
        size=len(header)+len(v.index)+asize
        timeline=audio=j=0
        s=bytearray(v.index)
        s[28 if v.wide else 24:v.entries-4]=asize.to_bytes(8 if v.wide else 4,'big')
        for n,(_,length,dur,sap) in enumerate(v.parts):
            start=size
            audio_start=audio
            self.offsets.append(size)
            self.order.append([(v,n)])
            size+=length
            timeline+=dur
            while j<len(a.parts) and (n+1==len(v.parts) or audio*v.scale<timeline*a.scale-dur*a.scale//2):
                self.order[-1].append((a,j))
                size+=a.parts[j][1]
                audio+=a.parts[j][2]
                j+=1
            a_idx.extend(pack('>III',size-start,audio-audio_start,0x90000000))
            pack_into('>I',s,v.entries+n*12,size-start)
        require(abs(timeline/v.scale-audio/a.scale)<2)
        self.header=header+bytes(s)+patch(bytes(a_idx),0,asize)
        self.size=size
        self.cache=OrderedDict()
        self.lock=threading.Lock()

    def chunk(self,i):
        with self.lock:
            if i not in self.cache:
                part=join([track.read(n,i+1) for track,n in self.order[i]])
                self.cache[i]=part
                while len(self.cache)>1 and (len(self.cache)>10 or sum(map(len,self.cache.values()))>48*1024*1024):
                    self.cache.popitem(last=False)
            self.cache.move_to_end(i)
            return self.cache[i]

    def write(self,stream,start,end):
        while start<=end:
            i=bisect_right(self.offsets,start)-1
            b=self.header if i<0 else self.chunk(i)
            offset=start-(0 if i<0 else self.offsets[i])
            part=memoryview(b)[offset:offset+min(262144,end-start+1)]
            require(len(part)>0)
            stream.write(part)
            start+=len(part)

    def serve(self,h):
        span=h.headers.get('Range','')
        start,end=0,self.size-1
        if span:
            try:
                if not span.startswith('bytes='):raise ValueError
                lo,hi=span[6:].split('-')
                start=int(lo) if lo else max(0,self.size-int(hi))
                if lo and hi:end=min(end,int(hi))
                if not 0<=start<=end:raise ValueError
            except ValueError:
                h.send_error(416)
                return
        h.send_response(206 if span else 200)
        h.send_header('Content-Type','video/mp4')
        h.send_header('Content-Length',str(end-start+1))
        h.send_header('Accept-Ranges','bytes')
        if span:h.send_header('Content-Range','bytes %d-%d/%d'%(start,end,self.size))
        h.end_headers()
        if h.command=='GET':
            try:self.write(h.wfile,start,end)
            except (OSError,Issue):return
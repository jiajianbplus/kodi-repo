"""Expose indexed DASH tracks to InputStream Adaptive on Kodi's loopback."""
import re
from xml.etree import ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from api import HEAD,Issue,media_open,u

class Media:
    def __init__(self,urls,limit,kind):
        self.urls=urls
        self.mime=kind+'/mp4'
        if not 0<limit<=2097152:raise Issue('媒体索引范围异常')
        self.header=self.fetch(0,limit)
        if b'moov' not in self.header:raise Issue('缺少媒体初始化信息')

    def fetch(self,start,end):
        urls=self.urls
        for url in urls[:3]:
            try:
                req=u.Request(url,headers=dict(HEAD,Range='bytes=%d-%d'%(start,end)))
                with media_open(req,timeout=10) as res:
                    cr=res.headers.get('Content-Range','')
                    if res.status!=206 or not cr.startswith('bytes %d-%d/'%(start,end)):
                        raise Issue('媒体服务器未返回指定片段')
                    size=int(cr.split('/')[-1])
                    if size<=end or size!=getattr(self,'size',size):raise Issue('媒体长度不一致')
                    data=res.read(end-start+1)
                    if len(data)!=end-start+1:raise Issue('媒体片段不完整')
                    self.size=size
                    if url!=urls[0]:self.urls=[url]+[x for x in urls if x!=url]
                    return data
            except (OSError,HTTPException,ValueError,Issue) as exc:error=exc
        raise error

    def serve(self,h):
        span=h.headers.get('Range')
        start,end=0,self.size-1
        if span:
            m=re.fullmatch(r'bytes=(\d*)-(\d*)',span)
            if not m or not any(m.groups()):return h.send_error(416)
            start=int(m[1]) if m[1] else max(0,self.size-int(m[2]))
            if m[1] and m[2]:end=min(end,int(m[2]))
            if start>end:return h.send_error(416)
        h.send_response(206 if span else 200)
        h.send_header('Content-Type',self.mime)
        h.send_header('Accept-Ranges','bytes')
        h.send_header('Content-Length',str(end-start+1))
        if span:h.send_header('Content-Range','bytes %d-%d/%d'%(start,end,self.size))
        h.end_headers()
        if h.command=='HEAD':return
        try:
            while start<=end:
                if start<len(self.header):buf=self.header[start:end+1]
                else:buf=self.fetch(start,min(end,start+4194303))
                h.wfile.write(buf)
                start+=len(buf)
        except (OSError,HTTPException,ValueError,Issue):h.close_connection=True

def localize(mpd,key,port):
    root=ET.fromstring(mpd)
    for node in root.iter():node.tag=node.tag.split('}')[-1]
    root.set('xmlns','urn:mpeg:dash:schema:mpd:2011')
    jobs={}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for i,group in enumerate(root.findall('.//AdaptationSet')):
            rep=group.find('Representation')
            nodes=rep.findall('BaseURL')
            urls=[node.text for node in nodes]
            limit=int(rep.find('SegmentBase').get('indexRange').split('-')[1])
            path=key[:-4]+'/%d.mp4'%i
            jobs[path]=pool.submit(Media,urls,limit,group.get('contentType'))
            nodes[0].text='http://127.0.0.1:%d%s'%(port,path)
            for extra in nodes[1:]:rep.remove(extra)
    return ET.tostring(root,encoding='utf8',xml_declaration=True),{p:f.result() for p,f in jobs.items()}


import json, time, os, html, re, http.cookiejar, urllib.request as u
from urllib.parse import urlencode,urlsplit

from pathlib import Path

ROOT='https://www.bilibili.com/'
UA='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
HEAD={'User-Agent':UA,'Referer':ROOT}
class Issue(Exception): pass

def save(p,data):
    tmp=p.with_suffix('.tmp')
    tmp.write_text(json.dumps(data,ensure_ascii=False),encoding='utf8')
    os.chmod(tmp,0o600)
    tmp.replace(p)

def count_text(value):
    if value is None:return ''
    text=str(value).strip().replace(',','')
    if not text.isdigit():return text if re.fullmatch(r'[0-9.]+[万亿]\\+?',text) else ''
    n=int(text)
    for unit,suffix in [(100000000,'亿'),(10000,'万')]:
        if n>=unit:
            return ('%.1f'%(int(n*10/unit)/10)).rstrip('0').rstrip('.')+suffix
    return str(n)

def card(x):
    stat=x.get('stat') or x.get('cnt_info') or {}
    plays=count_text(stat.get('view',stat.get('play',x.get('play'))))
    dm=count_text(stat.get('danmaku',x.get('video_review',x.get('danmaku'))))
    title=html.unescape(re.sub('<[^>]*>','',x.get('title') or ''))
    pic=x.get('pic') or x.get('cover') or ''
    if pic.startswith('//'):pic='https:'+pic
    if urlsplit(pic).hostname and urlsplit(pic).hostname.endswith('.hdslb.com'):
        pic='https://'+pic.split('://')[-1].split('@')[0]+'@640w_360h_1c.jpg'
    else:pic=''
    t=x.get('duration') or 0
    if isinstance(t,int):t=('%d:%02d:%02d'%(t//3600,t//60%60,t%60)) if t>=3600 else '%d:%02d'%divmod(t,60)
    owner=x.get('owner') or x.get('upper') or {}
    return dict(plays=plays,dm=dm,title=title,pic=pic,author=owner.get('name') or x.get('author') or x.get('author_name') or '',
                bv=x.get('bvid') or (x.get('history') or {}).get('bvid'),duration=t)

def cdn(item):
    urls=[item.get('url') or item.get('baseUrl') or item.get('base_url')]+(item.get('backup_url') or item.get('backupUrl') or [])
    return next((url for url in urls if url and (urlsplit(url).hostname or '').endswith('.bilivideo.com')),urls[0])

from urllib.parse import unquote
from functools import lru_cache

@lru_cache(maxsize=96)
def proxy_rule(host,proxy,minute):
    # Windows Python 3.8 may perform reverse DNS for every range request.
    return u.proxy_bypass(host)

class SystemProxy(u.ProxyHandler):
    def proxy_open(self,req,proxy,kind):
        parts=urlsplit(proxy)
        if (os.name!='nt' or not req.host or parts.scheme not in ('http','https')
                or not parts.netloc or parts.username is not None
                or (req.type!='https' and parts.scheme!=req.type)):
            return super().proxy_open(req,proxy,kind)
        if not proxy_rule(req.host,proxy,int(time.monotonic()//300)):
            req.set_proxy(unquote(parts.netloc),parts.scheme)
        return None

media_open=u.build_opener(SystemProxy()).open

class Client:
    def __init__(self,folder):
        self.folder=Path(folder)
        self.folder.mkdir(parents=True,exist_ok=True)
        self.path=self.folder/'login.cookies'
        self.jar=http.cookiejar.MozillaCookieJar(str(self.path))
        if self.path.exists():
            try:self.jar.load(ignore_discard=True)
            except (OSError,ValueError):self.jar.clear()
        self.http=u.build_opener(SystemProxy(),u.HTTPCookieProcessor(self.jar))
        self.http.addheaders=list(HEAD.items())
        self.ready=False

    def logged(self):
        return any(c.name=='SESSDATA' and not c.is_expired() for c in self.jar)

    def logout(self):
        self.path.unlink(missing_ok=True)
        self.jar.clear()
        self.ready=False

    def get(self,path,**params):
        if path.startswith('login/'):base='https://passport.bilibili.com/x/passport-login/web/qrcode/'
        else:base='https://api.bilibili.com/x/'
        with self.http.open(base+(path[6:] if path.startswith('login/') else path)+'?'+urlencode(params),timeout=7) as f:
            result=json.load(f)
        if result['code']!=0:raise Issue('请重新扫码登录' if result['code']==-101 else str(result.get('message') or result['code'])[:70])
        return result['data']

    def poll(self,key):
        d=self.get('login/poll',qrcode_key=key)
        if d['code']==0:
            if not self.logged():raise Issue('未收到登录凭据，请重试')
            self.path.touch(mode=0o600,exist_ok=True)
            self.jar.save(ignore_discard=True)
        return d['code']

    def external(self,service,path,**kw):
        base={'live':'https://api.live.bilibili.com/','pgc':'https://api.bilibili.com/pgc/'}[service]
        with self.http.open(base+path+'?'+urlencode(kw),timeout=8) as f:d=json.load(f)
        if d.get('code')!=0:raise Issue(str(d.get('message') or '内容暂不可用')[:70])
        return d.get('result') or d.get('data') or {}

    def live(self,room):
        d=self.external('live','room/v1/Room/playUrl',cid=room,quality=4,platform='h5')
        for x in d.get('durl',[]):
            if x.get('url','').startswith(('http://','https://')):return x['url']
        raise Issue('此直播间暂时没有可用信号')

    def room_stats(self,room):
        d=self.external('live','xlive/web-room/v1/index/getInfoByRoom',room_id=int(room))
        likes=d.get('like_info_v3') or {}
        return (count_text((d.get('watched_show') or {}).get('num')),
                '' if likes.get('count_block') else count_text(likes.get('total_likes')))

    def episodes(self,sid):
        d=self.external('pgc','view/web/season',season_id=sid)
        return [x for x in d.get('episodes',[]) if x.get('cid') and not x.get('is_view_hide')]

    def manifest(self,bv,cid,cap,ep=None,report=None,codec='auto'):
        from streams import build
        if ep:
            d=self.external('pgc','player/web/playurl',ep_id=ep,cid=cid,qn=cap,fnval=4048,fourk=1)
            if d.get('is_drm') or d.get('is_preview'):raise Issue('受保护内容或仅提供试看，请在官方客户端观看')
        else:d=self.get('player/playurl',bvid=bv,cid=cid,qn=cap,fnval=4048,fourk=1)
        return build(d,cap,report,codec)

    def browse(self,tab,page=1,arg=None,progress=None):
        if progress is None:progress={}
        progress['next']=None
        if tab=='直播':
            data=self.external('live','xlive/web-interface/v1/index/getList',platform='web')
            out=[]
            for g in data.get('room_list') or []:
                for x in (g or {}).get('list') or []:
                    if not x or not x.get('roomid') or x.get('is_ad'):continue
                    row=card(dict(x,author=x.get('uname')))
                    watched=count_text((x.get('watched_show') or {}).get('num'))
                    row.update(bv='live'+str(x['roomid']),room=x['roomid'],duration='直播',
                               plays='',dm='',watched=watched,likes='')
                    out.append(row)
            return out[:90]
        if tab=='番剧':
            data=self.external('pgc','season/index/result',season_type=1,type=1,order=3,sort=0,page=page,pagesize=24)
            out=[]
            if data.get('has_next',True) and data.get('list'):progress['next']=page+1
            for x in data.get('list') or []:
                row=card(dict(x,author=x.get('index_show') or '番剧'))
                row.update(bv='pgc'+str(x['season_id']),sid=x['season_id'],duration=x.get('badge') or '番剧')
                out.append(row)
            return out
        if tab=='推荐':
            data=self.get('web-interface/index/top/feed/rcmd',ps=24,fresh_idx=page,fresh_idx_1h=page,feed_version='V8')['item']
            progress['next']=page+1
            data=[x for x in data if x.get('goto','av')=='av']
        elif tab=='热门':
            result=self.get('web-interface/popular',pn=page,ps=24)
            data=result.get('list') or []
            if data and not result.get('no_more'):progress['next']=page+1
        elif tab=='分区':data=self.get('web-interface/ranking/v2',rid=arg,type='all')['list']
        elif tab=='搜索':
            if re.fullmatch('BV[a-zA-Z0-9]{10}',arg):data=[self.view(arg)]
            else:
                if not self.ready:
                    with self.http.open(ROOT,timeout=6):self.ready=True
                result=self.get('web-interface/search/type',search_type='video',keyword=arg,page=page)
                data=result.get('result') or []
                if data and page<int(result.get('numPages') or page+1):progress['next']=page+1
        elif tab=='动态':
            data=[]
            params={} if page==1 else dict(offset=page)
            result=self.get('polymer/web-dynamic/v1/feed/all',type='video',**params)
            if result.get('has_more') and result.get('offset'):progress['next']=result['offset']
            for x in result.get('items') or []:
                m=x['modules']
                a=((m['module_dynamic'].get('major') or {}).get('archive') or {})
                if a:data.append(dict(a,author=m['module_author']['name'],duration=a.get('duration_text')))
        elif tab=='稍后再看':data=self.get('v2/history/toview')['list'] or []
        elif tab=='收藏':
            result=self.get('v3/fav/resource/list',media_id=arg,pn=page,ps=20)
            data=result.get('medias') or []
            if data and result.get('has_more',len(data)==20):progress['next']=page+1
        elif tab=='观看历史':
            result=self.get('web-interface/history/cursor',type='archive',ps=30,**({} if page==1 else page))
            data=result.get('list') or []
            cursor=result.get('cursor') or {}
            if data and cursor.get('view_at'):
                progress['next']={k:cursor[k] for k in ('max','view_at','business') if k in cursor}
        elif tab=='相关视频':data=self.get('web-interface/archive/related',bvid=arg)
        else:raise Issue('未知栏目')
        return [v for v in map(card,data) if v['bv'] and v['title']][:100]

    def folders(self):
        uid=self.get('web-interface/nav')['mid']
        return self.get('v3/fav/folder/created/list-all',up_mid=uid).get('list') or []

    def view(self,bv):return self.get('web-interface/view',bvid=bv)

    def stream(self,bv,cid,cap):
        d=self.get('player/playurl',bvid=bv,cid=cid,qn=cap,fnval=0)
        if d.get('is_drm') or d.get('is_preview'):raise Issue('当前内容需要官方客户端播放')
        files=d.get('durl') or []
        if len(files)!=1 or not files[0]['url'].startswith(('http://','https://')):
            raise Issue('该视频没有可直接播放的 MP4 版本')
        return cdn(files[0]),{64:720,32:480,16:360}.get(d['quality'],0)
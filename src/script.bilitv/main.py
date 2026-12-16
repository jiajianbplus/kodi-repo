import os,sys,time,threading,struct,zlib,traceback
import guard
import xbmc,xbmcgui as gui,xbmcaddon,xbmcvfs
from api import media_open,Client,Issue,HEAD,save,Path,urlencode,json,u

addon=xbmcaddon.Addon()
home=addon.getAddonInfo('path')
folder=Path(xbmcvfs.translatePath(addon.getAddonInfo('profile')))
api=Client(folder)
def read_dict(path):
    try:
        data=json.loads(path.read_text(encoding='utf8'))
        if isinstance(data,dict):return data
    except (ValueError,OSError):pass
    return {}

prefs=folder/'preferences.json'
opt=read_dict(prefs) or {'cap':120}
dialog=gui.Dialog()
tabs=['推荐','热门','分区','搜索','动态','收藏','稍后再看','观看历史','直播','番剧','我的','设置']
zones={'动画':1,'音乐':3,'舞蹈':129,'游戏':4,'知识':36,'科技':188,'生活':160,'美食':211,'影视':181,'娱乐':5,'动物圈':217,'运动':234}
caps={126:'杜比优先',125:'HDR / 4K',120:'4K',116:'1080P60',112:'1080P+',80:'1080P',64:'720P',32:'480P',16:'360P'}
opt.setdefault('danmaku',True)
if opt.get('cap') not in caps:opt['cap']=64
def skin_page(name):
    suffix='' if xbmc.getSkinDir()=='skin.arctic.fuse.3' else '-Default'
    return name+suffix+('-Light' if opt.get('theme')=='light' else '')+'.xml'

options=[
 ('theme','主题',{'dark':'深色','light':'浅色'}),
 ('route','点播播放方式',{'auto':'原生高清 MP4 优先（支持 4K / HDR / 杜比）','dash':'DASH 优先（支持 4K，HDR / 杜比自动封装）','safe':'旧版直连 MP4 · 仅限 720P 及以下'}),
 ('codec','普通高清编码',{'auto':'自动（优先 HEVC）','avc':'优先 H.264','av1':'优先 AV1'}),
 ('retry','高清启动失败回退 MP4',{True:'开',False:'关'}),
 ('live_dm','直播弹幕',{True:'开启（跟随弹幕总开关）',False:'关闭'}),
 ('live_interval','直播弹幕刷新间隔',{2:'2 秒 · 标准',1:'1 秒 · 快速',4:'4 秒 · 省流量'}),
 ('speed','滚动弹幕速度',{320:'标准 · 6 秒',240:'慢 · 8 秒',480:'快 · 4 秒'}),
 ('opacity','弹幕不透明度',{255:'100%',204:'80%',153:'60%',102:'40%'}),
 ('resume','续播位置',{True:'保留进度',False:'始终从头播放'}),
 ('cache','首页快速启动',{True:'缓存两分钟',False:'每次刷新'}),
 ('info','播放提示',{'auto':'杜比与降级','all':'每次显示片源画质','off':'仅错误提示'}),
]
for key,_,choices in options:
    if opt.get(key) not in choices:opt[key]=next(iter(choices))
start_file=folder/'start-page.json'
def account_stamp():
    return api.path.stat().st_mtime_ns if api.logged() and api.path.is_file() else 0

def startup_rows():
    try:
        if not 0<=time.time()-start_file.stat().st_mtime<120:return []
        entry=json.loads(start_file.read_text(encoding='utf8'))
        if entry['account']!=account_stamp():return []
        rows=entry['rows']
        if isinstance(rows,list) and all(isinstance(x,dict) and x.get('bv') and x.get('title') and 'pic' in x for x in rows):return rows
    except (OSError,KeyError,TypeError,ValueError):pass
    return []

history_file=folder/'recent.json'
recent=read_dict(history_file)
def isa_ready():
    try:
        xbmcaddon.Addon('inputstream.adaptive')
        return xbmc.getCondVisibility('System.AddonIsEnabled(inputstream.adaptive)')
    except RuntimeError:return False

class Watch(xbmc.Player):
    def __init__(self):
        super().__init__()
        self.signal=threading.Event()
        self.result=None

    def finish(self,result):
        if not self.signal.is_set():
            self.result=result
            self.signal.set()

    def onAVStarted(self):self.finish('started')
    def onPlayBackError(self):self.finish('error')
    def onPlayBackStopped(self):self.finish('stop')
    def onPlayBackEnded(self):self.finish('stop')

    def wait_start(self,url):
        mon=xbmc.Monitor()
        for _ in range(180):
            if mon.waitForAbort(.1) or window.dead:return 'stop'
            if self.signal.is_set():break
            try:
                if self.isPlayingVideo() and self.getPlayingFile().startswith(url) and xbmc.getInfoLabel('VideoPlayer.VideoCodec'):
                    return 'started'
            except RuntimeError:pass
        if self.result:return self.result
        try:
            if self.isPlaying():return 'started' if self.getPlayingFile().startswith(url) else 'stop'
        except RuntimeError:return 'stop'
        return 'error'

def show_comments(player,url,cid,live):
    try:
        if live:
            from live_comments import display
            display(player,url,live,folder,opt,log)
        else:
            from comments import download,show
            events=download(cid,fixed=opt.get('fixed',False),speed=opt['speed'])
            if events:show(player,url,events,opt.get('fixed',False),opt)
    except Exception as exc:log('comments '+type(exc).__name__)

def remember(player,url,entry):
    key=str(entry['cid'])
    started=False
    monitor=xbmc.Monitor()
    for _ in range(100):
        if monitor.waitForAbort(.2):return
        if player.isPlayingVideo() and player.getPlayingFile().startswith(url):
            started=True
            break
    if not started:return
    while not monitor.abortRequested():
        try:
            if not player.isPlayingVideo() or not player.getPlayingFile().startswith(url):break
            t,total=player.getTime(),player.getTotalTime()
            entry['position']=int(t) if 5<t<total-6 else 0
            recent.pop(key,None)
            recent[key]=entry
            if len(recent)>100:recent.pop(next(iter(recent)))
            save(history_file,recent)
        except RuntimeError:break
        if monitor.waitForAbort(3):break

def log(msg):xbmc.log('[BiliTV] '+msg,xbmc.LOGINFO)
def note(msg):dialog.notification('BiliTV',msg,home+'/icon.png',3000,False)
def qr(url):
    import qrcode
    code=qrcode.QRCode(border=4)
    code.add_data(url)
    code.make(fit=True)
    m=code.get_matrix()
    n=len(m)*9
    def chunk(k,data):
        return struct.pack('>I',len(data))+k+data+struct.pack('>I',zlib.crc32(k+data))
    raw=b''.join((b'\0'+b''.join((b'\0' if v else b'\xff')*9 for v in row))*9 for row in m)
    p=folder/'login.png'
    p.write_bytes(b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',n,n,8,0,0,0,0))+chunk(b'IDAT',zlib.compress(raw))+chunk(b'IEND',b''))
    return str(p)

def relay(url,mpd=False):
    from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
    import secrets,shutil
    key='/'+secrets.token_hex(12)+('.mpd' if mpd else '.mp4')
    tracks={}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def do_HEAD(self):
            if self.path in tracks:return tracks[self.path].serve(self)
            if self.path!=key:return self.send_error(404)
            if hasattr(url,'serve'):return url.serve(self)
            head=self.command=='HEAD'
            if mpd:
                self.send_response(200)
                self.send_header('Content-Type','application/dash+xml')
                self.send_header('Content-Length',str(len(url)))
                self.end_headers()
                if not head:self.wfile.write(url)
                return
            headers=HEAD.copy()
            if head:headers['Range']='bytes=0-0'
            elif 'Range' in self.headers:headers['Range']=self.headers['Range']
            try:
                with media_open(u.Request(url,headers=headers),timeout=10) as src:
                    self.send_response(200 if head else src.status)
                    self.send_header('Content-Type','video/mp4')
                    self.send_header('Accept-Ranges','bytes')
                    n=src.headers.get('Content-Length')
                    cr=src.headers.get('Content-Range')
                    if cr and head:n=cr.split('/')[-1]
                    elif cr:self.send_header('Content-Range',cr)
                    if n:self.send_header('Content-Length',n)
                    self.end_headers()
                    if not head:shutil.copyfileobj(src,self.wfile,128*1024)
            except (ConnectionResetError,BrokenPipeError):pass
            except Exception as e:
                log('relay '+type(e).__name__)
                self.send_error(502)
        do_GET=do_HEAD
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    if mpd:
        from dash_local import localize
        try:url,tracks=localize(url,key,server.server_port)
        except Exception:
            server.server_close()
            raise
    server.timeout=.3
    def serve():
        with server:
            while not window.dead and window.server is server:server.handle_request()
    window.server=server
    threading.Thread(target=serve,daemon=True).start()
    return 'http://127.0.0.1:%s%s'%(server.server_port,key)

class Scan(gui.WindowDialog):
    def onAction(self,a):
        if a.getId() in (9,10,13,92,216):self.cancel=True

def login():
    d=api.get('login/generate')
    w=Scan()
    w.cancel=False
    w.addControl(gui.ControlImage(0,0,1280,720,home+'/resources/skins/Default/media/bt-bg.png'))
    image=gui.ControlImage(425,112,430,430,'')
    w.addControl(image)
    image.setImage(qr(d['url']),False)
    msg=gui.ControlLabel(0,564,1280,68,'使用哔哩哔哩手机端扫码登录    ·    返回取消',font='font_mini' if xbmc.getSkinDir()=='skin.arctic.fuse.3' else 'font13',alignment=2)
    w.addControl(msg)
    w.show()
    try:
        monitor=xbmc.Monitor()
        for _ in range(60):
            for i in range(20):
                if monitor.waitForAbort(.1) or w.cancel:return
            status=api.poll(d['qrcode_key'])
            if status==0:
                start_file.unlink(missing_ok=True)
                note('已登录')
                return
            if status==86038:break
            if status==86090:msg.setLabel('请在手机上确认登录')
        note('二维码已过期，请重新打开')
    finally:
        w.close()
        (folder/'login.png').unlink(missing_ok=True)

def choose(title,options):
    i=dialog.select(title,list(options))
    return list(options.values())[i] if i>=0 else None

class Detail(gui.WindowXMLDialog):
    def setup(self,v,data,cap):
        self.v,self.info,self.cap=v,data,cap
        self.parts=data['pages']
        ids={str(p['cid']):n for n,p in enumerate(self.parts)}
        self.idx=ids.get(str(v.get('cid')),next((ids[k] for k in reversed(recent) if k in ids),0))
        self.result=None
        self.other=[]
        self.closed=False
        self.reset_resume()

    def reset_resume(self):
        self.resume=recent.get(str(self.parts[self.idx]['cid']),{}).get('position',0) if opt['resume'] else 0

    def refresh(self):
        self.getControl(300).setLabel('继续 %d:%02d'%divmod(self.resume,60) if self.resume else '播放')
        self.getControl(301).setLabel('直播 · 自动' if self.v.get('room') else '画质 · '+caps[self.cap].replace('HDR / 4K','HDR/4K'))
        self.getControl(302).setLabel('选集 · %d/%d'%(self.idx+1,len(self.parts)) if len(self.parts)>1 else '视频简介')
        self.getControl(303).setLabel('从头播放' if self.resume else ('视频简介' if len(self.parts)>1 else '更多视频'))
        import re
        snippet=re.sub(r'https?://\S+','',self.info.get('desc') or '').strip()
        summary='P%d   '%(self.idx+1)+self.parts[self.idx]['part'] if len(self.parts)>1 else snippet or '向右选择本次画质，按下浏览更多视频'
        if self.v.get('room'):summary='按确定进入直播，向下浏览更多直播间'
        self.getControl(409).setLabel(' '.join(summary.split()))
        self.setFocusId(300)

    def onInit(self):
        from api import card,count_text,urlsplit
        d=self.info
        v=self.v
        owner=d.get('owner') or {}
        face=owner.get('face') or ''
        if (urlsplit(face).hostname or '').endswith('.hdslb.com'):
            self.getControl(405).setImage('https://'+face.split('//')[-1].split('@')[0]+'@100w_100h.jpg')
        else:self.getControl(405).setImage(home+'/icon.png')
        self.getControl(400).setImage(card(d)['pic'] or v.get('pic',''))
        for n,k in enumerate(('plays','dm','duration')):
            self.getControl(401+n).setLabel(card(d)[k] or v.get(k) or '–')
        if v.get('room'):
            self.getControl(403).setLabel('直播中')
            self.getControl(450).setImage(home+'/resources/skins/Default/media/bt-eye.png')
            self.getControl(451).setImage(home+'/resources/skins/Default/media/bt-like.png')
            self.getControl(401).setLabel(v.get('watched') or '–')
            self.getControl(402).setLabel(v.get('likes') or '–')
        self.getControl(404).setText(d['title'])
        self.getControl(406).setLabel(owner.get('name') or v.get('author') or 'BiliTV')
        date='%04d年%02d月%02d日'%time.gmtime(d['pubdate']+28800)[:3] if d.get('pubdate') else ''
        self.getControl(407).setLabel('   ·   '.join(filter(None,[d.get('tname'),date])))
        stats=d.get('stat') or {}
        self.getControl(408).setLabel('     '.join(t+' '+count_text(stats[k]) for k,t in [('like','点赞'),('coin','投币'),('favorite','收藏'),('share','分享'),('reply','评论')] if k in stats) or v.get('title',''))
        for n in range(6):self.getControl(500+n).setVisible(False)
        if v.get('room'):
            self.getControl(408).setLabel('看过  '+(v.get('watched') or '–')+'      点赞  '+(v.get('likes') or '–'))
        self.refresh()
        self.getControl(410).setLabel('正在加载更多视频…')
        threading.Thread(target=self.suggest,daemon=True).start()

    def suggest(self):
        try:
            items=api.browse('相关视频',arg=self.v['bv']) if not (self.v.get('room') or self.v.get('sid')) else window.rows
            items=[x for x in items if x['bv']!=self.v['bv']][:6]
        except Exception:items=[]
        if self.closed:return
        try:
            self.other=items
            for n,x in enumerate(items):
                if self.closed:return
                a=420+n*4
                self.getControl(a).setImage(x.get('pic',''))
                self.getControl(a+1).setLabel(x.get('duration',''))
                self.getControl(a+2).setText(x['title'])
                self.getControl(a+3).setLabel(' · '.join(filter(None,[x.get('author'),x.get('plays') and x['plays']+'播放'])))
                self.getControl(500+n).setVisible(True)
            self.getControl(410).setLabel(('更多直播' if self.v.get('room') else '更多视频') if items else '暂无相关推荐')
        except RuntimeError:pass

    def finish(self,result):
        self.closed=True
        self.result=result
        self.close()

    def onAction(self,a):
        if a.getId() in (9,10,92,216):self.finish(None)

    def onClick(self,i):
        if self.closed:return
        if i==300:return self.finish('play')
        if 310<=i<310+len(self.other):return self.finish(self.other[i-310])
        if i==301:
            if self.v.get('room'):return note('直播画质由平台自动选择')
            n=dialog.select('本次最高画质',list(caps.values()),preselect=list(caps).index(self.cap))
            if n>=0:self.cap=list(caps)[n]
        elif i==302 and len(self.parts)>1:
            n=dialog.select('选择分集',['P%d  %s'%(x['page'],x['part']) for x in self.parts],preselect=self.idx)
            if n>=0:
                self.idx=n
                self.reset_resume()
        elif i==303 and self.resume:
            self.resume=0
            return self.finish('play')
        elif i==303 and len(self.parts)==1:
            if self.other:self.setFocusId(310)
            else:note('暂无相关推荐')
            return
        else:dialog.textviewer(self.info['title'],self.info.get('desc') or self.info['title'])
        self.refresh()

COLS=4
PAGE=COLS*2

class TV(gui.WindowXML):
    def onInit(self):
        if getattr(self,'ready',False):return
        self.ready=True
        self.busy=False
        self.dead=False
        self.rows=[]
        self.history=[]
        self.tab='推荐'
        self.arg=None
        self.name='推荐'
        self.page={}
        self.setFocusId(100)
        self.footer()
        if getattr(self,'snapshot',None):
            self.tab,self.arg,self.name,self.rows,self.page,self.start,self.history=self.snapshot
            self.render(self.start)
            self.footer()
            return
        self.rows=startup_rows() if opt['cache'] else []
        if self.rows:
            self.page={'next':2}
            log('quick start')
            self.render()
            self.footer()
        else:self.load('推荐',startup=True)

    def status(self,msg):self.getControl(12).setLabel(msg)
    def work(self,fn):
        if self.busy:return
        self.busy=True
        self.status('正在加载…')
        def run():
            try:fn()
            except Exception as exc:
                if self.dead:return
                log(type(exc).__name__+' '+str([(Path(x.filename).name,x.lineno) for x in traceback.extract_tb(exc.__traceback__)]))
                if isinstance(exc,Issue):msg=str(exc)
                elif isinstance(exc,u.HTTPError):msg='请求暂时不可用 · HTTP '+str(exc.code)
                else:msg='加载失败，请稍后重试'
                self.status(msg)
                note(msg)
            finally:
                self.busy=False
                if not self.dead:self.footer()
        threading.Thread(target=run,daemon=True).start()

    def footer(self):
        self.getControl(11).setLabel((('已登录   ·   直连最高 '+caps[min(64,opt['cap'])] if opt['route']=='safe' else '已登录   ·   '+caps[opt['cap']]) if api.logged() else '游客模式   ·   普通视频最高 '+caps[min(64,opt['cap'])]))
        if self.tab=='直播' and self.rows:return self.status('封面统计   看过人数  /  点赞数      ·      确定  '+('查看详情' if opt.get('details',True) else '进入直播')+'      ·      返回  上一级')
        self.status(('确定  查看详情' if opt.get('details',True) else '确定  播放')+'     ·     菜单 / 信息  详情与分集     ·     返回  上一级' if self.rows else '选择左侧栏目，按确定重试')

    def paint(self,i,v):
        for key in ('title','pic','duration','author','plays','dm','watched','likes'):
            self.setProperty('bt%d%s'%(i,key),str(v.get(key,'')))

    def counter(self):
        suffix='+' if self.page.get('next') is not None else ''
        self.setProperty('btpage','%d / %d%s'%(self.start//PAGE+1,(len(self.rows)+PAGE-1)//PAGE,suffix))

    def prefetch(self,target=None):
        feed=self.page
        rows=self.rows
        if self.dead or feed.get('next') is None:return
        if target is not None:
            feed['pending']=(target,self.getFocusId(),self.start)
        elif len(rows)>self.start+3*PAGE or feed.get('failed'):return
        if feed.get('loading'):return
        feed['loading']=True
        tab,arg=self.tab,self.arg
        def current():
            return not self.dead and self.rows is rows and self.page is feed
        def fetch():
            try:
                cursor=feed['next']
                seen={x['bv'] for x in rows}
                fresh=[]
                for _ in range(3):
                    progress={}
                    batch=api.browse(tab,cursor,arg,progress)
                    if not current():return
                    for item in batch:
                        if item['bv'] not in seen:
                            seen.add(item['bv'])
                            fresh.append(item)
                    following=progress['next']
                    if following==cursor:following=None
                    cursor=following
                    if cursor is None or len(fresh)>=PAGE:break
                if not current():return
                old=len(rows)
                rows.extend(fresh)
                feed['next']=cursor if fresh else None
                feed['failed']=False
                if not current():return
                # Fill previously empty tiles without redrawing or moving focus.
                for pos in range(max(old,self.start),min(len(rows),self.start+PAGE)):
                    self.paint(pos-self.start,rows[pos])
                self.counter()
                log('prefetch %s +%d total=%d'%(tab,len(fresh),len(rows)))
                pending=feed.pop('pending',None)
                if pending and current() and not self.busy:
                    pos,focus,start=pending
                    if start==self.start and focus==self.getFocusId():
                        if not fresh:note('没有更多视频')
                        else:self.render(min(pos,len(rows)-1))
            except Exception as exc:
                feed['failed']=True
                log('prefetch '+tab+' '+type(exc).__name__)
                if current() and feed.pop('pending',None):note('加载失败，按方向键重试')
            finally:
                feed['loading']=False
                feed.pop('pending',None)
        threading.Thread(target=fetch,daemon=True).start()

    def render(self,pos=0):
        self.page_token=object()
        self.getControl(10).setLabel(self.name)
        self.start=pos//PAGE*PAGE
        for i in range(PAGE):
            self.paint(i,self.rows[self.start+i] if self.start+i<len(self.rows) else {})
        self.counter()
        xbmc.sleep(60)
        self.setFocusId(200+pos%PAGE)
        log('grid '+self.tab+' '+str(len(self.rows)))
        self.prefetch()
        if self.tab=='直播':
            threading.Thread(target=self.stats,args=(self.page_token,self.rows[self.start:self.start+PAGE]),daemon=True).start()

    def stats(self,token,rows):
        found=0
        for i,row in enumerate(rows):
            if self.dead or token is not self.page_token:return
            if time.monotonic()-row.get('checked',-100)<60:continue
            try:
                watched,likes=api.room_stats(row['room'])
                row.update(watched=watched or row.get('watched',''),likes=likes,checked=time.monotonic())
                if self.dead or token is not self.page_token:return
                for k in ('watched','likes'):self.setProperty('bt%d%s'%(i,k),row[k])
                found+=int(bool(likes))
            except Exception as exc:
                log('live stats '+type(exc).__name__)
                if isinstance(exc,Issue) or getattr(exc,'code',0) in (412,429):break
            time.sleep(.18)
        log('live likes loaded '+str(found))

    def load(self,tab,arg=None,name=None,startup=False):
        def task(tab=tab,name=name):
            page={}
            if startup:
                try:rows=api.browse(tab,1,arg,page)
                except (Issue,OSError,ValueError,KeyError,TypeError):rows=[]
                if self.dead:return
                if not rows:
                    tab,name='热门','热门  ·  推荐暂不可用'
                    self.status('正在加载热门视频…')
                    rows=api.browse(tab,1,arg,page)
            else:rows=api.browse(tab,1,arg,page)
            if self.dead:return
            seen=set()
            fresh=[]
            for v in rows:
                if v['bv'] not in seen:
                    seen.add(v['bv'])
                    fresh.append(v)
            if not fresh:raise Issue('暂无内容')
            if tab=='相关视频':
                self.history.append((self.tab,self.arg,self.name,self.rows,self.page,self.start+self.getFocusId()-200))
            else:self.history.clear()
            self.rows=list(fresh)
            self.tab,self.arg,self.name,self.page=tab,arg,name or tab,page
            self.render()
            if opt['cache'] and tab=='推荐' and not self.dead:
                try:save(start_file,dict(account=account_stamp(),rows=fresh))
                except OSError:log('startup cache unavailable')
        self.work(task)

    def menu(self,t):
        if t=='观看历史':
            history_type=dialog.select('观看历史',['本机记录','B站账号记录']) if api.logged() else 0
            if history_type<0:return
            if history_type==0:
                if not recent:return note('本机暂无播放记录')
                self.rows=[dict(x,author=x.get('part_label') or x.get('author','')) for x in reversed(list(recent.values()))]
                self.tab,self.name,self.arg,self.page=t,'本机观看历史',None,{}
                self.history.clear()
                self.render()
                return
        if t=='设置':
            labels=['最高画质   ·   '+caps[opt['cap']],'弹幕   ·   '+(('定点' if opt.get('fixed') else '匀速滚动') if opt.get('danmaku') else '关闭'),'清空本机观看历史','封面详情页   ·   '+('开启' if opt.get('details',True) else '关闭')]
            labels += [title+'   ·   '+choices[opt[key]] for key,title,choices in options]
            labels.append('播放诊断')
            i=dialog.select('设置',labels)
            if i==4+len(options):
                try:account='已登录' if api.get('web-interface/nav').get('isLogin') else '游客或登录已过期'
                except Exception:account='网络异常，暂时无法验证'
                dialog.textviewer('播放诊断','BiliTV '+addon.getAddonInfo('version')+'  ·  Kodi '+xbmc.getInfoLabel('System.BuildVersion')+'[CR]账号  '+account+'[CR]InputStream Adaptive  '+('已启用' if isa_ready() else '不可用')+'[CR]'+getattr(self,'diagnosis','本次尚未播放')+'[CR][CR]登录后建议选择原生高清 MP4 或 DASH。旧版直连最高 720P。')
                return
            if i>=4:
                key,title,choices=options[i-4]
                idx=dialog.select(title,list(choices.values()),preselect=list(choices).index(opt[key]))
                if idx<0:return
                old=opt[key]
                opt[key]=list(choices)[idx]
                if key=='cache' and not opt[key]:start_file.unlink(missing_ok=True)
                save(prefs,opt)
                if key=='theme' and old!=opt[key]:
                    if xbmc.Player().isPlaying():return note('主题将在重新打开插件时生效')
                    self.restart=True
                    self.dead=True
                    self.close()
                    return
                self.footer()
                note(title+' · '+choices[opt[key]])
                return
            if i<0:return
            if i==3:
                opt['details']=not opt.get('details',True)
                save(prefs,opt)
                self.footer()
                note('封面详情页已'+('开启' if opt['details'] else '关闭'))
                return
            if i==2:
                if dialog.yesno('观看历史','清除本机 BiliTV 记录和续播点？'):
                    recent.clear()
                    history_file.unlink(missing_ok=True)
                    if self.name=='本机观看历史':self.load('推荐')
                return
            if i==1:
                mode=dialog.select('弹幕显示',['关闭','匀速滚动','定点显示'])
                if mode<0:return
                opt['danmaku']=mode!=0
                opt['fixed']=mode==2
                save(prefs,opt)
                note('弹幕已'+('开启' if opt['danmaku'] else '关闭'))
                return
            k=choose('最高画质  ·  自动匹配可用清晰度',{v:i for i,v in caps.items()})
            if k:
                opt['cap']=k
                save(prefs,opt)
                self.footer()
            return
        if t=='我的' and api.logged():
            if dialog.yesno('我的账号','退出此设备的登录并清除本地凭据？'):
                start_file.unlink(missing_ok=True)
                api.logout()
                self.rows=[]
                self.history.clear()
                for i in range(PAGE):self.setProperty('bt%dtitle'%i,'')
                self.load('推荐')
            return
        if t in ('动态','收藏','稍后再看','观看历史','我的') and not api.logged():
            def signin():
                login()
                if api.logged() and not self.dead:
                    rows=api.browse('推荐')
                    if rows:
                        self.tab,self.name,self.arg,self.rows,self.page='推荐','推荐',None,rows,{'next':2}
                        self.history.clear()
                        self.render()
            self.work(signin)
            return
        if t=='搜索':
            q=dialog.input('输入关键词或 BV 号').strip()
            if q:self.load(t,q,'搜索  /  '+q)
        elif t=='分区':
            i=dialog.select('分区排行榜',list(zones))
            if i>=0:self.load(t,list(zones.values())[i],'分区  /  '+list(zones)[i])
        elif t=='收藏':
            def fav():
                fs=api.folders()
                if not fs:raise Issue('暂无收藏夹')
                i=dialog.select('收藏夹',[x['title'] for x in fs])
                if i>=0 and not self.dead:
                    f=fs[i]
                    page={}
                    rows=api.browse(t,1,f['id'],page)
                    if not rows:raise Issue('收藏夹为空')
                    self.history.clear()
                    self.rows,self.tab,self.name,self.page,self.arg=rows,t,'收藏  /  '+f['title'],page,f['id']
                    self.render()
            self.work(fav)
        else:self.load(t)

    def video(self,detail=False):
        pos=self.start+self.getFocusId()-200
        if pos<0 or not self.rows:return
        if pos>=len(self.rows):
            self.prefetch(pos)
            return
        v=self.rows[pos]
        bv=v['bv']
        if detail and not (v.get('sid') or v.get('room')):
            i=dialog.select(v['title'],['播放 / 选择分集','视频简介','相关推荐','选择本次清晰度'])
            if i<0:return
            if i==2:
                self.load('相关视频',bv,'相关推荐  /  '+v['title'])
                return
        else:i=0
        cap=opt['cap']
        if i==3:
            cap=choose('本次最高画质',{v:k for k,v in caps.items()})
            if not cap:return
        def task(v=v,bv=bv,cap=cap):
            self.diagnosis='等待片源 · '+caps[cap]
            stack=[]
            while True:
                live=v.get('room')
                series=v.get('sid')
                if live:
                    data=dict(title=v['title'],pages=[dict(cid=0,part='')])
                elif series:
                    episodes=api.episodes(series)
                    if not episodes:raise Issue('暂无可播放分集')
                    data=dict(title=v['title'],pages=[dict(cid=e['cid'],page=n+1,part=str(e.get('title',''))+' '+e.get('long_title',''),ep=e['id']) for n,e in enumerate(episodes)])
                else:data=api.view(bv)
                if self.dead:return
                if i==1:
                    dialog.textviewer(data['title'],data['owner']['name']+'   ·   '+bv+'\n\n'+data.get('desc',''))
                    return
                parts=data['pages']
                if not detail and opt.get('details',True):
                    panel=Detail(skin_page('Detail'),home,'Default','1080i')
                    panel.setup(v,data,cap)
                    panel.doModal()
                    panel.closed=True
                    if self.dead:return
                    if panel.result is None:
                        if not stack:return
                        v,bv,cap=stack.pop()
                        continue
                    if isinstance(panel.result,dict):
                        stack.append((v,bv,panel.cap))
                        v=panel.result
                        bv,cap=v['bv'],opt['cap']
                        continue
                    cap,idx,resume=panel.cap,panel.idx,panel.resume
                    cid=parts[idx]['cid']
                    break
                idx=dialog.select('选择分集',['P%d  %s'%(x['page'],x['part']) for x in parts]) if len(parts)>1 else 0
                if idx<0 or self.dead:return
                cid=parts[idx]['cid']
                resume=recent.get(str(cid),{}).get('position',0) if opt['resume'] else 0
                if resume and not dialog.yesno('继续观看','从 %d:%02d 继续播放？'%divmod(resume,60),nolabel='从头播放',yeslabel='继续播放'):resume=0
                break
            adaptive=False
            native_hdr=False
            report={}
            alternate=None
            if live:
                p,h=api.live(live),'LIVE'
                adaptive=isa_ready()
            elif series or (cap>64 and api.logged() and opt['route']!='safe'):
                try:
                    p,h=api.manifest(bv,cid,cap,parts[idx].get('ep'),report,opt['codec'])
                    if report.get('blocked') and not series:
                        import re
                        alt=next((n for n,x in enumerate(parts) if n!=idx and re.fullmatch(r'(?i)(?:DV\s*)?Profile\s*8(?:\.\d+)?',x.get('part','').strip())),None)
                        if alt is not None:
                            choice=dialog.select('当前杜比视界版本超宽，CB1 播放会退出',[
                                '尝试 P%d · %s（独立进度）'%(alt+1,parts[alt]['part']),
                                '保留当前分集，使用兼容画质'])
                            if choice<0:return
                            if choice==0:
                                idx=alt
                                cid=parts[idx]['cid']
                                resume=recent.get(str(cid),{}).get('position',0) if opt['resume'] else 0
                                report={}
                                p,h=api.manifest(bv,cid,cap,report=report)
                    adaptive=True
                    special=h in (125,126) or b'ec-3' in p
                    if special or opt['route']=='auto' or not isa_ready():
                        try:
                            from mux import Movie
                            movie=Movie(p)
                            movie.chunk(0)
                            if not special and isa_ready():alternate=(p,True)
                            p=movie
                            native_hdr=True
                            adaptive=False
                        except Exception as err:
                            log('native MP4 unavailable '+type(err).__name__)
                            if special:
                                if not opt['retry']:raise Issue('该片源无法封装，请降低画质')
                                note('高画质分片不兼容，尝试普通高清')
                                report={'failed':True}
                                p,h=api.manifest(bv,cid,120,parts[idx].get('ep'),report,opt['codec'])
                    elif not special:alternate=(p,False)
                    if adaptive and not isa_ready():raise Issue('InputStream Adaptive 不可用')
                except (Issue,KeyError,OSError,ValueError,TypeError) as err:
                    self.diagnosis='高清解析失败 · '+type(err).__name__
                    if series or not opt['retry']:raise
                    log('HD preparation failed '+type(err).__name__)
                    note('高清流不可用，切换至兼容 MP4')
                    adaptive=False
                    p,h=api.stream(bv,cid,64)
            else:p,h=api.stream(bv,cid,min(cap,64))
            if self.dead:return
            if xbmc.Player().isPlaying() and not dialog.yesno('BiliTV','停止当前节目并播放所选视频？'):return
            for attempt in range(3):
                if self.dead:return
                mode='直播 HLS' if live else 'DASH' if adaptive else '原生高清 MP4' if native_hdr else '兼容 MP4'
                quality=({125:'HDR',120:'4K SDR',126:'杜比视界'}.get(h,caps.get(h)) if adaptive or native_hdr else (str(h)+'P' if h else '普通画质'))
                if live:quality='直播'
                reason=''
                if not live and cap==126 and h!=126 and opt['route']!='safe':
                    reason='超宽杜比版本不兼容' if report.get('blocked') else '高画质分片不可用' if report.get('failed') else '游客模式，请登录' if not api.logged() else '未取得杜比视界流'
                dims='%s×%s '%(report['width'],report['height']) if (adaptive or native_hdr) and report.get('width') else ''
                self.diagnosis=' · '.join(filter(None,[mode,dims+quality,reason,'已回退' if attempt else '']))
                log('source '+self.diagnosis)
                if opt['info']=='all' or (opt['info']=='auto' and cap==126 and not live):note(self.diagnosis)
                if not live:
                    try:p=relay(p,adaptive)
                    except (OSError,Issue,ValueError,KeyError) as err:
                        log('relay setup '+type(err).__name__)
                        if not adaptive:raise
                        if alternate:
                            alternate=None
                            try:
                                from mux import Movie
                                movie=Movie(p)
                                movie.chunk(0)
                            except Exception as exc:log('native retry '+type(exc).__name__)
                            else:
                                p=movie
                                adaptive,native_hdr=False,True
                                continue
                        if not opt['retry'] or series:raise Issue('高清初始化失败，请尝试原生高清 MP4')
                        p,h=api.stream(bv,cid,64)
                        adaptive=native_hdr=False
                        note('高清初始化失败，切换至 720P 及以下')
                        continue
                li=gui.ListItem(path=p,offscreen=True)
                li.setContentLookup(False)
                if adaptive:
                    li.setProperty('inputstream','inputstream.adaptive')
                    li.setMimeType('application/vnd.apple.mpegurl' if live else 'application/dash+xml')
                    li.setProperty('inputstream.adaptive.common_headers',urlencode(HEAD))
                    if live:li.setProperty('IsLive','true')
                else:
                    li.setMimeType('application/vnd.apple.mpegurl' if live else 'video/mp4')
                if resume:li.setProperty('StartOffset',str(resume))
                li.setArt({'thumb':v.get('pic','')})
                meta=li.getVideoInfoTag()
                meta.setTitle(data['title']+(' · '+parts[idx]['part'] if len(parts)>1 else ''))
                meta.setPlot(data.get('desc',''))
                meta.setMediaType('video')
                player=Watch()
                guarded=adaptive or native_hdr or live
                try:
                    if guarded:guard.suspend()
                    player.play(p,li)
                    result=player.wait_start(p)
                except RuntimeError as exc:
                    log('player startup '+type(exc).__name__)
                    result='error'
                log('startup '+result+' '+mode)
                if result=='started':
                    if guarded:threading.Thread(target=guard.monitor,args=(player,p),daemon=True).start()
                    if opt['danmaku'] and (not live or opt['live_dm']):
                        threading.Thread(target=show_comments,args=(player,p,cid,live),daemon=True).start()
                    if not live:
                        entry=dict(v,cid=cid,part_label=('P%d · %s'%(idx+1,parts[idx]['part'])) if len(parts)>1 else '')
                        threading.Thread(target=remember,args=(player,p,entry),daemon=True).start()
                    return
                if guarded:guard.restore()
                if result=='stop' or self.dead:return
                self.diagnosis+=' · 启动失败'
                if not live and alternate and opt['retry'] and not xbmc.Player().isPlaying():
                    manifest,use_dash=alternate
                    alternate=None
                    try:
                        if use_dash:p=manifest
                        else:
                            from mux import Movie
                            p=Movie(manifest)
                            p.chunk(0)
                    except Exception as exc:log('same quality retry '+type(exc).__name__)
                    else:
                        adaptive,native_hdr=use_dash,not use_dash
                        note('切换播放方式，保留当前画质')
                        continue
                if attempt>=2 or series or not opt['retry'] or not (adaptive or native_hdr):
                    raise Issue('启动失败，请查看设置中的播放诊断')
                if xbmc.Player().isPlaying():return
                adaptive=native_hdr=False
                if live:
                    note('尝试原生直播播放')
                    p=api.live(live)
                else:
                    note('高清启动失败，改用兼容 MP4')
                    p,h=api.stream(bv,cid,64)
        self.work(task)


    def onClick(self,c):
        if self.busy:return
        if 100<=c<112:self.menu(tabs[c-100])
        if 200<=c<200+PAGE:self.video()

    def onAction(self,a):
        k=a.getId()
        focus=self.getFocusId()
        if k in (1,2,3,4,5,6,7,9,10,92,216):self.page.pop('pending',None)
        if 200<=focus<200+PAGE and k in (1,2,3,4,5,6):
            if self.busy:return
            slot=focus-200
            if k==1 and slot%COLS==0:
                self.setFocusId(100+(tabs.index(self.tab) if self.tab in tabs else 0))
                return
            pos=self.start+slot+{1:-1,2:1,3:-COLS,4:COLS,5:-PAGE,6:PAGE}[k]
            if pos<0:pos=0 if k==5 else self.start+slot
            if pos>=len(self.rows):
                if k==4 and slot<COLS and len(self.rows)>self.start+COLS:pos=len(self.rows)-1
                elif self.start+PAGE<len(self.rows):pos=len(self.rows)-1
                elif self.page.get('next') is not None:
                    self.prefetch(pos)
                    return
                else:return
            if pos//PAGE!=self.start//PAGE:self.render(pos)
            else:self.setFocusId(200+pos%PAGE)
            return
        if k in (9,10,92,216):
            if 200<=self.getFocusId()<200+PAGE and self.history and not self.busy:
                self.tab,self.arg,self.name,self.rows,self.page,pos=self.history.pop()
                self.render(pos)
            elif 200<=self.getFocusId()<200+PAGE:self.setFocusId(100+(tabs.index(self.tab) if self.tab in tabs else 0))
            else:
                self.dead=True
                self.close()
        elif k in (11,117) and 200<=self.getFocusId()<200+PAGE and not self.busy:self.video(True)

if __name__=='__main__':
    for p in folder.glob('video-*.mpd'):
        if time.time()-p.stat().st_mtime>86400:p.unlink(missing_ok=True)
    snapshot=None
    while True:
        window=TV(skin_page('BiliTV'),home,'Default','1080i')
        window.snapshot=snapshot
        try:window.doModal()
        finally:
            window.dead=True
            guard.restore()
        if not getattr(window,'restart',False):break
        snapshot=(window.tab,window.arg,window.name,window.rows,window.page,window.start,window.history) if window.rows else None
        del window
"""Fetch public timed comments and lay them out in four Kodi overlay lanes."""
import gzip
import zlib
import unicodedata
import xml.etree.ElementTree as ET
from urllib.request import Request
from api import media_open as urlopen
from api import HEAD

import bisect
import time

SPEED=320
WIDTH=1920

class Clock:
    def __init__(self):
        self.t=None
        self.last=0
        self.suspect=None
        self.jumps=0

    def update(self,now,media,paused,fresh=True):
        elapsed=max(0,now-self.last)
        self.last=now
        if self.t is None:
            self.t=media
            return media
        error=media-self.t
        # A seek can briefly expose an intermediate timestamp. Require a
        # consistent new timeline for 300 ms, not just two adjacent frames.
        if fresh:
            if abs(error)<=1.05:
                self.suspect=None
            elif self.suspect is None or abs(media-self.suspect[1])>.75:
                self.suspect=(now,media)
            elif now-self.suspect[0]>=.29:
                self.t=media
                self.jumps+=1
                self.suspect=None
                return self.t
        if not paused:
            self.t+=min(.09,elapsed)*max(.9,min(1.1,1+error*.25))
        return self.t

def clean(text):
    return text.translate(str.maketrans('[]${}\\','［］＄｛｝＼'))

def layout(raw,fixed=False,speed=SPEED):
    events=[]
    for node in ET.fromstring(raw).iter('d'):
        try:
            fields=node.attrib['p'].split(',')
            start=int(float(fields[0])*100)
            mode=int(fields[1])
            color=int(fields[3]) & 0xffffff
        except (KeyError,ValueError,IndexError,OverflowError):
            continue
        if mode not in (1,2,3,4,5) or not 0<=start<8640000:continue
        text=' '.join((node.text or '').split())[:100].translate(str.maketrans({'{':'｛','}':'｝','\\':'＼'}))
        if text:events.append((start,mode,color,text))
    lines=[]
    free=[0]*4
    for t,mode,color,text in sorted(events):
        text=text.replace('[','［').replace(']','］').replace('$','＄')
        t/=100
        if fixed:
            lane=min(range(4),key=free.__getitem__)
            if t<free[lane]:continue
            end=free[lane]=t+4
            text=text[:38]
        elif mode in (4,5):
            if t<free[3]:continue
            end=free[3]=t+4
            lane=3
            text=text[:38]
        else:
            lane=min(range(3),key=free.__getitem__)
            if t<free[lane]:continue
            width=sum(48 if unicodedata.east_asian_width(ch) in 'WF' else 31 for ch in text)
            free[lane]=t+max(1.55,(width+78)/speed)
            end=t+(WIDTH+width+32)/speed
        lines.append((t,end,lane,color,text))
    return lines

def download(cid,timeout=4,fixed=False,speed=SPEED):
    req=Request('https://comment.bilibili.com/%d.xml'%int(cid),headers=HEAD)
    with urlopen(req,timeout=timeout) as f:
        raw=f.read(4*1024*1024)
        encoding=f.headers.get('Content-Encoding','').lower()
    if encoding=='gzip':raw=gzip.decompress(raw)
    elif encoding=='deflate' or not raw.lstrip().startswith((b'<',b'\xef\xbb\xbf')):
        try:raw=zlib.decompress(raw,-15)
        except zlib.error:raw=zlib.decompress(raw)
    return layout(raw,fixed,speed)

def show(player,url,events,fixed_all=False,options=None,inbox=None):
    import xbmc,xbmcgui
    import queue
    options=options or {}
    speed=options.get('speed',320)
    alpha=options.get('opacity',255)
    born=time.monotonic()
    next_line=0
    free=[0]*4
    window=xbmcgui.Window(12005)
    monitor=xbmc.Monitor()
    clock=Clock()
    controls=[]
    active={}
    starts=[e[0] for e in events]
    font='font_huge' if xbmc.getSkinDir()=='skin.arctic.fuse.3' else 'font30'
    last_check=0
    next_tick=time.monotonic()
    frames=0
    last_state=None
    try:
        while not monitor.abortRequested():
            now=time.monotonic()
            fresh=now>=last_check
            if fresh:
                try:
                    if not player.isPlayingVideo() or not player.getPlayingFile().startswith(url):break
                    sampled=player.getTime() if inbox is None else now-born
                except RuntimeError:break
                paused=xbmc.getCondVisibility('Player.Paused | Player.Caching | Player.Seeking')
                sample_time=now
                last_check=now+.095
            t=clock.update(now,sampled if paused else sampled+now-sample_time,paused,fresh)
            if inbox is not None and not paused and t>=next_line:
                n=4 if fixed_all else 3
                lane=min(range(n),key=free.__getitem__)
                if free[lane]<=t:
                    while True:
                        try:stamp,text=inbox.get_nowait()
                        except queue.Empty:break
                        if now-stamp>3:continue
                        text=clean(text)[:38 if fixed_all else 72]
                        width=sum(48 if unicodedata.east_asian_width(ch) in 'WF' else 31 for ch in text)
                        free[lane]=t+(4 if fixed_all else max(1.55,(width+78)/speed))
                        end=t+(4 if fixed_all else (WIDTH+width+32)/speed)
                        events.append((t,end,lane,0xffffff,text))
                        starts.append(t)
                        if len(events)==1:xbmc.log('[BiliTV] live overlay first message, queue %d ms'%max(0,round((time.monotonic()-stamp)*1000)),xbmc.LOGINFO)
                        next_line=t+.15
                        if len(events)>180:
                            del events[:100]
                            del starts[:100]
                            active={i-100:v for i,v in active.items() if i>=100}
                        break
            frames+=1
            if frames==1 or clock.jumps!=getattr(clock,'reported',0):
                clock.reported=clock.jumps
                xbmc.log('[BiliTV] overlay sync %.2f jumps %d'%(t,clock.jumps),xbmc.LOGINFO)
            # Only schedule a new slide on entry, pause/resume or a confirmed seek.
            state=(clock.jumps,paused)
            if state!=last_state:
                for label in active.values():label.setVisible(False)
                active.clear()
                last_state=state
            lo=bisect.bisect_left(starts,t-34)
            hi=bisect.bisect_right(starts,t)
            visible={i for i in range(lo,hi) if events[i][1]>t}
            for i in active.keys()-visible:
                active.pop(i).setVisible(False)
            for i in sorted(visible):
                start,end,lane,color,text=events[i]
                x=0 if fixed_all or lane==3 else round(WIDTH-(t-start)*speed)
                y=24+lane*56
                if i not in active:
                    fixed=fixed_all or lane==3
                    label=next((c for c,center in controls if center==fixed and c not in active.values()),None)
                    if label is None:
                        label=xbmcgui.ControlLabel(0,y,WIDTH if fixed else 5000,55,'',font=font,textColor='F0FFFFFF',alignment=2 if fixed else 0)
                        window.addControl(label)
                        controls.append((label,fixed))
                    if fixed or paused:
                        label.setAnimations([])
                        label.setPosition(x,y)
                    else:
                        label.setPosition(0,y)
                        end_x=round(WIDTH-(end-start)*speed)
                        ms=max(1,round((end-t)*1000))
                        label.setAnimations([('Conditional',f'condition=true effect=slide start={x},0 end={end_x},0 time={ms} tween=linear reversible=false')])
                    label.setLabel('[COLOR %02X%06X]%s[/COLOR]'%(alpha,color,text))
                    label.setVisible(True)
                    active[i]=label

            next_tick=max(next_tick+1/30,time.monotonic())
            time.sleep(max(.001,next_tick-time.monotonic()))
    except Exception as exc:
        xbmc.log('[BiliTV] overlay error '+type(exc).__name__+' '+str(exc)[:90],xbmc.LOGWARNING)
    finally:
        if controls:
            try:window.removeControls([c for c,_ in controls])
            except RuntimeError:pass
        xbmc.log('[BiliTV] overlay closed frames=%d jumps=%d'%(frames,clock.jumps),xbmc.LOGINFO)
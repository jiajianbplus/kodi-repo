"""Read a bounded snapshot of recent room comments, keeping only new text."""
from collections import deque
import threading,time,calendar,queue
from api import Client,Issue

def poll(room,folder,out,stop,log,interval=2):
    client=Client(folder)
    seen=deque(maxlen=120)
    interval=interval if interval in (1,2,4) else 2
    delay=interval
    first=True
    while not stop.is_set():
        started=time.monotonic()
        try:
            snapshot=client.external('live','xlive/web-room/v1/dM/gethistory',roomid=int(room))
            if stop.is_set():return
            added=0
            for row in snapshot.get('room') or ():
                if stop.is_set():return
                text=' '.join(str(row.get('text') or '').split())[:72]
                if not text:continue
                key=row.get('id_str') or (row.get('timeline'),row.get('uid'),text)
                if key in seen:continue
                seen.append(key)
                if first:
                    try:age=time.time()-calendar.timegm(time.strptime(row['timeline'],'%Y-%m-%d %H:%M:%S'))+28800
                    except (ValueError,KeyError,TypeError):continue
                    if not -5<=age<=5:continue
                if out.full():
                    try:out.get_nowait()
                    except queue.Empty:pass
                out.put_nowait((time.monotonic(),text))
                added+=1
            if added or first:log('live comments +%d'%added)
            first=False
            delay=interval
            stop.wait(max(.25,interval-(time.monotonic()-started)))
        except Exception as exc:
            if stop.is_set():return
            limited=isinstance(exc,Issue) or getattr(exc,'code',0) in (412,429)
            delay=min(120,max(30 if limited else 4,delay*2))
            log('live comments retry %ds %s'%(delay,type(exc).__name__))
            stop.wait(delay)

def display(player,url,room,folder,opt,log):
    from comments import show
    stop=threading.Event()
    interval=opt.get('live_interval',2)
    log('live interval %ds'%interval)
    out=queue.Queue(6)
    thread=threading.Thread(target=poll,args=(room,folder,out,stop,log,interval),daemon=True)
    thread.start()
    try:show(player,url,[],opt.get('fixed',False),opt,out)
    finally:stop.set()
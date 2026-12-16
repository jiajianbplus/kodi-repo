import json,time,threading
from pathlib import Path
import xbmc,xbmcvfs
marker=Path(xbmcvfs.translatePath('special://profile/addon_data/script.bilitv/fast.restore'))
lock=threading.RLock()
def rpc(method,**args):
    args.update(addonid='vfs.stream.fast')
    res=json.loads(xbmc.executeJSONRPC(json.dumps(dict(jsonrpc='2.0',id=1,method='Addons.'+method,params=args))))
    return res.get('result',{})
def restore():
    with lock:
        if marker.exists():
            if rpc('SetAddonEnabled',enabled=True)=='OK':marker.unlink(missing_ok=True)
def suspend():
    with lock:
        if rpc('GetAddonDetails',properties=['enabled']).get('addon',{}).get('enabled'):
            marker.touch()
            if rpc('SetAddonEnabled',enabled=False)!='OK':
                restore()
                raise RuntimeError('FastVFS')
            xbmc.sleep(250)
def monitor(player,url):
    try:
        m=xbmc.Monitor()
        for _ in range(125):
            if m.waitForAbort(.2):return
            if player.isPlayingVideo() and player.getPlayingFile().startswith(url.split('?')[0]):break
        while player.isPlayingVideo() and player.getPlayingFile().startswith(url.split('?')[0]):
            if m.waitForAbort(.3):break
    except RuntimeError:pass
    finally:restore()
if __name__=='__main__' and marker.exists():restore()


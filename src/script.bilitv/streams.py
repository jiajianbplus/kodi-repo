import xml.etree.ElementTree as ET
from api import cdn,Issue

def build(d,cap,report=None,codec='auto'):
    dash=d.get('dash') or {}
    vids=[v for v in dash.get('video',[]) if v['id']<=cap and not v.get('drm_type')]
    offered=any(v['id']==126 for v in vids)
    # CB1 rejects oversized Profile 5 frames after opening the player.
    vids=[v for v in vids if not (v['id']==126 and v.get('codecs','').startswith(('dvh1.05','dvhe.05')) and int(v.get('width') or 0)>3840)]
    aud=[a for a in (dash.get('audio') or []) if not a.get('drm_type')]
    enhanced=(dash.get('dolby') or {}).get('audio') or []
    if cap==126:
        aud=[a for a in enhanced if a.get('codecs')=='ec-3' and not a.get('drm_type')] or aud
    if not vids or not aud:raise Issue('当前账号没有可用的普通音视频流')
    preferred={'avc':7,'av1':13}.get(codec,12)
    vid=max(vids,key=lambda v:(v['id'],v['id']<125 and v['codecid']==preferred,v['codecid']==12,v['codecid']==7,v['bandwidth']))
    if report is not None:
        report.update(blocked=offered and vid['id']!=126,width=vid.get('width'),height=vid.get('height'),codec=vid.get('codecs'))
    audio=max(aud,key=lambda a:a['bandwidth'])
    duration='PT%.3fS'%(d['timelength']/1000)
    root=ET.Element('MPD',xmlns='urn:mpeg:dash:schema:mpd:2011',type='static',profiles='urn:mpeg:dash:profile:isoff-on-demand:2011',minBufferTime='PT2S',mediaPresentationDuration=duration)
    period=ET.SubElement(root,'Period',id='0',duration=duration)
    for i,(kind,x) in enumerate([('video',vid),('audio',audio)]):
        group=ET.SubElement(period,'AdaptationSet',id=str(i),contentType=kind,mimeType=kind+'/mp4',segmentAlignment='true')
        attrs={k:str(x[k]) for k in ('id','bandwidth','codecs','width','height') if x.get(k)}
        rep=ET.SubElement(group,'Representation',attrs)
        url=cdn(x)
        if not url.startswith(('http://','https://')):raise Issue('媒体地址不可用')
        ET.SubElement(rep,'BaseURL').text=url
        for alt in dict.fromkeys([x.get('baseUrl') or x.get('base_url')]+(x.get('backupUrl') or x.get('backup_url') or [])):
            if alt and alt!=url and alt.startswith(('https://','http://')):
                ET.SubElement(rep,'BaseURL').text=alt
        seg=x.get('segment_base') or x['SegmentBase']
        b=ET.SubElement(rep,'SegmentBase',indexRange=seg.get('index_range') or seg['indexRange'])
        ET.SubElement(b,'Initialization',range=seg.get('initialization') or seg['Initialization'])
    return ET.tostring(root,encoding='utf-8',xml_declaration=True),vid['id']
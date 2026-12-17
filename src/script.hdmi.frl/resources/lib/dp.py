# SPDX-License-Identifier: MIT
"""DP rates in 10 Mbit/s units per lane. No DDC or link training on DP."""
from pathlib import Path
import os
import re
import time

AUX = Path("/sys/class/drm_dp_aux_dev")
TIERS = {162:"RBR",270:"HBR",540:"HBR2",810:"HBR3",1000:"UHBR10",1350:"UHBR13.5",2000:"UHBR20"}
LEGACY = {6:162,10:270,20:540,30:810}
TIERS.update({x:"%g Gbps"%(x/100) for x in (216,243,250,324,432,675)})
LEGACY.update({8:216,9:243,12:324,16:432})
DPCD = dict(LEGACY)
DPCD.update({1:1000,4:1350,2:2000})


def link(units, lanes, source, raw, dsc=None, branch=False, estimated=False):
    if units not in TIERS:
        units=None
    if lanes not in (1,2,4):
        lanes=None
    return dict(units=units, lanes=lanes, source=source, raw=raw, dsc=dsc, branch=branch,
                tier=TIERS.get(units), gbps=units*lanes/100 if units and lanes else None,
                estimated=estimated and units is not None,
                coding=("128b/132b" if units>=1000 else "8b/10b") if units else None)


def nv_link(data):
    if not data:
        return None
    if data["kind"]!="DP":
        return dict(link(None,None,"NV-CONTROL",data["kind"]),invalid=True)
    rate,old=data["rate"],data["legacy"]
    estimated=False
    if rate is not None:
        # Same scale used by NVIDIA's ctkdisplaydevice.c: value * 0.01 Gbps.
        units=rate
        code="443=%d"%rate
    else:
        units=675 if old==25 else LEGACY.get(old)
        if old in (0x25,0x32,0x4a):
            # Only for the old NVIDIA attribute in 270 Mbit/s steps. These
            # rounded aliases are hypotheses, never standard DPCD codes.
            units={0x25:1000,0x32:1350,0x4a:2000}[old]
            estimated=True
        code="291=0x%X"%old if old is not None else "291=?"
    raw=code+"  216="+str(data["lane_code"] if data["lane_code"] is not None else "?")
    # NV_CTRL_DISPLAYPORT_LINK_RATE(_10MHZ)_DISABLED is explicitly zero.
    # An old lane count may still be available after the output shuts off.
    if rate==0 or (rate is None and old==0):
        return dict(link(None,None,"NV-CONTROL",raw),disabled=True,target=data["target"])
    return dict(link(units,data["lanes"],"NV-CONTROL",raw,estimated=estimated),
                fmt=data["fmt"],target=data["target"])


def intel_pipe(data, crtc):
    if not crtc:
        return ""
    for part in re.split(r"(?m)^(?=\[CRTC:)",data):
        if re.match(r"\[CRTC:%d:"%crtc,part) and re.search(r"\bhw:.*\bactive=yes\b",part):
            return part
    return ""


def kernel_link(dbg, name, vendor, signal, text):
    folder=dbg/name
    if vendor=="AMD":
        raw=text(folder/"link_settings")
        cur=re.search(r"(?mi)^\s*Current:\s+(\d+)\s+0x([a-f0-9]+)\b",raw)
        if cur:
            code=int(cur[2],16)
            dsc=text(folder/"dsc_clock_en").strip("\0 \n\r\t")
            return link(LEGACY.get(code,code if code in (1000,1350,2000) else 0),int(cur[1]),
                        "amdgpu / link_settings",cur[0].strip(),{"1":True,"0":False}.get(dsc))
    if vendor=="Intel":
        part=intel_pipe(text(dbg/"i915_display_info"),signal.get("crtc"))
        cur=re.search(r"\bport_clock=(\d+),\s*lane_count=(\d+)",part)
        if cur:
            dsc=re.search(r"(?im)^\s*DSC_Enabled:\s*(yes|no)\s*$",text(folder/"i915_dsc_fec_support"))
            clock=int(cur[1])
            return link(clock//1000 if clock%1000==0 else None,int(cur[2]),"i915_display_info",cur[0],
                        dsc[1].lower()=="yes" if dsc else None)
    return None


def aux_node(port, card, text):
    # Never assume DP-1 corresponds to AUX0. Only use a direct association
    # or an unambiguous AUX name matching this port's DDC on this GPU.
    def nodes(parent):
        return [p for p in parent.glob("drm_dp_aux*") if re.fullmatch(r"drm_dp_aux\d+",p.name)]
    targets=nodes(AUX)
    names={p.name for p in nodes(port)}
    real=port.resolve()
    names.update(p.name for p in targets if real in p.resolve().parents or
                 (p/"device").resolve()==real)
    if not names:
        label=text(port/"ddc"/"name")
        gpu=(card/"device").resolve()
        if label and gpu.exists():
            names={p.name for p in targets if gpu in p.resolve().parents and text(p/"name")==label}
    return next(iter(names)) if len(names)==1 else None


def dpcd(read, source):
    rate,lanes=read(0x100),read(0x101)
    if rate is None and lanes is None:
        raise ValueError("DPCD rate and lanes unavailable")
    units=DPCD.get(rate)
    coding=read(0x108)
    def hx(value):
        return "?" if value is None else "0x%02X"%value
    raw="100h=%s  101h=%s  108h=%s"%(hx(rate),hx(lanes),hx(coding))
    count=lanes&15 if lanes is not None else None
    if units and coding is not None and (coding&3)!=(2 if units>=1000 else 1):
        return dict(link(None,count,source,raw),invalid=True)
    rev,kind,mst=read(0),read(5),read(0x111)
    branch=kind is None or mst is None or bool((kind|mst)&1)
    dsc=None
    if not branch and rev is not None and 0x14<=rev<=0x22:
        cap=read(0x60)
        if cap and cap!=255 and cap&1:
            value=read(0x160)
            if value in (0,1):
                dsc=bool(value)
                raw+="  160h="+hx(value)
    return dict(link(units,count,source,raw,dsc,branch),
                coding_bits=coding&3 if coding is not None else None)


def aux_link(node):
    if not re.fullmatch(r"drm_dp_aux\d+",node):
        raise ValueError("Invalid AUX path")
    fd=os.open("/dev/"+node,os.O_RDONLY|getattr(os,"O_CLOEXEC",0))
    try:
        def read(address):
            try:
                b=os.pread(fd,1,address)
                return b[0] if len(b)==1 else None
            except OSError:
                return None
        return dpcd(read,node)
    finally:
        os.close(fd)


def reconcile(kernel,direct,changed):
    if changed:
        return None,"changed"
    if not kernel and not direct:
        return None,"missing"
    if kernel and kernel.get("disabled"):
        return None,"conflict" if direct else "disabled"
    if any(x and x.get("invalid") for x in (kernel,direct)):
        return None,"invalid"
    if kernel and direct:
        if any(kernel[key] is not None and direct[key] is not None and kernel[key]!=direct[key]
               for key in ("units","lanes","dsc")):
            return None,"conflict"
    readings=[x for x in (direct,kernel) if x]
    def best(key):
        return next((x[key] for x in readings if x[key] is not None),None)
    units,lanes=best("units"),best("lanes")
    if direct and units and direct.get("coding_bits") is not None and direct["coding_bits"]!=(2 if units>=1000 else 1):
        return None,"conflict"
    estimated=bool(units and all(x["estimated"] for x in readings if x["units"]))
    base=direct or kernel
    value=link(units,lanes,base["source"],base["raw"],best("dsc"),
               any(x["branch"] for x in readings),estimated)
    if not units or not lanes:
        return value,"partial"
    if kernel and direct:
        return value,"both" if all(x["gbps"] for x in readings) else "mixed"
    return value,"single"


def minimum(s):
    if s.get("source")!="DRM CRTC" or s.get("interlace"):
        return 0
    factor={"RGB":3,"444":3,"422":2,"420":1.5}.get(s.get("fmt"),0)
    return s.get("w",0)*s.get("h",0)*s.get("hz",0)*s.get("bpc",0)*factor/1e9


def decide(v,s):
    if not v:
        return "?","unstable"
    if v.get("branch"):
        return "?","branch"
    lower=minimum(s)
    limit=(v["gbps"] or 0)*(128/132 if v["units"] and v["units"]>=1000 else 0.8)
    need=limit>0 and lower>limit+0.01
    if v["dsc"] is not None:
        if not v["dsc"] and need and not v["estimated"]:
            return "?","conflict"
        return ("on" if v["dsc"] else "off"),"direct"
    if not limit:
        return "?","partial"
    if need and v["estimated"]:
        return "likely","estimate"
    return ("on","need") if need else ("?","ambiguous")


def sample(port,card,dbg,name,vendor,driver,caps,s,text,active,unchanged,nv_read=None):
    notes=[]
    a=b=None
    changed=False
    def attempt(fn):
        try:
            return fn()
        except (OSError,ValueError,AttributeError,ImportError) as exc:
            if str(exc) not in notes:
                notes.append(str(exc))
            return None
    if active!="disabled" and text(port/"status")=="connected" and (active=="enabled" or s.get("w")):
        node=attempt(lambda:aux_node(port,card,text))
        def read():
            driver_read=attempt(lambda:nv_link(nv_read())) if nv_read else attempt(lambda:kernel_link(dbg,name,vendor,s,text))
            bus_read=attempt(lambda:aux_link(node)) if node else None
            return driver_read,bus_read
        a,b=read()
        time.sleep(0.06)
        changed=(a,b)!=read() or not unchanged() or node!=attempt(lambda:aux_node(port,card,text))
        if not changed and a and a.get("fmt"):
            if s.get("fmt") and s["fmt"]!=a["fmt"]:
                s=dict(s)
                s.pop("fmt")
                s.pop("fmt_source",None)
                notes.append("Pixel format conflict")
            elif not s.get("fmt"):
                s=dict(s,fmt=a["fmt"],fmt_source="NV-CONTROL")
        if not a:
            notes.append("DP driver status unavailable")
        if not node:
            notes.append("No unique DRM AUX device")
    else:
        notes.append("No active DP output")
    v,check=reconcile(a,b,changed)
    dsc,reason=decide(v,s)
    return dict(dp=True,port=port.name,vendor=vendor,driver=driver,caps=caps,signal=s,live=v,
                dsc=dsc,reason=reason,notes=notes,kernel=a,direct=b,check=check,
                stamp=time.strftime("%H:%M:%S"))

"""LibreELEC / Linux HDMI DDC and mode readers. No shell, no bus writes."""
import os
import re
import struct
import time
from pathlib import Path
from . import frl, dp, nvctrl

DRM = Path("/sys/class/drm")
DEBUG = Path("/sys/kernel/debug/dri")
BUSES = Path("/sys/bus/i2c/devices")
VENDORS = {"0x1002":"AMD", "0x8086":"Intel", "0x10de":"NVIDIA"}


def text(path):
    try:
        with path.open("rb") as f:
            return f.read(524288).decode("utf-8", "replace").strip()
    except OSError:
        return ""


def edid(path):
    try:
        with (path / "edid").open("rb") as f:
            return f.read(32768)
    except OSError:
        return b""


def connectors():
    return [p for p in sorted(DRM.glob("card*-*"))
            if re.fullmatch(r"card\d+-(?:HDMI-[AB]|DP)-\d+", p.name)
            and text(p / "status") == "connected"]


def buses(port, card, vendor):
    # A DRM connector's own DDC link takes priority. Some NVIDIA drivers
    # expose GPU-owned adapters with no connector symlink.
    direct = (port / "ddc").resolve()
    if re.fullmatch(r"i2c-\d+", direct.name):
        return [direct.name]
    children = [p.name for p in port.glob("i2c-*") if re.fullmatch(r"i2c-\d+", p.name)]
    if len(children) == 1:
        return children
    if vendor != "NVIDIA":
        return []
    pci = (card / "device").resolve()
    return [p.name for p in sorted(BUSES.glob("i2c-*"))
            if re.fullmatch(r"i2c-\d+", p.name) and pci in p.resolve().parents
            and text(p / "name").lower().startswith("nvidia i2c adapter ")][:32]


def i2c_read(fd, addr, offset, n):
    # Linux i2c-dev I2C_RDWR: combined one-byte index then a repeated-start read.
    # Native struct alignment works for both 32 and 64-bit processes.
    import array
    import fcntl
    if not ((addr == 0x50 and n == 16 and offset in range(0,128,16)) or
            (addr == 0x54 and n == 1 and offset in (1,0x20,0x31,0x40))):
        raise ValueError("Register not permitted")
    reg = array.array("B", [offset])
    data = array.array("B", [0]*n)
    messages = array.array("B", struct.pack("@HHHPHHHP", addr,0,1,reg.buffer_info()[0],
                                         addr,1,n,data.buffer_info()[0]))
    packet = bytearray(struct.pack("@PI0P", messages.buffer_info()[0], 2))
    if fcntl.ioctl(fd, 0x0707, packet, True) != 2:
        raise OSError("Incomplete I2C read")
    return data.tobytes()


def ddc(bus, expected):
    if not re.fullmatch(r"i2c-\d+",bus):
        raise ValueError("Invalid DDC bus")
    fd = os.open("/dev/"+bus, os.O_RDONLY | getattr(os,"O_CLOEXEC",0))
    try:
        return frl.via_ddc(lambda a,o,n: i2c_read(fd,a,o,n),expected,"DDC / "+bus)
    finally:
        os.close(fd)


def direct_link(port, card, vendor, e, caps, notes):
    if not frl.valid_base(e) or caps.get("scdc") is False:
        notes.append("No valid base EDID or SCDC not advertised")
        return None
    paths = buses(port, card, vendor)
    if not paths:
        notes.append("No mapped HDMI DDC bus")
        return None
    if len(paths)>1 and sum(edid(p)[:128]==e[:128] for p in DRM.glob("card*-*")
                            if text(p/"status")=="connected") != 1:
        notes.append("Duplicate EDIDs, ambiguous bus")
        return None
    hits = []
    errors = []
    for bus in paths:
        try:
            hits.append(ddc(bus, e))
        except (OSError, ValueError, ImportError) as ex:
            errors.append(bus+" "+str(ex))
    if any("Link changed" in err or "No TMDS clock" in err or "Invalid SCDC status" in err for err in errors):
        # These failures occur only after a matching EDID. A second candidate
        # showing a different state cannot safely resolve this output.
        notes.append("DDC changed")
        notes.extend(errors[:4])
        return None
    if len(hits)==1:
        return hits[0]
    if len(paths)==1 and any("EDID mismatch" in err for err in errors):
        notes.append("DDC changed")
    notes.extend(errors[:4] if not hits else ["Multiple DDC matches"])
    return None


def drm_mode(card, port):
    # Read only connector -> active encoder -> current CRTC (no modesets,
    # no force-probe, no DRM master required). Only copy stable ABI prefixes.
    import ctypes as c
    cid = text(port/"connector_id")
    if not cid.isdecimal():
        return {}
    lib = c.CDLL("libdrm.so.2")
    fd = os.open("/dev/dri/"+card.name, os.O_RDONLY | getattr(os,"O_CLOEXEC",0))
    def obj(name, ident, size):
        getter=getattr(lib, "drmModeGet"+name)
        free=getattr(lib, "drmModeFree"+name.replace("Current",""))
        getter.argtypes=[c.c_int,c.c_uint32]
        getter.restype=c.c_void_p
        free.argtypes=[c.c_void_p]
        free.restype=None
        p=getter(fd,ident)
        if not p:
            raise OSError("No current DRM "+name)
        try:
            return c.string_at(p,size)
        finally:
            free(p)
    try:
        encoder=struct.unpack_from("=I",obj("ConnectorCurrent",int(cid),8),4)[0]
        if not encoder:
            return {}
        crtc=struct.unpack_from("=I",obj("Encoder",encoder,12),8)[0]
        if not crtc:
            return {}
        data=obj("Crtc",crtc,60)
        if not struct.unpack_from("=I",data,24)[0]:
            return {}
        clock,w,_,_,ht,_,h,_,_,vt,vs,refresh,flags=struct.unpack_from("=I10HII",data,28)
        if not w or not h or not ht or not vt:
            return {}
        hz=clock*1000.0/(ht*vt*max(1,vs)) if clock else refresh
        if flags&16:
            hz*=2
        if flags&32:
            hz/=2
        return {"w":w,"h":h,"hz":hz,"interlace":bool(flags&16),"source":"DRM CRTC",
                "clock":clock,"crtc":crtc}
    finally:
        os.close(fd)


def from_state(state, name, dbg):
    result={}
    sections = re.split(r"(?m)^(?=(?:plane|crtc|connector)\[\d+\]:)",state)
    block = next((s for s in sections if re.match(r"connector\[\d+\]:\s*"+re.escape(name)+r"\s*$",s,re.M)),"")
    def field(key):
        m=re.search(r"(?m)^\s*"+key+r"=([^\n]+)",block)
        return m[1].strip() if m else ""
    crtc=field("crtc")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+",crtc):
        return result
    bpc=field("output_bpc")
    origin="DRM output_bpc"
    if not bpc or bpc=="0":
        cur=text(dbg/crtc/"amdgpu_current_bpc")
        bpc=(re.findall(r"Current:\s*(\d+)",cur) or [""])[0]
        origin="amdgpu_current_bpc"
    if bpc in ("6","8","10","12","16"):
        result["bpc"]=int(bpc)
        result["bpc_source"]=origin
    fmt=field("output_format").upper().replace(":","").replace(" ","")
    if fmt in ("RGB","YCBCR444","YCBCR420","YCBCR422"):
        result["fmt"]=fmt.replace("YCBCR","")
        result["fmt_source"]="DRM output_format"
    pipe=next((s for s in sections if re.match(r"crtc\[\d+\]:\s*"+re.escape(crtc)+r"\s*$",s,re.M)),"")
    if re.search(r"(?m)^\s*active=0\s*$",pipe):
        return {}
    if pipe:
        result["crtc"]=int(re.match(r"crtc\[(\d+)\]",pipe)[1])
    m=re.search(r'mode:\s*"[^"]*":?\s+(\d+)\s+\d+\s+(\d+)\s+\d+\s+\d+\s+\d+\s+(\d+)',pipe)
    if m:
        result.update(hz=int(m[1]),w=int(m[2]),h=int(m[3]),source="DRM state")
    return result


def signal(card,port,name,dbg):
    s=from_state(text(dbg/"state"),name,dbg)
    try:
        current=drm_mode(card,port)
        # Do not join an old debugfs color depth with a new scanout mode.
        if any(k in s and k in current and s[k]!=current[k] for k in ("crtc","w","h")) or (
                s.get("hz") and current.get("hz") and abs(s["hz"]-current["hz"])>0.51):
            s={}
        s.update(current)
    except (ImportError, OSError, AttributeError, ValueError, OverflowError, struct.error):
        pass
    # A connector-specific HDMI AVI InfoFrame can also establish pixel encoding.
    if name.startswith("HDMI-") and "fmt" not in s:
        try:
            with (dbg/name/"infoframes"/"avi").open("rb") as f:
                avi=f.read(64)
            if len(avi)>=17 and avi[0]==0x82 and avi[2]==13 and not sum(avi[:17])%256:
                fmt={0:"RGB",1:"422",2:"444",3:"420"}.get(avi[4]>>5)
                if fmt:
                    s["fmt"]=fmt
                    s["fmt_source"]="HDMI AVI InfoFrame"
        except OSError:
            pass
    if s.get("crtc"):
        data=dp.intel_pipe(text(dbg/"i915_display_info"),s["crtc"])
        depth=re.search(r"pipe src=.*?\bbpp=(\d+)",data)
        if depth and int(depth[1]) in (18,24,30,36,48):
            s["pipe_bpc"]=int(depth[1])//3
            s["pipe_source"]="i915_display_info"
    return s


def nvidia_read(e):
    if not frl.valid_base(e) or sum(edid(p)==e for p in connectors())!=1:
        raise ValueError("NV-CONTROL no unique EDID")
    return nvctrl.read(e)


def sample(port):
    cardname,name=port.name.split("-",1)
    card=DRM/cardname
    driver=(card/"device"/"driver").resolve().name
    vendor=VENDORS.get(text(card/"device"/"vendor").lower(),driver)
    dbg=DEBUG/cardname[4:]
    e=edid(port)
    caps=frl.capabilities(e)
    notes=[]
    active=text(port/"enabled")
    s=signal(card,port,name,dbg) if active!="disabled" and text(port/"status")=="connected" else {}
    nv_read=(lambda:nvidia_read(e)) if vendor=="NVIDIA" else None
    if name.startswith("DP-"):
        def unchanged():
            return (text(port/"status")=="connected" and active==text(port/"enabled")
                    and edid(port)==e and s==signal(card,port,name,dbg))
        return dp.sample(port,card,dbg,name,vendor,driver,caps,s,text,
                         active,unchanged,nv_read)
    def driver_hdmi():
        if nv_read:
            try:
                return nv_read()
            except (OSError,ValueError,ImportError,AttributeError) as exc:
                if str(exc) not in notes:
                    notes.append(str(exc))
        return None
    nv=None
    kernel=direct=None
    changed=False
    if active!="disabled" and text(port/"status")=="connected" and (active=="enabled" or s.get("w")):
        nv=driver_hdmi()
        path=dbg/name/"scdc_status"
        initial=text(path)
        if initial:
            try:
                kernel=frl.kernel_status(initial)
            except ValueError as exc:
                notes.append(str(exc))
                if str(exc)=="No TMDS clock":
                    changed=True
        else:
            notes.append("scdc_status unavailable")
        # Serialize access on the same physical DDC wires. Always sample both
        # paths, then verify the kernel result and the display are unchanged.
        direct=direct_link(port,card,vendor,e,caps,notes)
        if kernel:
            try:
                changed=kernel!=frl.kernel_status(text(path))
            except ValueError:
                changed=True
        changed=changed or "DDC changed" in notes or nv!=driver_hdmi()
        if (text(port/"status")!="connected" or active!=text(port/"enabled") or
                edid(port)!=e or s!=signal(card,port,name,dbg)):
            changed=True
            notes.append("Display changed, refresh")
    else:
        notes.append("Output disconnected or disabled")
    live,check=frl.reconcile(kernel,direct,changed)
    if nv and not changed:
        if nv["kind"]=="DP" or (live and nv["kind"]!=("FRL" if live["rate"] else "TMDS")):
            live,check=None,"conflict"
            notes.append("NV-CONTROL signal conflict")
        elif check=="missing":
            check="nv_only"
        if check not in ("conflict","unlocked") and nv.get("fmt"):
            if s.get("fmt") and s["fmt"]!=nv["fmt"]:
                s.pop("fmt")
                s.pop("fmt_source",None)
                notes.append("Pixel format conflict")
            elif not s.get("fmt"):
                s.update(fmt=nv["fmt"],fmt_source="NV-CONTROL")
    speed=frl.tmds_gbps(s)
    if live and live["rate"]==0 and (speed>18.05 or (live.get("ratio")==10 and speed>10.23)
                                    or (live.get("ratio")==40 and 0<speed<10.17)):
        live,check=None,"conflict"
        notes.append("TMDS timing conflict")
    inputs=s if not s.get("interlace") and s.get("source")=="DRM CRTC" else {}
    dsc,reason=frl.decide(live,caps,inputs)
    return dict(port=port.name,vendor=vendor,driver=driver,caps=caps,signal=s,live=live,
                dsc=dsc,reason=reason,notes=notes,kernel=kernel,direct=direct,
                nv=nv,check=check,stamp=time.strftime("%H:%M:%S"))


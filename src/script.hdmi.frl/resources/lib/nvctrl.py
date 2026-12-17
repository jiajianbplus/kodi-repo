# SPDX-License-Identifier: MIT
"""Optional local X11 NV-CONTROL reader. All attributes queried read-only.
See NVIDIA nvidia-settings src/libXNVCtrl/NVCtrl.h and gtk+-2.x/ctkdisplaydevice.c.
"""
import os
import re
import struct

GPU, DISPLAY = 1, 8
EDID, TARGETS = 0, 14
LANES, SIGNAL, OLD_RATE, FORMAT, RATE = 216, 217, 291, 414, 443


def identify(binary, integer, expected):
    raw=binary(GPU,0,TARGETS)
    if not raw or len(raw)<4:
        raise ValueError("NV-CONTROL no targets")
    n=struct.unpack_from("=I",raw)[0]
    if not 1<=n<=256 or len(raw)!=4+4*n:
        raise ValueError("NV-CONTROL bad target list")
    # randr names and DRM DP-n numbers need not match. Require a unique EDID.
    ids=struct.unpack_from("=%dI"%n,raw,4)
    hits=[i for i in ids if i<65536 and binary(DISPLAY,i,EDID)==expected]
    if len(hits)!=1:
        raise ValueError("NV-CONTROL EDID mismatch or ambiguous")
    target=hits[0]
    sig=integer(target,SIGNAL)
    kind={1:"TMDS",2:"DP",3:"FRL"}.get(sig)
    if not kind:
        raise ValueError("NV-CONTROL signal unavailable")
    result=dict(kind=kind,target=target,fmt={0:"RGB",1:"422",2:"444",3:"420"}.get(integer(target,FORMAT)))
    if kind=="DP":
        lanes=integer(target,LANES)
        modern=integer(target,RATE)
        # A disabled link (0) is not a reason to consult a stale legacy attribute.
        legacy=integer(target,OLD_RATE) if modern is None else None
        result.update(lane_code=lanes,lanes={0:1,1:2,3:4}.get(lanes),rate=modern,legacy=legacy)
    return result


def read(expected):
    name=os.environ.get("DISPLAY","")
    if not re.fullmatch(r"(?:unix)?:\d+(?:\.\d+)?",name):
        raise ValueError("No local X11")
    if not expected or len(expected)<128:
        raise ValueError("NV-CONTROL no unique EDID")
    import ctypes as c
    try:
        x=c.CDLL("libX11.so.6")
        nv=c.CDLL("libXNVCtrl.so.0")
    except OSError:
        raise ValueError("NV-CONTROL libraries unavailable")
    P,I,U=c.c_void_p,c.c_int,c.c_uint
    def func(lib,symbol,args,restype=I):
        fn=getattr(lib,symbol)
        fn.argtypes=args
        fn.restype=restype
        return fn
    op=func(x,"XOpenDisplay",[c.c_char_p],P)
    close=func(x,"XCloseDisplay",[P])
    free=func(x,"XFree",[P])
    ext=func(nv,"XNVCTRLQueryExtension",[P,c.POINTER(I),c.POINTER(I)])
    data=func(nv,"XNVCTRLQueryTargetBinaryData",[P,I,I,U,U,c.POINTER(P),c.POINTER(I)])
    attr=func(nv,"XNVCTRLQueryTargetAttribute",[P,I,I,U,U,c.POINTER(I)])
    d=op(name.encode("ascii"))
    if not d:
        raise ValueError("No local X11")
    try:
        ev,err=I(),I()
        if not ext(d,c.byref(ev),c.byref(err)):
            raise ValueError("NV-CONTROL extension unavailable")
        def binary(kind,index,key):
            ptr,n=P(),I()
            ok=data(d,kind,index,0,key,c.byref(ptr),c.byref(n))
            if not ptr.value:
                return None
            try:
                if ok and 0<n.value<=32768:
                    return c.string_at(ptr,n.value)
                return None
            finally:
                free(ptr)
        def integer(index,key):
            v=I()
            return v.value if attr(d,DISPLAY,index,0,key,c.byref(v)) else None
        return identify(binary,integer,expected)
    finally:
        close(d)


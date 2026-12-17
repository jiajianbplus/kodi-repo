# SPDX-License-Identifier: MIT
import sys
import os
import platform
import xbmc
import xbmcgui
import xbmcaddon
import xbmcvfs

BASE = xbmcvfs.translatePath(xbmcaddon.Addon().getAddonInfo("path"))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
from resources.lib import linux, frl

CN = xbmc.getLanguage(xbmc.ISO_639_1).lower().startswith("zh")
VERSION=xbmcaddon.Addon().getAddonInfo("version")


def tr(cn, en):
    return cn if CN else en


NO = tr("不可用", "Unavailable")
CHECK = {
    "disabled":tr("显卡报告输出已停用","Output disabled by driver"),
    "partial": tr("部分参数可读，详见原始值","Partial link data, see details"),
    "invalid": tr("读数不一致，档位未确认","Inconsistent data, rate unconfirmed"),
    "mixed": tr("两路数据互补，部分参数仅一路可读","Combined readings, partial overlap"),
    "nv_only":tr("仅 NVIDIA 报告传输模式","Mode from NVIDIA only"),
    "both": tr("两路一致", "Both readings agree"),
    "single": tr("仅一路可读", "One source available"),
    "conflict": tr("两路冲突，请刷新", "Readings disagree. Refresh."),
    "missing": tr("缺少实时读数", "No live reading"),
    "changed": tr("链路变化，请刷新", "Link changed. Refresh."),
    "unlocked": tr("通道未锁定", "Lanes not locked")
}
WHY = {
    "partial":tr("链路参数不完整。","Incomplete link data."),
    "estimate":tr("按推断的链路速率，无压缩画面超出带宽。","Uncompressed video exceeds the estimated bandwidth."),
    "direct":tr("显卡驱动或 DPCD 报告的 DSC 状态。","DSC state reported by the driver or DPCD."),
    "branch":tr("未确认直连，无法判断屏幕 DSC 状态。","Direct sink not confirmed. DSC is unknown."),
    "over": tr("当前档位高于设备声明的 DSC 上限。", "The link exceeds the sink's declared DSC limit."),
    "absent": tr("设备未声明 DSC 支持。", "The sink does not advertise DSC."),
    "need": tr("无压缩信号超过链路有效带宽。", "Uncompressed pixels exceed the available bandwidth."),
    "tmds": tr("TMDS 不使用 DSC，无法仅凭 TMDS 区分设备标称 2.0 和 2.1。", "TMDS does not use DSC. TMDS alone cannot identify HDMI 2.0 vs 2.1."),
    "failed": tr("接收端报告 DSC 解码错误。", "The sink reports a DSC decoding error."),
    "conflict": tr("时序、链路和 EDID 数据不一致。", "Timing, EDID or link information conflicts."),
    "unstable": tr("缺少稳定读数，暂停判断。", "Waiting for a stable reading."),
    "ambiguous": tr("现有数据不足以确认压缩状态。", "Not enough information to determine compression.")
}
DSC = {"?":tr("无法确定","Unknown"),"on":tr("已启用","On"),"off":tr("未启用","Off"),"likely":tr("很可能已启用","Likely on")}


def dp_label(v):
    if not v:
        return tr("未确认","Unknown")
    if not v["tier"]:
        return tr("速率未确认","Rate unknown")+(tr("  ·  %d 条通道","  ·  %d lanes")%v["lanes"] if v["lanes"] else "")
    return v["tier"]+(" × %d"%v["lanes"] if v["lanes"] else tr("  ·  通道数未知","  ·  lanes unknown"))


def hint(v):
    return tr("推断 ","Est. ") if v and v.get("estimated") else ""


def live_line(v):
    if v is None:
        return NO
    if v.get("disabled"):
        return CHECK["disabled"]
    if "tier" in v:
        state="" if v["dsc"] is None else "     DSC "+DSC["on" if v["dsc"] else "off"]
        speed="    %g Gbps"%v["gbps"] if v["gbps"] else ""
        return hint(v)+dp_label(v)+speed+state
    locks = "%s/%s" % (v["locked"],v["lanes"])
    return "%s     %s %s%s" % (frl.tag(v["rate"]), locks, tr("已锁定","locked"),
                                 "    DSC FAIL" if v["failed"] else ("    1/%s"%v["ratio"] if v.get("ratio") else ""))


def conclusion(r):
    v=r["live"]
    if r["check"]=="disabled":
        return tr("DP 输出已停用","DP output disabled")
    if r["check"]=="nv_only":
        return "HDMI  ·  "+r["nv"]["kind"]+tr("（驱动）"," (driver)")
    if not v:
        return ("DP" if r.get("dp") else "HDMI")+tr(" 模式未确认"," mode unconfirmed")
    if r.get("dp"):
        return ("DP  ·  " if v["tier"] else "DP ")+hint(v)+dp_label(v)
    if v["rate"]>0:
        return "HDMI 2.1+  ·  FRL%d"%v["rate"]
    if v.get("ratio")==40:
        return tr("HDMI 2.0 级高速 TMDS","HDMI 2.0-class TMDS")
    return tr("HDMI  ·  TMDS（2.0 / 2.1 无法区分）","HDMI  ·  TMDS (2.0 / 2.1 unknown)")


def dsc_label(r):
    prefix=tr("DSC 读取 ","DSC reported ") if r["reason"]=="direct" else tr("DSC 推断 ","DSC estimate ")
    state=tr("需要压缩","Compression needed") if r["reason"]=="need" else DSC[r["dsc"]]
    return prefix+state


def summary(r):
    v=r["live"]
    line=conclusion(r)
    if v and r.get("dp"):
        if v["gbps"]:
            line+="  ·  "+hint(v)+"%g Gbps"%v["gbps"]
    elif v and v["rate"]:
        line+=" / "+frl.tag(v["rate"]).split("/")[-1].strip()+"  ·  %d Gbps"%v["gbps"]
    elif v and frl.tmds_gbps(r["signal"]):
        line+="  ·  "+tr("估算 ","Est. ")+("%0.2f"%frl.tmds_gbps(r["signal"])).rstrip("0").rstrip(".")+" Gbps"
    if r["reason"]=="conflict" or r["check"] in ("conflict","invalid"):
        line=tr("读数不一致，待复查  |  ","Readings disagree  |  ")+line
    elif r["reason"]=="failed":
        line=tr("压缩解码异常  |  ","Decode error  |  ")+line
    return line+tr("  |  画面压缩（DSC）","  |  Compression (DSC) ")+compression(r)


def lines(r):
    t,c,v = r["signal"],r["caps"],r["live"]
    mode = NO
    if t.get("w") and t.get("h") and not t.get("hz"):
        mode = "%s × %s"%(t["w"],t["h"])
    elif t.get("w") and t.get("h"):
        mode = "%s × %s%s   %s Hz" % (t["w"], t["h"], "i" if t.get("interlace") else "",
                                     ("%.3f"%t["hz"]).rstrip("0").rstrip("."))
    color=t.get("fmt","")
    if color in ("444","420","422"):
        color="YCbCr "+":".join(color)
    color=(color+(tr("  输出 %s bit","  Out %s bit")%t["bpc"] if "bpc" in t else "")).strip() or NO
    if "bpc" not in t and "pipe_bpc" in t:
        color=("" if color==NO else color+"   ")+tr("管线 ","Pipe ")+str(t["pipe_bpc"])+" bit"
    verdict=CHECK[r["check"]]
    if r["check"]=="single":
        if r["direct"]:
            verdict=tr("仅 AUX 可读","AUX only") if r.get("dp") else tr("DDC 已读，内核未提供","DDC only, kernel unavailable")
        else:
            verdict=tr("仅驱动可读","Driver only") if r.get("dp") else tr("仅内核可读","Kernel only")
    if r.get("dp"):
        lanes=v.get("lanes") if v else None
        units=v.get("units") if v else None
        lane_text=(hint(v)+"%g Gbps"%(units/100) if units else "?")+" × "+(str(lanes) if lanes else "?")
        speed=hint(v)+"%g Gbps"%v["gbps"] if v and v["gbps"] else tr("总速率未确认","Total rate unknown")
        if v and v.get("estimated"):
            verdict+=tr("  ·  NVIDIA 旧速率码推断","  ·  Legacy NVIDIA rate estimate")
        if r["check"]=="partial":
            verdict=tr("只读到了部分连接信息","Partial link data")
        raw=r["direct"] or r["kernel"]
        return {
            301:r["vendor"]+"   /   "+r["driver"]+"     ·     "+r["port"],
            302:c.get("name") or "DisplayPort",303:dp_label(v),
            304:speed,305:verdict,306:mode,307:color,
            308:lane_text if v else NO,309:hint(v)+v["coding"] if v and v["coding"] else NO,
            310:live_line(r["kernel"]),311:live_line(r["direct"]),
            312:dsc_label(r)+"   ·   "+WHY[r["reason"]],
            313:raw["raw"].split("  108h=")[0] if raw else NO,
            314:r["stamp"],323:tr("单通道 × 数量","Lane rate × lanes"),324:tr("链路编码","Link encoding"),
            325:tr("驱动 DP","Driver DP"),326:"AUX / DPCD"
        }
    vrr = ("    VRR ≤ %s Hz"%c["vrr"]) if c.get("vrr") else ""
    mx=frl.tag(c["max"]) if c.get("max") else (tr("未声明 FRL","No FRL declared") if c.get("max")==0 else "")
    if c.get("tmds") and not c.get("max"):
        mx="TMDS %d MHz"%c["tmds"]
    mx=mx or NO
    dmax = (frl.tag(c["dmax"]) if c.get("dmax") else NO) if c.get("dsc") is not False else tr("未声明支持","Not advertised")
    head = frl.tag(v["rate"]) if v else tr("未确认","Unknown")
    speed = ("%s Gbps"%v["gbps"]) if v and v["gbps"] else ""
    if r["check"]=="nv_only":
        head=r["nv"]["kind"]
        speed=tr("档位未确认","Rate unknown") if head=="FRL" else tr("驱动报告","Driver reported")
    if v and v["rate"]==0:
        estimate=frl.tmds_gbps(t)
        speed=tr("估算 ","Est. ")+("%.2f Gbps"%estimate) if estimate else tr("3/3 数据通道已锁定","3/3 data lanes locked")
    return {
        323:tr("设备声明上限","EDID limit"),324:tr("DSC 上限","DSC limit"),
        325:tr("内核 HDMI","Kernel HDMI"),326:"DDC / SCDC",
        301: r["vendor"]+"   /   "+r["driver"]+"     ·     "+r["port"],
        302: c.get("name") or "HDMI", 303: head, 304: speed,
        305: verdict, 306: mode, 307: color, 308: mx+vrr, 309: dmax,
        310: live_line(r["kernel"]), 311: live_line(r["direct"]),
        312: dsc_label(r)+"     ·     "+WHY[r["reason"]],
        313: (r["direct"]["source"]+"      "+r["direct"]["raw"]) if r["direct"] else tr("DDC 原始值不可用","DDC data unavailable"),
        314: r["stamp"]
    }


def picture(s):
    w,h=s.get("w"),s.get("h")
    if not w or not h:
        return tr("分辨率未知","Resolution unknown")
    exact="%s × %s"%(w,h)
    size=exact+"i" if s.get("interlace") else {
        (3840,2160):"4K",(7680,4320):"8K",(1920,1080):"1080p",(2560,1440):"1440p"
    }.get((w,h),exact)
    hz=("%.3f"%s["hz"]).rstrip("0").rstrip(".")+" Hz" if s.get("hz") else tr("刷新率未知","Hz unknown")
    return size+"  "+hz


def colors(s):
    fmt=s.get("fmt")
    if fmt in ("444","422","420"):
        fmt="YCbCr "+":".join(fmt)
    depth=tr("%d 位","%d bit")%s["bpc"] if s.get("bpc") else tr("位深未知","Depth unknown")
    return (fmt or tr("颜色格式未知","Format unknown"))+"  ·  "+depth


def compression(r):
    why=r["reason"]
    if why=="conflict" or r["check"] in ("conflict","changed","invalid","unlocked"):
        return tr("待复查","Recheck")
    if why=="failed":
        return tr("解码异常","Decode error")
    if why=="direct":
        return DSC[r["dsc"]]+tr("（直接读取）"," (reported)")
    if why=="tmds":
        return tr("未启用（TMDS 模式）","Off (TMDS)")
    if why=="estimate":
        return tr("很可能已启用（推算）","Likely on (estimate)")
    if why=="need":
        return tr("需要压缩（按带宽推算）","Required by bandwidth")
    if r["dsc"]=="off":
        return tr("推测未启用","Likely off")
    return tr("暂时无法判断","Unknown")


def advice(r):
    v,s,why=r["live"],r["signal"],r["reason"]
    if r["check"] in ("changed","unlocked"):
        return tr("连接还没稳定，请等画面稳定后刷新。","Wait until the picture is stable, then refresh.")
    if why=="conflict" or r["check"] in ("conflict","invalid"):
        return tr("连接读数与画面或设备信息不一致。请等画面稳定后刷新。","The readings disagree. Wait for the picture to settle, then refresh.")
    if why=="failed":
        return tr("显示器报告画面解压失败。请刷新，若仍有提示可先降低刷新率。","Display reports a decoding failure. Refresh or try a lower refresh rate.")
    if r["check"]=="disabled":
        return tr("显卡报告此接口已停用。请选择正在输出画面的接口，或等画面稳定后刷新。","The driver reports this output is disabled. Choose an active output or refresh.")
    if r["check"]=="nv_only":
        return tr("显卡只报告了传输模式，无法确认连接速率。","The driver reports the mode only. Link speed is unknown.")
    if not v:
        if "No active DP output" in r["notes"] or "Output disconnected or disabled" in r["notes"]:
            return tr("未确认这个接口正在输出画面。请选择正在使用的接口。","Check that this output is active or choose another output.")
        return tr("没读到实时数据。请确认屏幕已开机、已切到电脑输入源，再刷新。","No live link data. Check the display is on and using this input, then refresh.")
    if not r.get("dp") and v["rate"]==0:
        if s.get("w")==3840 and s.get("h")==2160 and abs(s.get("hz",0)-60)<0.2:
            return tr("4K 60 Hz 常用 TMDS。提高刷新率后，同一接口也可能自动切到 FRL。","TMDS is common at 4K 60 Hz. Higher refresh rates may use FRL on the same port.")
        return tr("同一 HDMI 接口可自动切换传输模式。仅凭 TMDS 无法判断接口版本。","HDMI can switch modes. TMDS alone cannot identify the HDMI version.")
    if not v.get("gbps"):
        return tr("只读到了部分连接信息，无法计算总速率。可在详情查看具体原因。","Only partial link data is available. See Details for the missing values.")
    if why=="direct":
        return tr("画面压缩状态由驱动或显示器直接提供。","The driver or display reported the compression setting.")
    if why=="estimate":
        return tr("按估算的连接速率，这个画面需要压缩。显卡没有直接报告压缩状态。","The estimated rate suggests compression is needed. No direct DSC reading.")
    if v.get("estimated"):
        return tr("连接速率根据显卡返回的代码推算，详情里可看原始值。","Speed is estimated from a driver code. See Details for the original value.")
    if why=="over":
        n,rate=frl.RATES[r["caps"]["dmax"]]
        return tr("本次连接为 %d Gbps，显示器开启压缩时最高支持 %d Gbps，因此推测未压缩。","The link is %d Gbps. The display's DSC limit is %d Gbps. Compression is unlikely.")%(v["gbps"],n*rate)
    if why=="absent":
        return tr("显示器未声明支持画面压缩，因此推测这次没有使用压缩。","The display does not advertise DSC. Compression is unlikely.")
    if why=="need":
        return tr("按当前画面规格，不压缩就会超过连接带宽。压缩状态由此推算。","Uncompressed video would exceed the available bandwidth.")
    if why=="branch":
        return WHY["branch"]
    return tr("连接速率表示传输能力。仅凭这个数值无法判断画面有没有压缩。","Speed alone cannot tell you whether compression is active.")


def home(r):
    # Keep technical readings intact in lines() for the report.
    m=lines(r)
    v,s=r["live"],r["signal"]
    m.update({300:conclusion(r),303:picture(s),304:"",306:colors(s),
              307:tr("暂未读到总速率","Rate unknown"),308:tr("暂未读到","Unknown"),
              309:compression(r),312:advice(r),313:tr("原始数据请看详情","Raw data in Details"),
              321:tr("颜色与位深","Color / depth"),322:tr("当前连接速率","Link speed"),
              323:tr("传输通道","Data lanes"),324:tr("画面压缩 (DSC)","Compression")})
    if s.get("w") and s.get("h"):
        m[304]="%s × %s%s"%(s["w"],s["h"],"i" if s.get("interlace") else "")
        if m[303].startswith(m[304]):
            m[303],m[304]=m[304],m[303][len(m[304]):].strip()
    if r["reason"] in ("conflict","failed"):
        m[305]=tr("需要复查，请等画面稳定后刷新","Recheck after the picture settles")
    elif r["check"]=="single":
        m[305]=tr("已读到一路，另一路未提供数据","One reading available. Other source unavailable.")
    if v:
        if r.get("dp"):
            if v["lanes"]:
                m[308]=tr("%d 条通道在用","%d lanes in use")%v["lanes"]
            if v["gbps"]:
                m[307]=hint(v)+"%g Gbps"%v["gbps"]
        else:
            m[308]=tr("%d 条通道均已锁定","%d lanes locked")%v["lanes"]
            if v["rate"]:
                m[307]=("%s Gbps  ·  "%v["gbps"])+frl.tag(v["rate"]).split("/")[-1].strip()
            else:
                speed=frl.tmds_gbps(s)
                m[307]=tr("估算 ","Est. ")+("%.2f"%speed).rstrip("0").rstrip(".")+" Gbps" if speed else tr("无法估算","Cannot estimate")
    if r["check"]=="missing" and s.get("w"):
        m[305]=tr("仅有系统画面信息，未读到实时连接数据","System mode only. No live link data.")
    if r["check"]=="changed":
        m[303],m[304],m[306]=tr("请刷新","Refresh"),"",tr("信号变化","Changed")
    if r["check"]=="disabled":
        m[303],m[304],m[306]=tr("已停用","Disabled"),"",NO
    for key,source in ((310,r["kernel"]),(311,r["direct"])):
        if r["check"]=="changed":
            m[key]=tr("读数已变化，请刷新","Reading changed. Refresh.")
        elif not source:
            m[key]=tr("未提供数据","No data")
        elif source.get("disabled"):
            m[key]=CHECK["disabled"]
        elif r.get("dp"):
            m[key]=hint(source)+dp_label(source)
        elif source["stable"]:
            m[key]=frl.tag(source["rate"]) + tr("   ·   %d 条通道已锁定","   ·   %d lanes locked")%source["lanes"]
    return m


def report(r):
    m=lines(r)
    dp=r.get("dp")
    labels=(tr("驱动 DP","DP driver"),"AUX / DPCD",tr("单通道 × 数量","Lanes"),tr("编码","Coding")) if dp else ("DRM / scdc_status","DDC / SCDC",tr("设备上限 EDID","EDID limit"),tr("压缩模式上限 EDID","EDID DSC"))
    picture_line=tr("当前画面  ","Picture  ")+picture(r["signal"])+"  ·  "+colors(r["signal"])
    if not r["live"] and r["check"]!="nv_only":
        picture_line=tr("系统报告的画面  ","System mode  ")+picture(r["signal"])+"  ·  "+colors(r["signal"])
    if r["check"]=="changed":
        picture_line=tr("画面正在切换，详情保留切换前的读数。","Signal changed. Details show the earlier sample.")
    if r["check"]=="disabled":
        picture_line=CHECK["disabled"]
    rows=[tr("结论  ","Result  ")+summary(r),
          picture_line,advice(r),"",tr("【技术详情】","Technical details"),
          m[301]+"     "+m[302], m[306]+"    "+m[307]+"    "+r["signal"].get("source",""),
          m[305],labels[0]+"    "+m[310],labels[1]+"    "+m[311],
          labels[2]+"    "+m[308],labels[3]+"    "+m[309],m[312]]
    s=r["signal"]
    if s.get("fmt_source"):
        rows.append(tr("颜色格式来源    ","Color source    ")+s["fmt_source"])
    if s.get("bpc_source"):
        rows.append(tr("输出位深来源    ","Output depth source    ")+s["bpc_source"])
    if s.get("pipe_bpc"):
        rows.append(tr("显示管线    ","Display pipe    ")+str(s["pipe_bpc"])+" bit  ·  "+s.get("pipe_source",""))
    minimum=linux.dp.minimum(s)
    if minimum:
        rows.append(tr("未压缩画面至少需要 %.2f Gbps（仅有效像素）","Uncompressed pixels need at least %.2f Gbps (active video only)")%minimum)
    if not dp:
        rows.append(m[313])
        if r.get("nv"):
            rows.append("NVIDIA NV-CONTROL    "+r["nv"]["kind"])
        if r["check"]=="nv_only":
            rows.append(tr("仅确认传输模式，未读到 SCDC 档位与通道锁定状态。","Mode only. SCDC link rate and locks unavailable."))
        c=r["caps"]
        if c.get("max"):
            rows.append(tr("设备声明支持 HDMI 2.1 FRL。","Sink advertises HDMI 2.1 FRL."))
        elif c.get("max")==0:
            rows.append(tr("设备未声明支持 FRL。","Sink does not advertise FRL."))
        if c.get("tmds"):
            rows.append(tr("设备声明的 TMDS 上限    ","Declared maximum TMDS    ")+"%d MHz"%c["tmds"])
        rows.append(tr("EDID 是设备能力。内核与 DDC 可能读取同一组寄存器。","EDID describes capabilities. Both paths may share the same registers."))
    else:
        for x in (r["kernel"],r["direct"]):
            if x:
                rows.append(x["source"]+"    "+x["raw"])
                if x.get("estimated"):
                    rows.append(tr("仅旧版 NVIDIA 属性 291 按每单位 0.27 Gbps 推算。AUX 速率码单独解析。","Legacy NVIDIA attribute 291 was estimated in 0.27 Gbps steps. AUX uses separate codes."))
        if r["live"] and r["live"]["lanes"]:
            rows.append(tr("当前通道数    ","Reported lanes    ")+str(r["live"]["lanes"]))
        if r["reason"]=="direct":
            sources=[x["source"] for x in (r["kernel"],r["direct"]) if x and x["dsc"] is not None]
            rows.append(tr("DSC 状态来源    ","DSC source    ")+" + ".join(sources))
        rows.append(tr("速率为总线速率。无法由速率判断设备标称的 DP 版本。","Gross link rate does not identify the DP specification version."))
    if r["signal"].get("pipe_bpc") and not r["signal"].get("bpc"):
        rows.append(tr("管线位深来自显示引擎，输出位深还未确认。","Display pipe depth does not verify the output bit depth."))
    rows+=["", "HDMI + DP Link "+VERSION+"    "+m[314],
           "Kodi "+xbmc.getInfoLabel("System.BuildVersion").split(" Git:")[0]+"    Linux "+platform.release()]
    for note in r["notes"]:
        rows.append({"scdc_status unavailable":tr("内核未提供 scdc_status，DDC 可单独读取。","Kernel scdc_status unavailable. DDC can still work."),
                     "No local X11":tr("当前会话没有本地 X11，跳过 NV-CONTROL。","No local X11. NV-CONTROL skipped."),
                     "NV-CONTROL libraries unavailable":tr("系统未提供 NV-CONTROL 库。","NV-CONTROL libraries unavailable."),
                     "NV-CONTROL extension unavailable":tr("X11 未提供 NV-CONTROL 扩展。","NV-CONTROL extension unavailable."),
                     "NV-CONTROL EDID mismatch or ambiguous":tr("NVIDIA 输出与 EDID 无法唯一对应。","NV-CONTROL EDID match ambiguous."),
                     "NV-CONTROL no unique EDID":tr("无法唯一匹配 EDID，跳过 NV-CONTROL。","No unique EDID for NV-CONTROL."),
                     "NV-CONTROL signal conflict":tr("NVIDIA 报告的信号类型与接口或总线读数不符。","NVIDIA signal conflicts with port or bus."),
                     "Pixel format conflict":tr("颜色格式读数不一致，已暂停带宽推断。","Color format mismatch. Bandwidth inference skipped."),
                     "DPCD rate and lanes unavailable":tr("无法读取 AUX 的当前速率和通道数。","AUX rate and lane count unavailable."),
                     "No unique DRM AUX device":tr("未找到唯一对应的 AUX 设备。","No matching AUX device."),
                     "DP driver status unavailable":tr("驱动未提供 DP 链路参数。","Driver DP status unavailable.")}.get(note,note))
    return "\n".join(rows)


def choose(ports):
    if not ports:
        xbmcgui.Dialog().ok("HDMI + DP Link", tr("没有发现已连接的 DRM HDMI / DP 接口。请检查直连和显示驱动。","No connected DRM HDMI / DP port. Check the direct connection and display driver."))
        return None
    if len(ports)==1:
        return ports[0]
    labels=[p.name+"    "+frl.capabilities(linux.edid(p)).get("name","") for p in ports]
    i=xbmcgui.Dialog().select(tr("选择 HDMI 或 DP 输出","Choose HDMI or DP output"),labels)
    return ports[i] if i>=0 else None


class Screen(xbmcgui.WindowXMLDialog):
    busy=False
    data=None
    port=None

    def onInit(self):
        labels={
            201:tr("刷新","Refresh"),202:tr("选择接口","Output"),203:tr("详情","Details"),204:tr("关闭","Close"),
            327:tr("两路读数对照","Cross-check")}
        for idx,val in labels.items():
            self.getControl(idx).setLabel(val)
        self.setFocusId(201)
        self.refresh()

    def refresh(self):
        if self.busy:
            return
        self.busy=True
        self.data=None
        try:
            for idx in list(range(300,315))+list(range(321,327)):
                self.getControl(idx).setLabel("")
            self.getControl(303).setLabel(tr("正在读取…","Reading…"))
            result=linux.sample(self.port)
            for i,msg in home(result).items():
                self.getControl(i).setLabel(msg)
            self.data=result
        except Exception as exc:
            self.getControl(300).setLabel("HDMI + DP Link")
            self.getControl(303).setLabel(tr("请刷新","Refresh"))
            self.getControl(312).setLabel(tr("本次读取失败，请确认接口并刷新。","Read failed. Check the selected output and refresh."))
            xbmcgui.Dialog().ok("HDMI + DP Link", str(exc))
        finally:
            self.busy=False

    def onClick(self,controlId):
        if controlId==201:
            self.refresh()
        elif controlId==202:
            port=choose(linux.connectors())
            if port:
                self.port=port
                self.refresh()
        elif controlId==203 and self.data:
            xbmcgui.Dialog().textviewer("HDMI + DP Link",report(self.data))
        elif controlId==204:
            self.close()

    def onAction(self,action):
        if action.getId() in (9,10,92,216):
            self.close()


def main():
    port=choose(linux.connectors())
    if not port:
        return
    try:
        panel=Screen("HdmiLink.xml",BASE,"Default","1080i")
        panel.port=port
        panel.doModal()
        del panel
    except (RuntimeError, SystemError, TypeError, ValueError, OSError):
        # A text view remains available on skins unable to load the custom window.
        xbmcgui.Dialog().textviewer("HDMI + DP Link", report(linux.sample(port)))


if __name__=="__main__":
    main()


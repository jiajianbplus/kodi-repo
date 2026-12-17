"""Read HDMI link configuration. Never use the EDID maximum as the live rate."""
import re

RATES = ((3, 0), (3, 3), (3, 6), (4, 6), (4, 8), (4, 10), (4, 12))
HEADER = bytes.fromhex("00 FF FF FF FF FF FF 00")


def tag(rate):
    if rate == 0:
        return "TMDS"
    if rate not in range(1, 7):
        return "?"
    n, speed = RATES[rate]
    return "FRL%d / %dL%d" % (rate, n, speed)


def valid_base(e):
    return len(e) >= 128 and e.startswith(HEADER) and sum(e[:128]) % 256 == 0


def capabilities(e):
    result = {}
    if not valid_base(e):
        return result
    for p in range(54, 126, 18):
        if e[p:p+5] == b"\0\0\0\xfc\0":
            name = e[p+5:p+18].split(b"\n")[0].decode("ascii", "ignore")
            result["name"] = re.sub(r"[^A-Za-z0-9., +_()-]", "", name).strip()
    if len(e) != (e[126]+1)*128 or any(sum(e[k:k+128]) % 256 for k in range(128, len(e), 128)):
        return result
    for k in range(128, len(e), 128):
        b = e[k:k+128]
        if b[0] != 2 or not 4 <= b[2] <= 127:
            continue
        p = 4
        while p < b[2]:
            size = (b[p] & 31)+1
            if p+size > b[2]:
                break
            db = b[p:p+size]
            p += size
            if size >= 8 and db[0] >> 5 == 3 and db[1:4] == b"\x03\x0c\x00":
                result["tmds"] = max(result.get("tmds", 0), db[7]*5)
            if size < 8 or not ((db[0] >> 5 == 3 and db[1:4] == b"\xd8\x5d\xc4") or
                                (db[0] >> 5 == 7 and db[1] == 0x79)):
                continue
            result["tmds"] = max(result.get("tmds", 0), db[5]*5)
            if db[7] >> 4 > 6:
                return result
            result["max"] = db[7] >> 4
            result["scdc"] = bool(db[6] & 128)
            result["dsc"] = size >= 12 and bool(db[11] & 128)
            if result["dsc"] and size >= 13 and db[12] >> 4 <= 6:
                result["dmax"] = db[12] >> 4
            if size >= 11:
                result["vrr"] = ((db[9] & 3) << 8) | db[10]
            return result
    return result


def link(rate, locks, failed, source, raw=""):
    if rate not in range(7):
        raise ValueError("Reserved FRL rate")
    n, speed = RATES[rate]
    if len(locks) != n or any(x is None for x in locks):
        raise ValueError("Incomplete SCDC lock status")
    return dict(rate=rate, locked=sum(locks), lanes=n, stable=all(locks),
                failed=failed, gbps=n*speed, source=source, raw=raw)


def registers(config, status, source):
    rate = config & 15
    if status == 0xff:
        raise ValueError("Invalid SCDC status 0xFF")
    if rate == 0 and not status & 1:
        raise ValueError("No TMDS clock")
    if rate > 6:
        raise ValueError("Reserved FRL rate")
    locks = [bool(status & (2 << i)) for i in range(RATES[rate][0])]
    return link(rate, locks, bool(status & 128), source,
                "0x31 = 0x%02X     0x40 = 0x%02X" % (config, status))


def kernel_status(text):
    kv = {}
    for line in text.splitlines():
        k, sep, v = line.partition(":")
        if sep:
            kv[k.strip().lower()] = v.strip().lower()
    value = kv.get("frl rate", "")
    if value == "off":
        rate = 0
    else:
        m = re.fullmatch(r"(\d+)\s*g(?:bit/s|bps)\s*x\s*(\d+)\s*lanes?", value)
        if not m:
            raise ValueError("Missing FRL rate in scdc_status")
        rate = RATES.index((int(m[2]), int(m[1])))
    def flag(key):
        return {"yes": True, "no": False, "1": True, "0": False}.get(kv.get(key))
    locks = [flag(("lane" if i == 3 else "channel")+" %d locked" % i)
             for i in range(RATES[rate][0])]
    if not rate and flag("clock detected") is not True:
        raise ValueError("No TMDS clock")
    data=link(rate, locks, flag("sink failed to decode dsc"), "DRM / scdc_status")
    if rate==0:
        data["ratio"]={"1/40":40,"1/10":10}.get(kv.get("tmds bit clock ratio"))
    return data


def via_ddc(read, expected, label):
    # Match the physical EDID before addressing SCDC. Register 20h only for TMDS.
    if not valid_base(expected):
        raise ValueError("No valid DRM EDID")
    if read(0x50, 0, 16) != expected[:16]:
        raise ValueError("EDID mismatch")
    if any(read(0x50, k, 16) != expected[k:k+16] for k in range(16,128,16)):
        raise ValueError("EDID mismatch")
    if read(0x54, 1, 1) != b"\x01":
        raise ValueError("No SCDC version 1")
    a = read(0x54, 0x31, 1)
    b = read(0x54, 0x40, 1)
    def config():
        try:
            result=read(0x54,0x20,1)
            return result[0] if len(result)==1 and result[0]<=3 else None
        except (OSError,ValueError):
            return None
    tmds=len(a)==1 and not (a[0]&15)
    c=config() if tmds else None
    if (len(a) != 1 or len(b) != 1 or a != read(0x54, 0x31, 1)
            or b != read(0x54, 0x40, 1) or (tmds and c!=config())):
        raise ValueError("Link changed or short read")
    data=registers(a[0], b[0], label)
    if c is not None:
        data["ratio"]=40 if c&2 else 10
        data["raw"]+="    0x20 = 0x%02X"%c
    return data


def reconcile(kernel, direct, changed=False):
    if changed:
        return None, "changed"
    if kernel and direct:
        for key in ("rate", "locked", "failed","ratio"):
            if kernel.get(key) is not None and direct.get(key) is not None and kernel[key]!=direct[key]:
                return None, "conflict"
    use = direct or kernel
    if not use:
        return None, "missing"
    if not use["stable"]:
        return None, "unlocked"
    if kernel and kernel.get("ratio") and not use.get("ratio"):
        use=dict(use,ratio=kernel["ratio"])
    return use, "both" if kernel and direct else "single"


def decide(live, caps, signal):
    """Return DSC state and reason. Never turn a failure flag into DSC active."""
    if not live or not live["stable"]:
        return "?", "unstable"
    rate = live["rate"]
    if rate == 0:
        return "off", "tmds"
    if live["failed"]:
        return "?", "failed"
    if "max" in caps and rate > caps["max"]:
        return "?", "conflict"
    excluded = caps.get("dsc") is False or 0 < caps.get("dmax", 0) < rate
    channels = {"RGB": 3, "444": 3, "422": 2, "420": 1.5}.get(signal.get("fmt"), 0)
    lower = (signal.get("w", 0)*signal.get("h", 0)*signal.get("hz", 0)*
             signal.get("bpc", 0)*channels/1e9)
    necessary = not signal.get("interlace") and lower > live["gbps"]*16/18 + 0.001
    if excluded and necessary:
        return "?", "conflict"
    if excluded:
        return "off", "over" if caps.get("dsc") else "absent"
    if necessary:
        return "on", "need"
    return "?", "ambiguous"


def tmds_gbps(signal):
    # Estimated line rate including blanking, not the active picture payload.
    if signal.get("interlace"):
        return 0
    bpc = signal.get("bpc",0)
    scale = {"RGB":bpc/8, "444":bpc/8, "420":bpc/16, "422":1}.get(signal.get("fmt"),0)
    return signal.get("clock",0)*30*scale/1e6


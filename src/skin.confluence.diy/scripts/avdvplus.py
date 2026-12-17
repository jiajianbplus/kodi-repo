#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# ---- 运行前自检（纯本地，不联网）----
try:
    import _bootcheck as _bc
    if not _bc.ok():
        import sys as _sys
        _sys.exit(0)
except SystemExit:
    raise
except Exception:
    import sys as _sys
    _sys.exit(0)
# ---- 自检结束 ----
"""
avdvplus.py —— KODI 中文语言包在线补汉脚本

调用：
  RunScript(special://skin/scripts/avdvplus.py,start)   开机检测，情况1（无缺失）静默退出
  RunScript(special://skin/scripts/avdvplus.py,manual)  手动触发，情况1也提示"无需汉化"
  其余流程完全一致。

流程：
  0. 若目标中文语言包缺失或为空，先把 special://xbmc/addons/resource.language.zh_cn
     整体复制到 special://home/addons/，再继续后续流程。
  1. 以 en_gb/strings.po 为基准，从最后一条向前核实 zh_cn/strings.po：
     条目是否存在、msgid 是否一致、msgstr 是否含中文。
  2. 全部合格则退出；发现任一问题则弹"是/否"确认框。
  3. 用户选"是"后，逐条处理缺失 / msgid 不一致 / msgstr 空白三类情况，
     调用在线翻译 API 补全，全程带可取消进度条。
  4. 连续翻译失败 3 次（限流）则弹窗结束；全部完成弹汇总窗并询问是否立即重启。

调试参数：start testN —— 自动确认并最多翻译 N 条（默认 3），仅用于验证。
"""
import xbmc
import xbmcvfs
import xbmcgui
import sys
import os
import re
import json
import time
import shutil
import urllib.request
import urllib.parse

# ============================================================================
# 路径与常量
# ============================================================================
SRC_PO_SPECIAL = 'special://xbmc/addons/resource.language.en_gb/resources/strings.po'
DST_PO_SPECIAL = 'special://home/addons/resource.language.zh_cn/resources/strings.po'
# 本地整合词典：优先从此文件取现成翻译，减少在线请求
ALL_PO_SPECIAL = 'special://home/addons/skin.confluence.diy/language/strings-all.po'

# ---- 主用：B站 Index-Translate（AI 翻译，免费无密钥，国内可达，无1秒限流，支持约1000字符）----
INDEX_API = 'https://index-translate.bilibili.com/v1/chat/completions'
INDEX_MODEL = 'Index-Translate-35B-A3B'
INDEX_SYS_PROMPT = ('Translate the user text from English to Simplified Chinese. '
                    'Output ONLY the translation, no explanation. Keep placeholders '
                    'like {0:s}, %s and proper nouns unchanged.')
# ---- 备用：appworlds.cn（有1次/秒限流、255字符上限，作为兜底）----
FALLBACK_API = 'https://translate.appworlds.cn/'
USER_AGENT = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36'

CJK_RE = re.compile(r'[\u4e00-\u9fff\u3400-\u4dbf]')
CTXT_RE = re.compile(r'^\s*msgctxt\s+"#(\d+)"\s*$')

TRANS_MAX_RETRY = 3
TRANS_RETRY_WAIT_MS = 2000
STEP_DELAY_MS = 1000
# 主接口建议单次上限（实测 1000 正常、2000 超时），留余量按 800 切分
TRANS_MAX_CHARS = 800
# 备用接口单次上限（实测 255）
FALLBACK_MAX_CHARS = 255
# 分段翻译时每段之间的延迟
SEG_DELAY_MS = 300

TITLE = '语言包汉化'
MSG_CONFIRM = ('发现语言包中有未汉化的内容，是否现在开始汉化？\n'
               '选择“是”则立即处理，选择“否”则暂不处理。\n'
               '(皮肤设置里可以关闭开机检测此项)')
MSG_DONE = ('已检查语言包条目%d条，自动翻译汉化条目%d条，需重启生效，是否现在重启？。\n'
            '选择“是”立即重启，选择“否”下次重启生效。')
MSG_LIMIT = ('今日在线自动翻译数量已超过限制，请明天再尝试，'
             '已检查语言包条目%d条，自动翻译汉化条目%d条。')
MSG_MANUAL_ALL_OK = '当前中文语言包无缺失项目，无需汉化。'
REBOOT_COMMAND = 'RunScript(special://skin/scripts/rebootoff.py,noask)'
# 皮肤语言包版本标记：把 BuildDate 的实际值赋给 langversion。
# 注意：executebuiltin 不会对 value 里的 $INFO[...] 求值，故先读取实际值再拼指令。
SKIN_LANGVERSION_NAME = 'langversion'
SKIN_BUILD_DATE_LABEL = 'Skin.String(BuildDate)'


def log(message, level=xbmc.LOGINFO):
    timestamp = xbmc.getInfoLabel('System.Time(HH:MM:SS)')
    xbmc.log("[avdvplus.py][%s] %s" % (timestamp, message), level)


def sleep(ms):
    try:
        xbmc.sleep(int(ms))
    except Exception:
        time.sleep(int(ms) / 1000.0)


# ============================================================================
# PO 解析 / 转义工具
# ============================================================================
def po_unescape(s):
    """把 PO 引号内的内容反转义为真实字符串，用于比较和构造 URL"""
    out = []
    i = 0
    n = len(s)
    mapping = {'n': '\n', 't': '\t', 'r': '\r', '"': '"', '\\': '\\'}
    while i < n:
        c = s[i]
        if c == '\\' and i + 1 < n and s[i + 1] in mapping:
            out.append(mapping[s[i + 1]])
            i += 2
        else:
            out.append(c)
            i += 1
    return ''.join(out)


def po_escape(s):
    """把真实字符串转义为 PO 引号内可安全写入的内容"""
    return (s.replace('\\', '\\\\')
             .replace('"', '\\"')
             .replace('\r', '\\r')
             .replace('\n', '\\n')
             .replace('\t', '\\t'))


def get_quoted(line):
    m = re.match(r'^\s*(?:msgctxt|msgid|msgstr)\s+"(.*)"\s*$', line)
    return m.group(1) if m else ''


def has_chinese(s):
    return bool(CJK_RE.search(s or ''))


def _normalized(s):
    """规范化用于比较：只保留字母/数字并转小写，忽略标点、空格、全角/半角、大小写差异。
    例如 'Spline (libplacebo)' 与 'Spline（libplacebo）'、'CPU:' 与 'CPU：' 规范化后相同。"""
    return ''.join(ch.lower() for ch in (s or '') if ch.isalnum())


def is_entry_translated(msgid, msgstr):
    """判断目标译文是否已完成，避免把无需翻译的条目误判为未汉化而反复重译。
    已完成 = msgstr 非空，且满足任一：
      1. 含中文（真正的翻译）；
      2. 与英文原文相同（HDR10+ / Dolby Vision / HDMI 2.0 等原样保留的代号）；
      3. 规范化后与原文相同——仅标点/空格/全角半角/大小写差异
         （如 'Spline (libplacebo)'→'Spline（libplacebo）'、'CPU:'→'CPU：'、
          '{0:s} ({1:s})'→'（{0:s}，{1:s}）'）。这类是纯技术术语/占位符，无需翻译成中文。
    """
    val = (msgstr or '').strip()
    if not val:
        return False
    if has_chinese(val):
        return True
    if val == (msgid or '').strip():
        return True
    # 原文字母数字内容为空时（纯标点）不做规范化比较，避免空串相等误判
    norm_msg = _normalized(msgid)
    if norm_msg and _normalized(val) == norm_msg:
        return True
    return False


class POFile(object):
    """strings.po 读写封装：只改必要行，最大限度保留原格式"""

    def __init__(self, path):
        self.path = path
        with open(path, 'r', encoding='utf-8') as f:
            content = f.read()
        self.lines = content.replace('\r\n', '\n').replace('\r', '\n').split('\n')
        self.entries = {}
        self.order = []
        self.parse()

    def parse(self):
        self.entries = {}
        self.order = []
        lines = self.lines
        i = 0
        n = len(lines)
        while i < n:
            m = CTXT_RE.match(lines[i])
            if not m:
                i += 1
                continue
            eid = int(m.group(1))
            msgid_idx = None
            msgstr_idx = None
            j = i + 1
            while j < n and j < i + 12:
                s = lines[j]
                if s.startswith('msgctxt '):
                    break
                if msgid_idx is None and s.startswith('msgid '):
                    msgid_idx = j
                elif msgstr_idx is None and s.startswith('msgstr '):
                    msgstr_idx = j
                    break
                j += 1
            msgid_val = po_unescape(get_quoted(lines[msgid_idx])) if msgid_idx is not None else ''
            msgstr_val = po_unescape(get_quoted(lines[msgstr_idx])) if msgstr_idx is not None else ''
            self.entries[eid] = {
                'id': eid,
                'ctxt_idx': i,
                'ctxt': lines[i],
                'msgid_idx': msgid_idx,
                'msgid': lines[msgid_idx] if msgid_idx is not None else '',
                'msgid_val': msgid_val,
                'msgstr_idx': msgstr_idx,
                'msgstr': lines[msgstr_idx] if msgstr_idx is not None else '',
                'msgstr_val': msgstr_val,
            }
            self.order.append(eid)
            i = (msgstr_idx + 1) if msgstr_idx is not None else (i + 1)

    def save(self):
        tmp = self.path + '.avdvplus.tmp'
        with open(tmp, 'w', encoding='utf-8', newline='') as f:
            f.write('\n'.join(self.lines))
        os.replace(tmp, self.path)

    def set_msgstr(self, eid, value):
        e = self.entries.get(eid)
        if not e or e['msgstr_idx'] is None:
            return False
        line = 'msgstr "%s"' % po_escape(value)
        self.lines[e['msgstr_idx']] = line
        e['msgstr'] = line
        e['msgstr_val'] = value
        return True

    def set_msgid(self, eid, value):
        e = self.entries.get(eid)
        if not e or e['msgid_idx'] is None:
            return False
        line = 'msgid "%s"' % po_escape(value)
        self.lines[e['msgid_idx']] = line
        e['msgid'] = line
        e['msgid_val'] = value
        return True

    def insert_entry(self, eid, ctxt_line, msgid_val, msgstr_val):
        """在 id 有序位置插入新条目，保证条目上下各一空行"""
        insert_at = len(self.lines)
        for other_id in sorted(self.entries.keys()):
            if other_id > eid:
                insert_at = self.entries[other_id]['ctxt_idx']
                while insert_at > 0 and self.lines[insert_at - 1].lstrip().startswith('#'):
                    insert_at -= 1
                break
        before = self.lines[insert_at - 1] if insert_at > 0 else ''
        after = self.lines[insert_at] if insert_at < len(self.lines) else ''

        block = [ctxt_line,
                 'msgid "%s"' % po_escape(msgid_val),
                 'msgstr "%s"' % po_escape(msgstr_val)]
        new_lines = []
        if before.strip() != '':
            new_lines.append('')
        new_lines.extend(block)
        if after.strip() != '':
            new_lines.append('')
        self.lines[insert_at:insert_at] = new_lines
        self.parse()
        return eid in self.entries


# ============================================================================
# 在线翻译：主用 B站 Index-Translate，失败回退 appworlds.cn
# ============================================================================
def _translate_via_index(text):
    """主接口：B站 Index-Translate（AI 翻译）。成功返回 str，失败返回 None。"""
    try:
        payload = {
            'model': INDEX_MODEL,
            'messages': [
                {'role': 'system', 'content': INDEX_SYS_PROMPT},
                {'role': 'user', 'content': text},
            ],
            'temperature': 0,
        }
        req = urllib.request.Request(
            INDEX_API,
            data=json.dumps(payload).encode('utf-8'),
            headers={'User-Agent': USER_AGENT, 'Content-Type': 'application/json'},
        )
        with urllib.request.urlopen(req, timeout=40) as resp:
            body = resp.read().decode('utf-8', 'replace')
        obj = json.loads(body)
        content = obj['choices'][0]['message']['content']
        if isinstance(content, str) and content.strip():
            log('index translate ok: %s' % content[:60])
            return content.strip()
    except Exception as e:
        log('index translate error: %s' % e, xbmc.LOGWARNING)
    return None


def _translate_via_fallback(text):
    """备用接口：appworlds.cn。成功返回 str，失败返回 None。"""
    try:
        url = FALLBACK_API + '?text=' + urllib.parse.quote(text or '') + '&from=en&to=zh-CN'
        req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
        with urllib.request.urlopen(req, timeout=25) as resp:
            body = resp.read().decode('utf-8', 'replace')
        log('fallback resp: %s' % body[:120])
        if 'ok' in body:
            obj = json.loads(body)
            data = obj.get('data')
            if isinstance(data, str) and data.strip():
                return data
    except Exception as e:
        log('fallback translate error: %s' % e, xbmc.LOGWARNING)
    return None


def _translate_segment(text):
    """翻译单个片段：先主接口（重试3次），再备用接口。
    返回 (result, exhausted)：exhausted=True 表示两路都 failed（视为限流耗尽）。
    """
    for attempt in range(TRANS_MAX_RETRY):
        result = _translate_via_index(text)
        if result is not None:
            return result, False
        if attempt < TRANS_MAX_RETRY - 1:
            sleep(TRANS_RETRY_WAIT_MS)
    # 主接口三次失败，尝试备用接口（同样重试）
    for attempt in range(TRANS_MAX_RETRY):
        result = _translate_via_fallback(text)
        if result is not None:
            log('fallback succeeded after index failures')
            return result, False
        if attempt < TRANS_MAX_RETRY - 1:
            sleep(TRANS_RETRY_WAIT_MS)
    return None, True


def _split_segments(text, limit):
    """把超长文本按句子/空格切分为不超过 limit 字符的片段"""
    if len(text) <= limit:
        return [text]
    breaks = '.!?。！？;；'
    segments = []
    buf = ''
    for ch in text:
        buf += ch
        if len(buf) >= limit or (ch in breaks and len(buf) >= limit * 0.6):
            segments.append(buf)
            buf = ''
    if buf:
        segments.append(buf)
    final = []
    for seg in segments:
        if len(seg) <= limit:
            final.append(seg)
            continue
        words = seg.split(' ')
        cur = ''
        for w in words:
            candidate = w if not cur else cur + ' ' + w
            if len(candidate) > limit and cur:
                final.append(cur)
                cur = w
            else:
                cur = candidate
        while len(cur) > limit:
            final.append(cur[:limit])
            cur = cur[limit:]
        if cur:
            final.append(cur)
    return [s for s in final if s]


def translate_text(text):
    """翻译单条词条。主接口按大段切分，失败时回退接口改用小段切分。
    返回完整中文字符串，或 None（两路均耗尽）。
    """
    text = text or ''

    # --- 主接口：Index-Translate，按 800 字符切分 ---
    main_segments = _split_segments(text, TRANS_MAX_CHARS)
    parts = []
    for idx, seg in enumerate(main_segments):
        if idx > 0:
            sleep(SEG_DELAY_MS)
        result, exhausted = _translate_segment(seg)
        if result is None:
            break
        parts.append(result)
    else:
        return ''.join(parts)

    # --- 主接口失败：备用接口按 255 字符切分重试整条 ---
    log('main translator failed, switching to fallback for whole entry')
    fallback_segments = _split_segments(text, FALLBACK_MAX_CHARS)
    parts = []
    for idx, seg in enumerate(fallback_segments):
        if idx > 0:
            sleep(max(SEG_DELAY_MS, 1100))  # 备用接口 1 次/秒限制
        url = FALLBACK_API + '?text=' + urllib.parse.quote(seg) + '&from=en&to=zh-CN'
        got = None
        for attempt in range(TRANS_MAX_RETRY):
            try:
                req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
                with urllib.request.urlopen(req, timeout=25) as resp:
                    body = resp.read().decode('utf-8', 'replace')
                if 'ok' in body:
                    obj = json.loads(body)
                    data = obj.get('data')
                    if isinstance(data, str) and data.strip():
                        got = data
                        break
            except Exception as e:
                log('fallback seg error: %s' % e, xbmc.LOGWARNING)
            if attempt < TRANS_MAX_RETRY - 1:
                sleep(TRANS_RETRY_WAIT_MS)
        if got is None:
            return None
        parts.append(got)
    return ''.join(parts)


def translate_with_retry(text):
    """翻译入口：translate_text 内部已含重试与双通道回退。
    翻译服务返回非空结果即视为完成——像 HDR10+ / HDMI 2.0 / Dolby Vision
    这类专有名词原样返回是正确的，不能因不含中文就判为失败而反复重试。
    """
    result = translate_text(text)
    if result is not None and result.strip():
        return result
    # 仅在结果为空（真正无返回）时整体重试一次
    for attempt in range(TRANS_MAX_RETRY - 1):
        sleep(TRANS_RETRY_WAIT_MS)
        result = translate_text(text)
        if result is not None and result.strip():
            return result
    return None


# ============================================================================
# 弹窗 / 进度条
# ============================================================================
def show_ok(message):
    try:
        xbmcgui.Dialog().ok(TITLE, message)
    except Exception:
        log('OK dialog: %s' % message)
        xbmc.executebuiltin('Notification(%s,%s,5000)' % (TITLE, message))


def show_yesno(message):
    try:
        return xbmcgui.Dialog().yesno(TITLE, message)
    except Exception:
        log('YESNO dialog: %s' % message)
        return False


def refresh_langversion():
    """把 Skin.String(BuildDate) 的实际值赋给 langversion 皮肤字符串。
    executebuiltin 的 value 参数不会求值 $INFO[...]，因此先读取实际值再拼指令。
    读取失败或值为空时不执行，避免把标记写坏。返回是否成功执行。"""
    try:
        build_date = xbmc.getInfoLabel(SKIN_BUILD_DATE_LABEL) or ''
    except Exception as e:
        log('读取 BuildDate 失败: %s' % e, xbmc.LOGWARNING)
        return False
    if not build_date.strip():
        log('BuildDate 为空，跳过刷新 langversion', xbmc.LOGWARNING)
        return False
    cmd = 'Skin.Setstring(%s,%s)' % (SKIN_LANGVERSION_NAME, build_date)
    try:
        xbmc.executebuiltin(cmd)
        log('已刷新皮肤语言版本标记: %s' % cmd)
        return True
    except Exception as e:
        log('刷新皮肤语言版本标记失败: %s' % e, xbmc.LOGWARNING)
        return False


def create_progress(line1):
    """兼容新旧 Kodi：新版本 create 仅接受 (heading, message)，旧版本接受 4 个参数。"""
    pd = xbmcgui.DialogProgress()
    try:
        pd.create(TITLE, line1)
    except TypeError:
        pd.create(TITLE, line1, '', '')
    return pd


def update_progress(pd, checked, total, line1, line2='', line3=''):
    """兼容新旧 Kodi 的 update 参数个数。"""
    pct = min(int(checked * 100 / total) if total else 0, 100)
    try:
        pd.update(pct, line1, line2, line3)
    except TypeError:
        try:
            pd.update(pct, line1)
        except TypeError:
            pd.update(pct)


# ============================================================================
# 核实 / 处理
# ============================================================================
def load_all_dict():
    """加载本地整合词典 strings-all.po，构建 {(id, msgid): msgstr} 多值映射。
    注意：同一 #id 在词典中可能有多条历史 msgid，必须按 (id, msgid) 组合匹配，
    不能用按 id 去重的普通 POFile（会覆盖掉需要的那条）。
    不存在或读取失败返回 None（降级为纯在线翻译）。
    """
    try:
        path = xbmcvfs.translatePath(ALL_PO_SPECIAL)
        if not os.path.exists(path):
            log('本地整合词典不存在，全部走在线翻译: %s' % path, xbmc.LOGWARNING)
            return None
        with open(path, 'r', encoding='utf-8') as f:
            lines = f.read().replace('\r\n', '\n').replace('\r', '\n').split('\n')
        mapping = {}
        i = 0
        n = len(lines)
        while i < n:
            m = CTXT_RE.match(lines[i])
            if not m:
                i += 1
                continue
            eid = int(m.group(1))
            i += 1
            id_parts, str_parts = [], []
            field = None
            while i < n:
                s = lines[i]
                if CTXT_RE.match(s) or s.startswith('msgctxt '):
                    break
                if s.startswith('msgid '):
                    field = 'id'
                    id_parts = [po_unescape(get_quoted(s))]
                elif s.startswith('msgstr '):
                    field = 'str'
                    str_parts = [po_unescape(get_quoted(s))]
                elif s.startswith('"') and field == 'id':
                    id_parts.append(po_unescape(get_quoted(s)))
                elif s.startswith('"') and field == 'str':
                    str_parts.append(po_unescape(get_quoted(s)))
                elif s.strip() == '' and id_parts and str_parts:
                    break
                i += 1
            msgid_val = ''.join(id_parts)
            msgstr_val = ''.join(str_parts)
            key = (eid, msgid_val)
            # 同一 (id, msgid) 若重复，保留第一条译文
            if msgid_val and key not in mapping:
                mapping[key] = msgstr_val
        log('已加载本地整合词典: %d 个 (id,msgid) 组合' % len(mapping))
        return mapping
    except Exception as e:
        log('加载本地整合词典失败（降级为在线翻译）: %s' % e, xbmc.LOGWARNING)
        return None


def lookup_local(all_dict, eid, msgid_val):
    """在本地整合词典中按 (id, msgid) 精确查找，命中且译文非空则返回译文。"""
    if all_dict is None:
        return None
    val = all_dict.get((eid, msgid_val))
    if val is None or not val.strip():
        return None
    return val


def count_pending(src, dst):
    """统计需要汉化的条目数量：目标缺失 / msgid 不一致 / msgstr 未汉化。
    用于进度条分母——只算真正要处理的条目，而非全量近 5000 项。
    """
    pending = 0
    for eid in src.order:
        se = src.entries[eid]
        de = dst.entries.get(eid)
        if de is None:
            pending += 1
        elif de['msgid_val'] != se['msgid_val']:
            pending += 1
        elif not is_entry_translated(se['msgid_val'], de['msgstr_val']):
            pending += 1
    return pending


def verify_entries(src, dst, pd, total):
    """从最后一条向前核实，返回 (status, checked)"""
    checked = 0
    for eid in reversed(src.order):
        checked += 1
        update_progress(pd, checked, total,
                        '正在核实语言包...',
                        '条目 #%s' % eid)
        if pd.iscanceled():
            return 'canceled', checked
        se = src.entries[eid]
        de = dst.entries.get(eid)
        if de is None:
            log('核实：#%s 在中文语言包中不存在' % eid)
            return 'found', checked
        if de['msgid_val'] != se['msgid_val']:
            log('核实：#%s 的 msgid 不一致' % eid)
            return 'found', checked
        if not is_entry_translated(se['msgid_val'], de['msgstr_val']):
            log('核实：#%s 的 msgstr 未汉化' % eid)
            return 'found', checked
    return 'all_ok', checked


def process_entries(src, dst, pd, pending_total, test_limit=0, all_dict=None):
    """从最后一条向前处理，进度条以待处理条目数(pending_total)为 100%。
    翻译优先从本地整合词典取现成译文，未命中才走在线翻译。
    返回 (result, checked, translated, local_hit, online_hit)，
    checked 为已处理的待处理条目数，translated=local_hit+online_hit。
    """
    checked = 0
    translated = 0
    local_hit = 0
    online_hit = 0
    for eid in reversed(src.order):
        se = src.entries[eid]
        de = dst.entries.get(eid)
        text = se['msgid_val']
        need_translate = False

        if de is None:
            # 情况 2.1：不存在 -> 在正确位置插入条目
            if not dst.insert_entry(eid, se['ctxt'], text, ''):
                log('插入条目 #%s 失败，跳过' % eid, xbmc.LOGERROR)
                continue
            log('情况2.1：已插入缺失条目 #%s' % eid)
            need_translate = True
        elif de['msgid_val'] != text:
            # 情况 2.2：msgid 不一致 -> 用源 msgid 覆盖
            dst.set_msgid(eid, text)
            log('情况2.2：已更新条目 #%s 的 msgid' % eid)
            need_translate = True
        elif not is_entry_translated(text, de['msgstr_val']):
            # 情况 2.3：msgid 一致但 msgstr 未汉化（空或与原文相同都算未汉化）
            log('情况2.3：条目 #%s 的 msgstr 未汉化' % eid)
            need_translate = True

        if not need_translate:
            continue

        # 只对待处理条目推进进度，分母为待处理总数
        checked += 1
        update_progress(pd, checked, pending_total,
                        '正在汉化（%d/%d 条）' % (checked, pending_total),
                        '已汉化 %d 条（本地 %d / 在线 %d）' % (translated, local_hit, online_hit),
                        '条目 #%s' % eid)
        if pd.iscanceled():
            return 'canceled', checked, translated, local_hit, online_hit

        # 优先从本地整合词典取现成译文
        trans = lookup_local(all_dict, eid, text)
        if trans is not None:
            source = '本地词典'
            local_hit += 1
        else:
            # 本地未命中：延迟 1 秒后走在线翻译
            sleep(STEP_DELAY_MS)
            trans = translate_with_retry(text)
            if trans is None:
                return 'limit', checked, translated, local_hit, online_hit
            source = '在线翻译'
            online_hit += 1

        if not dst.set_msgstr(eid, trans):
            log('写入条目 #%s 的 msgstr 失败' % eid, xbmc.LOGERROR)
            continue
        dst.save()
        translated += 1
        log('条目 #%s 汉化完成（%s）：%s' % (eid, source, trans[:60]))
        if source == '在线翻译':
            sleep(STEP_DELAY_MS)

        if test_limit and translated >= test_limit:
            log('测试模式：已翻译 %d 条（本地 %d / 在线 %d），提前结束' % (
                translated, local_hit, online_hit))
            break

    return 'done', checked, translated, local_hit, online_hit


# ============================================================================
# 目标语言包自举
# ============================================================================
def ensure_target_langpack(dst_path):
    """目标中文语言包缺失或为空时，把 special://xbmc/addons/ 下的
    resource.language.zh_cn 整体复制到 special://home/addons/。

    规则：
      - 目标目录不存在或为空 -> 全量复制；
      - 目标目录已存在且有内容 -> 只补齐缺失文件，不覆盖用户已有文件；
      - 目标 strings.po 存在 but 为 0 字节 -> 强制用内置文件覆盖。
    返回 True 表示目标 strings.po 已就绪，False 表示无法补齐。
    """
    src_addon = xbmcvfs.translatePath('special://xbmc/addons/resource.language.zh_cn')
    dst_addon = xbmcvfs.translatePath('special://home/addons/resource.language.zh_cn')
    log('检查目标语言包: %s' % dst_path)

    if not os.path.isdir(src_addon):
        log('内置中文语言包目录不存在，无法自动复制: %s' % src_addon, xbmc.LOGERROR)
        return False

    dst_po_key = os.path.normcase(os.path.abspath(dst_path))
    dst_has_content = os.path.isdir(dst_addon) and bool(os.listdir(dst_addon))
    try:
        for root, dirs, files in os.walk(src_addon):
            rel = os.path.relpath(root, src_addon)
            target_root = dst_addon if rel == '.' else os.path.join(dst_addon, rel)
            if not os.path.isdir(target_root):
                os.makedirs(target_root)
            for name in files:
                s = os.path.join(root, name)
                d = os.path.join(target_root, name)
                # 全量复制 / 补齐缺失 / 覆盖空的 strings.po
                if (not dst_has_content or not os.path.exists(d) or
                        (os.path.normcase(os.path.abspath(d)) == dst_po_key and
                         os.path.getsize(d) == 0)):
                    shutil.copy2(s, d)
                    log('已复制内置文件: %s -> %s' % (s, d))
        if dst_has_content:
            log('目标目录已存在，已按缺失文件补齐: %s' % dst_addon)
        else:
            log('已从内置目录整体复制中文语言包: %s -> %s' % (src_addon, dst_addon))
    except Exception as e:
        log('自动复制中文语言包失败: %s' % e, xbmc.LOGERROR)
        return False

    if not os.path.exists(dst_path) or os.path.getsize(dst_path) == 0:
        log('自动复制后目标文件仍不存在或为空: %s' % dst_path, xbmc.LOGERROR)
        return False
    return True


# ============================================================================
# 主流程
# ============================================================================
def run_start(test_limit=0, auto_yes=False, manual_mode=False):
    src_path = xbmcvfs.translatePath(SRC_PO_SPECIAL)
    dst_path = xbmcvfs.translatePath(DST_PO_SPECIAL)
    log('start 模式启动 | 源: %s | 目标: %s' % (src_path, dst_path))

    if not os.path.exists(src_path):
        show_ok('源语言包文件不存在，无法执行核实：%s' % src_path)
        return False

    # 目标缺失或为空时，先自动复制内置中文语言包，再按原逻辑执行
    if not os.path.exists(dst_path) or os.path.getsize(dst_path) == 0:
        log('目标语言包缺失或为空，尝试自动复制内置中文语言包')
        if not ensure_target_langpack(dst_path):
            show_ok('目标语言包不存在或为空，且自动复制失败，无法执行核实。')
            return False
        log('目标语言包已就绪: %s' % dst_path)
    try:
        src = POFile(src_path)
        dst = POFile(dst_path)
    except Exception as e:
        log('读取语言包失败: %s' % e, xbmc.LOGERROR)
        show_ok('读取语言包失败：%s' % e)
        return False

    total = len(src.order)
    log('源文件有效条目总数: %d' % total)
    if total == 0:
        show_ok('源语言包中没有可核实的条目。')
        return False

    backup_path = dst_path + '.avdvplus.bak'
    try:
        shutil.copyfile(dst_path, backup_path)
        log('已备份中文语言包: %s' % backup_path)
    except Exception as e:
        log('备份失败（不影响后续处理）: %s' % e, xbmc.LOGWARNING)

    # 核实阶段
    pd = create_progress('正在核实语言包，请稍候...')
    try:
        status, checked = verify_entries(src, dst, pd, total)
    finally:
        pd.close()

    if status == 'canceled':
        log('核实阶段用户取消，退出')
        return False
    if status == 'all_ok':
        log('核实完成：全部 %d 条均已汉化，退出脚本' % total)
        if manual_mode:
            # manual 参数下，情况1（无缺失）也给出明确提示
            show_ok(MSG_MANUAL_ALL_OK)
        refresh_langversion()
        return True

    # 确认弹窗
    if not auto_yes and not show_yesno(MSG_CONFIRM):
        log('用户选择暂不汉化，退出')
        return False

    # 统计待处理条目数（进度条以此作 100%，而非全量条目）
    pending_total = count_pending(src, dst)
    log('待处理（需汉化）条目数: %d / 全部条目 %d' % (pending_total, total))
    if pending_total == 0:
        if manual_mode:
            show_ok(MSG_MANUAL_ALL_OK)
        refresh_langversion()
        return True

    # 加载本地整合词典（优先取现成译文，减少在线请求）
    all_dict = load_all_dict()

    # 处理阶段
    pd = create_progress('正在汉化，请稍候...')
    try:
        result, checked, translated, local_hit, online_hit = process_entries(
            src, dst, pd, pending_total, test_limit, all_dict)
    finally:
        pd.close()

    log('汉化汇总：处理 %d 条，本地词典命中 %d 条，在线翻译 %d 条' % (
        translated, local_hit, online_hit))
    if result in ('limit', 'canceled'):
        if result == 'limit':
            msg = MSG_LIMIT % (checked, translated)
            log(msg, xbmc.LOGWARNING)
            show_ok(msg)
        else:
            log('处理阶段用户取消，退出')
        return False

    # 处理已全部完成 —— 必须在弹出重启确认窗之前完成 langversion 赋值：
    # 用户选"是"会立即重启、脚本进程被杀，若放在重启指令之后将永远来不及赋值。
    refresh_langversion()

    done_msg = MSG_DONE % (total, translated)
    if auto_yes:
        # 调试模式不弹重启确认，也不真正重启
        log('调试模式完成：%s' % done_msg.replace('\n', ' '))
        return True
    if not show_yesno(done_msg):
        log('用户选择下次重启生效，退出')
        return True
    log('用户选择立即重启，执行 %s' % REBOOT_COMMAND)
    xbmc.executebuiltin(REBOOT_COMMAND)
    return True


def main():
    log('脚本启动')
    args = sys.argv[1:] if len(sys.argv) > 1 else []
    log('args: %s' % args)

    test_limit = 0
    auto_yes = False
    manual_mode = False
    for a in args:
        key = str(a).lower()
        if key == 'manual':
            manual_mode = True
            continue
        m = re.match(r'^test(\d*)$', key)
        if m:
            auto_yes = True
            test_limit = int(m.group(1)) if m.group(1) else 3

    try:
        run_start(test_limit=test_limit, auto_yes=auto_yes, manual_mode=manual_mode)
    except Exception as e:
        log('执行异常: %s' % e, xbmc.LOGERROR)
        show_ok('执行过程中发生错误：%s' % e)
    # langversion 赋值已在 run_start 内部、重启确认窗之前完成（见各 return True 分支），
    # 这样用户选"是"立即重启时赋值也不会丢失。main 不再重复调用。
    log('脚本结束')


if __name__ == "__main__":
    main()

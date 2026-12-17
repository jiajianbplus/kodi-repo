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
"""上传 CoreELEC 系统日志到国内在线剪贴板。

每次随机选择一个服务商，失败后自动切换到另一个作为备份。
仅依赖 Kodi 内置 Python 标准库和 CoreELEC 自带的 curl。
"""

import json
import os
import random
import re
import subprocess

import xbmc
import xbmcgui

# 日志太大时只保留尾部（排障时尾部信息通常最有用）
MAX_LOG_BYTES = 2 * 1024 * 1024
CURL = '/usr/bin/curl'
CONNECT_TIMEOUT = 10
MAX_TIME = 45

ZXJTB_URL = 'https://zxjtb.com/'
CLIPBOARD_API = 'https://clipboard.im/api'
CLIPBOARD_SITE = 'https://clipboard.im'


class _Canceled(Exception):
    """用户在进度框中点了取消。"""


class _Progress(object):
    """Kodi 进度框封装：显示阶段进度并支持取消。"""

    def __init__(self):
        self.canceled = False
        self._dialog = xbmcgui.DialogProgress()
        try:
            self._dialog.create('日志上传', '正在准备上传...')
        except Exception:
            self._dialog = None

    def update(self, percent, message):
        if self._dialog is None:
            return
        try:
            self._dialog.update(max(0, min(100, int(percent))), str(message))
            if self._dialog.iscanceled():
                self.canceled = True
        except Exception:
            pass

    def close(self):
        if self._dialog is not None:
            try:
                self._dialog.close()
            except Exception:
                pass
            self._dialog = None


def _check(progress):
    """在阶段之间检查用户是否取消了上传。"""
    if progress is not None and progress.canceled:
        raise _Canceled()


def _log(message, level=None):
    """写入 Kodi 日志，方便排查上传失败原因。"""
    try:
        if level is None:
            level = xbmc.LOGINFO
        xbmc.log('[uploadlog] ' + str(message), level)
    except Exception:
        pass


def is_coreelec():
    """
    判断当前系统是否为 CoreELEC
    通过 Kodi 内置的系统版本信息标签进行判断
    """
    try:
        os_info = xbmc.getInfoLabel('System.OSVersionInfo')
        return 'coreelec' in os_info.lower()
    except Exception:
        return False


def _find_log_path():
    """定位 kodi.log，优先使用 Kodi 的 special://logpath。"""
    candidates = []
    try:
        import xbmcvfs
        candidates.append(xbmcvfs.translatePath('special://logpath/kodi.log'))
    except Exception:
        pass
    candidates.append(os.path.expanduser('~/.kodi/temp/kodi.log'))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return candidates[-1]


def _read_log():
    """读取日志并限制大小，返回 UTF-8 文本。"""
    path = _find_log_path()
    if not os.path.isfile(path):
        raise IOError('找不到日志文件: ' + path)

    with open(path, 'rb') as f:
        data = f.read()

    truncated = len(data) > MAX_LOG_BYTES
    if truncated:
        data = data[-MAX_LOG_BYTES:]

    text = data.decode('utf-8', 'replace')
    if truncated:
        text = '[日志超过 %d 字节，仅上传最后 %d 字节]\n' % (
            MAX_LOG_BYTES, MAX_LOG_BYTES) + text
    _log('日志大小: %d 字节%s' % (len(data), '（已截断）' if truncated else ''))
    return text


def _curl(args, stdin_data=None):
    """调用 curl，返回 (returncode, stdout, stderr)。"""
    cmd = [CURL, '-sS', '-L', '-f',
           '--connect-timeout', str(CONNECT_TIMEOUT),
           '--max-time', str(MAX_TIME)]
    cmd.extend(args)
    process = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if stdin_data is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE
    )
    stdout, stderr = process.communicate(stdin_data)
    return process.returncode, stdout, stderr


def _upload_zxjtb(text, progress=None, base=12):
    """保存到 zxjtb.com，返回分享链接。"""
    payload = os.path.join(
        os.path.dirname(_find_log_path()),
        'uploadlog_payload_%d.txt' % os.getpid()
    )
    try:
        with open(payload, 'wb') as f:
            f.write(text.encode('utf-8', 'replace'))

        _check(progress)
        if progress:
            progress.update(base, '正在连接并上传到 zxjtb.com...')
        code, stdout, stderr = _curl([
            '-F', 'action=create',
            '-F', 'content=<' + payload,
            ZXJTB_URL,
        ])

        body = stdout.decode('utf-8', 'replace')
        if code != 0:
            raise RuntimeError('curl 失败: ' + stderr.decode('utf-8', 'replace').strip())

        if progress:
            progress.update(base + 28, 'zxjtb.com 已响应，正在解析链接...')
        match = re.search(r'https://zxjtb\.com/index\.php\?id=\d+', body)
        if not match:
            raise RuntimeError('页面未返回识别码')
        return match.group(0)
    finally:
        try:
            if os.path.isfile(payload):
                os.remove(payload)
        except Exception:
            pass


def _clipboardim_put(name, text, progress=None, percent=None, message=None):
    """向指定剪贴板写入文本（覆盖式写入，text 为空即清空）。"""
    if progress is not None and message:
        _check(progress)
        progress.update(percent, message)

    payload = json.dumps(
        {'text_content': text}, ensure_ascii=False
    ).encode('utf-8')
    code, stdout, stderr = _curl([
        '-X', 'PUT',
        '-H', 'Content-Type: application/json',
        '--data-binary', '@-',
        CLIPBOARD_API + '/clipboard/' + name,
    ], stdin_data=payload)
    if code != 0:
        raise RuntimeError('写入失败: ' + stderr.decode('utf-8', 'replace').strip())


def _clipboardim_read(name, progress=None, percent=None, message=None):
    """回读指定剪贴板的文本内容。"""
    if progress is not None and message:
        _check(progress)
        progress.update(percent, message)

    code, stdout, stderr = _curl([CLIPBOARD_API + '/clipboard/' + name])
    if code != 0:
        raise RuntimeError('读取失败: ' + stderr.decode('utf-8', 'replace').strip())
    data = json.loads(stdout.decode('utf-8', 'replace'))
    return data.get('text_content', '')


def _upload_clipboardim(text, progress=None, base=12):
    """保存到 clipboard.im，返回分享链接。"""
    if progress:
        _check(progress)
        progress.update(base, '正在连接 clipboard.im...')
    code, stdout, stderr = _curl([CLIPBOARD_API + '/clipboard/generate'])
    if code != 0:
        raise RuntimeError('获取识别码失败: ' + stderr.decode('utf-8', 'replace').strip())

    name = json.loads(stdout.decode('utf-8', 'replace')).get('clip_name', '')
    if not re.match(r'^[A-Za-z0-9_-]{3,}$', name):
        raise RuntimeError('识别码无效: ' + str(name))

    # 上传前检查：该识别码下若已有文本，先清空，避免文本累积
    try:
        existing = _clipboardim_read(
            name, progress, base + 5, '正在检查剪贴板已有内容...')
        if existing:
            _log('clipboard.im 检测到已有文本(%d 字符)，先清空' % len(existing),
                 xbmc.LOGWARNING)
            _clipboardim_put(
                name, '', progress, base + 8, '正在清空原有文本...')
    except _Canceled:
        raise
    except Exception as e:
        # 全新识别码通常读不到内容；检查失败不阻断上传，仅记录
        _log('检查已有文本失败: ' + str(e), xbmc.LOGWARNING)

    _clipboardim_put(name, text, progress, base + 13, '正在上传日志到 clipboard.im...')

    # 回读校验：确认写入内容与本次日志完全一致（没有旧内容残留）
    saved = _clipboardim_read(name, progress, base + 24, '正在校验上传结果...')
    if saved != text:
        _log('回读内容不一致，清空后重试', xbmc.LOGWARNING)
        _clipboardim_put(name, '', progress, base + 28, '校验未通过，正在清空重写...')
        _clipboardim_put(name, text, progress, base + 31, '正在重新上传日志...')
        saved = _clipboardim_read(name, progress, base + 36, '正在再次校验...')
        if saved != text:
            raise RuntimeError('校验失败: 服务端内容与本次日志不一致（可能仍有旧文本）')

    return CLIPBOARD_SITE + '/' + name


def upload_log():
    # 1. 判断当前系统是否为 CoreELEC
    if not is_coreelec():
        xbmcgui.Dialog().ok('系统提示', '当前系统不是CoreELEC系统，不支持该指令')
        return  # 终止并退出脚本

    progress = None
    result_url = None
    provider_name = None
    errors = []

    # 2. 读取日志（进度框在检查系统后立即出现，避免点击后长时间无反馈）
    try:
        progress = _Progress()
        try:
            log_text = _read_log()
        except Exception as e:
            _log('读取日志异常: ' + str(e), xbmc.LOGERROR)
            errors.append('读取日志: ' + str(e))
            log_text = None

        if log_text is not None:
            size_kb = len(log_text.encode('utf-8', 'replace')) / 1024.0
            progress.update(8, '日志读取完成 (%.0f KB)' % size_kb)

            # 3. 随机排序：先随机用一个，失败再用另一个
            providers = [
                ('zxjtb.com', _upload_zxjtb),
                ('clipboard.im', _upload_clipboardim),
            ]
            random.shuffle(providers)

            for index, (name, uploader) in enumerate(providers):
                base = 12 if index == 0 else 55
                progress.update(base, '正在尝试 ' + name + '...')
                try:
                    url = uploader(log_text, progress, base)
                    if url:
                        result_url = url
                        provider_name = name
                        break
                    errors.append(name + ': 未返回有效链接')
                except _Canceled:
                    break
                except Exception as e:
                    detail = str(e).strip() or e.__class__.__name__
                    _log(name + ' 上传失败: ' + detail, xbmc.LOGWARNING)
                    errors.append(name + ': ' + detail[:120])

            if not progress.canceled:
                progress.update(100, '上传完成' if result_url else '上传失败')
    finally:
        if progress is not None:
            progress.close()

    # 4. 结果提示（进度框关闭后再弹窗，避免两个窗口叠加）
    if progress is not None and progress.canceled:
        _log('用户取消上传')
        try:
            xbmcgui.Dialog().notification('日志上传', '已取消上传')
        except Exception:
            pass
        return

    if result_url:
        message = '已将你的系统日志上传到如下网址：\n{}'.format(result_url)
        if errors:
            message += '\n（首选站点失败：{}）'.format('；'.join(errors))
        _log('上传成功: ' + result_url)
        xbmcgui.Dialog().ok('日志上传提示', message)
    else:
        _log('全部上传失败: ' + ' | '.join(errors), xbmc.LOGERROR)
        xbmcgui.Dialog().ok('日志上传提示', '日志上传失败：\n' + '\n'.join(errors))


if __name__ == '__main__':
    upload_log()
    # 脚本执行完毕后自动退出关闭

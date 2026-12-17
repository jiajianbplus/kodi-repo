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
import xbmc
import xbmcgui
import xbmcvfs
import json
import os
import re
import sys
import xml.etree.ElementTree as ET

TARGET_NAME = "播放记录"
HEADER = "影视分库管理"
LOG_TAG = "[favrecord] "

# Skin.SelectBool(31400, 31448|fusefav, 31401|bigthumb, 31402|smallthumb, 31403|TextTitle)
# 对应的四个布尔皮肤设置；start 模式下需要静默选中 bigthumb（其余为否）。
SELECT_BOOL_SETTINGS = ("fusefav", "bigthumb", "smallthumb", "TextTitle")
SELECT_BOOL_CHOICE = "bigthumb"


def _get_log_level():
    """兼容不同 Kodi 版本：新版没有 LOGNOTICE，优先使用 LOGINFO。"""
    for name in ("LOGINFO", "LOGNOTICE", "LOGWARNING", "LOGERROR"):
        level = getattr(xbmc, name, None)
        if level is not None:
            return level
    return 2  # 兜底数值，对应 Kodi 的 NOTICE/INFO 级别


LOG_LEVEL = _get_log_level()


def log(message):
    """把运行过程写入 Kodi 日志。"""
    xbmc.log(LOG_TAG + str(message), LOG_LEVEL)


def read_favourites(path):
    """读取 favourites.xml 内容；文件不存在或读取失败时返回空字符串。"""
    try:
        if xbmcvfs.exists(path):
            with open(path, 'r', encoding='utf-8') as f:
                return f.read()
    except Exception as e:
        log("读取 favourites.xml 失败: {}".format(e))
    return ""


def has_target_entry(content):
    """检查内容中是否包含 name="播放记录" 的条目。"""
    return bool(re.search(r'name\s*=\s*"{}"'.format(re.escape(TARGET_NAME)), content))


def move_target_to_top(path):
    """把 name="播放记录" 的 favourite 节点移到 favourites.xml 的第一个。

    Kodi 没有提供移动收藏夹顺序的 JSON-RPC / 内置函数，顺序由 xml 中节点顺序决定。
    仅在添加成功后调用，失败只写日志，不影响后续皮肤字符串设置。
    """
    try:
        tree = ET.parse(path)
        root = tree.getroot()
        nodes = [node for node in list(root)
                 if node.tag == "favourite" and node.get("name") == TARGET_NAME]
        if not nodes:
            log("未在 favourites.xml 中找到可移动的“{}”节点".format(TARGET_NAME))
            return False

        node = nodes[0]
        fav_nodes = [child for child in list(root) if child.tag == "favourite"]
        if fav_nodes and fav_nodes[0] is node:
            log("“{}”已在收藏夹首位，无需移动".format(TARGET_NAME))
            return True

        root.remove(node)
        root.insert(0, node)

        tmp_path = path + ".favrecord.tmp"
        tree.write(tmp_path, encoding="utf-8", xml_declaration=False)
        os.replace(tmp_path, path)
        log("已将“{}”移动到收藏夹首位".format(TARGET_NAME))
        return True
    except Exception as e:
        log("移动“{}”到收藏夹首位失败: {}".format(TARGET_NAME, e))
        return False


def set_skin_string(value):
    """设置皮肤字符串 favrecord，并记录到日志。"""
    xbmc.executebuiltin("Skin.SetString(favrecord,{})".format(value))
    log("Skin.SetString(favrecord,{}) 已执行".format(value))


def set_skin_bool(setting, value):
    """静默设置皮肤布尔值，并记录到日志。"""
    text = "true" if value else "false"
    xbmc.executebuiltin("Skin.SetBool({},{})".format(setting, text))
    log("Skin.SetBool({},{}) 已执行".format(setting, text))


def apply_select_bool_choice():
    """等价于在 Skin.SelectBool(31400, ...) 中选中 bigthumb：bigthumb 为真，其余为否。

    Skin.SelectBool 本身会弹出选择窗口且不支持直接指定选中项，
    因此这里直接设置布尔值，以保持 start 模式完全静默。
    """
    for setting in SELECT_BOOL_SETTINGS:
        set_skin_bool(setting, setting == SELECT_BOOL_CHOICE)
    log("Skin.SelectBool(31400, 31448|fusefav, 31401|bigthumb, 31402|smallthumb, "
        "31403|TextTitle) 已静默选中 bigthumb：bigthumb=true，其余=false")


def is_start_mode():
    """判断是否以 start 参数运行（例如 RunScript(script.xxx,start)）。"""
    return any(str(arg).lower() == "start" for arg in sys.argv)


def main(start_mode=False):
    if start_mode:
        log("脚本以 start 参数运行，使用静默模式（不弹窗）")

    # 获取 favourites.xml 的物理路径
    fav_path = xbmcvfs.translatePath("special://userdata/favourites.xml")

    # 读取文件内容
    content = read_favourites(fav_path)

    # 检查是否已存在 "播放记录"
    # 使用正则匹配 name="播放记录"，避免 XML 命名空间问题
    if has_target_entry(content):
        if start_mode:
            log("收藏夹中已存在“{}”条目，跳过添加".format(TARGET_NAME))
        else:
            xbmcgui.Dialog().ok(HEADER, "影视分库（收藏夹）中已包含“播放记录”条目，无需重复添加！")
    else:
        # 执行添加操作
        payload = {
            "jsonrpc": "2.0",
            "method": "Favourites.AddFavourite",
            "params": {
                "title": TARGET_NAME,
                "type": "script",
                "path": "special://skin/scripts/history.py",
                "thumbnail": "special://skin/media/record.png"
            },
            "id": 1
        }

        try:
            response = xbmc.executeJSONRPC(json.dumps(payload))
            if start_mode:
                log("Favourites.AddFavourite 返回: {}".format(response))
        except Exception as e:
            log("调用 Favourites.AddFavourite 异常: {}".format(e))

        # 等待文件系统同步
        xbmc.sleep(1500)

        # 再次读取验证
        verify_content = read_favourites(fav_path)

        if has_target_entry(verify_content):
            # 添加成功后，把“播放记录”上移到收藏夹第一个
            move_target_to_top(fav_path)
            if start_mode:
                log("“{}”已添加至收藏夹".format(TARGET_NAME))
            else:
                xbmcgui.Dialog().ok(HEADER, "已将“播放记录”添加至影视分库（收藏夹）中！")
        else:
            if start_mode:
                log("“{}”添加失败，未在 favourites.xml 中找到该条目".format(TARGET_NAME))
            else:
                xbmcgui.Dialog().ok(HEADER, "添加失败！请排查原因！")

    if start_mode:
        # 按最终结果设置皮肤字符串并写入日志，不弹出任何确认/错误窗口
        final_content = read_favourites(fav_path)
        if has_target_entry(final_content):
            # 每次 start 运行都确保“播放记录”位于首位（幂等）
            move_target_to_top(fav_path)
            set_skin_string(1)
            apply_select_bool_choice()
            log("确认 favourites.xml 中存在“{}”条目，favrecord 已设为 1".format(TARGET_NAME))
        else:
            set_skin_string(0)
            log("确认 favourites.xml 中不存在“{}”条目，favrecord 已设为 0".format(TARGET_NAME))


if __name__ == '__main__':
    main(start_mode=is_start_mode())
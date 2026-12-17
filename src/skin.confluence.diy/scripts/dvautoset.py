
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
import sys
import os
import time
import json
import xbmc
import xbmcgui

# 定义日志标签，方便在kodi.log中过滤
LOG_TAG = "[DV-OPTIMIZE]"

def log(msg, level=xbmc.LOGINFO):
    """封装日志输出函数"""
    xbmc.log(f"{LOG_TAG} {msg}", level)

def get_setting(setting_name):
    """通过JSON-RPC获取Kodi设置项的值"""
    try:
        request = json.dumps({
            "jsonrpc": "2.0",
            "method": "Settings.GetSettingValue",
            "params": {"setting": setting_name},
            "id": 1
        })
        response = xbmc.executeJSONRPC(request)
        result = json.loads(response)
        if 'result' in result and 'value' in result['result']:
            value = result['result']['value']
            # log(f"读取设置 [{setting_name}] 成功: {value}") # 可选：开启此项会非常刷屏，建议仅在调试时开启
            return value
    except Exception as e:
        log(f"读取设置 [{setting_name}] 异常: {str(e)}", xbmc.LOGERROR)
    return None

def set_setting(setting_name, value):
    """通过JSON-RPC设置Kodi设置项的值"""
    log(f"正在写入设置 [{setting_name}] = {value}")
    request = json.dumps({
        "jsonrpc": "2.0",
        "method": "Settings.SetSettingValue",
        "params": {"setting": setting_name, "value": value},
        "id": 1
    })
    xbmc.executeJSONRPC(request)

def trigger_dvtype_detect():
    """执行dvtype.py检测脚本"""
    log("触发 dvtype.py 检测脚本")
    xbmc.executebuiltin('RunScript(special://skin/scripts/dvtype.py,detect)')

def check_and_optimize(target_settings, special_logic=None, is_option_mode=False):
    """
    检查设置项是否符合要求。
    """
    log(f"开始检查设置项 (Mode: {'Option' if is_option_mode else 'Start'})")
    needs_optimize = False
    
    # 检查常规设置项
    for key, val in target_settings.items():
        current = get_setting(key)
        
        # 如果读取失败 (current is None)，视为相符，跳过此项检查
        if current is None:
            log(f"设置项 [{key}] 读取失败(None)，视为符合，跳过检查")
            continue
            
        if isinstance(val, list):
            if current not in val:
                log(f"设置项 [{key}] 不符合: 当前值={current}, 期望值(列表)={val}")
                needs_optimize = True
                break
            else:
                log(f"设置项 [{key}] 符合: 当前值={current}")
        else:
            if current != val:
                log(f"设置项 [{key}] 不符合: 当前值={current}, 期望值={val}")
                needs_optimize = True
                break
            else:
                log(f"设置项 [{key}] 符合: 当前值={current}")
                
    # 检查特殊逻辑
    if special_logic and not needs_optimize:
        log("执行特殊逻辑检查...")
        if special_logic():
            log("特殊逻辑判定需要优化")
            needs_optimize = True
        else:
            log("特殊逻辑判定无需优化")
            
    dialog = xbmcgui.Dialog()
    
    if not needs_optimize:
        log("所有检查通过，无需优化")
        # 情况A: 设置已符合最优化
        if is_option_mode:
            dialog.ok("杜比视界设置检查", "当前杜比视界基本设置项为最优化设置，无需修改！")
            xbmc.executebuiltin('RunScript(special://skin/scripts/dvoption.py,set)')
        else:
            trigger_dvtype_detect()
        return
        
    # 情况B: 设置不符合最优化
    log("检测到设置不符合最优标准，准备询问用户")
    msg = "检测到你的杜比视界关键设置项并非最优设置! \n选择“是”一键完成设置，选择“否”无需理会。\n(可以在设置中关闭开机检测)。"
    
    if dialog.yesno("杜比视界设置优化", msg):
        log("用户选择：是，开始应用优化")
        # 应用常规设置
        for key, val in target_settings.items():
            current = get_setting(key)
            
            if current is None:
                continue

            if isinstance(val, list):
                if current not in val:
                    set_setting(key, val[0])
            else:
                if current != val:
                    set_setting(key, val)
                    
        # 应用特殊逻辑设置
        if special_logic:
            log("应用特殊逻辑设置")
            special_logic(apply=True)
            
        dialog.ok("设置完成", "已完成杜比视界关键设置项最优化！")
        log("优化完成，触发后续检测")
        trigger_dvtype_detect()
    else:
        log("用户选择：否，跳过优化")
        trigger_dvtype_detect()

def main():
    log("--- 脚本启动 ---")
    
    # 1. 检查参数
    if len(sys.argv) < 2:
        log("错误: 缺少参数，退出")
        sys.exit()
        
    arg = sys.argv[1]
    log(f"接收到参数: {arg}")
    
    # 2. 延时2秒 (仅针对start参数)
    if arg == 'start':
        log("Start模式: 延时2秒等待系统稳定")
        time.sleep(2)
    elif arg != 'option':
        log(f"未知参数: {arg}，退出")
        sys.exit()

    # 3. 确认 /etc/os-release 文件是否存在
    os_release_path = '/etc/os-release'
    if not os.path.exists(os_release_path):
        log(f"警告: 文件 {os_release_path} 不存在")
        if arg == 'start':
            trigger_dvtype_detect()
        sys.exit()

    # 读取 PRETTY_NAME
    pretty_name = ""
    try:
        with open(os_release_path, 'r', encoding='utf-8') as f:
            for line in f:
                if line.startswith('PRETTY_NAME='):
                    pretty_name = line.split('=', 1)[1].strip().strip('"')
                    log(f"读取到系统名称: {pretty_name}")
                    break
    except Exception as e:
        log(f"读取系统名称异常: {str(e)}")
        if arg == 'start':
            trigger_dvtype_detect()
        sys.exit()

    if not pretty_name:
        log("警告: 未能获取有效的系统名称")
        if arg == 'start':
            trigger_dvtype_detect()
        sys.exit()

    pretty_name_lower = pretty_name.lower()
    
    # 【新增逻辑】如果包含 "forbxy"，直接退出
    if 'forbxy' in pretty_name_lower:
        log(f"检测到 forbxy 系统 ({pretty_name})，跳过优化逻辑并退出")
        # 即使是 start 模式，如果是 forbxy 系统也直接退出，不触发后续检测
        sys.exit()

    # 如果包含 "official" 或 "nightly"，直接退出
    if 'official' in pretty_name_lower or 'nightly' in pretty_name_lower:
        log(f"检测到官方/夜间版系统 ({pretty_name})，跳过优化逻辑")
        if arg == 'start':
            trigger_dvtype_detect()
        sys.exit()

    # 4. 确认是否包含 "F9"、"F10" 或 "X10"
    is_f9 = 'f9' in pretty_name_lower or 'f10' in pretty_name_lower or 'x10' in pretty_name_lower
    log(f"设备型号判断: is_f9_like = {is_f9} (包含 F9/F10/X10)")
    
    # 获取 System.SupportedHDRTypes 并判断是否包含 "Vision"
    hdr_types = xbmc.getInfoLabel('System.SupportedHDRTypes').lower()
    has_vision = 'vision' in hdr_types
    log(f"HDR支持类型: {hdr_types}, 包含Vision: {has_vision}")

    # 定义各情况的示范设置项
    target_1_1 = {
        "coreelec.amlogic.dolbyvision.mode": 1,
        "coreelec.amlogic.dolbyvision.type": 0,
        "coreelec.amlogic.dolbyvision.vsvdb.inject": False,
        "coreelec.amlogic.dolbyvision.vs10.sdr8": 5,
        "coreelec.amlogic.dolbyvision.vs10.sdr10": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdr10": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdr10plus": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdrhlg": 5,
        "coreelec.amlogic.dolbyvision.vs10.dv": 0,
        "videoplayer.convertdovi": 0
    }

    target_1_2 = {
        "coreelec.amlogic.dolbyvision.mode": 1,
        "coreelec.amlogic.dolbyvision.type": 2,
        "coreelec.amlogic.dolbyvision.vsvdb.inject": True,
        "coreelec.amlogic.dolbyvision.vsvdb.colour.space": 1,
        "coreelec.amlogic.dolbyvision.vsvdb.min.luminance": 1,
        "coreelec.amlogic.dolbyvision.vs10.sdr8": 5,
        "coreelec.amlogic.dolbyvision.vs10.sdr10": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdr10": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdr10plus": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdrhlg": 5,
        "coreelec.amlogic.dolbyvision.vs10.dv": 0,
        "videoplayer.convertdovi": 0
    }

    target_2_1 = {
        "coreelec.amlogic.dolbyvision.mode": 1,
        "coreelec.amlogic.dolbyvision.type": 0,
        "coreelec.amlogic.dolbyvision.vs10.sdr8": 5,
        "coreelec.amlogic.dolbyvision.vs10.sdr10": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdr10": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdr10plus": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdrhlg": 5,
        "coreelec.amlogic.dolbyvision.vs10.dv": 0,
        "videoplayer.convertdovi": 0
    }

    target_2_2 = {
        "coreelec.amlogic.dolbyvision.mode": 1,
        "coreelec.amlogic.dolbyvision.type": [2, 4], 
        "coreelec.amlogic.dolbyvision.vsvdb.inject": True,
        "coreelec.amlogic.dolbyvision.vsvdb.colour.space": 1,
        "coreelec.amlogic.dolbyvision.vs10.sdr8": 5,
        "coreelec.amlogic.dolbyvision.vs10.sdr10": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdr10": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdr10plus": 5,
        "coreelec.amlogic.dolbyvision.vs10.hdrhlg": 5,
        "coreelec.amlogic.dolbyvision.vs10.dv": 0,
        "videoplayer.convertdovi": 0
    }

    # 特殊逻辑定义
    def special_logic_1_2(apply=False):
        current_max = get_setting("coreelec.amlogic.dolbyvision.vsvdb.max.luminance")
        if current_max is None:
            log("特殊逻辑1.2: max.luminance 读取失败，视为符合")
            return False
        log(f"特殊逻辑1.2: 当前 max.luminance = {current_max}")
        if current_max < 25:
            log(f"特殊逻辑1.2: 值 < 25，需要优化")
            if apply:
                set_setting("coreelec.amlogic.dolbyvision.vsvdb.max.luminance", 25)
                set_setting("coreelec.amlogic.dolbyvision.vsvdb.payload", "490BC85698A953")
            return True
        return False

    def special_logic_2_2(apply=False):
        current_max = get_setting("coreelec.amlogic.dolbyvision.vsvdb.max.luminance")
        if current_max is None:
            log("特殊逻辑2.2: max.luminance 读取失败，视为符合")
            return False
        log(f"特殊逻辑2.2: 当前 max.luminance = {current_max}")
        if current_max < 4000:
            log(f"特殊逻辑2.2: 值 < 4000，需要优化")
            if apply:
                set_setting("coreelec.amlogic.dolbyvision.vsvdb.max.luminance", 4000)
            return True
        return False

    # 5. 根据条件分发执行
    is_option_mode = (arg == 'option')
    
    log(f"进入分支判断: is_f9_like={is_f9}, has_vision={has_vision}")
    
    if not is_f9:
        if has_vision:
            log("匹配场景: 1.1 (非F9系列, 原生支持DV)")
            check_and_optimize(target_1_1, is_option_mode=is_option_mode)
        else:
            log("匹配场景: 1.2 (非F9系列, 非原生支持DV)")
            check_and_optimize(target_1_2, special_logic_1_2, is_option_mode=is_option_mode)
    else:
        if has_vision:
            log("匹配场景: 2.1 (F9/F10/X10系列, 原生支持DV)")
            check_and_optimize(target_2_1, is_option_mode=is_option_mode)
        else:
            log("匹配场景: 2.2 (F9/F10/X10系列, 非原生支持DV)")
            check_and_optimize(target_2_2, special_logic_2_2, is_option_mode=is_option_mode)

if __name__ == '__main__':
    main()
    sys.exit()
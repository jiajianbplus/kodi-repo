import os
import shutil
import sys

def log_message(msg):
    """智能日志输出：如果在Kodi环境中使用xbmc.log，否则使用print"""
    try:
        import xbmc
        xbmc.log(f"CleanLan: {msg}", level=xbmc.LOGINFO)
    except ImportError:
        print(f"[CleanLan] {msg}")

def notify_user(heading, message):
    """智能通知：如果在Kodi环境中弹出窗口，否则打印到控制台"""
    try:
        import xbmcgui
        xbmcgui.Dialog().notification(
            heading=heading,
            message=message,
            icon=xbmcgui.NOTIFICATION_INFO,
            time=5000
        )
    except ImportError:
        print(f"\n--- 结果通知 ---")
        print(f"标题: {heading}")
        print(f"内容: {message}")
        print("------------------\n")

def clean_language_folders():
    # 定义路径，优先使用环境变量或默认路径
    addons_path = '/storage/.kodi/addons/'
    
    if not os.path.exists(addons_path):
        log_message("错误: 找不到 addons 目录")
        notify_user("清理失败", "找不到 addons 目录")
        return

    log_message(f"开始扫描目录: {addons_path}")
    
    language_dirs = []
    
    # 逐层查找所有名为 'language' 的文件夹
    for root, dirs, files in os.walk(addons_path):
        # 检查当前目录名是否为 language (不区分大小写)
        if os.path.basename(root).lower() == 'language':
            language_dirs.append(root)
            
    if not language_dirs:
        log_message("未找到任何 language 文件夹")
        notify_user("清理完成", "未找到需要处理的 language 文件夹")
        return

    log_message(f"找到 {len(language_dirs)} 个 language 文件夹")
    
    deleted_count = 0
    error_count = 0

    # 逐个处理找到的 language 文件夹
    for lang_dir in language_dirs:
        try:
            items = os.listdir(lang_dir)
            for item in items:
                item_path = os.path.join(lang_dir, item)
                
                # 仅处理文件夹
                if os.path.isdir(item_path):
                    item_name_lower = item.lower()
                    
                    # 判断是否保留：名字中必须包含 'en_gb' 或 'zh_cn'
                    if 'en_gb' not in item_name_lower and 'zh_cn' not in item_name_lower:
                        try:
                            shutil.rmtree(item_path)
                            deleted_count += 1
                            log_message(f"已删除: {item_path}")
                        except Exception as e:
                            error_count += 1
                            log_message(f"删除失败: {item_path}, 错误: {str(e)}")
        except Exception as e:
            log_message(f"读取目录失败: {lang_dir}, 错误: {str(e)}")
            continue

    # 构建最终消息
    msg = f'成功清理 {deleted_count} 个语言文件夹'
    if error_count > 0:
        msg += f'，{error_count} 个删除失败'
        
    log_message(msg)
    notify_user("语言包清理完成", msg)

if __name__ == '__main__':
    clean_language_folders()
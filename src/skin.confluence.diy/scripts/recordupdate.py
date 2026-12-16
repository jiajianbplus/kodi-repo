import os
import re
import json
import time
import shutil
import zipfile
import tempfile
import sys
from urllib.request import Request, urlopen
import xbmc
import xbmcgui
import xbmcvfs
import base64
import traceback

SKIN_ADDON_ID = "skin.confluence.diy"
TOTAL_EXPECTED_SIZE = 25 * 1024 * 1024

IS_ANDROID = xbmc.getCondVisibility("System.Platform.Android")

if IS_ANDROID:
    DOWNLOAD_DIR = xbmcvfs.translatePath("special://home/downloads/")
    CACHE_DIR = xbmcvfs.translatePath("special://temp/")  # 使用Kodi的临时目录
else:
    DOWNLOAD_DIR = "/storage/downloads/"
    CACHE_DIR = tempfile.gettempdir()

DEBUG_ARCHIVE_DIR = os.path.join(DOWNLOAD_DIR, "skin_update_debug")

def init_directories():
    try:
        if IS_ANDROID:
            if not xbmcvfs.exists(DOWNLOAD_DIR):
                xbmcvfs.mkdirs(DOWNLOAD_DIR)
            if not xbmcvfs.exists(DEBUG_ARCHIVE_DIR):
                xbmcvfs.mkdirs(DEBUG_ARCHIVE_DIR)
            if not xbmcvfs.exists(CACHE_DIR):
                xbmcvfs.mkdirs(CACHE_DIR)
        else:
            if not os.path.exists(DOWNLOAD_DIR):
                os.makedirs(DOWNLOAD_DIR, exist_ok=True)
            if not os.path.exists(DEBUG_ARCHIVE_DIR):
                os.makedirs(DEBUG_ARCHIVE_DIR, exist_ok=True)
            if not os.path.exists(CACHE_DIR):
                os.makedirs(CACHE_DIR, exist_ok=True)
    except Exception as e:
        xbmc.log(f"[Skin Update] 初始化目录失败: {str(e)}, 异常详情: {traceback.format_exc()}", xbmc.LOGERROR)

init_directories()

def decode_base64_url(encoded_url):
    try:
        padding = 4 - len(encoded_url) % 4
        if padding != 4:
            encoded_url += '=' * padding
        decoded_bytes = base64.b64decode(encoded_url)
        decoded_url = decoded_bytes.decode('utf-8')
        return decoded_url
    except Exception as e:
        xbmc.log(f"[Skin Update] Base64解码失败: {encoded_url[:20]}..., 异常: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
        return None

PRIMARY_VER_URL = "aHR0cHM6Ly9naXRlZS5jb20vY2UtZmFucy9taW5zay1za2luL3Jhdy9tYXN0ZXIvbWluc2stc2tpbi92ZXJzaW9ubmV3LnR4dA=="
BACKUP_VER_BASE_URL = "aHR0cHM6Ly9odWIuZ2l0bWlycm9yLmNvbS9odHRwczovL3Jhdy5naXRodWJ1c2VyY29udGVudC5jb20vYml1YW5iL01JTlNLLVNLSU4vbWFpbi9yZXNvdXJjZS92ZXJzaW9uLnR4dA=="

PRIMARY_DL_PRE_URL = "aHR0cHM6Ly9naXRlZS5jb20vY2UtZmFucy9taW5zay1za2luL3Jhdy9tYXN0ZXIvbWluc2stc2tpbi9za2luLmNvbmZsdWVuY2UubWluc2st"
BACKUP_DL_PRE_URL = "aHR0cHM6Ly9odWIuZ2l0bWlycm9yLmNvbS9odHRwczovL3Jhdy5naXRodWJ1c2VyY29udGVudC5jb20vYml1YW5iL01JTlNLLVNLSU4vbWFpbi9yZXNvdXJjZS9za2luLmNvbmZsdWVuY2UubWluc2st"

DL_BASE_SUFFIX = ".zip"
SPLIT_SUFFIXES = ["001", "002", "003"]

ADDONS_DIR = xbmcvfs.translatePath("special://home/addons/")
SKIN_DIR = os.path.join(ADDONS_DIR, SKIN_ADDON_ID)

def clean_up_files(file_list):
    for file_path in file_list:
        try:
            if IS_ANDROID:
                # 在Android平台上，检查文件是否存在
                if xbmcvfs.exists(file_path):
                    # 检查是文件还是目录
                    try:
                        # 尝试使用xbmcvfs.Stat获取信息
                        stat_obj = xbmcvfs.Stat(file_path)
                        # 尝试获取st_mode来判断是文件还是目录
                        try:
                            mode = stat_obj.st_mode()
                        except AttributeError:
                            # 如果st_mode()不存在，则尝试其他方式
                            # 使用xbmcvfs.File对象来区分文件和目录
                            if xbmcvfs.File(file_path).read(1) is not None:
                                # 如果可以读取，说明是文件
                                xbmcvfs.delete(file_path)
                            else:
                                # 否则是目录
                                xbmcvfs.rmdir(file_path, force=True)
                        else:
                            # 根据mode判断是文件还是目录
                            import stat
                            if stat.S_ISDIR(mode):
                                xbmcvfs.rmdir(file_path, force=True)
                            else:
                                xbmcvfs.delete(file_path)
                    except:
                        # 如果上述方法都失败，尝试直接删除文件，如果失败再尝试删除目录
                        try:
                            xbmcvfs.delete(file_path)
                        except:
                            try:
                                xbmcvfs.rmdir(file_path, force=True)
                            except:
                                xbmc.log(f"[Skin Update] 无法删除文件或目录: {file_path}", xbmc.LOGWARNING)
            else:
                if os.path.exists(file_path):
                    if os.path.isfile(file_path):
                        os.remove(file_path)
                    elif os.path.isdir(file_path):
                        shutil.rmtree(file_path)
        except Exception as e:
            xbmc.log(f"[Skin Update] 清理文件失败: {file_path}, 异常: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGWARNING)

def get_current_skin_version():
    try:
        rpc_request = {
            "jsonrpc": "2.0",
            "method": "Addons.GetAddonDetails",
            "params": {"addonid": SKIN_ADDON_ID, "properties": ["version"]},
            "id": 1
        }
        response = xbmc.executeJSONRPC(json.dumps(rpc_request))
        result = json.loads(response)
        if "result" in result and "addon" in result["result"]:
            return result["result"]["addon"]["version"]
        return None
    except Exception as e:
        xbmc.log(f"[Skin Update] 获取当前皮肤版本失败: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
        return None

def get_versions_from_url(encoded_url, add_timestamp=False):
    try:
        url = decode_base64_url(encoded_url)
        if not url:
            xbmc.log(f"[Skin Update] 无法解码URL: {encoded_url[:20]}...", xbmc.LOGERROR)
            return None
            
        if add_timestamp:
            timestamp = int(time.time())
            separator = '&' if '?' in url else '?'
            url = f"{url}{separator}t={timestamp}"
            
        req = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urlopen(req, timeout=10) as response:
            content = response.read().decode('utf-8').strip()
            versions = []
            for line in content.splitlines():
                line = line.strip()
                if re.match(r'^\d+\.\d+\.\d+\.\d+$', line) or re.match(r'^\d+\.\d+\.\d+$', line):
                    versions.append(line)
            if versions:
                xbmc.log(f"[Skin Update] 从URL获取到版本: {versions}", xbmc.LOGINFO)
                return versions
        return None
    except Exception as e:
        xbmc.log(f"[Skin Update] 从URL获取版本失败: {encoded_url[:20]}..., 异常: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
        return None

def get_remote_versions_with_retry():
    max_retries = 2
    retry_delay = 20
    
    for attempt in range(max_retries):
        xbmc.log(f"[Skin Update] 尝试获取远程版本 (第 {attempt+1} 次)", xbmc.LOGINFO)
        primary_versions = get_versions_from_url(PRIMARY_VER_URL)
        if primary_versions:
            xbmc.log(f"[Skin Update] 成功从主源获取版本: {primary_versions}", xbmc.LOGINFO)
            return primary_versions, "primary"

        xbmc.log(f"[Skin Update] 主源获取失败，尝试备份源", xbmc.LOGINFO)
        backup_versions = get_versions_from_url(BACKUP_VER_BASE_URL, add_timestamp=True)
        if backup_versions:
            xbmc.log(f"[Skin Update] 成功从备份源获取版本: {backup_versions}", xbmc.LOGINFO)
            return backup_versions, "backup"

        if attempt < max_retries - 1:
            xbmc.log(f"[Skin Update] 等待 {retry_delay} 秒后重试", xbmc.LOGINFO)
            time.sleep(retry_delay)

    xbmc.log("[Skin Update] 所有版本获取尝试均失败", xbmc.LOGERROR)
    return None, None

def get_latest_version(versions):
    if not versions:
        xbmc.log("[Skin Update] 版本列表为空，无法获取最新版本", xbmc.LOGWARNING)
        return None
    latest = versions[0]
    for ver in versions[1:]:
        if compare_versions(ver, latest) > 0:
            latest = ver
    xbmc.log(f"[Skin Update] 最新版本: {latest}", xbmc.LOGINFO)
    return latest

def get_latest_split_urls(version, source_type):
    encoded_base_url = PRIMARY_DL_PRE_URL if source_type == "primary" else BACKUP_DL_PRE_URL
    base_url = decode_base64_url(encoded_base_url)
    if not base_url:
        xbmc.log(f"[Skin Update] 无法解码基础URL: {encoded_base_url[:20]}...", xbmc.LOGERROR)
        return None
        
    base_filename = f"{base_url}{version}{DL_BASE_SUFFIX}"
    
    split_urls = []
    for suffix in SPLIT_SUFFIXES:
        url = f"{base_filename}.{suffix}"
        split_urls.append(url)
    
    xbmc.log(f"[Skin Update] 构造的分片URLs: {split_urls}", xbmc.LOGINFO)
    return split_urls

def compare_versions(ver1, ver2):
    try:
        v1 = [int(p) for p in ver1.split('.')]
        v2 = [int(p) for p in ver2.split('.')]
        for i in range(max(len(v1), len(v2))):
            num1 = v1[i] if i < len(v1) else 0
            num2 = v2[i] if i < len(v2) else 0
            if num1 > num2:
                return 1
            elif num1 < num2:
                return -1
        return 0
    except Exception as e:
        xbmc.log(f"[Skin Update] 版本比较失败: {ver1} vs {ver2}, 异常: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
        return None

def get_file_size(file_path):
    """
    获取文件大小的统一方法，处理Android和非Android平台
    """
    try:
        if IS_ANDROID:
            # 对于Android平台，尝试不同的方法获取文件大小
            if xbmcvfs.exists(file_path):
                # 方法1: 尝试使用stat属性
                try:
                    stat_obj = xbmcvfs.Stat(file_path)
                    # 尝试获取文件大小的不同方法
                    size = getattr(stat_obj, 'st_size', None)
                    if size is not None:
                        return int(size)
                    
                    # 如果上面的方法失败，尝试另一种方法
                    size = getattr(stat_obj, 'st_size()', None)
                    if size is not None:
                        return int(size())
                        
                    # 最后尝试直接通过文件读取大小
                    with xbmcvfs.File(file_path) as f:
                        return f.size()
                except AttributeError:
                    # 如果属性不存在，使用xbmcvfs.File
                    with xbmcvfs.File(file_path) as f:
                        return f.size()
        else:
            # 非Android平台使用标准os.path
            if os.path.exists(file_path):
                return os.path.getsize(file_path)
    except Exception as e:
        xbmc.log(f"[Skin Update] 获取文件大小失败: {file_path}, 异常: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGWARNING)
        return 0
    return 0

def download_all_parts(split_urls, version, download_dir):
    try:
        if IS_ANDROID:
            if not xbmcvfs.exists(download_dir):
                xbmcvfs.mkdirs(download_dir)
        else:
            os.makedirs(download_dir, exist_ok=True)
        
        total_files = len(split_urls)
        downloaded_files = []
        total_downloaded = 0
        dialog = xbmcgui.DialogProgress()
        dialog.create("皮肤更新", f"准备下载...")
        
        for i, url in enumerate(split_urls, 1):
            filename = os.path.basename(url)
            save_path = os.path.join(download_dir, filename)
            
            # 使用新的get_file_size函数
            file_size = get_file_size(save_path)
            file_exists = file_size > 0
            
            if file_exists:
                # 文件已存在且非空，直接加入列表
                xbmc.log(f"[Skin Update] 文件已存在，跳过下载: {save_path} (大小: {file_size} bytes)", xbmc.LOGINFO)
                downloaded_files.append(save_path)
                continue
                
            xbmc.log(f"[Skin Update] 开始下载: {url}", xbmc.LOGINFO)
            try:
                req = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
                with urlopen(req) as response:
                    content_length = int(response.headers.get("Content-Length", 0))
                    downloaded_size = 0

                    with open(save_path, "wb") as out_file:
                        while True:
                            chunk = response.read(8192)
                            if not chunk:
                                break
                            out_file.write(chunk)
                            downloaded_size += len(chunk)
                            total_downloaded += len(chunk)
                            
                            if TOTAL_EXPECTED_SIZE > 0:
                                percent = min(int((total_downloaded / TOTAL_EXPECTED_SIZE) * 100), 100)
                            else:
                                percent = int((downloaded_size / content_length) * 100) if content_length > 0 else 0
                                
                            dialog.update(percent, f"下载中... {percent}%")
                            
                            if dialog.iscanceled():
                                dialog.close()
                                xbmcgui.Dialog().ok("下载取消", "您已取消下载。")
                                return downloaded_files

                    downloaded_files.append(save_path)
                    xbmc.log(f"[Skin Update] 下载完成: {save_path}, 大小: {downloaded_size} 字节", xbmc.LOGINFO)
            except Exception as e:
                xbmc.log(f"[Skin Update] 下载失败: {url}, 异常: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
                
        dialog.update(100, "下载完成，准备处理...")
        time.sleep(1)
        dialog.close()
        xbmc.log(f"[Skin Update] 总共下载了 {len(downloaded_files)} 个文件", xbmc.LOGINFO)
        return downloaded_files
        
    except Exception as e:
        xbmc.log(f"[Skin Update] 下载过程中发生异常: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
        try:
            dialog.close()
        except:
            pass
        return downloaded_files

def merge_split_files(split_files, output_path, version):
    try:
        version_archive_dir = os.path.join(DEBUG_ARCHIVE_DIR, version)
        if IS_ANDROID:
            if not xbmcvfs.exists(version_archive_dir):
                xbmcvfs.mkdirs(version_archive_dir)
        else:
            if not os.path.exists(version_archive_dir):
                os.makedirs(version_archive_dir, exist_ok=True)

        required_suffixes = set(SPLIT_SUFFIXES)
        found_suffixes = set()
        for file in split_files:
            for suffix in required_suffixes:
                if file.endswith(f".{suffix}"):
                    found_suffixes.add(suffix)
                    break
        missing = required_suffixes - found_suffixes
        if missing:
            xbmc.log(f"[Skin Update] 缺少分片文件: {missing}", xbmc.LOGERROR)
            return False, version_archive_dir

        def get_split_order(file_path):
            file_name = os.path.basename(file_path)
            for i, suffix in enumerate(SPLIT_SUFFIXES):
                if file_name.endswith(f".{suffix}"):
                    return i
            return 999

        split_files_sorted = sorted(split_files, key=get_split_order)

        archived_files = []
        for file in split_files_sorted:
            archive_path = os.path.join(version_archive_dir, os.path.basename(file))
            shutil.copy2(file, archive_path)
            archived_files.append(archive_path)

        merged_archive_path = os.path.join(version_archive_dir, f"merged_{version}{DL_BASE_SUFFIX}")
        with open(merged_archive_path, 'wb') as outfile:
            for file in archived_files:
                with open(file, 'rb') as infile:
                    while True:
                        chunk = infile.read(1024 * 1024)
                        if not chunk:
                            break
                        outfile.write(chunk)

        is_valid = zipfile.is_zipfile(merged_archive_path)
        xbmc.log(f"[Skin Update] ZIP文件验证结果: {is_valid}, 路径: {merged_archive_path}", xbmc.LOGINFO)
        
        shutil.copy2(merged_archive_path, output_path)
        xbmc.log(f"[Skin Update] 合并文件已保存到: {output_path}", xbmc.LOGINFO)
        return is_valid, version_archive_dir
            
    except Exception as e:
        xbmc.log(f"[Skin Update] 合并分片文件失败: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
        return False, None

def refresh_addon_database():
    try:
        xbmc.executebuiltin('UpdateLocalAddons')
        time.sleep(2)
        xbmc.log("[Skin Update] 插件数据库已刷新", xbmc.LOGINFO)
    except Exception as e:
        xbmc.log(f"[Skin Update] 刷新插件数据库失败: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)

def copy_override(src_dir, dst_dir):
    failed_files = []
    try:
        if IS_ANDROID:
            if not xbmcvfs.exists(dst_dir):
                xbmcvfs.mkdirs(dst_dir)
        else:
            if not os.path.exists(dst_dir):
                os.makedirs(dst_dir, exist_ok=True)

        for root, dirs, files in os.walk(src_dir):
            rel_path = os.path.relpath(root, src_dir)
            target_root = os.path.join(dst_dir, rel_path)
            
            if IS_ANDROID:
                if not xbmcvfs.exists(target_root):
                    xbmcvfs.mkdirs(target_root)
            else:
                if not os.path.exists(target_root):
                    os.makedirs(target_root, exist_ok=True)

            for file in files:
                src_file = os.path.join(root, file)
                dst_file = os.path.join(target_root, file)
                try:
                    if IS_ANDROID:
                        if xbmcvfs.exists(dst_file):
                            xbmcvfs.delete(dst_file)
                    else:
                        if os.path.exists(dst_file):
                            os.remove(dst_file)
                    shutil.copy2(src_file, dst_file)
                except Exception as e:
                    error_msg = f"{dst_file} (原因: {str(e)[:50]})"
                    failed_files.append(error_msg)
                    xbmc.log(f"[Skin Update] 复制文件失败: {error_msg}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)

        return True, failed_files
    except Exception as e:
        error_msg = f"整体复制失败: {str(e)}"
        xbmc.log(f"[Skin Update] 整体复制操作失败: {error_msg}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
        return False, [error_msg]

def create_custom_temp_directory(base_dir=None):
    """创建自定义临时目录"""
    try:
        if base_dir is None:
            base_dir = CACHE_DIR
        
        temp_dir = os.path.join(base_dir, f"skin_update_temp_{int(time.time())}_{os.getpid()}")
        
        if IS_ANDROID:
            if not xbmcvfs.exists(temp_dir):
                xbmcvfs.mkdirs(temp_dir)
        else:
            os.makedirs(temp_dir, exist_ok=True)
        
        xbmc.log(f"[Skin Update] 创建自定义临时目录: {temp_dir}", xbmc.LOGINFO)
        return temp_dir
    except Exception as e:
        xbmc.log(f"[Skin Update] 创建自定义临时目录失败: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
        return None

def remove_custom_temp_directory(temp_dir):
    """删除自定义临时目录"""
    try:
        if temp_dir and os.path.exists(temp_dir):
            if IS_ANDROID:
                xbmcvfs.rmdir(temp_dir, force=True)
            else:
                shutil.rmtree(temp_dir)
            xbmc.log(f"[Skin Update] 删除临时目录: {temp_dir}", xbmc.LOGINFO)
    except Exception as e:
        xbmc.log(f"[Skin Update] 删除临时目录失败: {temp_dir}, 异常: {str(e)}, 详情: {traceback.format_exc()}", xbmc.LOGWARNING)

def perform_update(version, source_type):
    files_to_clean = []
    temp_dir = None
    try:
        xbmc.log(f"[Skin Update] 开始更新版本 {version} (源类型: {source_type})", xbmc.LOGINFO)
        
        split_urls = get_latest_split_urls(version, source_type)
        if not split_urls:
            xbmcgui.Dialog().ok("更新失败", "无法构造下载链接")
            return False
        
        # 检查是否有足够的分片文件已存在于下载目录
        existing_files = []
        expected_filenames = [os.path.basename(url) for url in split_urls]
        xbmc.log(f"[Skin Update] 期望的分片文件名: {expected_filenames}", xbmc.LOGINFO)
        
        for filename in expected_filenames:
            file_path = os.path.join(DOWNLOAD_DIR, filename)
            # 使用统一的文件大小获取函数
            file_size = get_file_size(file_path)
            if file_size > 0:
                existing_files.append(file_path)
        
        # 如果已有全部分片文件，可以直接使用它们
        if len(existing_files) == len(expected_filenames):
            xbmc.log(f"[Skin Update] 所有分片文件已存在，跳过下载: {existing_files}", xbmc.LOGINFO)
            downloaded_files = existing_files
        else:
            # 否则执行下载过程
            xbmc.log(f"[Skin Update] 部分或无分片文件存在，开始下载。存在 {len(existing_files)} 个，需要 {len(expected_filenames)} 个", xbmc.LOGINFO)
            downloaded_files = download_all_parts(split_urls, version, DOWNLOAD_DIR)
            files_to_clean.extend(downloaded_files)
        
        # 验证下载的文件数量是否符合预期
        if not downloaded_files or len(downloaded_files) != len(split_urls):
            error_msg = f"文件下载不完整。期望 {len(split_urls)} 个文件，实际获得 {len(downloaded_files)} 个文件"
            xbmc.log(f"[Skin Update] {error_msg}", xbmc.LOGERROR)
            xbmcgui.Dialog().ok("下载错误", error_msg)
            return False
        
        merged_zip_path = os.path.join(DOWNLOAD_DIR, f"merged_{version}{DL_BASE_SUFFIX}")
        files_to_clean.append(merged_zip_path)
        
        merge_success, archive_dir = merge_split_files(downloaded_files, merged_zip_path, version)
        if archive_dir:
            files_to_clean.append(archive_dir)
        
        if not merge_success or not archive_dir:
            xbmcgui.Dialog().ok("合并失败", "分割文件合并失败或不完整")
            return False
        
        # 替代tempfile.TemporaryDirectory()，使用自定义临时目录
        temp_dir = create_custom_temp_directory()
        if not temp_dir:
            xbmcgui.Dialog().ok("错误", "无法创建临时目录")
            return False

        try:
            with zipfile.ZipFile(merged_zip_path, 'r') as zip_ref:
                zip_ref.extractall(temp_dir)
                xbmc.log(f"[Skin Update] ZIP文件已解压到临时目录: {temp_dir}", xbmc.LOGINFO)
        except Exception as e:
            error_msg = f"解压失败: {str(e)}"
            xbmc.log(f"[Skin Update] {error_msg}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
            xbmcgui.Dialog().ok("解压失败", f"错误: {str(e)}")
            return False

        src_skin_dir = temp_dir
        if not os.path.exists(os.path.join(temp_dir, "addon.xml")):
            for root, dirs, files in os.walk(temp_dir):
                if "addon.xml" in files:
                    src_skin_dir = root
                    break

        success, failed_files = copy_override(src_skin_dir, SKIN_DIR)

        if not success:
            xbmcgui.Dialog().ok("更新失败", f"复制错误:\n{failed_files[0]}")
            return False
        if failed_files:
            fail_msg = "部分文件覆盖失败:\n" + "\n".join(failed_files[:3])
            if len(failed_files) > 3:
                fail_msg += f"\n... 共 {len(failed_files)} 个"
            xbmcgui.Dialog().ok("更新警告", f"{fail_msg}\n建议重启Kodi。")

        refresh_addon_database()
        xbmc.executebuiltin('ReloadSkin()')
        time.sleep(3)

        new_version = get_current_skin_version()
        if new_version == version:
            xbmc.executebuiltin('Skin.SetString(skincanupdate,0)')
            xbmcgui.Dialog().ok("操作成功", f"已成功更新到版本 {new_version}！")
            xbmc.log(f"[Skin Update] 成功更新到版本 {new_version}", xbmc.LOGINFO)
            return True
        else:
            xbmcgui.Dialog().ok("更新未生效", f"当前版本: {new_version}\n建议手动更新或重启。")
            xbmc.log(f"[Skin Update] 更新未生效，当前版本: {new_version}, 目标版本: {version}", xbmc.LOGWARNING)
            return False
            
    except Exception as e:
        error_msg = f"更新过程中发生异常: {str(e)}"
        xbmc.log(f"[Skin Update] {error_msg}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
        xbmcgui.Dialog().ok("更新异常", f"发生错误: {str(e)}")
        return False
    finally:
        xbmc.log(f"[Skin Update] 开始清理临时文件: {files_to_clean}", xbmc.LOGINFO)
        clean_up_files(files_to_clean)
        if temp_dir:
            remove_custom_temp_directory(temp_dir)
        xbmc.log("[Skin Update] 临时文件清理完成", xbmc.LOGINFO)

def main():
    files_to_clean = []
    
    if len(sys.argv) <= 1:
        is_auto_check_mode = True
        is_manual_mode = False
    else:
        is_manual_mode = sys.argv[1].lower() == "manual"
        is_auto_check_mode = sys.argv[1].lower() == "start"
    
    xbmc.log(f"[Skin Update] 脚本启动，模式: {'手动' if is_manual_mode else '自动检查' if is_auto_check_mode else '未知'}", xbmc.LOGINFO)
    
    try:
        current_ver = get_current_skin_version()
        xbmc.log(f"[Skin Update] 当前皮肤版本: {current_ver}", xbmc.LOGINFO)
        
        remote_versions, source_type = get_remote_versions_with_retry()

        if not current_ver or not remote_versions:
            xbmc.log(f"[Skin Update] 版本检查失败 - 当前版本: {current_ver}, 远程版本: {remote_versions}", xbmc.LOGINFO)
            if is_manual_mode:
                show_manual_install_dialog()
            return

        latest_ver = get_latest_version(remote_versions)

        if is_auto_check_mode:
            comparison_result = compare_versions(current_ver, latest_ver)
            xbmc.log(f"[Skin Update] 版本比较结果: {comparison_result} ({current_ver} vs {latest_ver})", xbmc.LOGINFO)
            
            if comparison_result == 0:
                xbmc.log("[Skin Update] 当前已是最新版本，退出", xbmc.LOGINFO)
                return
            elif comparison_result < 0:
                xbmc.log("[Skin Update] 发现新版本，继续处理", xbmc.LOGINFO)
                pass
            else:
                xbmc.log("[Skin Update] 当前版本较新，退出", xbmc.LOGINFO)
                return

        if compare_versions(current_ver, latest_ver) == 0:
            options = [
                f"当前为最新版本 ({current_ver})，点击后重新安装",
                "选择切换版本",
                "手动ZIP包更新",
                "不更新"
            ]
        else:
            options = [
                f"当前: {current_ver} -> 最新 ({latest_ver})",
                "选择切换版本",
                "手动ZIP包更新",
                "不更新"
            ]
        
        title = "皮肤更新"
        dialog = xbmcgui.Dialog()
        ret = dialog.select(title, options)

        if ret == -1:
            xbmc.log("[Skin Update] 用户取消操作", xbmc.LOGINFO)
            return

        show_manual_dialog = is_manual_mode

        if ret == 0:
            xbmc.log("[Skin Update] 用户选择更新到最新版本", xbmc.LOGINFO)
            perform_update(latest_ver, source_type)
            show_manual_dialog = False

        elif ret == 1:
            version_ret = dialog.select("选择版本", remote_versions)
            if version_ret != -1:
                selected_version = remote_versions[version_ret]
                xbmc.log(f"[Skin Update] 用户选择特定版本: {selected_version}", xbmc.LOGINFO)
                perform_update(selected_version, source_type)
                show_manual_dialog = False

        elif ret == 2:
            xbmc.log("[Skin Update] 用户选择手动更新", xbmc.LOGINFO)
            show_manual_install_dialog()
            show_manual_dialog = False

        elif ret == 3:
            xbmc.log("[Skin Update] 用户选择不更新", xbmc.LOGINFO)
            xbmc.executebuiltin('Skin.SetString(skincanupdate,0)')
            show_manual_dialog = False

        if show_manual_dialog:
            show_manual_install_dialog()
    
    except Exception as e:
        error_msg = f"主程序执行异常: {str(e)}"
        xbmc.log(f"[Skin Update] {error_msg}, 详情: {traceback.format_exc()}", xbmc.LOGERROR)
        xbmcgui.Dialog().ok("更新异常", f"发生错误: {str(e)}")
    
    finally:
        xbmc.log(f"[Skin Update] 主程序结束，开始最终清理: {files_to_clean}", xbmc.LOGINFO)
        clean_up_files(files_to_clean)
        xbmc.log("[Skin Update] 最终清理完成", xbmc.LOGINFO)

def show_manual_install_dialog():
    dialog = xbmcgui.Dialog()
    if dialog.ok("手动更新", "请把皮肤ZIP包复制到 downloads 文件夹后点击确定。"):
        xbmc.executebuiltin('InstallFromZip')
        xbmc.executebuiltin('Skin.SetString(skincanupdate,0)')

if __name__ == "__main__":
    main()
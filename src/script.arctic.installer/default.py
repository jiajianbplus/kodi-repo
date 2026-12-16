import json
import os
import re
import shutil
import xml.etree.ElementTree as ET
import zipfile

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs


FALLBACK_SKIN_ID = "skin.estuary"
LEGACY_UPSTREAM_ADDON_IDS = (
    "script.texturemaker",
    "resource.images.arctic.splash",
    "resource.images.studios.coloured",
)


def get_self_addon():
    addon = xbmcaddon.Addon()
    return addon, addon.getAddonInfo("id"), addon.getAddonInfo("name")


def log(msg, level=xbmc.LOGINFO):
    try:
        addon_id = xbmcaddon.Addon().getAddonInfo("id")
    except Exception:
        addon_id = "script.arctic.installer"
    xbmc.log(f"[{addon_id}] {msg}", level)


def parse_version(ver_str):
    if not ver_str:
        return ((0,), ())
    parts = ver_str.split("+", 1)
    main_nums = tuple(int(x) for x in re.findall(r"\d+", parts[0])) or (0,)
    suffix_nums = tuple(int(x) for x in re.findall(r"\d+", parts[1])) if len(parts) > 1 else ()
    return (main_nums, suffix_nums)


def get_installed_version(addons_dir, addon_id):
    xml_path = os.path.join(addons_dir, addon_id, "addon.xml")
    if not os.path.isfile(xml_path):
        return None
    try:
        root = ET.parse(xml_path).getroot()
        return root.get("version")
    except Exception as exc:
        log(f"Failed to parse installed {xml_path}: {exc}", xbmc.LOGWARNING)
        return None


def get_kodi_gui_version():
    try:
        return xbmcaddon.Addon("xbmc.gui").getAddonInfo("version")
    except Exception:
        return None


def safe_extract_zip(zip_path, target_dir):
    abs_target = os.path.abspath(target_dir)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            rel = member.filename.replace("\\", "/")
            if rel.startswith("/") or ".." in rel.split("/"):
                raise ValueError(f"Unsafe zip path detected: {member.filename}")
            dest = os.path.abspath(os.path.join(abs_target, rel))
            if not (dest == abs_target or dest.startswith(abs_target + os.sep)):
                raise ValueError(f"Path traversal detected: {member.filename}")
        zf.extractall(abs_target)


def jsonrpc_call(method, params=None):
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": method,
            "params": params or {},
            "id": 1,
        }
    )
    raw = xbmc.executeJSONRPC(payload)
    try:
        return json.loads(raw), raw
    except Exception as exc:
        return None, f"{raw} ({exc})"


def get_setting(setting_id):
    data, _ = jsonrpc_call("Settings.GetSettingValue", {"setting": setting_id})
    if isinstance(data, dict) and isinstance(data.get("result"), dict):
        return data["result"].get("value")
    return None


def set_setting(setting_id, value):
    data, raw = jsonrpc_call(
        "Settings.SetSettingValue",
        {"setting": setting_id, "value": value},
    )
    return isinstance(data, dict) and data.get("result") is True, raw


def ensure_estuary_cjk_font(preferred_font=None):
    """Restore Arial fontset on Estuary so CJK characters do not render as boxes."""
    if xbmc.getSkinDir() != FALLBACK_SKIN_ID:
        return False

    cur_font = get_setting("lookandfeel.font")
    if cur_font and cur_font != "Default":
        return False

    locale_lang = get_setting("locale.language") or ""
    needs_cjk = (preferred_font and preferred_font != "Default") or locale_lang.startswith(
        ("resource.language.zh", "resource.language.ja", "resource.language.ko")
    )
    if not needs_cjk:
        return False

    target_font = preferred_font if (preferred_font and preferred_font != "Default") else "Arial"
    ok, raw = set_setting("lookandfeel.font", target_font)
    if ok:
        log(f"Restored {FALLBACK_SKIN_ID} font to {target_font}")
    else:
        log(f"Failed to restore {FALLBACK_SKIN_ID} font to {target_font}: {raw}", xbmc.LOGWARNING)
    return ok


def set_addon_enabled(addon_id, enabled, retries=3):
    last_resp = ""
    for attempt in range(1, retries + 1):
        data, raw = jsonrpc_call(
            "Addons.SetAddonEnabled",
            {"addonid": addon_id, "enabled": enabled},
        )
        last_resp = raw
        if isinstance(data, dict) and data.get("result") == "OK":
            return True, None
        if attempt < retries:
            xbmc.sleep(400)
    return False, last_resp


def get_skin_settings_path(skin_id):
    return xbmcvfs.translatePath(f"special://profile/addon_data/{skin_id}/settings.xml")


def read_skin_setting_from_xml(settings_path, setting_id):
    if not os.path.isfile(settings_path):
        return None
    try:
        root = ET.parse(settings_path).getroot()
        for elem in root.findall("setting"):
            if elem.get("id") == setting_id:
                stype = (elem.get("type") or "").lower()
                text = (elem.text or "").strip()
                if stype in ("bool", "boolean") or text.lower() in ("true", "false"):
                    return text.lower() == "true"
                return text
    except Exception as exc:
        log(f"Failed to read setting {setting_id} from {settings_path}: {exc}", xbmc.LOGWARNING)
    return None


def get_skin_bool(skin_id, setting_id, default=False):
    if xbmc.getSkinDir() == skin_id:
        return bool(xbmc.getCondVisibility(f"Skin.HasSetting({setting_id})"))
    val = read_skin_setting_from_xml(get_skin_settings_path(skin_id), setting_id)
    if isinstance(val, bool):
        return val
    return default


def get_skin_string(skin_id, setting_id, default=""):
    if xbmc.getSkinDir() == skin_id:
        return xbmc.getInfoLabel(f"Skin.String({setting_id})") or default
    val = read_skin_setting_from_xml(get_skin_settings_path(skin_id), setting_id)
    if val is None or isinstance(val, bool):
        return default
    return str(val)


def update_skin_settings_xml(settings_path, bool_updates=None, string_updates=None):
    bool_updates = bool_updates or {}
    string_updates = string_updates or {}
    if not bool_updates and not string_updates:
        return

    os.makedirs(os.path.dirname(settings_path), exist_ok=True)
    if os.path.isfile(settings_path):
        try:
            tree = ET.parse(settings_path)
            root = tree.getroot()
        except Exception as exc:
            log(f"Failed to parse {settings_path}, recreating: {exc}", xbmc.LOGWARNING)
            root = ET.Element("settings", {"version": "2"})
            tree = ET.ElementTree(root)
    else:
        root = ET.Element("settings", {"version": "2"})
        tree = ET.ElementTree(root)

    existing = {elem.get("id"): elem for elem in root.findall("setting") if elem.get("id")}

    for key, val in bool_updates.items():
        elem = existing.get(key)
        if elem is None:
            elem = ET.SubElement(root, "setting", {"id": key, "type": "boolean"})
            existing[key] = elem
        elem.attrib.pop("default", None)
        elem.set("type", "boolean")
        elem.text = "true" if val else "false"

    for key, val in string_updates.items():
        elem = existing.get(key)
        if elem is None:
            elem = ET.SubElement(root, "setting", {"id": key, "type": "string"})
            existing[key] = elem
        elem.attrib.pop("default", None)
        elem.set("type", "string")
        elem.text = val or ""

    tree.write(settings_path, encoding="utf-8", xml_declaration=True)


def apply_skin_settings(skin_id, bool_updates=None, string_updates=None):
    bool_updates = bool_updates or {}
    string_updates = string_updates or {}
    if xbmc.getSkinDir() == skin_id:
        for key, val in bool_updates.items():
            xbmc.executebuiltin(f"Skin.SetBool({key})" if val else f"Skin.Reset({key})")
        for key, val in string_updates.items():
            if val:
                xbmc.executebuiltin(f"Skin.SetString({key},{val})")
            else:
                xbmc.executebuiltin(f"Skin.Reset({key})")
    else:
        update_skin_settings_xml(
            get_skin_settings_path(skin_id),
            bool_updates=bool_updates,
            string_updates=string_updates,
        )


def prepare_skin_first_run(skin_id):
    """Ensure first-run setup wizard triggers even after reinstall/re-switch in the same Kodi session."""
    xbmc.executebuiltin("ClearProperty(ReloadDone,Home)")
    xbmc.executebuiltin("ClearProperty(FirstStart,1198)")

    settings_path = xbmcvfs.translatePath(f"special://profile/addon_data/{skin_id}/settings.xml")
    if not os.path.isfile(settings_path):
        return
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            content = f.read()
        init_done = re.search(
            r'<setting\s+id=["\']DefaultConfig\.InitDone["\'][^>]*>\s*true\s*</setting>',
            content,
            re.I,
        )
        if not init_done:
            updated = re.sub(
                r'(<setting\s+id=["\']Home\.FirstRun["\'][^>]*>)\s*true\s*(</setting>)',
                r"\1false\2",
                content,
                flags=re.I,
            )
            if updated != content:
                with open(settings_path, "w", encoding="utf-8") as f:
                    f.write(updated)
                log(f"Reset stale Home.FirstRun in {settings_path} for first-run wizard")
    except Exception as exc:
        log(f"Failed to check/reset {settings_path}: {exc}", xbmc.LOGWARNING)


def switch_skin(skin_id, wait_confirm_sec=6.0):
    """Persistently switch Kodi skin via lookandfeel.skin and auto-confirm Kodi's keep-skin dialog."""
    prev_font = get_setting("lookandfeel.font")
    set_addon_enabled(skin_id, True, retries=1)
    if skin_id != FALLBACK_SKIN_ID:
        prepare_skin_first_run(skin_id)
        sync_powermenu_and_browse_defaults(skin_id)

    cur_skin = get_setting("lookandfeel.skin")
    if cur_skin == skin_id:
        log(f"lookandfeel.skin already {skin_id}; executing ReloadSkin()")
        xbmc.executebuiltin("ReloadSkin()")
        xbmc.sleep(400)
        ensure_estuary_cjk_font(prev_font)
        return xbmc.getSkinDir() == skin_id

    ok, raw = set_setting("lookandfeel.skin", skin_id)
    if not ok:
        log(f"Settings.SetSettingValue failed for {skin_id}: {raw}; falling back to LoadSkin", xbmc.LOGWARNING)
        xbmc.executebuiltin(f"LoadSkin({skin_id})")
        xbmc.sleep(400)
        ensure_estuary_cjk_font(prev_font)
        return False

    log(f"Switched skin via Settings.SetSettingValue: {skin_id}")
    deadline_steps = max(1, int(wait_confirm_sec / 0.08))
    confirmed = False
    for _ in range(deadline_steps):
        if xbmc.getSkinDir() == skin_id and xbmc.getCondVisibility("Window.IsVisible(10100)"):
            # Auto-confirm Kodi's native 10s "Keep this change?" dialog (button 11 = Yes)
            xbmc.executebuiltin("SendClick(10100,11)")
            for _ in range(10):
                xbmc.sleep(100)
                if not xbmc.getCondVisibility("Window.IsVisible(10100)"):
                    confirmed = True
                    break
            if not confirmed and xbmc.getCondVisibility("Window.IsVisible(10100)"):
                xbmc.executebuiltin("SendClick(10100,11)")
                xbmc.sleep(200)
            break
        xbmc.sleep(80)

    if xbmc.getSkinDir() == FALLBACK_SKIN_ID:
        ensure_estuary_cjk_font(prev_font)

    return xbmc.getSkinDir() == skin_id


def parse_addon_requires(addon_xml_path):
    reqs = []
    try:
        root = ET.parse(addon_xml_path).getroot()
        for imp in root.findall("./requires/import"):
            dep = imp.get("addon")
            if dep and not dep.startswith(("xbmc.", "kodi.")):
                reqs.append(dep)
    except Exception as exc:
        log(f"Failed to read requires from {addon_xml_path}: {exc}", xbmc.LOGWARNING)
    return reqs


def collect_protected_addons(addons_dirs, bundle_ids, self_addon_id="script.arctic.installer"):
    """Find addons in bundle_ids still required by external installed addons (transitively)."""
    if isinstance(addons_dirs, str):
        addons_dirs = [addons_dirs]

    deps_map = {}
    for base_dir in addons_dirs:
        if not base_dir or not os.path.isdir(base_dir):
            continue
        for entry in os.listdir(base_dir):
            xml_path = os.path.join(base_dir, entry, "addon.xml")
            if os.path.isfile(xml_path) and entry not in deps_map:
                deps_map[entry] = parse_addon_requires(xml_path)

    protected = set()
    queue = [aid for aid in deps_map if aid not in bundle_ids and aid != self_addon_id]
    visited = set(queue)

    while queue:
        cur = queue.pop(0)
        for dep in deps_map.get(cur, []):
            if dep in bundle_ids:
                protected.add(dep)
            if dep not in visited:
                visited.add(dep)
                queue.append(dep)
    return protected


def prompt_switch_away_if_active(dialog, addon_name, skin_id, action_label):
    """If skin_id is currently active, switch to fallback skin automatically before continuing."""
    if xbmc.getSkinDir() != skin_id:
        return True

    if not xbmc.getCondVisibility(f"System.HasAddon({FALLBACK_SKIN_ID})"):
        dialog.ok(
            addon_name,
            f"当前正在使用 {skin_id}，且未检测到默认皮肤 {FALLBACK_SKIN_ID}。\n"
            f"请先手动切换到其他皮肤后再执行{action_label}。",
        )
        return False

    if not dialog.yesno(
        addon_name,
        f"当前正在使用 {skin_id} 皮肤，{action_label}前需先切回默认皮肤（{FALLBACK_SKIN_ID}）。\n\n"
        f"点击“立即切换并继续”后，将自动切回默认皮肤并直接执行{action_label}。",
        nolabel="取消",
        yeslabel="立即切换并继续",
    ):
        return False

    switched = switch_skin(FALLBACK_SKIN_ID)
    xbmc.sleep(600)
    if xbmc.getSkinDir() == skin_id or not switched:
        dialog.ok(
            addon_name,
            f"未能自动切回默认皮肤（{FALLBACK_SKIN_ID}），已中止{action_label}。\n"
            "请手动切回默认皮肤后再试。",
        )
        return False
    return True


def install_addon_list(addon_name, packages, packages_dir, addons_dir, force_overwrite=False):
    progress = xbmcgui.DialogProgress()
    progress.create(addon_name, "准备释放安装包...")

    total_steps = len(packages) * 2 + 1
    step = 0
    extracted_count = 0
    skipped_count = 0
    failed = []

    try:
        for idx, item in enumerate(packages, 1):
            if progress.iscanceled():
                progress.close()
                return None, 0, 0, []

            aid = item["id"]
            ver = item["version"]
            zip_file = os.path.join(packages_dir, item["zip"])
            step += 1
            pct = int(step * 100 / total_steps)

            installed_ver = get_installed_version(addons_dir, aid)
            if not force_overwrite and installed_ver and parse_version(installed_ver) >= parse_version(ver):
                progress.update(pct, f"已存在较新或同版本，跳过解压：\n{aid} (v{installed_ver})")
                skipped_count += 1
                log(f"Skipped extraction for {aid}: installed={installed_ver}, bundle={ver}")
                continue

            progress.update(pct, f"正在解压 ({idx}/{len(packages)})：\n{aid} (v{ver})")
            target_addon_dir = os.path.join(addons_dir, aid)
            if os.path.exists(target_addon_dir):
                # Disable existing addon first so background services release file handles cleanly
                if xbmc.getCondVisibility(f"System.HasAddon({aid})"):
                    set_addon_enabled(aid, False, retries=1)
                    xbmc.sleep(150)
                shutil.rmtree(target_addon_dir, ignore_errors=True)
            safe_extract_zip(zip_file, addons_dir)
            extracted_count += 1
            log(f"Extracted {aid} v{ver}")

        if progress.iscanceled():
            progress.close()
            return None, extracted_count, skipped_count, []

        step += 1
        progress.update(int(step * 100 / total_steps), "正在扫描并注册本地插件...")
        xbmc.executebuiltin("UpdateLocalAddons()")
        xbmc.sleep(800)

        for idx, item in enumerate(packages, 1):
            if progress.iscanceled():
                progress.close()
                return False, extracted_count, skipped_count, failed

            aid = item["id"]
            step += 1
            pct = int(step * 100 / total_steps)
            progress.update(pct, f"正在按顺序启用组件 ({idx}/{len(packages)})：\n{aid}")

            ok, err = set_addon_enabled(aid, True)
            if not ok:
                log(f"Failed to enable {aid}: {err}", xbmc.LOGERROR)
                failed.append((aid, err))
            else:
                log(f"Enabled {aid}")
    finally:
        progress.close()

    return True, extracted_count, skipped_count, failed


def get_skinvariables_node_dirs(skin_id):
    """Return script.skinvariables node directories for skin_id (including multi-user suffixes)."""
    dirs = []
    seen = set()

    def _add(path, folder_name):
        norm = os.path.normcase(os.path.normpath(path))
        if norm not in seen and os.path.isdir(path):
            seen.add(norm)
            dirs.append((path, folder_name))

    nodes_root = xbmcvfs.translatePath("special://profile/addon_data/script.skinvariables/nodes/")
    if os.path.isdir(nodes_root):
        try:
            for entry in sorted(os.listdir(nodes_root)):
                if entry == skin_id or entry.startswith(f"{skin_id}-"):
                    _add(os.path.join(nodes_root, entry), entry)
        except OSError as exc:
            log(f"Failed to scan {nodes_root}: {exc}", xbmc.LOGWARNING)

    # Also check legacy path directly under addon_data/<skin_id> if present
    legacy_dir = xbmcvfs.translatePath(f"special://profile/addon_data/{skin_id}")
    _add(legacy_dir, skin_id)
    return dirs


def sync_stale_tmdb_state_if_absent(skin_id, addons_dir):
    """Clear stale TMDbHelper settings and TMDb search widgets on upgrades when TMDbHelper is not installed."""
    if get_installed_version(addons_dir, "plugin.video.themoviedb.helper"):
        return

    settings_path = get_skin_settings_path(skin_id)
    if os.path.isfile(settings_path):
        cur_dialog_bg = read_skin_setting_from_xml(settings_path, "Background.DialogImage")
        str_updates = {"Background.DialogImage": ""} if cur_dialog_bg == "Adaptive" else {}
        update_skin_settings_xml(
            settings_path,
            bool_updates={
                "TMDbHelper.EnableData": False,
                "TMDbHelper.EnableBlur": False,
                "TMDbHelper.EnableCrop": False,
                "TMDbHelper.Service": False,
                "HomeSwitcher.Search.DisableDiscover": True,
            },
            string_updates=str_updates,
        )

    filename = "skinvariables-shortcut-searchwidgets.json"
    for node_dir, folder_name in get_skinvariables_node_dirs(skin_id):
        search_widgets_path = os.path.join(node_dir, filename)
        if not os.path.isfile(search_widgets_path):
            continue
        try:
            with open(search_widgets_path, "r", encoding="utf-8") as f:
                items = json.load(f)
            if isinstance(items, list):
                filtered = [
                    it for it in items
                    if not str(it.get("path", "")).startswith("DefaultSearch-TMDB")
                    and "plugin.video.themoviedb.helper" not in str(it.get("path", ""))
                ]
                if len(filtered) != len(items):
                    with open(search_widgets_path, "w", encoding="utf-8") as f:
                        json.dump(filtered, f, indent=4, ensure_ascii=False)
                    xbmc.executebuiltin(
                        f"ClearProperty(SkinVariables.ShortcutsNode.{folder_name}-{filename},Home)"
                    )
                    log(f"Removed {len(items) - len(filtered)} stale TMDb search widgets from {search_widgets_path}")
        except Exception as exc:
            log(f"Failed to clean {search_widgets_path}: {exc}", xbmc.LOGWARNING)


def sync_powermenu_and_browse_defaults(skin_id):
    """Ensure video library default click opens movie info and existing powermenu includes Restart/Reboot."""
    cur_select = get_setting("myvideos.selectaction")
    if cur_select in (0, 1, 2):
        ok, raw = set_setting("myvideos.selectaction", 3)
        if ok:
            log("Set myvideos.selectaction=3 (Show information)")
        else:
            log(f"Failed to set myvideos.selectaction=3: {raw}", xbmc.LOGWARNING)

    filename = "skinvariables-shortcut-powermenu.json"
    updated_any = False
    for node_dir, folder_name in get_skinvariables_node_dirs(skin_id):
        powermenu_path = os.path.join(node_dir, filename)
        if not os.path.isfile(powermenu_path):
            continue
        try:
            with open(powermenu_path, "r", encoding="utf-8") as f:
                items = json.load(f)
            if isinstance(items, list):
                changed = False
                for it in items:
                    p = str(it.get("path", "")).strip()
                    if p in ("RestartApp()", "RestartApp") and it.get("label") != "$LOCALIZE[31587]":
                        it["label"] = "$LOCALIZE[31587]"
                        changed = True
                    elif p in ("Reboot()", "Reboot") and it.get("label") != "$LOCALIZE[31588]":
                        it["label"] = "$LOCALIZE[31588]"
                        changed = True

                existing_paths = {str(it.get("path", "")).strip() for it in items}
                add_items = []
                if "RestartApp()" not in existing_paths and "RestartApp" not in existing_paths:
                    add_items.append(
                        {
                            "icon": "special://skin/extras/icons/rotate.png",
                            "label": "$LOCALIZE[31587]",
                            "path": "RestartApp()",
                            "target": "",
                        }
                    )
                if "Reboot()" not in existing_paths and "Reboot" not in existing_paths:
                    add_items.append(
                        {
                            "icon": "special://skin/extras/icons/recycle.png",
                            "label": "$LOCALIZE[31588]",
                            "path": "Reboot()",
                            "target": "",
                        }
                    )
                if add_items:
                    quit_idx = next(
                        (i for i, it in enumerate(items) if str(it.get("path", "")).startswith("Quit")),
                        len(items),
                    )
                    items[quit_idx:quit_idx] = add_items
                    changed = True

                if changed:
                    with open(powermenu_path, "w", encoding="utf-8") as f:
                        json.dump(items, f, indent=4, ensure_ascii=False)
                    xbmc.executebuiltin(
                        f"ClearProperty(SkinVariables.ShortcutsNode.{folder_name}-{filename},Home)"
                    )
                    updated_any = True
                    log(f"Updated RestartApp/Reboot in {powermenu_path}")
        except Exception as exc:
            log(f"Failed to update {powermenu_path}: {exc}", xbmc.LOGWARNING)

    if updated_any:
        apply_skin_settings(skin_id, string_updates={"script-skinvariables-generator-hash": ""})


def do_install(addon_name, manifest, packages_dir, addons_dir, force_overwrite=False):
    dialog = xbmcgui.Dialog()
    skin_id = manifest.get("skin_id", "skin.arctic.fuse.3")
    packages = manifest.get("packages", [])
    min_gui = manifest.get("min_gui_version", "5.17.0")
    gui_ver = get_kodi_gui_version()

    skin_pkg = next((item for item in packages if item.get("id") == skin_id), None)
    installed_skin_ver = get_installed_version(addons_dir, skin_id)
    will_update_skin = force_overwrite or (
        skin_pkg is not None
        and (not installed_skin_ver or parse_version(installed_skin_ver) < parse_version(skin_pkg.get("version")))
    )
    if will_update_skin and not prompt_switch_away_if_active(
        dialog,
        addon_name,
        skin_id,
        "强制覆盖修复" if force_overwrite else "升级",
    ):
        return

    if gui_ver and parse_version(gui_ver) < parse_version(min_gui):
        if not dialog.yesno(
            addon_name,
            f"检测到当前 Kodi GUI 版本为 {gui_ver}，而本皮肤要求至少 {min_gui}（Kodi 21 Omega / CoreELEC 21-ng 及以上）。\n"
            "在更低版本 Kodi 上安装可能会导致皮肤无法启用。\n\n是否仍要继续安装？",
            nolabel="取消",
            yeslabel="仍要继续",
        ):
            return

    mode_text = "强制覆盖修复核心组件" if force_overwrite else "智能安装精简核心版（跳过已存在的同/更新版本）"
    if not dialog.yesno(
        addon_name,
        f"模式：{mode_text}\n"
        f"即将离线处理 {skin_id} 及核心依赖（共 {len(packages)} 个组件）。\n"
        "全程无需联网；天气、直播 TV、TMDb 增强可在安装后按需开启。\n\n是否开始？",
        nolabel="取消",
        yeslabel="开始",
    ):
        return

    try:
        status, extracted_count, skipped_count, failed = install_addon_list(
            addon_name, packages, packages_dir, addons_dir, force_overwrite=force_overwrite
        )
    except Exception as exc:
        log(f"Installation error: {exc}", xbmc.LOGERROR)
        dialog.ok(addon_name, f"安装过程发生错误：\n{exc}\n\n详细信息请查看 kodi.log。")
        return

    if status is None:
        dialog.ok(addon_name, "已取消安装。")
        return
    if status is False:
        dialog.ok(addon_name, "在启用阶段取消，部分插件可能仍处于禁用状态。")
        return

    if failed:
        failed_list = "\n".join(f"- {aid}" for aid, _ in failed[:8])
        if len(failed) > 8:
            failed_list += f"\n... 另有 {len(failed) - 8} 个组件"
        dialog.ok(
            addon_name,
            f"解压完成（新释放 {extracted_count} 个，跳过 {skipped_count} 个），但以下组件未能自动启用：\n"
            f"{failed_list}\n\n请检查 Kodi 版本兼容性，或在“我的插件”中手动启用。",
        )
        return

    sync_stale_tmdb_state_if_absent(skin_id, addons_dir)
    sync_powermenu_and_browse_defaults(skin_id)

    if xbmc.getSkinDir() == skin_id:
        dialog.ok(
            addon_name,
            f"全部 {len(packages)} 个核心组件处理并启用成功！（新释放 {extracted_count} 个，已存在跳过 {skipped_count} 个）\n"
            "当前已处于该皮肤中，建议重启一次 Kodi 以使更新完全生效。",
        )
        return

    switch_now = dialog.yesno(
        addon_name,
        f"全部 {len(packages)} 个核心组件安装并启用成功！（新释放 {extracted_count} 个，已存在跳过 {skipped_count} 个）\n\n"
        f"是否立即切换到 {skin_id} 皮肤？\n"
        "（提示：切换后将自动弹出 1 步观影方式选择；天气 / TMDb 增强 / 直播 TV 也可随时在安装器的「可选功能管理」中按需开启）",
        nolabel="稍后手动切换",
        yeslabel="立即切换",
    )
    if switch_now:
        if not switch_skin(skin_id):
            dialog.ok(
                addon_name,
                f"未能完成向 {skin_id} 的皮肤切换（已自动保持/恢复默认皮肤）。\n"
                "请在 Kodi“设置 → 界面 → 皮肤”中手动切换，或查看 kodi.log。",
            )


def get_all_manifest_packages(manifest):
    seen = set()
    all_pkgs = []
    for item in manifest.get("packages", []):
        if item["id"] not in seen:
            seen.add(item["id"])
            all_pkgs.append(item)
    for pack in manifest.get("optional_packs", {}).values():
        for item in pack.get("packages", []):
            if item["id"] not in seen:
                seen.add(item["id"])
                all_pkgs.append(item)
    return all_pkgs


def get_uninstall_package_pool(manifest, addons_dir):
    """Include manifest packages plus installed legacy/upstream skin dependencies for clean uninstallation."""
    skin_id = manifest.get("skin_id", "skin.arctic.fuse.3")
    all_pkgs = get_all_manifest_packages(manifest)
    seen = {item["id"] for item in all_pkgs}

    extra_ids = []
    skin_xml = os.path.join(addons_dir, skin_id, "addon.xml")
    if os.path.isfile(skin_xml):
        for dep in parse_addon_requires(skin_xml):
            if dep not in seen and dep not in extra_ids:
                extra_ids.append(dep)
    for legacy_id in LEGACY_UPSTREAM_ADDON_IDS:
        if legacy_id not in seen and legacy_id not in extra_ids:
            extra_ids.append(legacy_id)

    # Insert upstream/high-level extras right before the skin item so reverse() removes them
    # before lower-level shared dependencies (e.g., script.texturemaker before jurialmunkey).
    skin_idx = next((i for i, item in enumerate(all_pkgs) if item["id"] == skin_id), len(all_pkgs))
    extra_pkgs = [{"id": aid} for aid in extra_ids if os.path.exists(os.path.join(addons_dir, aid))]
    return all_pkgs[:skin_idx] + extra_pkgs + all_pkgs[skin_idx:]


def remove_addon_packages(addon_id, addon_name, targets, all_bundle_ids, addons_dir, system_addons_dir, clean_userdata=False):
    progress = xbmcgui.DialogProgress()
    progress.create(addon_name, "准备移除组件...")

    removed_count = 0
    failed_remove = []

    try:
        total = len(targets) + 1
        for idx, item in enumerate(targets, 1):
            aid = item["id"]
            pct = int(idx * 100 / total)
            msg = f"正在禁用并移除 ({idx}/{len(targets)})：\n{aid}"
            if not xbmc.getCondVisibility("Window.IsVisible(10101)"):
                progress.create(addon_name, msg)
            progress.update(pct, msg)
            if progress.iscanceled():
                break

            if xbmc.getCondVisibility(f"System.HasAddon({aid})"):
                set_addon_enabled(aid, False, retries=1)
                xbmc.sleep(100)

            target_dir = os.path.join(addons_dir, aid)
            if os.path.exists(target_dir):
                try:
                    shutil.rmtree(target_dir)
                    removed_count += 1
                    log(f"Removed addon directory: {aid}")
                except Exception as exc:
                    log(f"Failed to remove {target_dir}: {exc}", xbmc.LOGERROR)
                    failed_remove.append((aid, str(exc)))

            if clean_userdata:
                data_dir = xbmcvfs.translatePath(f"special://profile/addon_data/{aid}")
                if os.path.exists(data_dir):
                    shutil.rmtree(data_dir, ignore_errors=True)

            if not xbmc.getCondVisibility("Window.IsVisible(10101)"):
                progress.create(addon_name, msg)
                progress.update(pct, msg)

        if not xbmc.getCondVisibility("Window.IsVisible(10101)"):
            progress.create(addon_name, "正在刷新本地插件数据库...")
        progress.update(95, "正在刷新本地插件数据库...")
        xbmc.executebuiltin("UpdateLocalAddons()")
        xbmc.sleep(600)
    finally:
        progress.close()

    return removed_count, failed_remove


def uninstall_optional_pack(addon_id, addon_name, pack_packages, all_bundle_ids, addons_dir, system_addons_dir):
    pack_ids = {item["id"] for item in pack_packages}
    protected = collect_protected_addons([addons_dir, system_addons_dir], pack_ids, addon_id)
    targets = [
        item for item in reversed(pack_packages)
        if item["id"] not in protected and os.path.exists(os.path.join(addons_dir, item["id"]))
    ]
    kept = [
        item["id"] for item in reversed(pack_packages)
        if item["id"] in protected and os.path.exists(os.path.join(addons_dir, item["id"]))
    ]
    if not targets:
        return 0, len(kept), []
    removed_count, failed_remove = remove_addon_packages(
        addon_id, addon_name, targets, all_bundle_ids, addons_dir, system_addons_dir, clean_userdata=False
    )
    return removed_count, len(kept), failed_remove


def manage_optional_features(addon_id, addon_name, manifest, packages_dir, addons_dir, system_addons_dir):
    dialog = xbmcgui.Dialog()
    skin_id = manifest.get("skin_id", "skin.arctic.fuse.3")
    optional_packs = manifest.get("optional_packs", {})
    all_bundle_ids = {item["id"] for item in get_all_manifest_packages(manifest)}

    while True:
        weather_pack = optional_packs.get("weather", {})
        weather_installed = bool(get_installed_version(addons_dir, "resource.images.weathericons.white"))
        weather_disabled = get_skin_bool(skin_id, "Header.DisableWeather", default=not weather_installed)
        if weather_installed and not weather_disabled:
            weather_status = "已启用"
        elif weather_installed:
            weather_status = "已安装（页眉已隐藏）"
        else:
            weather_status = "未安装"

        has_pvr_addon = xbmc.getCondVisibility("System.HasPVRAddon")
        livetv_force_on = get_skin_bool(skin_id, "HomeSwitcher.EnableLiveTV", default=False)
        livetv_force_off = get_skin_bool(skin_id, "HomeSwitcher.DisableLiveTV", default=False)
        if livetv_force_off:
            livetv_status = "已隐藏"
        elif livetv_force_on:
            livetv_status = "强制显示"
        else:
            livetv_status = "自动（已检测到 PVR）" if has_pvr_addon else "自动（当前无 PVR，已隐藏）"

        tmdb_pack = optional_packs.get("tmdbhelper", {})
        tmdb_installed = bool(get_installed_version(addons_dir, "plugin.video.themoviedb.helper"))
        tmdb_blur = get_skin_bool(skin_id, "TMDbHelper.EnableBlur", default=False)
        tmdb_data = get_skin_bool(skin_id, "TMDbHelper.EnableData", default=False)
        if tmdb_installed and tmdb_data:
            tmdb_status = "完整在线增强（模糊+在线评分）"
        elif tmdb_installed and tmdb_blur:
            tmdb_status = "仅动态模糊（推荐流畅模式）"
        elif tmdb_installed:
            tmdb_status = "已安装（皮肤内未开启）"
        else:
            tmdb_status = "未安装（极速纯净模式）"

        menu_items = [
            f"1. 天气显示（72 KB 图标包 + 页眉天气） [{weather_status}]",
            f"2. 直播 TV / PVR 导航入口 [{livetv_status}]",
            f"3. TMDb 视觉增强（动态模糊背景 / 在线评分） [{tmdb_status}]",
            "返回上一级菜单",
        ]
        sel = dialog.select(f"{addon_name} - 可选功能与扩展管理", menu_items)
        if sel < 0 or sel == 3:
            return

        if sel == 0:
            if not weather_pack.get("packages"):
                dialog.ok(addon_name, "当前安装包未包含天气图标包，请重新运行 fetch_deps.py 构建。")
                continue
            sub_opts = [
                "安装并开启天气显示（图标包 + 页眉温度）",
                "仅关闭页眉天气显示（保留图标包）",
                "关闭天气显示并卸载图标包",
            ]
            act = dialog.select("天气显示设置", sub_opts)
            if act == 0:
                try:
                    status, _, _, failed = install_addon_list(
                        addon_name, weather_pack["packages"], packages_dir, addons_dir
                    )
                except Exception as exc:
                    dialog.ok(addon_name, f"安装天气图标包失败：\n{exc}")
                    continue
                if status is True and not failed:
                    apply_skin_settings(skin_id, bool_updates={"Header.DisableWeather": False})
                    tip = "" if xbmc.getCondVisibility("Weather.IsFetched") else "\n\n提示：请在 Kodi“设置 → 服务 → 天气”中选择一个天气源后才会显示温度。"
                    dialog.ok(addon_name, f"已开启天气显示并安装图标包！{tip}")
                elif failed:
                    dialog.ok(addon_name, "天气图标包未能自动启用，请检查日志。")
            elif act == 1:
                apply_skin_settings(skin_id, bool_updates={"Header.DisableWeather": True})
                dialog.ok(addon_name, "已在皮肤中关闭页眉天气显示。")
            elif act == 2:
                apply_skin_settings(skin_id, bool_updates={"Header.DisableWeather": True})
                removed, kept_cnt, failed_rm = uninstall_optional_pack(
                    addon_id, addon_name, weather_pack["packages"], all_bundle_ids, addons_dir, system_addons_dir
                )
                msg = f"已关闭天气显示（卸载 {removed} 个组件）。"
                if kept_cnt:
                    msg += f"\n保留了 {kept_cnt} 个被其他插件依赖的模块。"
                if failed_rm:
                    msg += "\n部分文件可能被占用，重启 Kodi 后可重试。"
                dialog.ok(addon_name, msg)

        elif sel == 1:
            sub_opts = [
                "自动检测（推荐：有 PVR 客户端时自动显示，无则隐藏）",
                "强制显示直播 TV 入口",
                "强制隐藏直播 TV 入口",
            ]
            act = dialog.select("直播 TV / PVR 菜单入口", sub_opts)
            if act == 0:
                apply_skin_settings(
                    skin_id,
                    bool_updates={"HomeSwitcher.EnableLiveTV": False, "HomeSwitcher.DisableLiveTV": False},
                )
                dialog.ok(addon_name, "已设为自动检测模式（安装并启用 PVR 客户端后自动显示）。")
            elif act == 1:
                apply_skin_settings(
                    skin_id,
                    bool_updates={"HomeSwitcher.EnableLiveTV": True, "HomeSwitcher.DisableLiveTV": False},
                )
                note = "" if has_pvr_addon else "\n\n提示：当前未检测到已启用的 PVR 客户端（如 IPTV Simple Client），请先在插件中启用对应客户端。"
                dialog.ok(addon_name, f"已开启直播 TV 导航入口！{note}")
            elif act == 2:
                apply_skin_settings(
                    skin_id,
                    bool_updates={"HomeSwitcher.EnableLiveTV": False, "HomeSwitcher.DisableLiveTV": True},
                )
                dialog.ok(addon_name, "已隐藏直播 TV 导航入口。")

        elif sel == 2:
            if not tmdb_pack.get("packages"):
                dialog.ok(addon_name, "当前安装包未包含 TMDb 增强包，请重新运行 fetch_deps.py 构建。")
                continue
            sub_opts = [
                "启用「仅动态模糊背景」（推荐：无后台刮削，丝滑且带自适应毛玻璃）",
                "启用「完整在线增强」（动态模糊 + 在线多平台评分/演职员）",
                "关闭并安全卸载 TMDb 增强（恢复零后台极速纯净版）",
            ]
            act = dialog.select("TMDb 视觉增强管理", sub_opts)
            if act in (0, 1):
                try:
                    status, _, _, failed = install_addon_list(
                        addon_name, tmdb_pack["packages"], packages_dir, addons_dir
                    )
                except Exception as exc:
                    dialog.ok(addon_name, f"安装 TMDb 增强包失败：\n{exc}")
                    continue
                if status is not True or failed:
                    dialog.ok(addon_name, "部分 TMDb 组件未能成功安装/启用，请查看 kodi.log。")
                    continue
                if act == 0:
                    apply_skin_settings(
                        skin_id,
                        bool_updates={
                            "TMDbHelper.InstallerConfigured": True,
                            "TMDbHelper.EnableBlur": True,
                            "TMDbHelper.EnableCrop": True,
                            "TMDbHelper.EnableData": False,
                            "TMDbHelper.Service": False,
                        },
                        string_updates={"Background.DialogImage": "Adaptive"},
                    )
                    dialog.ok(addon_name, "已启用「仅动态模糊背景」模式！\n弹窗与背景将根据影片海报自适应模糊。")
                else:
                    apply_skin_settings(
                        skin_id,
                        bool_updates={
                            "TMDbHelper.InstallerConfigured": True,
                            "TMDbHelper.EnableBlur": True,
                            "TMDbHelper.EnableCrop": True,
                            "TMDbHelper.EnableData": True,
                            "TMDbHelper.Service": True,
                        },
                        string_updates={"Background.DialogImage": "Adaptive"},
                    )
                    dialog.ok(addon_name, "已启用「完整在线增强」模式！")
            elif act == 2:
                cur_dialog_bg = get_skin_string(skin_id, "Background.DialogImage", "")
                str_updates = {"Background.DialogImage": ""} if cur_dialog_bg == "Adaptive" else {}
                apply_skin_settings(
                    skin_id,
                    bool_updates={
                        "TMDbHelper.InstallerConfigured": True,
                        "TMDbHelper.EnableBlur": False,
                        "TMDbHelper.EnableCrop": False,
                        "TMDbHelper.EnableData": False,
                        "TMDbHelper.Service": False,
                    },
                    string_updates=str_updates,
                )
                removed, kept_cnt, failed_rm = uninstall_optional_pack(
                    addon_id, addon_name, tmdb_pack["packages"], all_bundle_ids, addons_dir, system_addons_dir
                )
                msg = f"已关闭 TMDb 增强并恢复极速纯净模式（移除 {removed} 个组件）。"
                if kept_cnt:
                    msg += f"\n已自动保留 {kept_cnt} 个被其他插件公用的模块。"
                if failed_rm:
                    msg += "\n部分文件可能正被占用，重启 Kodi 后可再试。"
                dialog.ok(addon_name, msg)


def do_uninstall(addon_id, addon_name, manifest, addons_dir, system_addons_dir, smart_mode=True):
    dialog = xbmcgui.Dialog()
    skin_id = manifest.get("skin_id", "skin.arctic.fuse.3")
    all_packages = get_uninstall_package_pool(manifest, addons_dir)
    bundle_ids = {item["id"] for item in all_packages}

    if not prompt_switch_away_if_active(dialog, addon_name, skin_id, "卸载"):
        return

    protected = (
        collect_protected_addons([addons_dir, system_addons_dir], bundle_ids, addon_id)
        if smart_mode
        else set()
    )
    # Reverse topological order: optional addons & scripts/resources -> underlying modules, with skin.* moved last
    # because disabling/removing a skin addon triggers Kodi's UnloadSkin which destroys DialogProgress.
    reverse_packages = list(reversed(all_packages))

    targets = [
        item for item in reverse_packages
        if item["id"] not in protected and os.path.exists(os.path.join(addons_dir, item["id"]))
    ]
    targets.sort(key=lambda item: 1 if item["id"].startswith("skin.") else 0)
    kept = [
        item["id"] for item in reverse_packages
        if item["id"] in protected and os.path.exists(os.path.join(addons_dir, item["id"]))
    ]

    if not targets:
        dialog.ok(addon_name, "未检测到需要卸载的已安装组件。")
        return

    mode_desc = "智能安全卸载（自动保留被其他插件依赖的公共模块）" if smart_mode else "强制全部卸载（包括所有公共模块）"
    extra_note = f"\n将自动保留 {len(kept)} 个公共模块。" if kept else ""
    if not dialog.yesno(
        addon_name,
        f"模式：{mode_desc}\n即将卸载 {len(targets)} 个组件。{extra_note}\n\n确定要卸载吗？",
        nolabel="取消",
        yeslabel="确认卸载",
    ):
        return

    clean_userdata = dialog.yesno(
        addon_name,
        "是否同时清除皮肤及关联插件的用户配置数据（addon_data）？\n"
        "（若日后可能重新安装并保留当前菜单布局，建议选“保留配置”）",
        nolabel="保留配置",
        yeslabel="一并清除",
    )

    removed_count, failed_remove = remove_addon_packages(
        addon_id, addon_name, targets, bundle_ids, addons_dir, system_addons_dir, clean_userdata=clean_userdata
    )

    ensure_estuary_cjk_font()

    msg = f"卸载完成：已移除 {removed_count} 个组件。"
    if kept:
        msg += f"\n已自动保留 {len(kept)} 个被其他插件依赖的公共模块。"
    if failed_remove:
        err_lines = "\n".join(f"- {aid}: {err}" for aid, err in failed_remove[:5])
        msg += f"\n\n以下组件删除失败（可能文件被占用，重启 Kodi 后可重试）：\n{err_lines}"
    dialog.ok(addon_name, msg)


def main():
    ensure_estuary_cjk_font()
    addon, addon_id, addon_name = get_self_addon()
    dialog = xbmcgui.Dialog()
    installer_path = xbmcvfs.translatePath(addon.getAddonInfo("path"))
    addons_dir = xbmcvfs.translatePath("special://home/addons/")
    system_addons_dir = xbmcvfs.translatePath("special://xbmc/addons/")
    packages_dir = os.path.join(installer_path, "resources", "packages")
    manifest_path = os.path.join(packages_dir, "manifest.json")

    if not os.path.isfile(manifest_path):
        dialog.ok(addon_name, "未找到安装清单文件 manifest.json，安装包可能已损坏。")
        return

    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    skin_id = manifest.get("skin_id", "skin.arctic.fuse.3")
    core_count = len(manifest.get("packages", []))

    while True:
        installed_skin_ver = get_installed_version(addons_dir, skin_id)
        status_tag = f"已安装 v{installed_skin_ver}" if installed_skin_ver else "未安装"

        options = [
            f"一键安装 / 升级 Arctic Fuse 3（精简核心版 {core_count} 组件，当前：{status_tag}）",
            "可选功能与扩展管理（天气 / 直播 TV / TMDb 动态模糊增强）",
            "一键强制覆盖修复（重装核心组件）",
            "一键卸载（智能安全模式：自动保留其他插件公用的底层模块）",
            "一键彻底卸载（强制删除全部皮肤及关联依赖组件）",
        ]

        if installed_skin_ver:
            if xbmc.getSkinDir() == skin_id:
                options.append(f"切换回默认皮肤（{FALLBACK_SKIN_ID}）")
            else:
                options.append(f"立即切换到皮肤（{skin_id}）")

        choice = dialog.select(addon_name, options)
        if choice < 0:
            return
        if choice == 0:
            do_install(addon_name, manifest, packages_dir, addons_dir, force_overwrite=False)
            return
        if choice == 1:
            manage_optional_features(addon_id, addon_name, manifest, packages_dir, addons_dir, system_addons_dir)
            continue
        if choice == 2:
            do_install(addon_name, manifest, packages_dir, addons_dir, force_overwrite=True)
            return
        if choice == 3:
            do_uninstall(addon_id, addon_name, manifest, addons_dir, system_addons_dir, smart_mode=True)
            return
        if choice == 4:
            do_uninstall(addon_id, addon_name, manifest, addons_dir, system_addons_dir, smart_mode=False)
            return
        if choice == 5:
            target = FALLBACK_SKIN_ID if xbmc.getSkinDir() == skin_id else skin_id
            switch_skin(target)
            return


if __name__ == "__main__":
    main()

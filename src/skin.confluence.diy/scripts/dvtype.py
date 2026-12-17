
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
import json
import sys
import os

def log(msg):
    """Helper function to log messages to Kodi log"""
    xbmc.log(f"[dvtype.py] {msg}", level=xbmc.LOGINFO)

def get_info_label(label):
    """Get the value of a Kodi InfoLabel"""
    try:
        value = xbmc.getInfoLabel(label)
        return value
    except Exception as e:
        log(f"Error getting InfoLabel {label}: {e}")
        return ""

def execute_json_rpc(method, params=None):
    """Execute a JSON-RPC request and return the parsed result object"""
    request = {
        "jsonrpc": "2.0",
        "method": method,
        "id": 1
    }
    if params:
        request["params"] = params
    
    json_string = json.dumps(request)
    response_string = xbmc.executeJSONRPC(json_string)
    
    try:
        response = json.loads(response_string)
        if 'error' in response:
            log(f"RPC Error for {method}: {response['error']}")
            return None
        
        if 'result' in response:
            return response['result']
        else:
            log(f"No result field in RPC response for {method}: {response}")
            return None
    except Exception as e:
        log(f"Failed to parse JSON RPC response: {e}")
        return None

def set_skin_string(name, value):
    """Set a skin string variable using Skin.SetString builtin"""
    command = f'Skin.SetString({name},{value})'
    xbmc.executebuiltin(command)
    log(f"Executed builtin: {command}")

def get_setting_value(setting_id):
    """Get the value of a specific setting via JSON-RPC"""
    rpc_params = {
        "setting": setting_id
    }
    
    result = execute_json_rpc("Settings.GetSettingValue", rpc_params)
    
    if result is not None and isinstance(result, dict) and 'value' in result:
        return result['value']
        
    return None

def read_file_content(filepath):
    """Read content from a system file safely"""
    try:
        if os.path.exists(filepath):
            with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
                return f.read()
        else:
            log(f"File does not exist: {filepath}")
            return None
    except Exception as e:
        log(f"Error reading file {filepath}: {e}")
        return None

def process_dv_type_setting(setting_id, mapping_dict, default_val="VS10 Only"):
    """Helper to read DV type setting and map it to a string"""
    current_type = get_setting_value(setting_id)
    log(f"Current DV Type setting: {current_type}")
    
    try:
        type_int = int(current_type)
        if type_int in mapping_dict:
            return mapping_dict[type_int]
        else:
            log(f"Unknown type value: {type_int}, defaulting to {default_val}")
            return default_val
    except (ValueError, TypeError):
        log(f"Invalid type value: {current_type}, defaulting to {default_val}")
        return default_val

def main():
    # Check arguments
    args = sys.argv[1:]
    if not args or "detect" not in args:
        log("Script run without 'detect' parameter. Exiting.")
        return

    log("Starting Dolby Vision Type detection...")

    # 1. Get System.SupportedHDRTypes using InfoLabel
    supported_hdr_types = get_info_label("System.SupportedHDRTypes")
    log(f"System.SupportedHDRTypes (InfoLabel): '{supported_hdr_types}'")

    # Normalize for case-insensitive comparison
    hdr_types_lower = supported_hdr_types.lower()
    
    cpmdvmode_val = ""
    hidehdr_val = ""
    
    # Define mappings
    map_dv = {
        0: "DV-std",
        1: "DV-LL",
        2: "HDR-444",
        3: "VS10 Only",
        4: "HDR-422"
    }
    
    map_hdr = {
        0: "PL-HDR",
        1: "PL-HDR",
        2: "HDR-444",
        3: "VS10 Only",
        4: "HDR-422"
    }

    dv_type_setting_id = "coreelec.amlogic.dolbyvision.type"
    vsvdb_setting_id = "coreelec.amlogic.dolbyvision.vsvdb.inject"

    # Determine Case
    if "vision" in hdr_types_lower:
        # Case 1: Contains "Vision"
        log("Case 1: Vision detected")
        cpmdvmode_val = process_dv_type_setting(dv_type_setting_id, map_dv)
            
    elif "hdr" in hdr_types_lower:
        # Case 2: Contains "HDR" but not "Vision"
        log("Case 2: HDR detected (no Vision)")
        cpmdvmode_val = process_dv_type_setting(dv_type_setting_id, map_hdr)
            
    else:
        # Case 3: Empty or neither Vision nor HDR in InfoLabel
        log("Case 3: No Vision or HDR detected in InfoLabel. Checking EDID file...")
        
        edid_path = "/sys/class/amhdmitx/amhdmitx0/edid"
        edid_content = read_file_content(edid_path)
        
        if edid_content:
            # Normalize for case-insensitive comparison
            edid_lower = edid_content.lower()
            has_dv = "dolbyvision" in edid_lower
            has_hdr = "hdr" in edid_lower
            
            if has_dv:
                # Sub-case 3.1: Contains "DolbyVision"
                log("Sub-case 3.1: DolbyVision detected in EDID.")
                cpmdvmode_val = process_dv_type_setting(dv_type_setting_id, map_dv)
                hidehdr_val = "2"
                
            elif has_hdr:
                # Sub-case 3.2: Contains "HDR" but not "DolbyVision"
                log("Sub-case 3.2: HDR (no DolbyVision) detected in EDID.")
                cpmdvmode_val = process_dv_type_setting(dv_type_setting_id, map_hdr)
                hidehdr_val = "1"
                
            else:
                # Sub-case 3.3: Neither "DolbyVision" nor "HDR"
                log("Sub-case 3.3: Neither DolbyVision nor HDR detected in EDID.")
                cpmdvmode_val = "VS10 Only"
                hidehdr_val = "0"
        else:
            # Fallback if EDID file cannot be read
            log("Could not read EDID file or file is empty. Defaulting to VS10 Only.")
            cpmdvmode_val = "VS10 Only"
            hidehdr_val = "0"

    # Common Step: Read vsvdb.inject for all cases (Applies to Case 1, 2, 3.1, 3.2, 3.3)
    vsvdb_value = get_setting_value(vsvdb_setting_id)
    log(f"VSVDB Inject setting: {vsvdb_value}")
    
    if isinstance(vsvdb_value, bool):
        cpmvsvdb_val = "ON" if vsvdb_value else "OFF"
    elif isinstance(vsvdb_value, str):
        cpmvsvdb_val = "ON" if vsvdb_value.lower() == "true" else "OFF"
    else:
        cpmvsvdb_val = "OFF"
        log(f"Unknown VSVDB value type: {type(vsvdb_value)}, defaulting to OFF")

    # Apply Skin Strings
    if cpmdvmode_val:
        set_skin_string("cpmdvmode", cpmdvmode_val)
    
    if hidehdr_val:
        set_skin_string("hidehdr", hidehdr_val)
        
    set_skin_string("cpmvsvdb", cpmvsvdb_val)

    log("Detection script finished.")

if __name__ == "__main__":
    main()
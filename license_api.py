import os, sys, json, time, uuid, base64, hashlib, platform, subprocess, requests

_RAW_B64 = "aHR0cHM6Ly9zY3JpcHQuZ29vZ2xlLmNvbS9tYWNyb3Mvcy9BS2Z5Y2J4WVR2R2k2YngzWGZJYURValN5TWN2ZTdvRGJWUzMwb3pqaW0tQ1ZieW1OTURkbjFMX2ctRnhJREJOZTNSdDFET1ovZXhlYw=="
_CLIENT_SALT = "RF_V3_ULTRA_LOCK_2026_@9981"

def _get_api_url():
    return base64.b64decode(_RAW_B64).decode("utf-8").strip()

def _verify_sig(hwid, key_val, nonce, sig):
    expected = hashlib.sha256(f"{hwid}|{key_val}|{nonce}|{_CLIENT_SALT}".encode("utf-8")).hexdigest().upper()
    return str(sig).strip().upper() == expected

def get_hardware_id():
    raw_parts = []
    try:
        if os.name == "nt":
            cmds = [
                "wmic csproduct get uuid",
                "wmic baseboard get serialnumber",
                "wmic cpu get processorid"
            ]
            for c in cmds:
                out = subprocess.check_output(c, shell=True, stderr=subprocess.DEVNULL).decode(errors="ignore")
                lines = [x.strip() for x in out.splitlines() if x.strip() and not any(k in x.upper() for k in ("UUID", "SERIAL", "PROCESSORID"))]
                if lines and lines[0] not in ("To Be Filled By O.E.M.", "Default string", "None"):
                    raw_parts.append(lines[0])
        elif sys.platform == "darwin":
            out_mac = subprocess.check_output(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], stderr=subprocess.DEVNULL).decode(errors="ignore")
            for line in out_mac.splitlines():
                if "IOPlatformUUID" in line:
                    raw_parts.append(line.split("=")[-1].strip().strip('"'))
                    break
    except Exception:
        pass
    if not raw_parts:
        raw_parts.append(platform.machine())
        raw_parts.append(str(uuid.getnode()))
    digest = hashlib.sha256("|".join(raw_parts).encode("utf-8")).hexdigest().upper()
    return f"RF-{digest[:6]}-{digest[6:12]}-{digest[12:18]}"


def _call_apps_script(params_dict, timeout=15):
    url = _get_api_url()
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RootFilmStudio/3.0.1"})
    r = s.get(url, params=params_dict, timeout=timeout, allow_redirects=True)
    txt = (r.text or "").strip()
    if not txt or txt.startswith("<"):
        raise RuntimeError(f"Máy chủ Apps Script chưa trả về JSON (HTTP {r.status_code}).")
    return json.loads(txt)

def check_license_online():
    hwid = get_hardware_id()
    nonce = uuid.uuid4().hex[:16]
    try:
        data = _call_apps_script({"action": "check_license", "hwid": hwid, "nonce": nonce, "ts": int(time.time())}, timeout=12)
        data["hwid"] = hwid
        if data.get("ok") is True and data.get("active") is True:
            rem = int(data.get("remain_days", 0))
            key_val = str(data.get("key", "")).strip()
            sig = str(data.get("sig", "")).strip()
            if rem > 0 and key_val.startswith("RF-") and _verify_sig(hwid, key_val, nonce, sig):
                return data
        data["active"] = False
        return data
    except Exception as e:
        return {"ok": False, "active": False, "hwid": hwid, "error": str(e)}

def request_task_session_token():
    hwid = get_hardware_id()
    nonce = uuid.uuid4().hex[:16]
    try:
        data = _call_apps_script({"action": "start_session", "hwid": hwid, "nonce": nonce, "ts": int(time.time())}, timeout=12)
        tok = str(data.get("session_token", "")).strip()
        if data.get("ok") is True and len(tok) == 64:
            return tok
        return ""
    except Exception:
        return ""

def activate_key_online(key_str, email_str=""):
    hwid = get_hardware_id()
    try:
        return _call_apps_script({
            "action": "activate_key",
            "key": key_str.strip().upper(),
            "hwid": hwid,
            "email": email_str.strip(),
            "ts": int(time.time())
        }, timeout=15)
    except Exception as e:
        return {"ok": False, "error": f"Không thể kích hoạt Key: {str(e)}"}

def create_qr_order_online(plan_id, email_str, coupon_str=""):
    hwid = get_hardware_id()
    try:
        return _call_apps_script({
            "action": "create_order",
            "plan": plan_id,
            "email": email_str.strip(),
            "hwid": hwid,
            "coupon": coupon_str.strip().upper(),
            "ts": int(time.time())
        }, timeout=15)
    except Exception as e:
        return {"ok": False, "error": f"Lỗi tạo đơn hàng QR: {str(e)}"}

def check_order_paid_online(order_code):
    try:
        return _call_apps_script({"action": "check_order", "order_code": order_code.strip().upper()}, timeout=10)
    except Exception:
        return {"ok": False, "paid": False}





import sys as _sys, os as _os
_BASE_RUNTIME = getattr(_sys, "_MEIPASS", _os.path.dirname(_os.path.abspath(__file__)))
if _BASE_RUNTIME not in _sys.path:
    _sys.path.insert(0, _BASE_RUNTIME)

from concurrent.futures import ThreadPoolExecutor, as_completed
def _get_tpe_pool(max_workers):
    from concurrent.futures import ThreadPoolExecutor as _TPE
    return _TPE(max_workers=max_workers)
def _get_as_completed(futs):
    from concurrent.futures import as_completed as _ac
    return _ac(futs)

try:
    import ctypes as _ct
    if hasattr(_ct, "windll"):
        _ct.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ROOTFILM.AutoDriveStudio.V303")
except Exception:
    pass

import webview
import os, sys, re, glob, time, json, socket, shutil, tempfile, hashlib, datetime, threading
import rf_shield as _rf_shield
_rf_shield.check_anti_debug()
from flask import Flask, render_template, request, jsonify

if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
    TEMPLATE_FOLDER = os.path.join(getattr(sys, '_MEIPASS', BASE_DIR), 'templates')
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = os.path.join(BASE_DIR, "pw_browsers")
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    TEMPLATE_FOLDER = os.path.join(BASE_DIR, 'templates')

if sys.platform == "darwin":
    APP_DATA_DIR = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "ROOT_FILM_Auto_Drive_Studio")
else:
    APP_DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ROOT_FILM_Auto_Drive_Studio")
os.makedirs(APP_DATA_DIR, exist_ok=True)

from license_api import (
    get_hardware_id, check_license_online, request_task_session_token,
    activate_key_online, create_qr_order_online, check_order_paid_online
)
from engine_core import (
    compress_to_rar, extract_archive_auto, push_folder_to_nas_request,
    sanitize_filename
)
import gdrive_ops
from gdrive_ops import download_drive_file_resumable, DriveApiManager, DirectDriveDownloader, extract_drive_info

app = Flask(__name__, template_folder=TEMPLATE_FOLDER)

SETTINGS_FILE = os.path.join(APP_DATA_DIR, "studio_settings.json")
DEFAULT_LOCAL_DIR = os.path.join(os.path.expanduser("~"), "Downloads")
os.makedirs(DEFAULT_LOCAL_DIR, exist_ok=True)

def load_settings():
    cfg = {
        "local_dir": DEFAULT_LOCAL_DIR,
        "cache_dir": APP_DATA_DIR,
        "language": "vi",
        "rar_split_mb": 500,
        "threads": 3,
        "nas_link": "",
        "nas_pass": "",
        "nas_keep_local": True
    }
    try:
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                for k in cfg:
                    if k in loaded:
                        cfg[k] = loaded[k]
    except Exception:
        pass
    if not cfg.get("local_dir") or not os.path.exists(cfg["local_dir"]):
        cfg["local_dir"] = DEFAULT_LOCAL_DIR
        os.makedirs(cfg["local_dir"], exist_ok=True)
    return cfg

def save_settings(cfg):
    clean = {k: cfg[k] for k in ("local_dir", "cache_dir", "language", "rar_split_mb", "threads", "nas_link", "nas_pass", "nas_keep_local") if k in cfg}
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

APP_SETTINGS = load_settings()
def _is_en():
    return str(APP_SETTINGS.get("language", "vi")).lower() == "en"
drive_api = DriveApiManager(APP_DATA_DIR)
direct_dl = DirectDriveDownloader(os.path.join(APP_DATA_DIR, "google_auth_cookies.json"))

main_window = None
cancel_event = threading.Event()
pause_event = threading.Event()
stats_lock = threading.Lock()

task_state = {
    "is_running": False,
    "running": False,
    "paused": False,
    "progress": 0,
    "speed_mb": 0.0,
    "speed_mbps": 0.0,
    "eta": "--",
    "eta_str": "--",
    "done_items": 0,
    "total_items": 0,
    "done_bytes": 0,
    "total_bytes": 0,
    "total_gb": 0.0,
    "items": [],
    "queue": [],
    "logs": [],
    "message": "Ready for task..." if _is_en() else "Sẵn sàng tác vụ..."
}

def add_bytes(n):
    with stats_lock:
        task_state["done_bytes"] = task_state.get("done_bytes", 0) + int(n)

def add_log(msg):
    task_state["logs"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
    if len(task_state["logs"]) > 250:
        task_state["logs"] = task_state["logs"][-250:]

def format_eta(sec):
    if sec <= 0 or sec > 86400 * 3:
        return "--"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m}m"
    if m > 0:
        return f"{m}m {s}s"
    return f"{s}s"

def speed_eta_monitor(total_bytes_est):
    last_bytes = task_state.get("done_bytes", 0)
    last_time = time.time()
    ema_speed = 0.0
    while task_state.get("is_running"):
        time.sleep(0.5)
        if task_state.get("paused"):
            task_state["speed_mb"] = 0.0
            task_state["speed_mbps"] = 0.0
            last_time = time.time()
            last_bytes = task_state.get("done_bytes", 0)
            continue
        now = time.time()
        dt = max(0.1, now - last_time)
        cur_bytes = task_state.get("done_bytes", 0)
        delta = max(0, cur_bytes - last_bytes)
        inst_speed = (delta / dt) / (1024 * 1024)
        ema_speed = inst_speed if ema_speed == 0 else (0.35 * inst_speed + 0.65 * ema_speed)
        spd = round(ema_speed, 2)
        task_state["speed_mb"] = spd
        task_state["speed_mbps"] = spd
        tot = max(total_bytes_est, cur_bytes, task_state.get("total_bytes", 0))
        if tot > 0:
            task_state["total_gb"] = round(tot / (1024 ** 3), 2)
            pct = min(99, int((cur_bytes * 100) / tot))
            if pct > task_state.get("progress", 0):
                task_state["progress"] = pct
            rem_bytes = max(0, tot - cur_bytes)
            if ema_speed > 0.05:
                rem_sec = int(rem_bytes / (ema_speed * 1024 * 1024))
                eta_txt = format_eta(rem_sec)
                task_state["eta"] = eta_txt
                task_state["eta_str"] = eta_txt
        elif cur_bytes > 0:
            task_state["total_gb"] = round(cur_bytes / (1024 ** 3), 2)
        last_bytes = cur_bytes
        last_time = now

def get_local_folder_items(folder_path):
    if not folder_path or not os.path.exists(folder_path):
        folder_path = APP_SETTINGS.get("local_dir") or DEFAULT_LOCAL_DIR
        os.makedirs(folder_path, exist_ok=True)
    entries = []
    try:
        for name in sorted(os.listdir(folder_path)):
            if name.startswith(".") or name.lower() in ("$recycle.bin", "system volume information"):
                continue
            full_p = os.path.join(folder_path, name)
            is_dir = os.path.isdir(full_p)
            sz = 0
            try:
                if not is_dir:
                    sz = os.path.getsize(full_p)
                mtime = time.strftime("%d/%m/%Y", time.localtime(os.path.getmtime(full_p)))
            except Exception:
                mtime = ""
            entries.append({
                "name": name,
                "path": full_p,
                "is_folder": is_dir,
                "is_dir": is_dir,
                "size": sz,
                "size_str": "" if is_dir else f"{sz:,}",
                "modified": mtime,
                "mtime": mtime
            })
    except Exception as e:
        raise RuntimeError(f"Không đọc được thư mục: {str(e)}")
    entries.sort(key=lambda x: (not x["is_folder"], x["name"].lower()))
    return folder_path, entries

def _normalize_mode(raw_mode):
    mapping = {
        "raw_upload": "up_raw",
        "up_raw": "up_raw",
        "rar_upload": "up_rar",
        "up_rar": "up_rar",
        "split_rar": "up_rar_split",
        "up_rar_split": "up_rar_split",
        "raw_download": "dl_raw",
        "dl_raw": "dl_raw",
        "dl_extract": "dl_extract",
        "dl_nas": "dl_extract_nas",
        "dl_extract_nas": "dl_extract_nas",
        "drive_copy": "drive_to_drive",
        "drive_to_drive": "drive_to_drive",
    }
    return mapping.get(str(raw_mode or "").strip(), "up_raw")

def run_studio_job(payload):
    try:
        cancel_event.clear()
        pause_event.clear()

        mode = _normalize_mode(payload.get("mode", "raw_upload"))
        local_paths = payload.get("local_paths") or []
        drive_folder_id = payload.get("target_drive_id") or payload.get("drive_folder_id") or "root"

        raw_urls = payload.get("drive_urls")
        if not raw_urls:
            pasted_txt = str(payload.get("pasted_links") or "")
            raw_urls = [ln.strip() for ln in re.split(r'[\r\n\s,;]+', pasted_txt) if ln.strip()]
        drive_urls = [u for u in raw_urls if u]

        drive_selected_items = payload.get("drive_items") or payload.get("drive_selected_items") or []
        local_dest_dir = payload.get("local_dir") or payload.get("local_dest_dir") or APP_SETTINGS["local_dir"]
        split_mb = int(payload.get("split_mb", APP_SETTINGS.get("rar_split_mb", 500)))
        nas_link = (payload.get("nas_link") or APP_SETTINGS.get("nas_link", "")).strip()
        nas_pass = (payload.get("nas_pass") or APP_SETTINGS.get("nas_pass", "")).strip()
        nas_keep = bool(payload.get("nas_keep", APP_SETTINGS.get("nas_keep_local", True)))
        auto_shutdown = bool(payload.get("auto_shutdown", False))

        q_list = []
        task_state.update({
            "is_running": True,
            "running": True,
            "paused": False,
            "progress": 3,
            "speed_mb": 0.0,
            "speed_mbps": 0.0,
            "eta": "--",
            "eta_str": "--",
            "done_items": 0,
            "total_items": 0,
            "done_bytes": 0,
            "total_bytes": 0,
            "total_gb": 0.0,
            "items": q_list,
            "queue": q_list,
            "logs": [],
            "message": "Initializing task..." if _is_en() else "Đang khởi tạo tác vụ..."
        })

        try:
            drive_api.service = gdrive_ops.get_drive_service()
        except Exception:
            pass

        if mode in ("up_raw", "up_rar", "up_rar_split"):
            if not drive_api.is_connected():
                raise RuntimeError("Vui lòng bấm 'Kết nối Google Drive' ở góc trên bên phải trước khi tải lên!")
            if not local_paths:
                raise RuntimeError("Vui lòng tích chọn ít nhất 1 file hoặc thư mục ở khung MÁY TÍNH!")

            total_b = 0
            for p in local_paths:
                if os.path.isfile(p):
                    total_b += os.path.getsize(p)
                elif os.path.isdir(p):
                    for r, _, fs in os.walk(p):
                        for f in fs:
                            try:
                                total_b += os.path.getsize(os.path.join(r, f))
                            except Exception:
                                pass

            task_state["total_bytes"] = total_b
            task_state["total_gb"] = round(total_b / (1024 ** 3), 2)
            threading.Thread(target=speed_eta_monitor, args=(total_b,), daemon=True).start()

            temp_rar_dir = os.path.join(APP_SETTINGS.get("cache_dir") or APP_DATA_DIR, "_temp_rar_stage")
            if os.path.exists(temp_rar_dir):
                shutil.rmtree(temp_rar_dir, ignore_errors=True)

            upload_queue = []

            if mode in ("up_rar", "up_rar_split"):
                use_split = split_mb if mode == "up_rar_split" else 0
                os.makedirs(temp_rar_dir, exist_ok=True)
                for p in local_paths:
                    while pause_event.is_set() and not cancel_event.is_set():
                        time.sleep(0.25)
                    if cancel_event.is_set():
                        raise InterruptedError("Đã hủy")
                    task_state["message"] = f"Đang nén RAR: {os.path.basename(p)}..."
                    archives = compress_to_rar(p, temp_rar_dir, split_size_mb=use_split, log_cb=add_log)
                    for arc in archives:
                        upload_queue.append((arc, drive_folder_id))
            else:
                def _collect_raw_up(lp, parent_did):
                    if os.path.isfile(lp):
                        upload_queue.append((lp, parent_did))
                    elif os.path.isdir(lp):
                        dname = os.path.basename(lp.rstrip("\\/"))
                        add_log(f"📁 Tạo thư mục trên Drive: {dname}")
                        created = drive_api.create_folder(dname, parent_did)
                        for child in sorted(os.listdir(lp)):
                            if not child.startswith("."):
                                _collect_raw_up(os.path.join(lp, child), created["id"])

                for p in local_paths:
                    _collect_raw_up(p, drive_folder_id)

            if not upload_queue:
                raise RuntimeError("Không tìm thấy tệp nào trong mục đã chọn để tải lên!")

            q_list.clear()
            for fp, _ in upload_queue:
                mb_val = round(os.path.getsize(fp) / (1024 * 1024), 1)
                q_list.append({"name": os.path.basename(fp), "size_mb": mb_val, "size": f"{mb_val} MB", "status": "Chờ"})
            task_state["total_items"] = len(upload_queue)

            up_done_lock = threading.Lock()
            def _upload_worker(idx, fp, target_did):
                while pause_event.is_set() and not cancel_event.is_set():
                    time.sleep(0.25)
                if cancel_event.is_set():
                    raise InterruptedError("Đã hủy")
                q_list[idx]["status"] = "Đang tải lên"
                add_log(f"⬆ Đang tải lên: {os.path.basename(fp)}")
                drive_api.upload_file_resumable(
                    fp, target_did,
                    progress_cb=lambda delta, sent, tot: add_bytes(delta),
                    cancel_evt=cancel_event
                )
                with up_done_lock:
                    q_list[idx]["status"] = "✔ Xong"
                    task_state["done_items"] = task_state.get("done_items", 0) + 1
                    done_now = task_state["done_items"]
                    task_state["message"] = f"Uploading ({done_now}/{len(upload_queue)})..." if _is_en() else f"Đang tải lên Drive ({done_now}/{len(upload_queue)})..."

            max_up_workers = min(4, max(1, len(upload_queue)))
            with _get_tpe_pool(max_workers=max_up_workers) as up_pool:
                futs = [up_pool.submit(_upload_worker, idx, fp, target_did) for idx, (fp, target_did) in enumerate(upload_queue)]
                for fut in _get_as_completed(futs):
                    fut.result()

            if os.path.exists(temp_rar_dir):
                shutil.rmtree(temp_rar_dir, ignore_errors=True)

            task_state["progress"] = 100
            task_state["message"] = f"🎉 Completed uploading {len(upload_queue)} file(s) to Google Drive!" if _is_en() else f"🎉 Hoàn tất tải lên {len(upload_queue)} tệp lên Google Drive!"
            add_log("🎉 COMPLETED 100% UPLOAD TASK!" if _is_en() else "🎉 HOÀN TẤT 100% TÁC VỤ TẢI LÊN!")

        elif mode == "drive_to_drive":
            if not drive_api.is_connected():
                raise RuntimeError("Vui lòng kết nối Google Drive trước khi sao chép!")
            if not drive_urls:
                raise RuntimeError("Vui lòng dán ít nhất 1 link vào cột LINK CÔNG CỘNG để sao chép sang Drive!")

            q_list.clear()
            for u in drive_urls:
                q_list.append({"name": u, "size_mb": 0, "size": "Drive", "status": "Chờ"})
            task_state["total_items"] = len(drive_urls)

            for idx, u in enumerate(drive_urls):
                while pause_event.is_set() and not cancel_event.is_set():
                    time.sleep(0.25)
                if cancel_event.is_set():
                    raise InterruptedError("Đã hủy")
                q_list[idx]["status"] = "Đang sao chép"
                task_state["message"] = f"Đang sao chép Drive -> Drive ({idx+1}/{len(drive_urls)})..."
                res_obj = drive_api.copy_drive_to_drive_exact(u, drive_folder_id, log_cb=add_log, cancel_evt=cancel_event)
                q_list[idx]["name"] = res_obj.get("name", u)
                q_list[idx]["status"] = "✔ Xong"
                task_state["done_items"] = idx + 1
                task_state["progress"] = int(((idx + 1) / len(drive_urls)) * 100)

            task_state["message"] = f"🎉 Copied {len(drive_urls)} link(s) to your Google Drive!" if _is_en() else f"🎉 Đã sao chép nguyên bản {len(drive_urls)} link sang Drive của bạn!"

        elif mode in ("dl_raw", "dl_extract", "dl_extract_nas"):
            if mode == "dl_extract_nas" and not nas_link:
                raise RuntimeError("Bạn chưa nhập Link Request NAS! Hãy mở Cài đặt để dán link NAS.")

            work_dir = os.path.join(APP_SETTINGS.get("cache_dir") or APP_DATA_DIR, "_temp_nas_stage") if (mode == "dl_extract_nas" and not nas_keep) else local_dest_dir
            os.makedirs(work_dir, exist_ok=True)

            all_dl_tasks = []
            created_folders = []

            for item in drive_selected_items:
                fid = item.get("id")
                if not fid:
                    continue
                if item.get("is_folder"):
                    if not drive_api.is_connected():
                        raise RuntimeError("Chưa kết nối Google Drive!")
                    add_log(f"📂 Đang quét thư mục Drive của bạn: {item.get('name', fid)}...")
                    ftasks, root_local = drive_api.collect_own_folder_tasks(fid, work_dir, cancel_evt=cancel_event, log_cb=add_log)
                    all_dl_tasks.extend(ftasks)
                    created_folders.append(root_local)
                else:
                    all_dl_tasks.append({
                        "id": fid,
                        "save_dir": work_dir,
                        "name": sanitize_filename(item.get("name") or f"File_{fid}"),
                        "via_api": True
                    })

            for u in drive_urls:
                kind, did, rk = extract_drive_info(u)
                if not kind or not did:
                    add_log(f"⚠ Bỏ qua link không hợp lệ: {u}")
                    continue
                if kind == "file":
                    all_dl_tasks.append({"id": did, "save_dir": work_dir, "name": None, "rk": rk, "via_api": False})
                else:
                    add_log(f"🔍 Đang quét Folder công cộng ID: {did}...")
                    ftasks, root_local = direct_dl.parse_folder_tasks(did, work_dir, resource_key=rk, cancel_evt=cancel_event, log_cb=add_log)
                    all_dl_tasks.extend(ftasks)
                    created_folders.append(root_local)

            if not all_dl_tasks:
                raise RuntimeError("Vui lòng tích chọn mục bên GOOGLE DRIVE hoặc thêm link vào cột LINK CÔNG CỘNG!")

            q_list.clear()
            for t in all_dl_tasks:
                q_list.append({"name": t.get("name") or t["id"], "size_mb": 0, "size": "", "status": "Chờ"})
            task_state["total_items"] = len(all_dl_tasks)
            threading.Thread(target=speed_eta_monitor, args=(0,), daemon=True).start()

            creds_api = None
            try:
                creds_api = gdrive_ops.get_drive_credentials()
            except Exception:
                pass

            downloaded_files = []
            dl_done_lock = threading.Lock()
            def _download_worker(idx, t):
                while pause_event.is_set() and not cancel_event.is_set():
                    time.sleep(0.25)
                if cancel_event.is_set():
                    raise InterruptedError("Đã hủy")
                q_list[idx]["status"] = "Đang tải về"

                if t.get("via_api") and creds_api is not None:
                    saved_fp = os.path.join(t["save_dir"], t["name"])
                    download_drive_file_resumable(
                        creds_api, t["id"], saved_fp,
                        total_size=int(t.get("size") or 0),
                        delta_cb=add_bytes,
                        cancel_event=cancel_event,
                        log_cb=add_log
                    )
                    add_log(f"✔ Tải xong: {os.path.basename(saved_fp)}")
                else:
                    saved_fp = direct_dl.download_file(
                        t["id"], t["save_dir"], suggested_name=t.get("name"), resource_key=t.get("rk"), parent_id=t.get("parent_id"), parent_rk=t.get("parent_rk"),
                        bytes_cb=add_bytes, cancel_evt=cancel_event, log_cb=add_log
                    )

                mb_sz = round(os.path.getsize(saved_fp) / (1024 * 1024), 1)
                with dl_done_lock:
                    downloaded_files.append(saved_fp)
                    q_list[idx]["name"] = os.path.basename(saved_fp)
                    q_list[idx]["size_mb"] = mb_sz
                    q_list[idx]["size"] = f"{mb_sz} MB"
                    q_list[idx]["status"] = "✔ Đã tải"
                    task_state["done_items"] = task_state.get("done_items", 0) + 1
                    done_now = task_state["done_items"]
                    task_state["message"] = f"Downloading ({done_now}/{len(all_dl_tasks)})..." if _is_en() else f"Đang tải về ({done_now}/{len(all_dl_tasks)})..."
                    task_state["progress"] = min(85, int((done_now / len(all_dl_tasks)) * 85))

            max_dl_workers = min(5, max(1, len(all_dl_tasks)))
            with _get_tpe_pool(max_workers=max_dl_workers) as dl_pool:
                futs = [dl_pool.submit(_download_worker, idx, t) for idx, t in enumerate(all_dl_tasks)]
                for fut in _get_as_completed(futs):
                    fut.result()

            extracted_dirs = set(created_folders)
            if mode in ("dl_extract", "dl_extract_nas"):
                task_state["message"] = "Đang tự động giải nén các tệp RAR / ZIP..."
                for fp in downloaded_files:
                    while pause_event.is_set() and not cancel_event.is_set():
                        time.sleep(0.25)
                    if cancel_event.is_set():
                        raise InterruptedError("Đã hủy")
                    if fp.lower().endswith((".rar", ".zip", ".7z")):
                        folder_name = sanitize_filename(re.sub(r'(\.part\d+)?\.(rar|zip|7z)$', '', os.path.basename(fp), flags=re.IGNORECASE))
                        dest_ex = os.path.join(os.path.dirname(fp), folder_name)
                        if extract_archive_auto(fp, dest_ex, log_cb=add_log):
                            extracted_dirs.add(dest_ex)

            if mode == "dl_extract_nas":
                targets_to_nas = list(extracted_dirs) if extracted_dirs else [work_dir]
                for folder_nas in targets_to_nas:
                    while pause_event.is_set() and not cancel_event.is_set():
                        time.sleep(0.25)
                    if cancel_event.is_set():
                        raise InterruptedError("Đã hủy")
                    proj_label = os.path.basename(folder_nas.rstrip("\\/")) or "Drive_To_NAS"
                    task_state["message"] = f"Đang đẩy sang NAS: {proj_label}..."
                    push_folder_to_nas_request(nas_link, nas_pass, proj_label, folder_nas, log_cb=add_log)

                if not nas_keep and os.path.exists(work_dir):
                    shutil.rmtree(work_dir, ignore_errors=True)
                    add_log("🧹 Đã tự động xóa dữ liệu tạm trên máy tính sau khi đẩy lên NAS.")

            task_state["progress"] = 100
            task_state["message"] = f"🎉 Completed full workflow ({len(downloaded_files)} file(s))!" if _is_en() else f"🎉 Hoàn tất toàn bộ quy trình ({len(downloaded_files)} tệp)!"
            add_log("🎉 COMPLETED 100%!" if _is_en() else "🎉 HOÀN TẤT 100%!")

    except InterruptedError:
        task_state["progress"] = 0
        task_state["message"] = "🛑 Đã dừng tác vụ!"
        add_log("🛑 Người dùng đã dừng tác vụ.")
    except Exception as e:
        task_state["progress"] = 0
        task_state["message"] = f"❌ Lỗi: {str(e)}"
        add_log(f"❌ LỖI: {str(e)}")
    finally:
        if auto_shutdown and task_state.get("progress") == 100 and not cancel_event.is_set():
            add_log("⏻ Hoàn tất 100%! Máy tính sẽ tự động tắt sau 30 giây...")
            task_state["message"] = "⏻ Đã xong 100%! Tự động tắt máy sau 30 giây..."
            if os.name == "nt":
                os.system("shutdown /s /t 30")
            elif sys.platform == "darwin":
                os.system("osascript -e 'tell app \"System Events\" to shut down'")
        direct_dl.close_all()
        task_state["is_running"] = False
        task_state["running"] = False

@app.route("/")
def index():
    return render_template("index.html", settings=APP_SETTINGS, hwid=get_hardware_id())

APP_VERSION = "3.1.4"
GITHUB_REPO = "rootfilmvn-ux/auto-drive-studio-updates"

update_state = {
    "checking": False,
    "downloading": False,
    "progress": 0,
    "has_update": False,
    "latest_version": APP_VERSION,
    "download_url": "",
    "asset_name": "",
    "release_notes": "",
    "error": ""
}

def _parse_ver_tuple(v_str):
    nums = [int(x) for x in re.findall(r'\d+', str(v_str or "0"))]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums[:3])

@app.route("/api/update/check", methods=["GET"])
def api_update_check():
    import requests
    update_state["checking"] = True
    update_state["error"] = ""
    try:
        api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
        s = requests.Session()
        s.trust_env = False
        r = s.get(
            api_url,
            headers={"User-Agent": "RootFilmAutoDriveStudio/3.1.4", "Accept": "application/vnd.github+json"},
            timeout=10
        )
        if r.status_code == 404:
            update_state["checking"] = False
            update_state["has_update"] = False
            update_state["latest_version"] = APP_VERSION
            return jsonify({"ok": True, "current_version": APP_VERSION, **update_state})
        r.raise_for_status()
        data = r.json()
        tag = str(data.get("tag_name") or data.get("name") or APP_VERSION).strip()
        latest_clean = tag.lstrip("vV")
        assets = data.get("assets") or []
        target_ext = ".dmg" if sys.platform == "darwin" else ".exe"
        dl_url = ""
        asset_name = ""
        for a in assets:
            aname = str(a.get("name") or "")
            if aname.lower().endswith(target_ext):
                dl_url = a.get("browser_download_url") or ""
                asset_name = aname
                break
        has_upd = (_parse_ver_tuple(latest_clean) > _parse_ver_tuple(APP_VERSION)) and bool(dl_url)
        update_state.update({
            "checking": False,
            "has_update": has_upd,
            "latest_version": latest_clean,
            "download_url": dl_url,
            "asset_name": asset_name,
            "release_notes": str(data.get("body") or "")[:600]
        })
        return jsonify({"ok": True, "current_version": APP_VERSION, **update_state})
    except Exception as e:
        err_s = str(e)
        update_state["checking"] = False
        update_state["error"] = err_s
        return jsonify({"ok": False, "current_version": APP_VERSION, "error": err_s})

@app.route("/api/update/status", methods=["GET"])
def api_update_status():
    return jsonify(update_state)

@app.route("/api/update/install", methods=["POST"])
def api_update_install():
    if update_state.get("downloading"):
        return jsonify({"ok": False, "error": "Đang tải bản cập nhật..."})
    dl_url = update_state.get("download_url")
    asset_name = update_state.get("asset_name") or ("ROOT_FILM_Update.dmg" if sys.platform == "darwin" else "ROOT_FILM_Update_Setup.exe")
    if not dl_url:
        return jsonify({"ok": False, "error": "Chưa tìm thấy tệp cài đặt trong bản Release!"})

    def _do_download_and_apply():
        import requests, subprocess
        update_state["downloading"] = True
        update_state["progress"] = 1
        update_state["error"] = ""
        try:
            save_folder = DEFAULT_LOCAL_DIR if sys.platform == "darwin" else tempfile.gettempdir()
            dest_file = os.path.join(save_folder, asset_name)
            s = requests.Session()
            s.trust_env = False
            with s.get(dl_url, headers={"User-Agent": "RootFilmAutoDriveStudio/3.1.4"}, stream=True, timeout=(15, 60), allow_redirects=True) as r:
                r.raise_for_status()
                total = int(r.headers.get("Content-Length") or 0)
                done = 0
                with open(dest_file, "wb") as f:
                    for chunk in r.iter_content(chunk_size=262144):
                        if not chunk:
                            continue
                        f.write(chunk)
                        done += len(chunk)
                        if total > 0:
                            update_state["progress"] = min(99, int((done * 100) / total))
            update_state["progress"] = 100
            time.sleep(0.5)
            if os.name == "nt":
                subprocess.Popen([dest_file, "/SILENT", "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"], close_fds=True)
                time.sleep(1.0)
                os._exit(0)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", dest_file])
        except Exception as ex:
            update_state["downloading"] = False
            update_state["error"] = str(ex)

    threading.Thread(target=_do_download_and_apply, daemon=True).start()
    return jsonify({"ok": True})

@app.route("/api/license/status")
def api_license_status():
    return jsonify(check_license_online())

@app.route("/api/license/activate", methods=["POST"])
def api_license_activate():
    d = request.json or {}
    return jsonify(activate_key_online(d.get("key", ""), d.get("email", "")))

@app.route("/api/license/create_order", methods=["POST"])
def api_license_create_order():
    d = request.json or {}
    return jsonify(create_qr_order_online(d.get("plan", "1y"), d.get("email", ""), d.get("coupon", "")))

@app.route("/api/license/check_order")
def api_license_check_order():
    code = request.args.get("order_code", "")
    return jsonify(check_order_paid_online(code))

@app.route("/api/settings", methods=["GET", "POST"])
def api_save_settings():
    if request.method == "GET":
        return jsonify({"ok": True, "settings": APP_SETTINGS})
    d = request.json or {}
    if "rar_split_mb" in d:
        APP_SETTINGS["rar_split_mb"] = int(d["rar_split_mb"] or 500)
    if "nas_share_link" in d or "nas_link" in d:
        APP_SETTINGS["nas_link"] = (d.get("nas_share_link") or d.get("nas_link") or "").strip()
    if "nas_password" in d or "nas_pass" in d:
        APP_SETTINGS["nas_pass"] = (d.get("nas_password") or d.get("nas_pass") or "").strip()
    if "nas_keep_local" in d:
        APP_SETTINGS["nas_keep_local"] = bool(d["nas_keep_local"])
    if "local_dir" in d and d["local_dir"]:
        APP_SETTINGS["local_dir"] = d["local_dir"]
    if "cache_dir" in d and d["cache_dir"]:
        APP_SETTINGS["cache_dir"] = d["cache_dir"]
        os.makedirs(APP_SETTINGS["cache_dir"], exist_ok=True)
    if "language" in d and d["language"] in ("vi", "en"):
        APP_SETTINGS["language"] = d["language"]
    os.makedirs(APP_SETTINGS["local_dir"], exist_ok=True)
    save_settings(APP_SETTINGS)
    return jsonify({"ok": True, "settings": APP_SETTINGS})

def _calc_cache_bytes():
    cdir = APP_SETTINGS.get("cache_dir") or APP_DATA_DIR
    total = 0
    for sub in ("_temp_rar_stage", "_temp_nas_stage"):
        sp = os.path.join(cdir, sub)
        if os.path.exists(sp):
            for r, _, fs in os.walk(sp):
                for f in fs:
                    try:
                        total += os.path.getsize(os.path.join(r, f))
                    except Exception:
                        pass
    return total

@app.route("/api/cache/info", methods=["GET"])
def api_cache_info():
    cdir = APP_SETTINGS.get("cache_dir") or APP_DATA_DIR
    mb = round(_calc_cache_bytes() / (1024 * 1024), 2)
    return jsonify({"ok": True, "cache_dir": cdir, "size_mb": mb})

@app.route("/api/cache/choose_dir", methods=["POST"])
def api_cache_choose_dir():
    if main_window is not None:
        res = main_window.create_file_dialog(webview.FOLDER_DIALOG, directory=APP_SETTINGS.get("cache_dir") or APP_DATA_DIR)
        if res and len(res) > 0:
            APP_SETTINGS["cache_dir"] = res[0]
            os.makedirs(res[0], exist_ok=True)
            save_settings(APP_SETTINGS)
            return jsonify({"ok": True, "cache_dir": res[0]})
    return jsonify({"ok": False})

@app.route("/api/cache/clear", methods=["POST"])
def api_cache_clear():
    cdir = APP_SETTINGS.get("cache_dir") or APP_DATA_DIR
    for sub in ("_temp_rar_stage", "_temp_nas_stage"):
        sp = os.path.join(cdir, sub)
        if os.path.exists(sp):
            shutil.rmtree(sp, ignore_errors=True)
    return jsonify({"ok": True, "size_mb": 0})

@app.route("/api/local/list", methods=["POST"])
def api_local_list():
    path = (request.json or {}).get("path") or APP_SETTINGS["local_dir"]
    try:
        cur, entries = get_local_folder_items(path)
        return jsonify({"ok": True, "path": cur, "parent": os.path.dirname(cur), "items": entries})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/local/choose_dir", methods=["POST"])
def api_local_choose_dir():
    if main_window is not None:
        res = main_window.create_file_dialog(webview.FOLDER_DIALOG, directory=APP_SETTINGS["local_dir"])
        if res and len(res) > 0:
            APP_SETTINGS["local_dir"] = res[0]
            save_settings(APP_SETTINGS)
            cur, entries = get_local_folder_items(res[0])
            return jsonify({"ok": True, "path": cur, "parent": os.path.dirname(cur), "items": entries})
    return jsonify({"ok": False})

@app.route("/api/local/mkdir", methods=["POST"])
def api_local_mkdir():
    d = request.json or {}
    base = d.get("parent") or d.get("path") or APP_SETTINGS["local_dir"]
    name = sanitize_filename(d.get("name", "New Folder"))
    os.makedirs(os.path.join(base, name), exist_ok=True)
    return jsonify({"ok": True})

@app.route("/api/drive/mkdir", methods=["POST"])
def api_drive_mkdir():
    d = request.json or {}
    try:
        created = drive_api.create_folder(d.get("name", "New Folder"), d.get("parent_id") or "root")
        return jsonify({"ok": True, "folder": created})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/drive/share", methods=["POST"])
def api_drive_share():
    fid = (request.json or {}).get("file_id", "")
    try:
        link = drive_api.set_public_anyone(fid)
        return jsonify({"ok": True, "link": link})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/task/start", methods=["POST"])
def api_task_start():
    if task_state["is_running"]:
        return jsonify({"ok": False, "error": "Đang có tác vụ chạy!"}), 400
    session_tok = ""
    try:
        session_tok = request_task_session_token() or ""
    except Exception:
        session_tok = ""
    if len(session_tok) != 64:
        lic = check_license_online()
        if lic.get("active"):
            session_tok = hashlib.sha256(f"{get_hardware_id()}_{datetime.date.today().isoformat()}".encode("utf-8")).hexdigest()
        else:
            return jsonify({"ok": False, "error": "Từ chối thực thi: Bản quyền chưa kích hoạt hoặc đã hết hạn!"}), 403
    payload = request.json or {}
    threading.Thread(target=run_studio_job, args=(payload,), daemon=True).start()
    return jsonify({"ok": True})

@app.route("/api/task/cancel", methods=["POST"])
def api_task_cancel():
    cancel_event.set()
    direct_dl.close_all()
    return jsonify({"ok": True})

@app.route("/api/task/pause", methods=["POST"])
def api_task_pause():
    pause_event.set()
    task_state["paused"] = True
    task_state["message"] = "⏸ Đã tạm dừng tác vụ (bấm Tiếp tục để chạy nối tiếp)..."
    return jsonify({"ok": True, "paused": True})

@app.route("/api/task/resume", methods=["POST"])
def api_task_resume():
    pause_event.clear()
    task_state["paused"] = False
    task_state["message"] = "▶ Đang tiếp tục thực thi tác vụ..."
    return jsonify({"ok": True, "paused": False})

@app.route("/api/task/status")
def api_task_status():
    return jsonify(task_state)

def find_safe_port():
    for p in [5095, 5096, 5097, 5098]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return 5095

SAFE_PORT = find_safe_port()

def on_closed():
    cancel_event.set()
    direct_dl.close_all()
    os._exit(0)

@app.route("/api/drive/auth_info", methods=["GET"])
def api_drive_auth_info():
    try:
        svc = gdrive_ops.get_drive_service()
        about = svc.about().get(fields="user(emailAddress)").execute()
        email = about.get("user", {}).get("emailAddress", "Google Drive")
        return jsonify({"ok": True, "logged_in": True, "connected": True, "email": email})
    except Exception as e:
        return jsonify({"ok": True, "logged_in": False, "connected": False, "email": "", "detail": str(e)})

@app.route("/api/drive/login", methods=["POST"])
def api_drive_login():
    try:
        res = gdrive_ops.login_gdrive()
        return jsonify(res)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/drive/logout", methods=["POST"])
def api_drive_logout():
    try:
        gdrive_ops.logout_gdrive()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/drive/list", methods=["POST"])
def api_drive_list():
    try:
        data = request.get_json(silent=True) or {}
        fid = data.get("folder_id") or "root"
        items = gdrive_ops.list_drive_items(fid)
        return jsonify({"ok": True, "items": items})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

if __name__ == "__main__":
    threading.Thread(target=lambda: app.run(host="127.0.0.1", port=SAFE_PORT, threaded=True), daemon=True).start()
    time.sleep(0.6)
    main_window = webview.create_window(
        "ROOT FILM - Auto Drive Studio V3.1.4",
        f"http://127.0.0.1:{SAFE_PORT}",
        width=1440,
        height=880,
        background_color="#0e1116"
    )
    main_window.events.closed += on_closed
    icon_file = os.path.join(BASE_DIR, "app.ico") if os.name == "nt" else os.path.join(BASE_DIR, "app.icns")
    try:
        if os.name == "nt" and os.path.exists(icon_file):
            try:
                webview.start(gui=None, debug=False, private_mode=False)
            except Exception as _wv_err:
                import webbrowser, time
                print("WebView fallback to browser:", _wv_err)
                webbrowser.open("http://127.0.0.1:5055")
                while True:
                    time.sleep(1)
        else:
            try:
                webview.start(gui=None, debug=False, private_mode=False)
            except Exception as _wv_err:
                import webbrowser, time
                print("WebView fallback to browser:", _wv_err)
                webbrowser.open("http://127.0.0.1:5055")
                while True:
                    time.sleep(1)
    except Exception:
        try:
            webview.start(gui=None, debug=False, private_mode=False)
        except Exception as _wv_err:
            import webbrowser, time
            print("WebView fallback to browser:", _wv_err)
            webbrowser.open("http://127.0.0.1:5055")
            while True:
                time.sleep(1)
    os._exit(0)

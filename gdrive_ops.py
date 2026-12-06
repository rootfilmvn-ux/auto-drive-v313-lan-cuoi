import os
import re
import sys
import json
import html
import inspect
import threading
import urllib.parse
import requests
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup
import gdown
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
import rf_shield

SCOPES = ["https://www.googleapis.com/auth/drive"]

def get_fixed_token_path():
    if sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "ROOT_FILM_Auto_Drive_Studio")
    else:
        base = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ROOT_FILM_Auto_Drive_Studio")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "token.json")

def sanitize_filename(name):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "")).strip().rstrip(".")
    return s or "unnamed"

def extract_drive_info(url):
    u = str(url or "").strip()
    rk_m = re.search(r'[?&]resourcekey=([a-zA-Z0-9_-]+)', u, re.IGNORECASE)
    rk = rk_m.group(1) if rk_m else None
    m_folder = re.search(r'/folders/([a-zA-Z0-9_-]{15,})', u)
    if m_folder:
        return "folder", m_folder.group(1), rk
    m_file = re.search(r'/file/d/([a-zA-Z0-9_-]{15,})', u)
    if m_file:
        return "file", m_file.group(1), rk
    m_id = re.search(r'[?&]id=([a-zA-Z0-9_-]{15,})', u)
    if m_id:
        return "file", m_id.group(1), rk
    if re.fullmatch(r'[a-zA-Z0-9_-]{20,}', u):
        return "file", u, rk
    return None, None, None

def get_drive_credentials():
    tpath = get_fixed_token_path()
    creds = None
    if os.path.exists(tpath):
        creds = Credentials.from_authorized_user_file(tpath, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(tpath, "w", encoding="utf-8") as f:
                f.write(creds.to_json())
        else:
            raise RuntimeError("Chưa đăng nhập Google Drive!")
    return creds

def get_drive_service(*args, **kwargs):
    creds = get_drive_credentials()
    return build("drive", "v3", credentials=creds, static_discovery=False)

def login_gdrive(*args, **kwargs):
    tpath = get_fixed_token_path()
    cfg = rf_shield.get_embedded_client_secret_dict()
    if not cfg:
        raise RuntimeError("Không tìm thấy cấu hình OAuth trong rf_shield!")
    flow = InstalledAppFlow.from_client_config(cfg, SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent")
    with open(tpath, "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    svc = build("drive", "v3", credentials=creds, static_discovery=False)
    about = svc.about().get(fields="user(emailAddress)").execute()
    email = about.get("user", {}).get("emailAddress", "Google Drive")
    return {"ok": True, "logged_in": True, "connected": True, "email": email}

def logout_gdrive(*args, **kwargs):
    tpath = get_fixed_token_path()
    if os.path.exists(tpath):
        os.remove(tpath)
    return True

def _fmt_size(sz):
    try:
        b = int(sz)
        for u in ["B", "KB", "MB", "GB", "TB"]:
            if b < 1024:
                return f"{b:.1f} {u}" if u != "B" else f"{b} B"
            b /= 1024.0
    except Exception:
        pass
    return ""

def list_drive_items(folder_id="root"):
    svc = get_drive_service()
    q = f"'{folder_id}' in parents and trashed = false"
    res = svc.files().list(
        q=q, pageSize=500,
        fields="files(id, name, mimeType, size, modifiedTime)",
        orderBy="folder,name",
        supportsAllDrives=True, includeItemsFromAllDrives=True
    ).execute()
    items = []
    for f in res.get("files", []):
        items.append({
            "id": f.get("id"),
            "name": f.get("name"),
            "mimeType": f.get("mimeType"),
            "size": f.get("size", ""),
            "size_str": _fmt_size(f.get("size")),
            "modifiedTime": f.get("modifiedTime", "")
        })
    return items

class DriveApiManager:
    def __init__(self, *args, **kwargs):
        self._service = None
        self.creds = None

    @property
    def service(self):
        if self._service is None:
            self._service = get_drive_service()
        return self._service

    @service.setter
    def service(self, val):
        self._service = val

    def is_connected(self):
        try:
            _ = self.service
            return True
        except Exception:
            return False

    def set_public_anyone(self, file_id):
        if not file_id:
            raise RuntimeError("Thiếu ID tệp/thư mục Google Drive!")
        if not self.is_connected():
            raise RuntimeError("Chưa kết nối Google Drive API!")
        try:
            self.service.permissions().create(
                fileId=file_id,
                body={"type": "anyone", "role": "reader"},
                supportsAllDrives=True
            ).execute()
        except Exception:
            pass
        meta = self.service.files().get(
            fileId=file_id, fields="id, name, webViewLink", supportsAllDrives=True
        ).execute()
        return meta.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view?usp=sharing"

    def create_folder(self, name, parent_id="root"):
        meta = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id or "root"]
        }
        return self.service.files().create(
            body=meta, fields="id, name, webViewLink", supportsAllDrives=True
        ).execute()

    def upload_file_resumable(self, local_path, parent_id, progress_cb=None, cancel_evt=None):
        svc = get_drive_service()
        fname = os.path.basename(local_path)
        fsize = os.path.getsize(local_path)
        meta = {"name": fname, "parents": [parent_id or "root"]}
        media = MediaFileUpload(local_path, chunksize=32 * 1024 * 1024, resumable=True)
        req = svc.files().create(body=meta, media_body=media, fields="id, name, webViewLink", supportsAllDrives=True)
        response = None
        last_sent = 0
        while response is None:
            if cancel_evt and cancel_evt.is_set():
                raise InterruptedError("Đã hủy upload")
            status, response = req.next_chunk()
            if status and progress_cb:
                sent = int(status.resumable_progress)
                progress_cb(max(0, sent - last_sent), sent, fsize)
                last_sent = sent
        if progress_cb and fsize > last_sent:
            progress_cb(fsize - last_sent, fsize, fsize)
        return response

    def collect_own_folder_tasks(self, folder_id, parent_dir, cancel_evt=None, log_cb=None):
        meta = self.service.files().get(fileId=folder_id, fields="id, name", supportsAllDrives=True).execute()
        cur_dir = os.path.join(parent_dir, sanitize_filename(meta.get("name") or f"Folder_{folder_id[:8]}"))
        os.makedirs(cur_dir, exist_ok=True)
        tasks = []
        q = f"'{folder_id}' in parents and trashed = false"
        children = self.service.files().list(
            q=q, pageSize=500, fields="files(id, name, mimeType, size)",
            supportsAllDrives=True, includeItemsFromAllDrives=True
        ).execute().get("files", [])
        for ch in children:
            if cancel_evt and cancel_evt.is_set():
                break
            if ch.get("mimeType") == "application/vnd.google-apps.folder":
                if log_cb:
                    log_cb(f"📂 Quét thư mục con Drive: {ch['name']}")
                sub_t, _ = self.collect_own_folder_tasks(ch["id"], cur_dir, cancel_evt=cancel_evt, log_cb=log_cb)
                tasks.extend(sub_t)
            else:
                tasks.append({
                    "id": ch["id"],
                    "save_dir": cur_dir,
                    "name": sanitize_filename(ch["name"]),
                    "size": int(ch.get("size") or 0),
                    "via_api": True
                })
        return tasks, cur_dir

    def copy_drive_to_drive_exact(self, source_url, dest_parent_id="root", log_cb=None, cancel_evt=None):
        if not self.is_connected():
            raise RuntimeError("Chưa kết nối Google Drive API!")
        kind, src_id, _ = extract_drive_info(source_url)
        if not kind or not src_id:
            raise RuntimeError("Link Google Drive nguồn không hợp lệ!")
        meta = self.service.files().get(fileId=src_id, fields="id, name, mimeType", supportsAllDrives=True).execute()
        if meta.get("mimeType") != "application/vnd.google-apps.folder":
            if log_cb:
                log_cb(f"Đang sao chép file: {meta['name']}")
            return self.service.files().copy(
                fileId=src_id,
                body={"name": meta["name"], "parents": [dest_parent_id or "root"]},
                fields="id, name, webViewLink",
                supportsAllDrives=True
            ).execute()

        def _clone_tree(s_fid, s_name, target_parent):
            if cancel_evt and cancel_evt.is_set():
                raise InterruptedError("Đã hủy sao chép")
            if log_cb:
                log_cb(f"Tạo thư mục đích (tên gốc): {s_name}")
            new_dir = self.create_folder(s_name, target_parent)
            q = f"'{s_fid}' in parents and trashed = false"
            children = self.service.files().list(
                q=q, pageSize=500, fields="files(id, name, mimeType)",
                supportsAllDrives=True, includeItemsFromAllDrives=True
            ).execute().get("files", [])
            for ch in children:
                if cancel_evt and cancel_evt.is_set():
                    raise InterruptedError("Đã hủy sao chép")
                if ch.get("mimeType") == "application/vnd.google-apps.folder":
                    _clone_tree(ch["id"], ch["name"], new_dir["id"])
                else:
                    if log_cb:
                        log_cb(f"Sao chép: {ch['name']}")
                    self.service.files().copy(
                        fileId=ch["id"],
                        body={"name": ch["name"], "parents": [new_dir["id"]]},
                        fields="id, name, webViewLink",
                        supportsAllDrives=True
                    ).execute()
            return new_dir

        return _clone_tree(src_id, meta["name"], dest_parent_id or "root")


def _download_url_segmented(session_factory, url, headers_base, dest_path, total_size, delta_cb=None, cancel_evt=None, log_cb=None, num_workers=4):
    """Tải song song 4 luồng HTTP Range cho file >= 32MB, tự động nối lại 50 lần với độ trễ tăng dần."""
    import time as _t
    from concurrent.futures import ThreadPoolExecutor
    part_path = dest_path + ".part"
    with open(part_path, "wb") as f:
        f.truncate(total_size)

    file_lock = threading.Lock()
    seg_size = (total_size + num_workers - 1) // num_workers
    ranges = []
    for i in range(num_workers):
        st = i * seg_size
        ed = min(total_size - 1, (i + 1) * seg_size - 1)
        if st <= ed:
            ranges.append((i + 1, st, ed))

    def _fetch_range(seg_idx, st, ed):
        pos = st
        attempt = 0
        max_retries = 50
        while pos <= ed:
            if cancel_evt and cancel_evt.is_set():
                raise InterruptedError("Đã hủy tải")
            s = session_factory()
            try:
                hdrs = dict(headers_base or {})
                hdrs["Range"] = f"bytes={pos}-{ed}"
                with s.get(url, headers=hdrs, stream=True, timeout=(15, 45), allow_redirects=True) as r:
                    if r.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {r.status_code}")
                    if r.status_code == 200 and pos > st:
                        raise RuntimeError("Server không hỗ trợ tiếp tục Range")
                    for chunk in r.iter_content(chunk_size=1024 * 1024):
                        if cancel_evt and cancel_evt.is_set():
                            raise InterruptedError("Đã hủy tải")
                        if not chunk:
                            continue
                        rem_allow = (ed - pos) + 1
                        data_slice = chunk[:rem_allow] if len(chunk) > rem_allow else chunk
                        with file_lock:
                            with open(part_path, "r+b") as fp:
                                fp.seek(pos)
                                fp.write(data_slice)
                        clen = len(data_slice)
                        pos += clen
                        if delta_cb:
                            delta_cb(clen)
                        if pos > ed:
                            break
            except Exception:
                if cancel_evt and cancel_evt.is_set():
                    raise
                attempt += 1
                if attempt > max_retries:
                    raise RuntimeError(f"Mất kết nối luồng #{seg_idx} sau {max_retries} lần thử nối lại!")
                wait_sec = min(30, attempt * 2)
                if log_cb:
                    log_cb(f"⚠ Luồng #{seg_idx} gián đoạn → tự nối lại sau {wait_sec}s (lần {attempt}/{max_retries})...")
                _t.sleep(wait_sec)
            finally:
                try:
                    s.close()
                except Exception:
                    pass

    with ThreadPoolExecutor(max_workers=len(ranges)) as ex:
        futs = [ex.submit(_fetch_range, idx, st, ed) for idx, st, ed in ranges]
        for fut in futs:
            fut.result()

    if os.path.exists(dest_path):
        try:
            os.remove(dest_path)
        except Exception:
            pass
    os.replace(part_path, dest_path)


class DirectDriveDownloader:
    def __init__(self, cookie_file):
        self.cookie_file = cookie_file
        self.sessions_lock = threading.Lock()
        self.active_sessions = set()

    def load_cookies(self):
        try:
            if os.path.exists(self.cookie_file):
                with open(self.cookie_file, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass
        return []

    def create_session(self):
        s = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=2)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        s.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,vi;q=0.8"
        })
        for c in self.load_cookies():
            try:
                s.cookies.set(c["name"], c["value"], domain=c.get("domain", ".google.com"), path=c.get("path", "/"))
            except Exception:
                pass
        with self.sessions_lock:
            self.active_sessions.add(s)
        return s

    def close_session(self, s):
        if s is None:
            return
        with self.sessions_lock:
            self.active_sessions.discard(s)
        try:
            s.close()
        except Exception:
            pass

    def close_all(self):
        with self.sessions_lock:
            lst = list(self.active_sessions)
            self.active_sessions.clear()
        for s in lst:
            try:
                s.close()
            except Exception:
                pass

    def read_limited_html(self, resp, max_bytes=262144):
        buf = bytearray()
        try:
            for chunk in resp.iter_content(chunk_size=16384):
                if chunk:
                    buf.extend(chunk)
                    if len(buf) >= max_bytes:
                        break
        except Exception:
            pass
        finally:
            try:
                resp.close()
            except Exception:
                pass
        return buf.decode("utf-8", errors="ignore")

    def check_quota(self, html_text):
        soup = BeautifulSoup(html_text, "html.parser")
        if soup.find("form", {"id": "download-form"}):
            return False
        txt = soup.get_text(" ", strip=True).lower()
        return any(p in txt for p in ["too many users have viewed or downloaded", "quota exceeded", "không thể xem hoặc tải tệp này xuống"])

    def resolve_stream(self, session, file_id, resource_key=None, range_header=None, cancel_evt=None):
        req_headers = {"Range": range_header} if range_header else {}
        rk_param = f"&resourcekey={resource_key}" if resource_key else ""
        try:
            r_v = session.get(f"https://drive.google.com/file/d/{file_id}/view?usp=sharing{rk_param}", stream=True, timeout=12)
            self.read_limited_html(r_v, 65536)
        except Exception:
            pass

        candidates = [
            f"https://drive.usercontent.google.com/download?id={file_id}&export=download&authuser=0&confirm=t{rk_param}",
            f"https://drive.google.com/uc?export=download&id={file_id}&confirm=t{rk_param}",
            f"https://drive.google.com/uc?export=download&id={file_id}{rk_param}"
        ]
        real_quota = False
        access_denied = False

        for u in candidates:
            if cancel_evt and cancel_evt.is_set():
                return None, "cancelled"
            try:
                resp = session.get(u, headers=req_headers, stream=True, timeout=(12, 30), allow_redirects=True)
                ctype = resp.headers.get("Content-Type", "").lower()
                cd = resp.headers.get("Content-Disposition", "")
                if resp.status_code in (200, 206) and (cd or "text/html" not in ctype):
                    return resp, "ok"
                if resp.status_code in (401, 403):
                    access_denied = True
                html_text = self.read_limited_html(resp)
                if self.check_quota(html_text):
                    real_quota = True

                soup = BeautifulSoup(html_text, "html.parser")
                form = soup.find("form", {"id": "download-form"}) or soup.find("form")
                if form and form.get("action"):
                    action = urllib.parse.urljoin(u, form.get("action"))
                    method = (form.get("method") or "get").lower()
                    params = {inp.get("name"): inp.get("value", "") for inp in form.find_all("input") if inp.get("name")}
                    params.setdefault("id", file_id)
                    params.setdefault("export", "download")
                    params.setdefault("confirm", "t")
                    if resource_key:
                        params.setdefault("resourcekey", resource_key)
                    fh = dict(req_headers)
                    fh["Referer"] = u
                    resp2 = session.post(action, data=params, headers=fh, stream=True, timeout=(15, 35)) if method == "post" else session.get(action, params=params, headers=fh, stream=True, timeout=(15, 35))
                    if resp2.status_code in (200, 206) and (resp2.headers.get("Content-Disposition") or "text/html" not in resp2.headers.get("Content-Type", "").lower()):
                        return resp2, "ok"
                    if self.check_quota(self.read_limited_html(resp2)):
                        real_quota = True
            except Exception:
                pass

        if real_quota:
            return None, "quota"
        if access_denied:
            return None, "denied"
        return None, "error"

    def _parse_folder_via_api(self, folder_id, parent_dir, resource_key=None, depth=0, cancel_evt=None, log_cb=None):
        creds = get_drive_credentials()
        svc = build("drive", "v3", credentials=creds, static_discovery=False)
        hdrs = {}
        if resource_key:
            hdrs["X-Goog-Drive-Resource-Keys"] = f"{folder_id}/{resource_key}"

        req_meta = svc.files().get(fileId=folder_id, fields="id, name, resourceKey", supportsAllDrives=True)
        if hdrs:
            req_meta.headers.update(hdrs)
        meta = req_meta.execute()
        folder_name = sanitize_filename(meta.get("name") or f"Folder_{folder_id[:8]}")
        cur_dir = os.path.join(parent_dir, folder_name)
        os.makedirs(cur_dir, exist_ok=True)

        q = f"'{folder_id}' in parents and trashed = false"
        req_list = svc.files().list(
            q=q, pageSize=500,
            fields="files(id, name, mimeType, size, resourceKey)",
            orderBy="folder,name",
            supportsAllDrives=True, includeItemsFromAllDrives=True
        )
        if hdrs:
            req_list.headers.update(hdrs)
        children = req_list.execute().get("files", [])

        tasks = []
        for ch in children:
            if cancel_evt and cancel_evt.is_set():
                break
            cid = ch.get("id")
            cname = sanitize_filename(ch.get("name") or f"Item_{cid}")
            crk = ch.get("resourceKey")
            if ch.get("mimeType") == "application/vnd.google-apps.folder":
                if log_cb:
                    log_cb(f"📂 Quét thư mục con: {cname}")
                sub_t, _ = self._parse_folder_via_api(cid, cur_dir, resource_key=crk, depth=depth + 1, cancel_evt=cancel_evt, log_cb=log_cb)
                tasks.extend(sub_t)
            else:
                tasks.append({
                    "id": cid,
                    "save_dir": cur_dir,
                    "name": cname,
                    "rk": crk,
                    "parent_id": folder_id,
                    "parent_rk": resource_key
                })
        return tasks, cur_dir

    def parse_folder_tasks(self, folder_id, parent_dir, resource_key=None, depth=0, cancel_evt=None, log_cb=None):
        if (cancel_evt and cancel_evt.is_set()) or depth > 6:
            return [], parent_dir
        try:
            return self._parse_folder_via_api(folder_id, parent_dir, resource_key=resource_key, depth=depth, cancel_evt=cancel_evt, log_cb=log_cb)
        except Exception:
            pass
        s = self.create_session()
        try:
            rk_q = f"?resourcekey={resource_key}" if resource_key else ""
            folder_url = f"https://drive.google.com/drive/folders/{folder_id}{rk_q}"
            resp = s.get(folder_url, timeout=20)
            if resp.status_code != 200:
                raise RuntimeError(f"Không thể mở Folder ID {folder_id} (HTTP {resp.status_code})")
            unescaped = html.unescape(resp.text)
            soup = BeautifulSoup(resp.text, "html.parser")

            folder_name = f"Folder_{folder_id[:8]}"
            t_tag = soup.find("title")
            if t_tag and t_tag.text:
                cand = re.sub(r'\s*-\s*Google\s*Drive\s*$', '', t_tag.text, flags=re.IGNORECASE).strip()
                if cand and "google drive" not in cand.lower() and "sign" not in cand.lower():
                    folder_name = sanitize_filename(cand)

            cur_dir = os.path.join(parent_dir, folder_name)
            os.makedirs(cur_dir, exist_ok=True)
            discovered = {}

            emb_url = f"https://drive.google.com/embeddedfolderview?id={folder_id}{'&resourcekey=' + resource_key if resource_key else ''}#list"
            try:
                r_e = s.get(emb_url, timeout=15)
                if r_e.status_code == 200:
                    es = BeautifulSoup(r_e.text, "html.parser")
                    for entry in es.select(".flip-entry"):
                        eid = entry.get("id", "").replace("entry-", "").strip()
                        tel = entry.select_one(".flip-entry-title")
                        ename = sanitize_filename(tel.text.strip()) if tel else f"Item_{eid}"
                        lel = entry.find("a", href=True)
                        href = lel["href"] if lel else ""
                        is_sub = ("/folders/" in href) or bool(entry.select_one(".flip-entry-list-icon .folder"))
                        if eid:
                            discovered[eid] = (ename, is_sub, None)
            except Exception:
                pass

            if not discovered:
                pat = re.compile(r'\["([a-zA-Z0-9_-]{25,45})"\s*,\s*\["[^"]*"\]\s*,\s*"([^"]+)"\s*,\s*"([^"]+)"')
                for m in pat.finditer(unescaped):
                    iid, iname, mime = m.group(1), m.group(2), m.group(3)
                    if iid != folder_id:
                        discovered[iid] = (sanitize_filename(iname), "folder" in mime.lower(), None)
        finally:
            self.close_session(s)

        if not discovered:
            sig = inspect.signature(gdown.download_folder)
            kw = {"url": folder_url, "output": cur_dir, "quiet": True, "use_cookies": False}
            if "remaining_ok" in sig.parameters:
                kw["remaining_ok"] = True
            if "skip_download" in sig.parameters:
                kw["skip_download"] = True
                items = gdown.download_folder(**kw)
                tasks = []
                for it in (items or []):
                    fid = getattr(it, "id", None) or it[0]
                    lp = getattr(it, "local_path", None) or it[2]
                    tasks.append({"id": fid, "save_dir": os.path.dirname(lp), "name": os.path.basename(lp), "rk": resource_key, "parent_id": folder_id, "parent_rk": resource_key})
                return tasks, cur_dir

        tasks = []
        for iid, (iname, is_sub, irk) in discovered.items():
            if cancel_evt and cancel_evt.is_set():
                break
            if is_sub:
                if log_cb:
                    log_cb(f"📂 Quét thư mục con: {iname}")
                sub_t, _ = self.parse_folder_tasks(iid, cur_dir, resource_key=irk, depth=depth + 1, cancel_evt=cancel_evt, log_cb=log_cb)
                tasks.extend(sub_t)
            else:
                tasks.append({"id": iid, "save_dir": cur_dir, "name": iname, "rk": irk, "parent_id": folder_id, "parent_rk": resource_key})
        return tasks, cur_dir

    def download_file(self, file_id, save_dir, suggested_name=None, resource_key=None, parent_id=None, parent_rk=None, bytes_cb=None, cancel_evt=None, log_cb=None):
        os.makedirs(save_dir, exist_ok=True)
        s = self.create_session()
        try:
            resp, reason = self.resolve_stream(s, file_id, resource_key=resource_key, cancel_evt=cancel_evt)
            if resp is None and resource_key:
                resp, reason = self.resolve_stream(s, file_id, resource_key=None, cancel_evt=cancel_evt)
            if resp is None:
                try:
                    creds = get_drive_credentials()
                    extra_hdrs = {}
                    rk_pairs = []
                    if parent_id and parent_rk:
                        rk_pairs.append(f"{parent_id}/{parent_rk}")
                    if resource_key:
                        rk_pairs.append(f"{file_id}/{resource_key}")
                    if rk_pairs:
                        extra_hdrs["X-Goog-Drive-Resource-Keys"] = ",".join(rk_pairs)
                    svc = build("drive", "v3", credentials=creds, static_discovery=False)
                    req_meta = svc.files().get(fileId=file_id, fields="name,size", supportsAllDrives=True)
                    if extra_hdrs:
                        req_meta.headers.update(extra_hdrs)
                    meta = req_meta.execute()
                    fname = sanitize_filename(suggested_name or meta.get("name") or f"GDrive_{file_id}.bin")
                    final_path = os.path.join(save_dir, fname)
                    download_drive_file_resumable(
                        creds, file_id, final_path,
                        total_size=int(meta.get("size") or 0),
                        delta_cb=bytes_cb,
                        cancel_event=cancel_evt,
                        log_cb=log_cb,
                        extra_headers=extra_hdrs
                    )
                    if log_cb:
                        log_cb(f"✔ Tải xong (API): {fname}")
                    return final_path
                except Exception:
                    pass
                try:
                    fname_gd = sanitize_filename(suggested_name or f"GDrive_{file_id}.bin")
                    out_gd = os.path.join(save_dir, fname_gd)
                    gdown_url = f"https://drive.google.com/uc?id={file_id}" + (f"&resourcekey={resource_key}" if resource_key else "")
                    res_gd = gdown.download(gdown_url, out_gd, quiet=True, fuzzy=True)
                    if res_gd and os.path.exists(res_gd) and os.path.getsize(res_gd) > 0:
                        if bytes_cb:
                            bytes_cb(os.path.getsize(res_gd))
                        if log_cb:
                            log_cb(f"✔ Tải xong: {os.path.basename(res_gd)}")
                        return res_gd
                except Exception:
                    pass

                if reason == "quota":
                    raise RuntimeError(f"File '{suggested_name or file_id}' chạm giới hạn tải 24h! Hãy dùng tính năng '7. Sao chép Drive → Drive' rồi tải từ Drive của bạn.")
                raise RuntimeError(f"Không lấy được luồng tải cho '{suggested_name or file_id}' ({reason}).")

            cd = resp.headers.get("Content-Disposition", "")
            fname = sanitize_filename(suggested_name or f"GDrive_{file_id}.bin")
            if cd:
                m_u = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.IGNORECASE)
                m_s = re.search(r'filename="([^"]+)"', cd, re.IGNORECASE)
                if m_u:
                    fname = sanitize_filename(urllib.parse.unquote(m_u.group(1)))
                elif m_s:
                    fname = sanitize_filename(m_s.group(1))

            final_path = os.path.join(save_dir, fname)
            temp_path = final_path + ".part"
            total_sz = int(resp.headers.get("Content-Length", 0))

            if total_sz > 0 and os.path.exists(final_path) and os.path.getsize(final_path) == total_sz:
                resp.close()
                if bytes_cb:
                    bytes_cb(total_sz)
                return final_path

            accept_ranges = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
            final_url = resp.url
            if total_sz >= 32 * 1024 * 1024 and accept_ranges and final_url:
                resp.close()
                _download_url_segmented(
                    self.create_session, final_url, {}, final_path, total_sz,
                    delta_cb=bytes_cb, cancel_evt=cancel_evt, log_cb=log_cb, num_workers=4
                )
                if log_cb:
                    log_cb(f"✔ Tải xong (4 luồng): {fname}")
                return final_path

            with open(temp_path, "wb", buffering=16 * 1024 * 1024) as fp:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if cancel_evt and cancel_evt.is_set():
                        resp.close()
                        raise InterruptedError("Đã hủy tải")
                    if chunk:
                        fp.write(chunk)
                        if bytes_cb:
                            bytes_cb(len(chunk))
            resp.close()
            if os.path.exists(final_path):
                try:
                    os.remove(final_path)
                except Exception:
                    pass
            os.rename(temp_path, final_path)
            if log_cb:
                log_cb(f"✔ Tải xong: {fname}")
            return final_path
        finally:
            self.close_session(s)


def download_drive_file_resumable(creds_or_token, file_id, dest_path, total_size=0, progress_cb=None, delta_cb=None, cancel_event=None, log_cb=None, extra_headers=None):
    import time
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    part_path = dest_path + ".part"
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&acknowledgeAbuse=true"

    max_retries = 50
    attempt = 0
    chunk_size = 16 * 1024 * 1024

    if total_size >= 32 * 1024 * 1024 and not os.path.exists(part_path):
        try:
            token_str = creds_or_token.token if hasattr(creds_or_token, "token") else str(creds_or_token)
            base_h = {"Authorization": f"Bearer {token_str}", "User-Agent": "RootFilmAutoDriveStudio/3.1.2"}
            if extra_headers:
                base_h.update(extra_headers)
            def _mk_s():
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
                sess.mount("https://", adapter)
                return sess
            _download_url_segmented(_mk_s, url, base_h, dest_path, total_size, delta_cb=delta_cb, cancel_evt=cancel_event, log_cb=log_cb, num_workers=4)
            return
        except Exception:
            if cancel_event and cancel_event.is_set():
                raise

    while attempt < max_retries:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Đã hủy tác vụ tải xuống.")

        downloaded = os.path.getsize(part_path) if os.path.exists(part_path) else 0
        if total_size > 0 and downloaded >= total_size:
            break

        token_str = creds_or_token.token if hasattr(creds_or_token, "token") else str(creds_or_token)
        headers = {
            "Authorization": f"Bearer {token_str}",
            "User-Agent": "RootFilmAutoDriveStudio/3.0.3"
        }
        if extra_headers:
            headers.update(extra_headers)
        if downloaded > 0:
            headers["Range"] = f"bytes={downloaded}-"

        try:
            with requests.get(url, headers=headers, stream=True, timeout=(20, 60)) as r:
                if r.status_code == 416:
                    break
                if r.status_code in (401, 403) and hasattr(creds_or_token, "refresh"):
                    creds_or_token.refresh(Request())
                    attempt += 1
                    continue
                r.raise_for_status()

                mode = "ab" if (r.status_code == 206 and downloaded > 0) else "wb"
                if mode == "wb":
                    downloaded = 0

                if total_size <= 0:
                    cr = r.headers.get("Content-Range", "")
                    if "/" in cr:
                        try:
                            total_size = int(cr.split("/")[-1])
                        except Exception:
                            pass
                    if total_size <= 0:
                        cl = int(r.headers.get("Content-Length", 0) or 0)
                        if cl > 0:
                            total_size = downloaded + cl

                last_ui_ts = time.time()
                last_bytes = downloaded
                with open(part_path, mode) as out_f:
                    for chunk in r.iter_content(chunk_size=chunk_size):
                        if cancel_event and cancel_event.is_set():
                            raise InterruptedError("Đã hủy tác vụ tải xuống.")
                        if not chunk:
                            continue
                        out_f.write(chunk)
                        clen = len(chunk)
                        downloaded += clen
                        if delta_cb:
                            delta_cb(clen)
                        now = time.time()
                        if progress_cb and (now - last_ui_ts >= 0.35):
                            speed_mb = ((downloaded - last_bytes) / max(0.05, now - last_ui_ts)) / (1024 * 1024)
                            progress_cb(downloaded, total_size, speed_mb)
                            last_ui_ts = now
                            last_bytes = downloaded

                if total_size <= 0 or downloaded >= total_size:
                    break
        except Exception:
            if cancel_event and cancel_event.is_set():
                raise
            attempt += 1
            wait_sec = min(30, attempt * 2)
            if log_cb:
                gb_done = downloaded / (1024 ** 3)
                log_cb(f"⚠ Mạng gián đoạn tại {gb_done:.2f} GB → tự động nối lại sau {wait_sec}s (lần {attempt}/{max_retries})...")
            time.sleep(wait_sec)

    if os.path.exists(part_path):
        if os.path.exists(dest_path):
            os.remove(dest_path)
        os.replace(part_path, dest_path)

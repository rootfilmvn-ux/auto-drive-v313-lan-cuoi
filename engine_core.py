import os, re, sys, time, json, html, shutil, zipfile, inspect, threading, subprocess, urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup
import gdown

def sanitize_filename(name):
    if not name:
        return "Untitled"
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip()
    cleaned = cleaned.rstrip(". ")
    return cleaned or "Untitled"

def find_winrar_cli():
    candidates = [
        r"C:\Program Files\WinRAR\Rar.exe",
        r"C:\Program Files (x86)\WinRAR\Rar.exe",
        r"C:\Program Files\WinRAR\WinRAR.exe",
        r"C:\Program Files (x86)\WinRAR\WinRAR.exe"
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    which_rar = shutil.which("rar") or shutil.which("winrar")
    return which_rar or ""

def find_unrar_cli():
    candidates = [
        r"C:\Program Files\WinRAR\UnRAR.exe",
        r"C:\Program Files (x86)\WinRAR\UnRAR.exe",
        r"C:\Program Files\WinRAR\WinRAR.exe",
        r"C:\Program Files\7-Zip\7z.exe"
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return shutil.which("unrar") or shutil.which("7z") or ""

def compress_to_rar(source_path, out_dir, split_size_mb=0, log_cb=None):
    rar_exe = find_winrar_cli()
    os.makedirs(out_dir, exist_ok=True)
    base_name = sanitize_filename(os.path.basename(source_path.rstrip("\\/")))

    if rar_exe:
        archive_path = os.path.join(out_dir, f"{base_name}.rar")
        cpu_threads = min(16, max(2, os.cpu_count() or 4))
        cmd = [rar_exe, "a", "-ep1", "-r", "-m3", f"-mt{cpu_threads}", "-y"]
        if int(split_size_mb) > 0:
            cmd.append(f"-v{int(split_size_mb)}m")
        cmd.extend([archive_path, source_path])
        if log_cb:
            mode_txt = f"chia nhỏ {split_size_mb}MB/part" if int(split_size_mb) > 0 else "nguyên khối"
            log_cb(f"🗜 Đang nén RAR ({mode_txt}): {base_name}...")
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        produced = []
        for fn in sorted(os.listdir(out_dir)):
            if fn.startswith(base_name) and fn.lower().endswith(".rar"):
                produced.append(os.path.join(out_dir, fn))
        return produced
    else:
        # Dự phòng nếu máy chưa cài WinRAR: nén ZIP chuẩn
        if log_cb:
            log_cb("⚠ Máy chưa cài WinRAR, chuyển sang nén ZIP tiêu chuẩn...")
        zip_base = os.path.join(out_dir, base_name)
        if os.path.isdir(source_path):
            res_zip = shutil.make_archive(zip_base, "zip", os.path.dirname(source_path), os.path.basename(source_path))
        else:
            res_zip = zip_base + ".zip"
            with zipfile.ZipFile(res_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(source_path, os.path.basename(source_path))
        return [res_zip]

def extract_archive_auto(archive_path, dest_dir, log_cb=None):
    os.makedirs(dest_dir, exist_ok=True)
    low = archive_path.lower()
    if low.endswith(".zip"):
        if log_cb:
            log_cb(f"📂 Đang giải nén ZIP: {os.path.basename(archive_path)}")
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.extractall(dest_dir)
        return True
    elif low.endswith(".rar") or low.endswith(".7z"):
        # Nếu là file chia nhỏ part2.rar, part3.rar... chỉ giải nén từ part1.rar
        if re.search(r'\.part0*([2-9]|[1-9]\d+)\.rar$', low):
            return True
        unrar_exe = find_unrar_cli()
        if not unrar_exe:
            if log_cb:
                log_cb(f"⚠ Không tìm thấy WinRAR/7-Zip để giải nén: {os.path.basename(archive_path)}")
            return False
        if log_cb:
            log_cb(f"📂 Đang giải nén RAR: {os.path.basename(archive_path)}")
        if "7z.exe" in unrar_exe.lower():
            cmd = [unrar_exe, "x", archive_path, f"-o{dest_dir}", "-y"]
        else:
            cmd = [unrar_exe, "x", "-o+", "-y", archive_path, dest_dir + os.sep]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    return False


def _fill_synology_your_name(page, uploader_name, file_count=0):
base_name = (uploader_name or "ROOT FILM").strip()
display_val = f"{base_name} ({file_count} files)" if file_count and f"({file_count} files)" not in base_name else base_name
selectors = [
    "input[placeholder*='Your name' i]",
    "input[placeholder*='name' i]",
    "input[aria-label*='Your name' i]",
    "input[name*='name' i]",
    "input[type='text']",
]
for sel in selectors:
    try:
        locs = page.locator(sel)
        n = locs.count()
        for i in range(n):
            el = locs.nth(i)
            if not el.is_visible():
                continue
            ph = (el.get_attribute("placeholder") or "").lower()
            inp_type = (el.get_attribute("type") or "text").lower()
            if inp_type in ("password", "file", "hidden"):
                continue
            if "password" in ph or "mật khẩu" in ph:
                continue
            el.click(timeout=3000)
            el.fill(display_val, timeout=3000)
            return display_val
    except Exception:
        continue
return display_val

def push_folder_to_nas_request(nas_link, nas_password, uploader_name, local_folder, log_cb=None):
    from playwright.sync_api import sync_playwright
    if log_cb:
        log_cb(f"☁ Đang đẩy dữ liệu sang Link Request NAS: {uploader_name}")
    pw = sync_playwright().start()
    browser = None
    last_launch_err = None
    for _ch in ("msedge", "chrome", None):
        try:
            if _ch:
                browser = None
                last_launch_err = None
                for _ch in ("msedge", "chrome", None):
                    try:
                        if _ch:
                            browser = pw.chromium.launch(channel=_ch, headless=True, args=["--disable-blink-features=AutomationControlled", "--ignore-certificate-errors"])
                        else:
                            browser = pw.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled", "--ignore-certificate-errors"])
                        break
                    except Exception as _le:
                        last_launch_err = _le
                if browser is None:
                    raise RuntimeError(f"Khong mo duoc trinh duyet Edge/Chrome de day NAS: {last_launch_err}")
            else:
                browser = pw.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled", "--ignore-certificate-errors"])
            break
        except Exception as _le:
            last_launch_err = _le
    if browser is None:
        raise RuntimeError(f"Khong mo duoc trinh duyet Edge/Chrome de day NAS: {last_launch_err}")
    try:
        context = browser.new_context(ignore_https_errors=True, viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(nas_link, wait_until="networkidle", timeout=25000)
        time.sleep(0.8)

        pwd_input = page.locator("input[type='password']").first
        if pwd_input.count() > 0 and pwd_input.is_visible():
            if not nas_password:
                raise RuntimeError("Link Request NAS có đặt mật khẩu! Vui lòng nhập mật khẩu NAS trong Cài đặt.")
            pwd_input.fill(nas_password)
            pwd_input.press("Enter")
            time.sleep(1.5)

        if page.locator("input[type='file']").count() == 0:
            add_btn = page.locator("button:has-text('Add Files'), button:has-text('Thêm tệp')").first
            if add_btn.count() > 0:
                add_btn.click()
                time.sleep(0.6)

        all_files = []
        for r, _, fs in os.walk(local_folder):
            for f in fs:
                if not f.startswith("."):
                    all_files.append(os.path.join(r, f))

        if not all_files:
            raise RuntimeError("Không có tệp nào sau giải nén để đẩy lên NAS.")

        file_inputs = page.locator("input[type='file']")
        dir_inp = None
        norm_inp = None
        for i in range(file_inputs.count()):
            inp = file_inputs.nth(i)
            if inp.get_attribute("webkitdirectory") is not None or inp.get_attribute("directory") is not None:
                dir_inp = inp
            else:
                norm_inp = inp

        if dir_inp is not None and os.path.isdir(local_folder):
            dir_inp.set_input_files(local_folder)
        elif norm_inp is not None:
            norm_inp.set_input_files(all_files)
        else:
            file_inputs.first.set_input_files(all_files)

        time.sleep(1.2)
        name_inp = page.locator("input[placeholder*='required']:visible, input[placeholder*='name']:visible, input[type='text']:visible").first
        name_inp.wait_for(state="visible", timeout=20000)
        name_inp.fill(f"{uploader_name} ({len(all_files)} files)")
        time.sleep(0.4)

        up_btn = page.locator("button:has-text('Upload'), button:has-text('Tải lên')").last
        up_btn.click()

        for _ in range(600):
            time.sleep(1.0)
            txt = page.locator("body").inner_text(timeout=2000).lower()
            if any(k in txt for k in ["upload complete", "uploaded successfully", "tải lên hoàn tất", "đã tải lên thành công", "upload another"]):
                if log_cb:
                    log_cb(f"✔ Đã đẩy xong {len(all_files)} file lên NAS!")
                return True
        raise RuntimeError("Hết thời gian chờ khi đẩy dữ liệu lên NAS.")
    finally:
        try: browser.close()
        except Exception: pass
        try: pw.stop()
        except Exception: pass



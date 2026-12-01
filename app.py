import os
import json
import signal
import subprocess
import shutil
import zipfile
import hashlib
import psutil
import threading
import time
import urllib.request
import sys
import shlex
import re
from dotenv import load_dotenv
from pathlib import Path
from functools import wraps
from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, session, jsonify

load_dotenv()

# ==================== ANSI COLOR PARSER ====================
ANSI_ESCAPE = re.compile(r'\x1b\[[0-9;]*m')

ANSI_COLORS = {
    '30': '#000000', '31': '#ff5555', '32': '#50fa7b', '33': '#f1fa8c',
    '34': '#6272a4', '35': '#ff79c6', '36': '#8be9fd', '37': '#f8f8f2',
    '90': '#6272a4', '91': '#ff5555', '92': '#50fa7b', '93': '#f1fa8c',
    '94': '#8be9fd', '95': '#ff79c6', '96': '#8be9fd', '97': '#ffffff',
}

def ansi_to_html(text):
    """Convert ANSI escape codes to HTML spans for colored terminal output."""
    if not text:
        return ""
    
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    
    result = []
    current_color = None
    pos = 0
    
    for match in ANSI_ESCAPE.finditer(text):
        if match.start() > pos:
            chunk = text[pos:match.start()]
            if current_color:
                result.append(f'<span style="color:{current_color}">{chunk}</span>')
            else:
                result.append(chunk)
        
        codes = match.group(0)[2:-1].split(';')
        for code in codes:
            if code == '0' or code == '':
                current_color = None
            elif code in ANSI_COLORS:
                current_color = ANSI_COLORS[code]
        
        pos = match.end()
    
    if pos < len(text):
        chunk = text[pos:]
        if current_color:
            result.append(f'<span style="color:{current_color}">{chunk}</span>')
        else:
            result.append(chunk)
    
    return ''.join(result)
# ==================== END ANSI PARSER ====================

app = Flask(__name__)
BASE_DIR = Path(__file__).resolve().parent
# Railway Volume: mount at /data and set DATA_DIR=/data. Locally, data stays in ./data.
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data"))).expanduser().resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATA_FILE = DATA_DIR / "data.json"
SERVERS_DIR = DATA_DIR / "servers"
SERVERS_DIR.mkdir(parents=True, exist_ok=True)

# Keep sessions stable across restarts even if SECRET_KEY was not supplied.
_secret = os.environ.get("SECRET_KEY", "").strip()
if not _secret:
    secret_file = DATA_DIR / ".flask_secret"
    if secret_file.exists():
        _secret = secret_file.read_text(encoding="utf-8").strip()
    else:
        import secrets
        _secret = secrets.token_hex(32)
        secret_file.write_text(_secret, encoding="utf-8")
        try:
            secret_file.chmod(0o600)
        except OSError:
            pass
app.secret_key = _secret
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "true").lower() in ("1", "true", "yes"),
    MAX_CONTENT_LENGTH=int(os.environ.get("MAX_UPLOAD_MB", "100")) * 1024 * 1024,
)

NORMAL_PASSWORD = os.environ.get("NORMAL_PASSWORD", "").strip()

RUNNING_PROCESSES = {}

def load_data():
    if DATA_FILE.exists():
        try:
            return json.loads(DATA_FILE.read_text())
        except Exception:
            pass
    return {
        "servers": {},
        "users": {},
        "settings": {
            "maintenance": False,
            "maintenance_msg": "System under maintenance.",
            "theme_color": "#f04452",
            "normal_password": NORMAL_PASSWORD,
            "site_name": "HACKER x HOSTING",
            "auto_restart_interval": 300
        }
    }

def save_data(data):
    DATA_FILE.write_text(json.dumps(data, indent=2, default=str))

def hash_password(password):
    return hashlib.sha256(password.encode()).hexdigest()

def get_theme_color():
    data = load_data()
    return data.get("settings", {}).get("theme_color", "#00ff41")


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response

@app.route("/api/ping", methods=["GET"])
def railway_healthcheck():
    return jsonify({"status": "ok"}), 200

@app.context_processor
def inject_theme():
    return {"theme_color": get_theme_color()}

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("username"):
            return redirect(url_for("login"))
        data = load_data()
        settings = data.get("settings", {})
        if settings.get("maintenance"):
            return render_template("maintenance.html", message=settings.get("maintenance_msg", "Under maintenance"), site_name=settings.get("site_name", "ZX JIHAD HOST"), theme_color=get_theme_color())
        return f(*args, **kwargs)
    return decorated

def is_process_alive(pid):
    try:
        if not pid:
            return False
        p = psutil.Process(pid)
        return p.is_running() and p.status() not in [psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD]
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False

def kill_process(pid):
    try:
        p = psutil.Process(pid)
        children = p.children(recursive=True)
        p.terminate()
        for child in children:
            try:
                child.terminate()
            except Exception:
                pass
        try:
            p.wait(timeout=5)
        except psutil.TimeoutExpired:
            p.kill()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass

def auto_detect_main_file(extract_dir):
    candidates = ["main.py", "bot.py", "app.py", "index.js", "bot.js", "app.js", "index.ts", "server.js"]
    for f in candidates:
        if (extract_dir / f).exists():
            return f
    for p in extract_dir.iterdir():
        if p.is_file() and p.suffix in [".py", ".js", ".ts", ".php", ".go", ".sh"]:
            return p.name
    return "main.py"

def prepare_environment_and_deps(extract_dir, log_path, runtime="python"):
    env = os.environ.copy()
    subfolders = [str(extract_dir)]
    for item in extract_dir.iterdir():
        if item.is_dir() and not item.name.startswith((".", "__pycache__", "node_modules")):
            subfolders.append(str(item))
    
    existing_pythonpath = env.get("PYTHONPATH", "")
    new_pythonpath = os.pathsep.join(subfolders)
    env["PYTHONPATH"] = f"{new_pythonpath}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else new_pythonpath

    try:
        if runtime == "node":
            pkg_json = extract_dir / "package.json"
            node_modules = extract_dir / "node_modules"
            if pkg_json.exists() and not node_modules.exists():
                with open(log_path, "a") as lf:
                    lf.write(f"\n[SYSTEM] Installing Node.js dependencies via npm install...\n")
                subprocess.run(["npm", "install"], cwd=str(extract_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            req_file = extract_dir / "requirements.txt"
            if req_file.exists():
                with open(log_path, "a") as lf:
                    lf.write(f"\n[SYSTEM] Installing Python dependencies via pip install...\n")
                subprocess.run([sys.executable, "-m", "pip", "install", "-r", "requirements.txt"], cwd=str(extract_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        with open(log_path, "a") as lf:
            lf.write(f"\n[SYSTEM WARNING] Dependency auto-install error: {e}\n")

    return env

def get_run_command(runtime, main_file):
    ext = Path(main_file).suffix.lower()
    if runtime == "node" or ext in (".js", ".ts", ".mjs"):
        return ["node", main_file]
    elif runtime == "php" or ext == ".php":
        return ["php", main_file]
    elif runtime == "go" or ext == ".go":
        return ["go", "run", main_file]
    elif runtime == "sh" or ext == ".sh":
        return ["bash", main_file]
    elif runtime == "static":
        return [sys.executable, "-m", "http.server", "8080"]
    else:
        return [sys.executable, "-u", main_file]

def _sync_process_status():
    data = load_data()
    changed = False
    for name, cfg in data["servers"].items():
        pid = cfg.get("pid")
        if pid and not is_process_alive(pid):
            cfg["status"] = "stopped"
            cfg["pid"] = None
            changed = True
    if changed:
        save_data(data)

_sync_process_status()

# Railway manages web-service health and restarts; no self-pinging thread is needed.

# ==================== AUTO RESTART SYSTEM ====================
def auto_restart_server(name):
    try:
        data = load_data()
        cfg = data["servers"].get(name)
        if not cfg:
            return
        
        pid = cfg.get("pid")
        if pid and is_process_alive(pid):
            kill_process(pid)
            if name in RUNNING_PROCESSES:
                try:
                    RUNNING_PROCESSES[name]["proc"].terminate()
                    RUNNING_PROCESSES[name]["log_file"].close()
                except Exception:
                    pass
                del RUNNING_PROCESSES[name]
        
        extract_dir = SERVERS_DIR / name / "extracted"
        main_file = cfg.get("main_file") or auto_detect_main_file(extract_dir)
        main_cmd = cfg.get("main_command") or ""
        main_path = extract_dir / main_file
        
        if not main_path.exists():
            return
        
        log_path = SERVERS_DIR / name / "logs.txt"
        if main_cmd:
            cmd = shlex.split(main_cmd)
        else:
            cmd = get_run_command(cfg.get("runtime", "python"), main_file)
            
        env = prepare_environment_and_deps(extract_dir, log_path, cfg.get("runtime", "python"))
        env["PORT"] = str(cfg.get("port", 8080))
        
        with open(log_path, "a") as lf:
            lf.write(f"\n{'='*50}\n[{datetime.now().isoformat()}] AUTO-RESTART triggered\n{'='*50}\n")
        log_file = open(log_path, "a")
        proc = subprocess.Popen(cmd, cwd=str(extract_dir), stdout=log_file, stderr=log_file, env=env, start_new_session=True)
        RUNNING_PROCESSES[name] = {"proc": proc, "log_file": log_file}
        cfg["status"] = "running"
        cfg["pid"] = proc.pid
        data["servers"][name] = cfg
        save_data(data)
    except Exception as e:
        print(f"Auto-restart error for {name}: {e}")

def auto_restart_monitor():
    while True:
        try:
            data = load_data()
            settings = data.get("settings", {})
            interval = settings.get("auto_restart_interval", 300)
            
            for name, cfg in data["servers"].items():
                pid = cfg.get("pid")
                if pid and not is_process_alive(pid):
                    cfg["status"] = "stopped"
                    cfg["pid"] = None
                    save_data(data)
                
                if cfg.get("status") == "stopped":
                    extract_dir = SERVERS_DIR / name / "extracted"
                    main_file = cfg.get("main_file") or auto_detect_main_file(extract_dir)
                    
                    # 🔥 SMART CHECK: Agar token galat hai ya auth error hai, toh restart mat karo!
                    log_path = SERVERS_DIR / name / "logs.txt"
                    should_restart = True
                    
                    if log_path.exists():
                        try:
                            with open(log_path, "r", errors="ignore") as lf:
                                lf.seek(0, 2) # End of file
                                size = lf.tell()
                                lf.seek(max(0, size - 2000)) # Last 2000 chars
                                last_logs = lf.read()
                                
                                auth_errors = ["Unauthorized", "InvalidToken", "bot token is invalid", "401 Unauthorized", "ADMIN_IDS is missing"]
                                if any(err in last_logs for err in auth_errors):
                                    should_restart = False
                                    print(f"[SMART-RESTART] {name} crashed due to Auth/Token error. Auto-restart disabled.")
                                    # Status stopped hi rahega
                        except Exception:
                            pass

                    if should_restart and (extract_dir / main_file).exists():
                        threading.Thread(target=auto_restart_server, args=[name], daemon=True).start()
            
            time.sleep(interval)
        except Exception:
            time.sleep(30)

threading.Thread(target=auto_restart_monitor, daemon=True).start()

# ==================== LANDING + LOGIN ====================
USERNAME_RE = re.compile(r"^[a-z0-9_.-]{2,20}$")

def site_name_value():
    return load_data().get("settings", {}).get("site_name", "ZX FILE")

@app.route("/")
def landing():
    if session.get("username"):
        return redirect(url_for("dashboard"))
    data = load_data()
    return render_template("landing.html", site_name=site_name_value(),
                           total_users=len(data.get("users", {})),
                           total_servers=len(data.get("servers", {})),
                           theme_color=get_theme_color())

@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("username"):
        return redirect(url_for("dashboard"))

    data = load_data()
    settings = data.get("settings", {})
    site_name = settings.get("site_name", "ZX FILE")

    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "").strip()
        normal_pass = os.environ.get("NORMAL_PASSWORD", settings.get("normal_password", NORMAL_PASSWORD)).strip()

        def fail(msg):
            return render_template("login.html", error=msg, username=username,
                                   theme_color=get_theme_color(), site_name=site_name)

        if username != os.environ.get("ADMIN_USERNAME", "hacker").strip().lower():
            return fail("Invalid username")
        if not normal_pass:
            return fail("Hosting setup incomplete: set NORMAL_PASSWORD in Railway Variables.")

        if not USERNAME_RE.match(username):
            return fail("Username must be 2-20 chars (a-z, 0-9, _ . -)")
        if password != normal_pass:
            return fail("Wrong password")

        users = data.setdefault("users", {})
        if username not in users:
            users[username] = {"joined": datetime.now().isoformat()}
        users[username]["password_hash"] = hash_password(password)
        save_data(data)

        session["username"] = username
        return redirect(url_for("dashboard"))

    return render_template("login.html", error=None, username="",
                           theme_color=get_theme_color(), site_name=site_name)

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

# ==================== DASHBOARD ====================
@app.route("/dashboard")
@login_required
def dashboard():
    username = session["username"]
    data = load_data()
    settings = data.get("settings", {})
    site_name = settings.get("site_name", "ZX JIHAD HOST")
    user_servers = {k: v for k, v in data["servers"].items() if v.get("owner") == username}
    changed = False
    for name, cfg in user_servers.items():
        pid = cfg.get("pid")
        if pid and not is_process_alive(pid):
            cfg["status"] = "stopped"
            cfg["pid"] = None
            data["servers"][name] = cfg
            changed = True
    if changed:
        save_data(data)
    running = sum(1 for v in user_servers.values() if v.get("status") == "running")
    return render_template("dashboard.html", servers=user_servers, running=running, total=len(user_servers), username=username, site_name=site_name, theme_color=get_theme_color())

@app.route("/api/stats")
@login_required
def system_stats():
    cpu = psutil.cpu_percent(interval=0.1)
    ram = psutil.virtual_memory().percent
    disk = psutil.disk_usage("/").percent
    return jsonify({"cpu": cpu, "ram": ram, "disk": disk})

# ==================== SERVER CRUD ====================
@app.route("/server/create", methods=["POST"])
@login_required
def create_server():
    name = request.form.get("name", "").strip().replace(" ", "-")
    runtime = request.form.get("runtime", "python")
    if not name:
        return redirect(url_for("dashboard"))
    data = load_data()
    if name in data["servers"]:
        return redirect(url_for("dashboard"))
    cfg = {
        "name": name,
        "owner": session["username"],
        "runtime": runtime,
        "status": "stopped",
        "main_file": "",
        "main_command": "",
        "port": 8080,
        "pid": None,
        "created": datetime.now().isoformat()
    }
    data["servers"][name] = cfg
    save_data(data)
    (SERVERS_DIR / name / "extracted").mkdir(parents=True, exist_ok=True)
    return redirect(url_for("server_detail", name=name))

@app.route("/server/delete/<name>", methods=["POST"])
@login_required
def delete_server(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if cfg and cfg.get("owner") == session["username"]:
        pid = cfg.get("pid")
        if pid:
            kill_process(pid)
        if name in RUNNING_PROCESSES:
            try:
                RUNNING_PROCESSES[name]["proc"].terminate()
                RUNNING_PROCESSES[name]["log_file"].close()
            except Exception:
                pass
            del RUNNING_PROCESSES[name]
        del data["servers"][name]
        save_data(data)
        shutil.rmtree(SERVERS_DIR / name, ignore_errors=True)
    return redirect(url_for("dashboard"))

@app.route("/server/<name>")
@login_required
def server_detail(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg:
        return "Server not found", 404
    if cfg.get("owner") != session["username"]:
        return "Access denied", 403
    pid = cfg.get("pid")
    if pid and not is_process_alive(pid):
        cfg["status"] = "stopped"
        cfg["pid"] = None
        data["servers"][name] = cfg
        save_data(data)
    if "main_command" not in cfg:
        cfg["main_command"] = ""
    extract_dir = SERVERS_DIR / name / "extracted"
    files = list_files(extract_dir)
    return render_template("server.html", server_name=name, config=cfg, files=files, theme_color=get_theme_color(), site_name=site_name_value())

def list_files(directory, base=""):
    result = []
    if not directory.exists():
        return result
    try:
        for entry in sorted(directory.iterdir(), key=lambda e: (e.is_file(), e.name)):
            rel = f"{base}/{entry.name}" if base else entry.name
            if entry.is_dir():
                result.append({"name": entry.name, "path": rel, "type": "dir", "size": 0})
                result.extend(list_files(entry, rel))
            else:
                result.append({"name": entry.name, "path": rel, "type": "file", "size": entry.stat().st_size})
    except Exception:
        pass
    return result

def pip_run(args, cwd=None):
    base = [sys.executable, "-m", "pip", "install"]
    res = subprocess.run(base + args, cwd=cwd, capture_output=True, text=True)
    if res.returncode != 0 and "externally-managed" in (res.stderr or ""):
        res = subprocess.run(base + ["--break-system-packages"] + args, cwd=cwd, capture_output=True, text=True)
    return res

def _auto_install_from_files(name):
    extract_dir = SERVERS_DIR / name / "extracted"
    log_path = SERVERS_DIR / name / "logs.txt"
    def log(msg):
        with open(log_path, "a") as lf:
            lf.write(msg)
    try:
        reqs = [p for p in extract_dir.rglob("requirements.txt") if "node_modules" not in p.parts]
        reqs.sort(key=lambda p: len(p.parts))
        if reqs:
            req = reqs[0]
            log(f"\n[AUTO-INSTALL] requirements.txt found ({req.relative_to(extract_dir)}). Installing modules...\n")
            res = pip_run(["-r", str(req)], cwd=str(req.parent))
            if res.returncode == 0:
                log("[AUTO-INSTALL] DONE: all modules installed successfully\n")
            else:
                log((res.stderr or res.stdout or "")[-1500:] + "\n[AUTO-INSTALL] FAILED: some modules could not be installed\n")
        pkgs = [p for p in extract_dir.rglob("package.json") if "node_modules" not in p.parts]
        pkgs.sort(key=lambda p: len(p.parts))
        if pkgs:
            pj = pkgs[0]
            log(f"\n[AUTO-INSTALL] package.json found. Running npm install...\n")
            res = subprocess.run(["npm", "install"], cwd=str(pj.parent), capture_output=True, text=True)
            if res.returncode == 0:
                log("[AUTO-INSTALL] DONE: npm modules installed successfully\n")
            else:
                log((res.stderr or res.stdout or "")[-1500:] + "\n[AUTO-INSTALL] FAILED: npm install error\n")
    except Exception as e:
        log(f"[AUTO-INSTALL] ERROR: {e}\n")

@app.route("/server/<name>/upload", methods=["POST"])
@login_required
def upload_file(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg:
        return jsonify({"success": False, "error": "Server not found"}), 404
    
    if cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403
    
    if "file" not in request.files:
        return jsonify({"success": False, "error": "No file uploaded"}), 400
    
    f = request.files["file"]
    if f.filename == "":
        return jsonify({"success": False, "error": "Empty filename"}), 400
    
    extract_dir = SERVERS_DIR / name / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    
    upload_path = SERVERS_DIR / name / f"upload_{f.filename}"
    f.save(upload_path)
    
    extracted_files = []
    
    if f.filename.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(upload_path, "r") as z:
                for member in z.infolist():
                    if member.filename.startswith(("/", "\\", "..", "../")):
                        upload_path.unlink(missing_ok=True)
                        return jsonify({"success": False, "error": "Invalid zip path"})
                
                z.extractall(extract_dir)
                for member in z.infolist():
                    if not member.is_dir():
                        extracted_files.append(member.filename)
            upload_path.unlink(missing_ok=True)
        except Exception as e:
            upload_path.unlink(missing_ok=True)
            return jsonify({"success": False, "error": f"Zip extraction failed: {str(e)}"}), 500
    else:
        dest = extract_dir / f.filename
        shutil.move(str(upload_path), str(dest))
        extracted_files = [f.filename]
        
    if not cfg.get("main_file"):
        cfg["main_file"] = auto_detect_main_file(extract_dir)
        data['servers'][name] = cfg
        save_data(data)

    threading.Thread(target=_auto_install_from_files, args=(name,), daemon=True).start()
    return redirect(url_for('server_detail', name=name))



# ==================== ZX_BACKUP_FEATURE_V1 ====================
def _backup_paths(name):
    root = (SERVERS_DIR / name).resolve()
    if root.parent != SERVERS_DIR.resolve():
        raise ValueError("Invalid server path")
    extracted = root / "extracted"
    backup_id = hashlib.sha256(name.encode()).hexdigest()[:20]
    folder = BASE_DIR / "backups" / backup_id
    folder.mkdir(parents=True, exist_ok=True)
    return root, extracted, folder

def _backup_owner(name):
    cfg = load_data().get("servers", {}).get(name)
    if not cfg:
        return None, (jsonify({"success": False, "error": "Server not found"}), 404)
    if cfg.get("owner") != session["username"]:
        return None, (jsonify({"success": False, "error": "Access denied"}), 403)
    return cfg, None

def _create_server_backup(name, prefix="backup"):
    from datetime import datetime
    _, extracted, folder = _backup_paths(name)
    extracted.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = folder / f"{prefix}_{stamp}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for item in extracted.rglob("*"):
            if item.is_file():
                z.write(item, item.relative_to(extracted).as_posix())
    return target

@app.route("/server/<name>/backup", methods=["POST"])
@login_required
def create_server_backup(name):
    _, error = _backup_owner(name)
    if error: return error
    try:
        target = _create_server_backup(name)
        return jsonify({"success": True, "filename": target.name})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/server/<name>/backups", methods=["GET"])
@login_required
def list_server_backups(name):
    _, error = _backup_owner(name)
    if error: return error
    try:
        _, _, folder = _backup_paths(name)
        items = []
        for f in sorted(folder.glob("*.zip"), key=lambda x: x.stat().st_mtime, reverse=True):
            items.append({
                "filename": f.name,
                "size": f.stat().st_size,
                "created": __import__("datetime").datetime.fromtimestamp(
                    f.stat().st_mtime
                ).strftime("%d-%m-%Y %I:%M %p")
            })
        return jsonify({"success": True, "backups": items})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/server/<name>/backup/<filename>/download")
@login_required
def download_server_backup(name, filename):
    _, error = _backup_owner(name)
    if error: return error
    from flask import send_file
    _, _, folder = _backup_paths(name)
    if Path(filename).name != filename or not filename.endswith(".zip"):
        return "Invalid filename", 400
    target = folder / filename
    if not target.is_file(): return "Backup not found", 404
    return send_file(target, as_attachment=True, download_name=filename)

@app.route("/server/<name>/backup/<filename>/restore", methods=["POST"])
@login_required
def restore_server_backup(name, filename):
    _, error = _backup_owner(name)
    if error: return error
    import tempfile
    temp = None
    try:
        root, extracted, folder = _backup_paths(name)
        if Path(filename).name != filename or not filename.endswith(".zip"):
            return jsonify({"success": False, "error": "Invalid filename"}), 400
        archive_path = folder / filename
        if not archive_path.is_file():
            return jsonify({"success": False, "error": "Backup not found"}), 404

        temp = Path(tempfile.mkdtemp(prefix=".restore-", dir=str(root)))
        with zipfile.ZipFile(archive_path) as z:
            for member in z.infolist():
                dest = (temp / member.filename).resolve()
                if dest != temp.resolve() and temp.resolve() not in dest.parents:
                    raise ValueError("Unsafe ZIP path")
            z.extractall(temp)

        _create_server_backup(name, "safety")
        if extracted.exists():
            shutil.rmtree(extracted)
        os.replace(str(temp), str(extracted))
        temp = None
        return jsonify({"success": True, "message": "Restored. Automatic safety backup created."})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        if temp and temp.exists():
            shutil.rmtree(temp, ignore_errors=True)
# ==================== END ZX_BACKUP_FEATURE_V1 ====================


# ==================== ZX_ENV_ROUTES_V1 ====================

def _get_env_file(name):
    root = (SERVERS_DIR / name).resolve()
    if root.parent != SERVERS_DIR.resolve():
        raise ValueError("Invalid server path")
    return root / "extracted" / ".env"

@app.route("/server/<name>/env/read", methods=["GET"])
@login_required
def read_server_env(name):
    data = load_data()
    cfg = data.get("servers", {}).get(name)

    if not cfg:
        return jsonify({"success": False, "error": "Server not found"}), 404
    if cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403

    try:
        env_file = _get_env_file(name)
        content = env_file.read_text(encoding="utf-8") if env_file.exists() else ""
        return jsonify({"success": True, "content": content})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/server/<name>/env/save", methods=["POST"])
@login_required
def save_server_env(name):
    data = load_data()
    cfg = data.get("servers", {}).get(name)

    if not cfg:
        return jsonify({"success": False, "error": "Server not found"}), 404
    if cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403

    try:
        payload = request.get_json(silent=True) or {}
        content = payload.get("content")

        if not isinstance(content, str):
            return jsonify({"success": False, "error": "Invalid content"}), 400
        if len(content.encode("utf-8")) > 1024 * 1024:
            return jsonify({"success": False, "error": "ENV file is too large"}), 413

        env_file = _get_env_file(name)
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text(content, encoding="utf-8")

        return jsonify({"success": True, "message": "ENV saved successfully"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

# ==================== END ZX_ENV_ROUTES_V1 ====================

@app.route("/server/<name>/settings", methods=["POST"])
@login_required
def save_settings(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg:
        return jsonify({"success": False, "error": "Server not found"}), 404
    
    if cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403
    
    payload = request.get_json()
    cfg["main_file"] = payload.get("main_file", cfg.get("main_file", ""))
    cfg["main_command"] = payload.get("main_command", cfg.get("main_command", ""))
    cfg["port"] = payload.get("port", cfg.get("port", 8080))
    data["servers"][name] = cfg
    save_data(data)
    return jsonify({"success": True})

@app.route("/server/<name>/start", methods=["POST"])
@login_required
def start_server(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg:
        return jsonify({"success": False, "error": "Server not found"}), 404
    
    if cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403
    
    pid = cfg.get("pid")
    if pid and is_process_alive(pid):
        return jsonify({"success": False, "error": "Already running"})
    
    extract_dir = SERVERS_DIR / name / "extracted"
    main_file = cfg.get("main_file") or auto_detect_main_file(extract_dir)
    main_cmd = cfg.get("main_command") or ""
    main_path = extract_dir / main_file
    
    if not main_path.exists():
        return jsonify({"success": False, "error": f"{main_file} not found. Upload your files first."})
    
    log_path = SERVERS_DIR / name / "logs.txt"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    
    if main_cmd:
        cmd = shlex.split(main_cmd)
    else:
        cmd = get_run_command(cfg.get("runtime", "python"), main_file)
    
    env = prepare_environment_and_deps(extract_dir, log_path, cfg.get("runtime", "python"))
    env["PORT"] = str(cfg.get("port", 8080))
    
    try:
        with open(log_path, "a") as lf:
            lf.write(f"\n{'='*50}\n[{datetime.now().isoformat()}] Starting: {' '.join(cmd)}\n{'='*50}\n")
        log_file = open(log_path, "a")
        proc = subprocess.Popen(cmd, cwd=str(extract_dir), stdout=log_file, stderr=log_file, env=env, start_new_session=True)
        RUNNING_PROCESSES[name] = {"proc": proc, "log_file": log_file}
        cfg["status"] = "running"
        cfg["pid"] = proc.pid
        cfg["main_file"] = main_file
        data["servers"][name] = cfg
        save_data(data)
        return jsonify({"success": True, "pid": proc.pid})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})

@app.route("/server/<name>/stop", methods=["POST"])
@login_required
def stop_server(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg:
        return jsonify({"success": False}), 404
    
    if cfg.get("owner") != session["username"]:
        return jsonify({"success": False}), 403
    
    pid = cfg.get("pid")
    stopped = False
    
    if name in RUNNING_PROCESSES:
        entry = RUNNING_PROCESSES[name]
        proc = entry["proc"]
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            entry["log_file"].close()
        except Exception:
            pass
        del RUNNING_PROCESSES[name]
        stopped = True
    
    if pid and not stopped:
        kill_process(pid)
    
    log_path = SERVERS_DIR / name / "logs.txt"
    try:
        with open(log_path, "a") as lf:
            lf.write(f"[{datetime.now().isoformat()}] Server stopped\n")
    except Exception:
        pass
    
    cfg["status"] = "stopped"
    cfg["pid"] = None
    data["servers"][name] = cfg
    save_data(data)
    return jsonify({"success": True})


@app.route("/server/<name>/restart", methods=["POST"])
@login_required
def restart_server(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg:
        return jsonify({"success": False, "error": "Server not found"}), 404

    if cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403

    # ---------- STOP ----------
    pid = cfg.get("pid")
    stopped = False
    if name in RUNNING_PROCESSES:
        entry = RUNNING_PROCESSES[name]
        proc = entry["proc"]
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            entry["log_file"].close()
        except Exception:
            pass
        del RUNNING_PROCESSES[name]
        stopped = True
    if pid and not stopped:
        kill_process(pid)

    log_path = SERVERS_DIR / name / "logs.txt"
    try:
        with open(log_path, "a") as lf:
            lf.write(f"[{datetime.now().isoformat()}] Server stopping for restart...\n")
    except Exception:
        pass

    time.sleep(1)

    # ---------- START ----------
    extract_dir = SERVERS_DIR / name / "extracted"
    main_file = cfg.get("main_file") or auto_detect_main_file(extract_dir)
    main_cmd = cfg.get("main_command") or ""
    main_path = extract_dir / main_file

    if not main_path.exists():
        cfg["status"] = "stopped"
        cfg["pid"] = None
        data["servers"][name] = cfg
        save_data(data)
        return jsonify({"success": False, "error": f"{main_file} not found"})

    log_path.parent.mkdir(parents=True, exist_ok=True)

    if main_cmd:
        cmd = shlex.split(main_cmd)
    else:
        cmd = get_run_command(cfg.get("runtime", "python"), main_file)

    env = prepare_environment_and_deps(extract_dir, log_path, cfg.get("runtime", "python"))
    env["PORT"] = str(cfg.get("port", 8080))

    try:
        with open(log_path, "a") as lf:
            lf.write(f"\n{'='*50}\n[{datetime.now().isoformat()}] RESTART\n{'='*50}\n")
        log_file = open(log_path, "a")
        proc = subprocess.Popen(
            cmd, cwd=str(extract_dir), stdout=log_file, stderr=log_file,
            env=env, start_new_session=True
        )
        RUNNING_PROCESSES[name] = {"proc": proc, "log_file": log_file}
        cfg["status"] = "running"
        cfg["pid"] = proc.pid
        cfg["main_file"] = main_file
        data["servers"][name] = cfg
        save_data(data)
        return jsonify({"success": True, "pid": proc.pid})
    except Exception as e:
        cfg["status"] = "stopped"
        cfg["pid"] = None
        data["servers"][name] = cfg
        save_data(data)
        return jsonify({"success": False, "error": str(e)})


# ==================== LOGS & EXECUTION ====================
@app.route("/server/<name>/logs")
@login_required
def get_logs(name):
    data = load_data()
    cfg = data["servers"].get(name)

    if not cfg or cfg.get("owner") != session["username"]:
        return jsonify({"logs": "Access denied"}), 403

    log_path = SERVERS_DIR / name / "logs.txt"

    if not log_path.exists():
        return jsonify({"logs": ""})

    try:
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 50000))
            content = f.read().decode("utf-8", errors="replace")

        lines = content.splitlines()
        if len(lines) > 200:
            content = "... (showing last 200 lines) ...\n" + "\n".join(lines[-200:])

        return jsonify({"logs": content, "raw": content})
    except Exception as e:
        return jsonify({"logs": f"Error reading logs: {e}"}), 500


@app.route("/server/<name>/exec", methods=["POST"])
@login_required
def exec_command(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg or cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403

    payload = request.get_json() or {}
    cmd_text = payload.get("command", "").strip()

    if not cmd_text:
        return jsonify({"success": False, "error": "No command specified"})

    log_path = SERVERS_DIR / name / "logs.txt"
    extract_dir = SERVERS_DIR / name / "extracted"

    try:
        with open(log_path, "a") as lf:
            lf.write(f"\n$ {cmd_text}\n")

        cmd_args = shlex.split(cmd_text)
        with open(log_path, "a") as lf:
            subprocess.Popen(
                cmd_args,
                cwd=str(extract_dir),
                stdout=lf,
                stderr=lf
            )
        return jsonify({"success": True})
    except Exception as e:
        with open(log_path, "a") as lf:
            lf.write(f"Command execution error: {e}\n")
        return jsonify({"success": False, "error": str(e)})

@app.route("/server/<name>/logs/clear", methods=["POST"])
@login_required
def clear_logs(name):
    data = load_data()
    cfg = data["servers"].get(name)

    if not cfg or cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403

    log_path = SERVERS_DIR / name / "logs.txt"

    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("", encoding="utf-8")
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ==================== PACKAGE MANAGER ENDPOINTS ====================

@app.route("/server/<name>/packages", methods=["GET"])
@login_required
def list_packages(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg or cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403

    runtime = cfg.get("runtime", "python")
    installed = []

    try:
        if runtime == "node":
            extract_dir = SERVERS_DIR / name / "extracted"
            pkg_json = extract_dir / "package.json"
            if pkg_json.exists():
                pdata = json.loads(pkg_json.read_text())
                deps = pdata.get("dependencies", {})
                for pkg, ver in deps.items():
                    installed.append({"name": pkg, "version": ver})
        else:
            req_file = SERVERS_DIR / name / "extracted" / "requirements.txt"
            if req_file.exists():
                lines = req_file.read_text().splitlines()
                for line in lines:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        parts = line.split("==")
                        pkg_name = parts[0].strip()
                        ver = parts[1].strip() if len(parts) > 1 else "latest"
                        installed.append({"name": pkg_name, "version": ver})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

    return jsonify({"success": True, "packages": installed, "runtime": runtime})

PKG_RE = re.compile(r"^[A-Za-z0-9@/_.\-]+$")

def _run_install(name, runtime, pkg_name, version):
    extract_dir = SERVERS_DIR / name / "extracted"
    log_path = SERVERS_DIR / name / "logs.txt"
    label = f"{pkg_name}=={version}" if (version and runtime != "node") else (f"{pkg_name}@{version}" if version else pkg_name)
    def log(msg):
        with open(log_path, "a") as lf:
            lf.write(msg)
    try:
        log(f"\n[PACKAGE] Installing {label} ...\n")
        if runtime == "node":
            cmd = ["npm", "install", label]
            res = subprocess.run(cmd, cwd=str(extract_dir), capture_output=True, text=True)
        else:
            res = pip_run([label])
        if res.returncode != 0:
            log((res.stderr or res.stdout or "")[-1500:] + f"\n[PACKAGE] FAILED: {label}\n")
            return
        if runtime != "node":
            req_file = extract_dir / "requirements.txt"
            lines = req_file.read_text().splitlines() if req_file.exists() else []
            lines = [l for l in lines if not re.match(rf"^{re.escape(pkg_name)}(==|$)", l.strip(), re.I)]
            lines.append(label)
            req_file.write_text("\n".join(lines) + "\n")
        log(f"[PACKAGE] DONE: {label} installed successfully\n")
    except Exception as e:
        log(f"[PACKAGE] ERROR: {e}\n")

@app.route("/server/<name>/packages/install", methods=["POST"])
@login_required
def install_package(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg or cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403

    payload = request.get_json() or {}
    pkg_name = payload.get("name", "").strip()
    version = payload.get("version", "").strip()

    if not pkg_name or not PKG_RE.match(pkg_name) or (version and not PKG_RE.match(version)):
        return jsonify({"success": False, "error": "Invalid package name"}), 400

    runtime = cfg.get("runtime", "python")
    (SERVERS_DIR / name / "extracted").mkdir(parents=True, exist_ok=True)
    threading.Thread(target=_run_install, args=(name, runtime, pkg_name, version), daemon=True).start()
    return jsonify({"success": True, "message": f"Installing {pkg_name}... check LOGS"})

@app.route("/server/<name>/file/delete", methods=["POST"])
@login_required
def delete_file(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg or cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403
    rel = (request.get_json() or {}).get("filename", "").strip()
    base = (SERVERS_DIR / name / "extracted").resolve()
    target = (base / rel).resolve()
    if not rel or base not in target.parents or not target.exists():
        return jsonify({"success": False, "error": "Not found"}), 404
    if target.is_dir():
        shutil.rmtree(target, ignore_errors=True)
    else:
        target.unlink()
    return jsonify({"success": True})

@app.route("/server/<name>/packages/remove", methods=["POST"])
@login_required
def remove_package(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg or cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403

    payload = request.get_json() or {}
    pkg_name = payload.get("name", "").strip()

    if not pkg_name:
        return jsonify({"success": False, "error": "Package name is required"}), 400

    runtime = cfg.get("runtime", "python")
    extract_dir = SERVERS_DIR / name / "extracted"

    try:
        if runtime == "node":
            cmd = ["npm", "uninstall", pkg_name]
            res = subprocess.run(cmd, cwd=str(extract_dir), capture_output=True, text=True)
            if res.returncode != 0:
                return jsonify({"success": False, "error": res.stderr or "Failed to remove NPM package"})
        else:
            req_file = extract_dir / "requirements.txt"
            if req_file.exists():
                lines = req_file.read_text().splitlines()
                lines = [l for l in lines if not l.startswith(pkg_name + "==") and l != pkg_name]
                req_file.write_text("\n".join(lines))

        return jsonify({"success": True, "message": f"Package {pkg_name} removed successfully!"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ==================== FILE TEXT EDITOR ====================

TEXT_EXTENSIONS = {
    '.py', '.js', '.ts', '.jsx', '.tsx', '.json', '.txt', '.md', '.html',
    '.htm', '.css', '.scss', '.less', '.xml', '.yml', '.yaml', '.toml',
    '.ini', '.cfg', '.conf', '.env', '.sh', '.bash', '.zsh', '.php',
    '.rb', '.go', '.rs', '.java', '.c', '.cpp', '.h', '.hpp', '.sql',
    '.csv', '.gitignore', '.dockerignore', '.editorconfig', '.properties',
    '.kt', '.swift', '.lua', '.r', '.pl', '.vue', '.svelte', '.graphql'
}

MAX_EDIT_SIZE = 2 * 1024 * 1024

def _safe_resolve(name, rel):
    base = (SERVERS_DIR / name / "extracted").resolve()
    target = (base / rel).resolve()
    if target == base or base not in target.parents:
        return None
    return target


@app.route("/server/<name>/file/create", methods=["POST"])
@login_required
def create_file(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg or cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403

    payload = request.get_json() or {}
    rel = payload.get("filename", "").strip()
    
    if not rel:
        return jsonify({"success": False, "error": "Filename required"}), 400
        
    target = _safe_resolve(name, rel)
    if not target:
        return jsonify({"success": False, "error": "Invalid path"}), 400
    if target.exists():
        return jsonify({"success": False, "error": "File already exists"}), 400
        
    try:
        # Create parent folders if they don't exist
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
        return jsonify({"success": True, "message": "File created successfully"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/server/<name>/file/read", methods=["GET"])
@login_required
def read_file(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg or cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403
    rel = request.args.get("filename", "").strip()
    if not rel:
        return jsonify({"success": False, "error": "Filename required"}), 400
    target = _safe_resolve(name, rel)
    if not target or not target.exists() or not target.is_file():
        return jsonify({"success": False, "error": "File not found"}), 404
    ext = target.suffix.lower()
    if ext not in TEXT_EXTENSIONS and target.name not in TEXT_EXTENSIONS:
        return jsonify({"success": False, "error": "Binary file cannot be edited"}), 400
    size = target.stat().st_size
    if size > MAX_EDIT_SIZE:
        return jsonify({"success": False, "error": "File too large (max 2MB)"}), 400
    try:
        content = target.read_text(encoding="utf-8", errors="replace")
        return jsonify({"success": True, "content": content, "filename": rel, "size": size, "extension": ext})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/server/<name>/file/save", methods=["POST"])
@login_required
def save_file(name):
    data = load_data()
    cfg = data["servers"].get(name)
    if not cfg or cfg.get("owner") != session["username"]:
        return jsonify({"success": False, "error": "Access denied"}), 403
    payload = request.get_json() or {}
    rel = payload.get("filename", "").strip()
    content = payload.get("content", "")
    if not rel:
        return jsonify({"success": False, "error": "Filename required"}), 400
    target = _safe_resolve(name, rel)
    if not target:
        return jsonify({"success": False, "error": "Invalid path"}), 400
    if not target.exists():
        return jsonify({"success": False, "error": "File not found"}), 404
    if target.is_dir():
        return jsonify({"success": False, "error": "Cannot edit directory"}), 400
    try:
        backup = target.with_suffix(target.suffix + ".bak")
        if target.stat().st_size < MAX_EDIT_SIZE:
            shutil.copy2(target, backup)
        target.write_text(content, encoding="utf-8")
        return jsonify({"success": True, "message": "File saved successfully"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)

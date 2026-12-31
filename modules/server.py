from flask import Flask, send_file, request, jsonify, g
from werkzeug.wsgi import ClosingIterator
from waitress import create_server
from collections import deque
from datetime import datetime
import os
import sys
import secrets
import threading
from .whitelist import WhitelistManager
from .file_manager import ServerFileManager
from .server_tasks import ServerTasks
from .display import mask_ips

modules_dir = os.path.dirname(os.path.abspath(__file__))
server_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(modules_dir)
base_dir = os.environ.get("SMALLCLOUD_BASE_DIR") or server_dir
base_dir = os.path.abspath(base_dir)
os.environ["SMALLCLOUD_BASE_DIR"] = base_dir
# Do not change cwd here; main should already set it to APP_BASE_DIR

SERVER_SECRET_TOKEN = secrets.token_hex(24)
SERVER_THREADS = 32

app = Flask(__name__)

whitelist_manager = WhitelistManager()
file_manager = ServerFileManager()
recent_requests = deque(maxlen=100)
active_tasks = ServerTasks()

@app.before_request
def begin_task():
    operation = {"index": "connect", "get_manifest": "manifest", "download_file": "file"}.get(request.endpoint)
    if operation:
        g.task = active_tasks.start(request.remote_addr or "-", operation, (request.view_args or {}).get("filename", ""))

@app.teardown_request
def finish_task(error):
    if "task" in g:
        active_tasks.finish(g.task)

def tracked_download(source, token):
    for chunk in source:
        active_tasks.advance(token, len(chunk))
        yield chunk

@app.after_request
def record_request(response):
    if response.direct_passthrough and "task" in g:
        token = g.pop("task")
        active_tasks.begin_transfer(token, response.content_length or 0)
        source = response.response
        response.response = ClosingIterator(tracked_download(source, token),
                                            [lambda: active_tasks.finish(token), source.close])
    route = request.url_rule.rule if request.url_rule else "-"
    recent_requests.append(
        f"{datetime.now():%H:%M:%S}  {response.status_code}  {request.remote_addr}  {request.method} {route}"
    )
    return response

def is_request_authorized(req):
    hwid = req.headers.get("X-HWID")
    if not whitelist_manager.valid_hwid(hwid):
        return False
    if not whitelist_manager.is_authorized(hwid):
        whitelist_manager.record_pending_hwid(hwid, req.remote_addr)
        return False

    ua = req.headers.get("User-Agent", "").lower()
    if "curl" in ua:
        return False

    token = req.headers.get("X-Secret-Token")
    if token != SERVER_SECRET_TOKEN:
        return False

    return True

@app.route('/', methods=['GET', 'POST'])
def index():
    if request.method == 'GET':
        return "404 Not Found", 404

    if request.method == 'POST':
        hwid = request.get_json(silent=True) if request.is_json else request.get_data(as_text=True)
            
        client_ip = request.remote_addr
        print(f"[Server] Received auth request from IP: {mask_ips(client_ip or '-')}")

        if not whitelist_manager.valid_hwid(hwid):
            return "Bad Request", 400

        if whitelist_manager.is_authorized(hwid):
            print(f"├── HWID: {hwid}\n└── Status: Authorized (200)")
            return jsonify({"status": "success", "token": SERVER_SECRET_TOKEN}), 200
        else:
            print(f"├── HWID: {hwid}\n└── Status: Denied (403)")
            whitelist_manager.record_pending_hwid(hwid, client_ip)
            return "Access Denied.", 403

@app.route('/manifest', methods=['GET'])
def get_manifest():
    if not is_request_authorized(request):
        print(f"[Server][Warning] Unauthorized manifest request from IP: {mask_ips(request.remote_addr or '-')}")
        return jsonify({"error": "Unauthorized."}), 403
        
    current_manifest = file_manager.generate_manifest()
    return jsonify(current_manifest), 200

@app.route('/download/<path:filename>', methods=['GET'])
def download_file(filename):
    if not is_request_authorized(request):
        print(f"[Server][Warning] Unauthorized file download request from IP: {mask_ips(request.remote_addr or '-')}")
        return "Unauthorized access.", 403

    cleaned_filename = filename.replace("..", "").strip("/")
    
    safe_path = os.path.abspath(os.path.join(file_manager.mods_dir, cleaned_filename))
    base_path = os.path.abspath(file_manager.mods_dir)

    if not safe_path.startswith(base_path):
        print(f"[Server][Warning] Invalid file path requested from IP: {mask_ips(request.remote_addr or '-')}")
        return "Invalid file path.", 400

    if not os.path.exists(safe_path) or os.path.isdir(safe_path):
        return "File not found.", 404

    return send_file(safe_path)

class ServerApp:
    def __init__(self):
        self.host = "127.0.0.1"
        self.port = 5000
        self.status = "server_stopped"
        self.error = ""
        self.whitelist = whitelist_manager
        self.uploads_dir = file_manager.mods_dir
        self.requests = recent_requests
        self.tasks = active_tasks
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def start(self):
        self.error = ""
        self.status = "server_starting"
        channels = {}
        server = None
        try:
            server = create_server(app, host=self.host, port=self.port, threads=SERVER_THREADS, map=channels)
            self.status = "server_running"
            print(f"[Server] Listening locally on: http://{mask_ips(self.host)}:{self.port}")
            while not self._stop.is_set():
                server.asyncore.loop(timeout=0.2, map=channels, count=1)
        except (OSError, ValueError) as exc:
            self.error = str(exc)
            print(f"[Server] {exc}")
        finally:
            if server is not None:
                server.task_dispatcher.shutdown()
                server.asyncore.close_all(map=channels)
            self._stop.clear()
            self.status = "server_stopped"
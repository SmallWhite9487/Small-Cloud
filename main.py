import sys
import os
from modules.gui import SmallCloudGUI
import tkinter as tk
import threading

def get_app_base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.argv[0]))
    return os.path.dirname(os.path.abspath(__file__))

def ensure_server_workspace(base_dir):
    os.makedirs(base_dir, exist_ok=True)

    env_path = os.path.join(base_dir, ".env")
    if not os.path.exists(env_path):
        with open(env_path, "w", encoding="utf-8") as handle:
            handle.write(
                "# SmallCloud Server configuration\n"
                "SERVER_SECRET_TOKEN=change_me_to_a_long_random_string\n"
                "SERVER_THREADS=32\n"
            )
        print(f"[Server] Created preset .env at: {env_path}")

    whitelist_path = os.path.join(base_dir, "whitelist.txt")
    if not os.path.exists(whitelist_path):
        with open(whitelist_path, "w", encoding="utf-8") as handle:
            handle.write("# SmallCloud Whitelist\n# Add one authorized HWID per line.\n")
        print(f"[Server] Created preset whitelist at: {whitelist_path}")

    uploads_dir = os.path.join(base_dir, "uploads")
    os.makedirs(uploads_dir, exist_ok=True)
    print(f"[Server] Ensured uploads directory exists at: {uploads_dir}")

    return base_dir, env_path, whitelist_path, uploads_dir

from modules.server import ServerApp

def get_resource_path(relative_path):
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, relative_path)

modules_path = get_resource_path("modules")
if modules_path not in sys.path:
    sys.path.append(modules_path)

def GUImain():
    root = tk.Tk()
    icon_path = get_resource_path("icon.ico")
    if os.path.exists(icon_path):
        root.iconbitmap(icon_path)
        
    app = SmallCloudGUI(root)
    root.mainloop()

def SERVERmain():
    print("[Server] Please edit .env and whitelist.txt before allowing clients to connect.")
    ServerApp().start()

if __name__ == "__main__":
    server_thread = threading.Thread(target=SERVERmain, daemon=True)
    server_thread.start()
    try:
        GUImain()
    except KeyboardInterrupt:
        print("[SmallCloud] Stopped by user.")
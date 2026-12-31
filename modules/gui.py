import json
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
from concurrent.futures import CancelledError
from pathlib import Path
from queue import Empty, Queue
from tkinter import filedialog, font, messagebox, ttk

import requests

from .display import mask_ips
from .i18n import I18n
from .p2p_transport import P2PClient
from .p2p_ui import P2PUI, PairingError, pairing_error, route_label
from .server_sync import HTTPTransport, ServerSync, SyncError


BG = "#f5f7fb"
INK = "#192d44"
MUTED = "#52657a"
BLUE = "#155cc6"
ERROR = "#ad3030"


def format_size(value):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024


def run_job(events, stop, client, changes, cleanup, workers):
    lock = threading.Lock()
    received = 0
    last_update = 0

    def progress(size):
        nonlocal received, last_update
        with lock:
            received += size
            now = time.monotonic()
            if now - last_update >= 0.1:
                events.put(("bytes", received))
                last_update = now

    def report(name, error):
        events.put(("file", (name, error)))

    try:
        if changes is None:
            events.put(("preview", client.check(stop)))
        else:
            events.put(("result", client.apply(changes, cleanup, workers, stop, progress, report)))
    except CancelledError:
        events.put(("error", ("sync_cancelled", "")))
    except PairingError as error:
        events.put(("error", (pairing_error(error), "")))
    except SyncError as error:
        events.put(("error", (str(error), "")))
    except requests.RequestException as error:
        events.put(("error", ("connection_failed", str(error))))
    except (OSError, ValueError, RuntimeError, TypeError, OverflowError, subprocess.SubprocessError) as error:
        events.put(("error", ("operation_failed", str(error))))


class TaskCard(tk.Frame):
    def __init__(self, parent):
        super().__init__(parent, bg="white", highlightthickness=1, highlightbackground="#ccd6e3")
        self.title = tk.Label(self, bg="white", fg=BLUE, font=("TkDefaultFont", 12, "bold"), justify="left")
        self.title.pack(anchor="w", padx=10, pady=(8, 3))
        self.progress = ttk.Progressbar(self, mode="indeterminate")
        self.progress.pack(fill="x", padx=10, pady=3)
        self.progress.start()
        self.stats = tk.Label(self, bg="white", fg=MUTED, justify="left")
        self.stats.pack(anchor="w", padx=10, pady=(0, 4))
        self.body = tk.Label(self, bg="white", fg=INK, justify="left")
        self.body.pack(anchor="w", padx=10, pady=(0, 8))
        self.bind("<Configure>", self.wrap)

    def wrap(self, event):
        for label in (self.title, self.stats, self.body):
            label.configure(wraplength=max(1, event.width - 26))

    def render(self, ip, group, tr):
        threads = tr("task_threads", requests=len(group.requests), count=len(group.threads))
        self.title.configure(text=f"{mask_ips(ip)}   ·   {threads}")
        stats = f"{format_size(group.speed)}/s"
        if group.total:
            if str(self.progress["mode"]) != "determinate":
                self.progress.stop()
            percent = min(100, group.sent * 100 / group.total)
            self.progress.configure(mode="determinate", value=percent)
            stats = f"{percent:.1f}%  ·  {format_size(group.sent)} / {format_size(group.total)}  ·  {stats}"
        elif str(self.progress["mode"]) != "indeterminate":
            self.progress.configure(mode="indeterminate")
            self.progress.start()
        self.stats.configure(text=stats)
        lines = [f'{tr("task_" + op)}  {name}'.strip() for op, name in group.requests]
        self.body.configure(text=mask_ips("\n".join(lines)))


class SmallCloudGUI(P2PUI):
    def __init__(self, root, server):
        self.root = root
        self.server = server
        root.title("SmallCloud")
        root.geometry("864x600")
        root.resizable(False, False)
        root.configure(bg=BG)
        self.i18n = I18n()
        self.tr = self.i18n.t
        self.settings = Path.home() / ".smallcloud" / "settings.json"
        self.max_workers_var = tk.IntVar(value=8)
        self.load_settings()
        self.language = tk.StringVar(value=self.i18n.current_language)
        self.server_url = tk.StringVar()
        self.active_route = ""
        self.mod_dir = tk.StringVar(value=str(Path.cwd() / "mods"))
        self.cleanup = tk.BooleanVar()
        self.labels = []
        self.events = Queue()
        self.jobs = {}
        self.stop = threading.Event()
        self.busy = False
        self.closing = False
        self.changes = []
        self.failures = {}
        self.completed = set()
        self.status = ("ready", {})
        self.last_requests = []
        self.last_tasks = None
        self.style_widgets()
        self.create_pages()
        self.init_pairing()
        self.create_client(self.pages["client_tab"])
        self.create_server(self.pages["server_tab"])
        self.create_options(self.pages["options_tab"])
        self.refresh_server()
        self.server_url.trace_add("write", self.invalidate)
        self.invite_input.trace_add("write", self.invalidate)
        self.mod_dir.trace_add("write", self.invalidate)
        self.translate()
        self.poll()
        root.protocol("WM_DELETE_WINDOW", self.close)

    def style_widgets(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", font="TkDefaultFont", foreground=INK, background=BG)
        style.configure("TLabel", background=BG)
        style.configure("Heading.TLabel", font=("TkDefaultFont", 17, "bold"))
        style.configure("Strong.TLabel", font=("TkDefaultFont", 11, "bold"))
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("TButton", padding=(13, 8), background="white", bordercolor="#ccd6e3", width=0)
        style.map("TButton", background=[("active", "#e6eefb")])
        style.configure("Primary.TButton", foreground="white", background=BLUE, bordercolor=BLUE)
        style.map("Primary.TButton", background=[("disabled", "#8399b6"), ("active", "#114ba3")],
                  foreground=[("disabled", "white")])
        style.map("Check.Primary.TButton", background=[("disabled", "#548bd8"), ("active", "#114ba3")])
        style.configure("TEntry", padding=8, fieldbackground="white")
        style.configure("Treeview", rowheight=28, fieldbackground="white", background="white")
        style.configure("Treeview.Heading", padding=6, background="#e9eff7")
        style.configure("Horizontal.TProgressbar", background=BLUE, troughcolor="#dfe7f1")
        style.layout("Tab.TRadiobutton", [("Radiobutton.label", {"sticky": "nswe"})])
        style.configure("Tab.TRadiobutton", font=("TkDefaultFont", 11, "bold"), foreground=MUTED)
        style.map("Tab.TRadiobutton", foreground=[("selected", BLUE), ("active", BLUE)])

    def text(self, widget, key):
        self.labels.append((widget, key))
        widget.configure(text=self.tr(key))
        return widget

    def label(self, parent, key, style="TLabel"):
        return self.text(ttk.Label(parent, style=style), key)

    def button(self, parent, key, command, style="TButton"):
        return self.text(ttk.Button(parent, command=command, style=style), key)

    def create_pages(self):
        bar = ttk.Frame(self.root, padding=(24, 0))
        bar.pack(fill="x")
        ttk.Label(bar, text="SmallCloud", style="Strong.TLabel", foreground=MUTED).pack(side="right")
        self.active_tab = tk.StringVar(value="client_tab")
        self.pages = {}
        self.lines = {}
        self.tab_buttons = {}
        for key in ("client_tab", "server_tab", "options_tab"):
            tab = ttk.Frame(bar)
            tab.pack(side="left", padx=(0, 26))
            button = ttk.Radiobutton(tab, style="Tab.TRadiobutton", value=key, variable=self.active_tab,
                                     cursor="hand2", command=self.show_tab)
            self.tab_buttons[key] = self.text(button, key)
            button.pack(pady=(16, 9))
            self.lines[key] = tk.Frame(tab, height=3)
            self.lines[key].pack(fill="x")
            self.pages[key] = ttk.Frame(self.root, padding=(24, 18, 24, 20))
        self.root.bind("<Control-Tab>", lambda event: self.cycle(1))
        self.root.bind("<Control-Shift-Tab>", lambda event: self.cycle(-1))
        self.show_tab()

    def cycle(self, step):
        keys = list(self.pages)
        self.active_tab.set(keys[(keys.index(self.active_tab.get()) + step) % len(keys)])
        self.show_tab()
        return "break"

    def show_tab(self):
        for key, page in self.pages.items():
            selected = self.active_tab.get() == key
            self.lines[key].configure(bg=BLUE if selected else BG)
            if selected:
                page.pack(fill="both", expand=True)
            else:
                page.pack_forget()

    def create_client(self, page):
        self.create_connections(page)
        form = ttk.Frame(page)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        self.label(form, "mod_dir").grid(row=1, column=0, sticky="w", padx=(0, 12))
        entry = ttk.Entry(form, textvariable=self.mod_dir)
        entry.grid(row=1, column=1, sticky="ew", pady=4)
        self.inputs.append(entry)
        browse = self.button(form, "browse", self.browse)
        browse.grid(row=1, column=2, padx=(10, 0), sticky="ew")
        self.inputs.append(browse)

        footer = ttk.Frame(page)
        footer.pack(side="bottom", fill="x", pady=(12, 0))
        self.details = self.button(footer, "logs", self.toggle_log)
        self.details.pack(side="left")
        self.apply_button = ttk.Button(footer, style="Primary.TButton", command=self.apply)
        self.cancel_button = self.button(footer, "cancel", self.cancel)
        self.check_button = self.button(footer, "check", self.check, "Check.Primary.TButton")
        self.cleanup_button = ttk.Checkbutton(page, variable=self.cleanup, command=self.controls)
        self.text(self.cleanup_button, "cleanup")
        self.progress = ttk.Progressbar(page, maximum=100)
        self.progress.pack(side="bottom", fill="x", pady=(8, 0))
        self.speed = ttk.Label(page, style="Muted.TLabel")
        self.speed.pack(side="bottom", anchor="w")
        self.summary = ttk.Label(page, style="Strong.TLabel", wraplength=700)
        self.summary.pack(fill="x", pady=(14, 10))
        self.table_frame = ttk.Frame(page)
        self.table_frame.pack(fill="both", expand=True)
        self.table_frame.columnconfigure(0, weight=1)
        self.table_frame.rowconfigure(0, weight=1)
        self.table = ttk.Treeview(self.table_frame, columns=("action", "file", "size"), show="headings", height=5)
        for key, width in (("action", 125), ("file", 390), ("size", 110)):
            self.table.column(key, width=width, stretch=key == "file", anchor="e" if key == "size" else "w")
        self.table.tag_configure("failed", foreground=ERROR)
        self.table.tag_configure("done", foreground="#14714e")
        self.table.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(self.table_frame, command=self.table.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.table.configure(yscrollcommand=scroll.set)
        horizontal = ttk.Scrollbar(self.table_frame, orient="horizontal", command=self.table.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.table.configure(xscrollcommand=horizontal.set)
        self.log = self.log_widget(page)

    def log_widget(self, parent):
        return tk.Text(parent, state="disabled", wrap="word", bg="white", fg=INK, relief="flat",
                       height=5, font="TkFixedFont", padx=12, pady=10, highlightthickness=0)

    def toggle_log(self):
        if self.log.winfo_manager():
            self.log.pack_forget()
            self.table_frame.pack(fill="both", expand=True)
        else:
            self.table_frame.pack_forget()
            self.log.pack(fill="both", expand=True)
        self.controls()

    def write_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", f"{time.strftime('%H:%M:%S')}  {mask_ips(text)}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def browse(self):
        path = filedialog.askdirectory(parent=self.root)
        if path:
            self.mod_dir.set(path)

    def invalidate(self, *_):
        self.active_route = ""
        self.route_status.grid_remove()
        self.changes = []
        self.completed.clear()
        self.failures.clear()
        self.cleanup.set(False)
        self.table.delete(*self.table.get_children())
        self.progress["value"] = 0
        self.speed.configure(text="")
        self.status = ("ready", {})
        self.summary.configure(text=self.tr("ready"), foreground=INK)
        self.table.column("file", minwidth=390)
        self.controls()

    def set_status(self, key, **values):
        self.status = key, values
        self.summary.configure(text=mask_ips(self.tr(key, **values)), foreground=ERROR if key in (
            "failed", "operation_failed", "connection_failed", "manifest_failed", "auth_failed",
            "invalid_url", "error_dir_empty", "invalid_folder", "invite_invalid", "invite_expired",
            "pair_denied", "cert_mismatch", "peer_unreachable", "p2p_failed") else INK)
        self.write_log(self.summary.cget("text"))

    def controls(self):
        for widget in self.inputs:
            widget.state(["disabled" if self.busy else "!disabled"])
        self.connection_controls()
        for button in (self.apply_button, self.check_button, self.cancel_button, self.cleanup_button):
            button.pack_forget()
        self.details.configure(text=self.tr("files" if self.log.winfo_manager() else "logs"))
        if self.busy:
            self.cancel_button.pack(side="right")
            return
        remaining = [c for c in self.changes if c.name not in self.completed]
        if any(c.action == "extra" for c in remaining):
            self.cleanup_button.pack(side="bottom", anchor="w", before=self.speed, pady=(6, 0))
        actionable = any(c.action != "extra" or self.cleanup.get() for c in remaining)
        if actionable:
            self.apply_button.configure(text=self.tr("retry" if self.failures else "apply"))
            self.apply_button.pack(side="right", padx=(10, 0))
        self.check_button.pack(side="right")

    def check(self):
        self.invalidate()
        directory = self.mod_dir.get().strip()
        url = self.server_url.get().strip()
        transport = self.transport
        target = self.target
        store = self.store

        def factory():
            peer = (transport or P2PClient(store, target)) if target else None
            return ServerSync(url, directory, transport=peer)

        self.busy = True
        self.total = 0
        self.stop.clear()
        self.controls()
        self.set_status("checking_consistency")
        self.background("prepare", factory, self.prepared)

    def prepared(self, client, error):
        if self.stop.is_set():
            self.finish("error", ("sync_cancelled", ""))
        elif error:
            localized = isinstance(error, (SyncError, PairingError))
            key = str(error) if localized else "operation_failed"
            self.finish("error", (key, "" if localized else str(error)))
        else:
            self.client = client
            self.start_job(None)

    def apply(self):
        remaining = [c for c in self.changes if c.name not in self.completed]
        extras = [c for c in remaining if c.action == "extra"]
        if self.cleanup.get() and extras:
            prompt = self.tr("confirm_cleanup", count=len(extras), folder=self.client.root)
            if not messagebox.askyesno(self.tr("cleanup_confirm_title"), prompt, default="no"):
                return
        self.start_job(remaining)

    def start_job(self, changes):
        if self.log.winfo_manager():
            self.toggle_log()
        self.busy = True
        self.stop.clear()
        self.cancel_button.state(["!disabled"])
        self.controls()
        self.total = sum(c.size for c in changes or [] if c.action != "extra")
        self.received = 0
        self.started = time.monotonic()
        self.speed.configure(text="")
        self.progress["value"] = 0
        if changes is None:
            self.progress.configure(mode="indeterminate")
            self.progress.start()
            self.set_status("checking_consistency")
        else:
            self.set_status("syncing")
        args = (self.events, self.stop, self.client, changes, self.cleanup.get(), self.max_workers_var.get())
        threading.Thread(target=run_job, args=args, daemon=True).start()

    def cancel(self):
        self.stop.set()
        self.set_status("stopping")
        self.cancel_button.state(["disabled"])

    def close(self):
        self.closing = True
        if self.busy:
            self.cancel()
        self.shutdown_server()

    def render_changes(self):
        self.table.delete(*self.table.get_children())
        face = font.nametofont("TkDefaultFont")
        width = max((face.measure(c.name) + 20 for c in self.changes), default=390)
        self.table.column("file", minwidth=max(390, width))
        for change in self.changes:
            self.table.insert("", "end", iid=change.name, values=("", change.name, format_size(change.size)))
            self.render_row(change.name, change.action)

    def render_row(self, name, action):
        key = "done" if name in self.completed else "file_failed" if name in self.failures else action
        self.table.set(name, "action", self.tr(key))
        self.table.item(name, tags=("failed" if name in self.failures else key,))

    def finish(self, event, data):
        self.busy = False
        self.progress.stop()
        self.progress.configure(mode="determinate")
        self.speed.configure(text="")
        if event == "error":
            self.invalidate()
            key, detail = data
            self.set_status(key, detail=detail)
            if detail:
                self.write_log(detail)
        elif event == "preview":
            transport = self.client.transport
            if isinstance(transport, HTTPTransport):
                self.active_route = mask_ips(transport.base_url)
            else:
                self.transport = transport
                self.active_route = "P2P · " + route_label(transport.preferred)
            self.route_status.configure(text=self.tr("active_route", route=self.active_route))
            self.route_status.grid()
            self.changes = data
            self.render_changes()
            if data:
                counts = {key: sum(c.action == key for c in data) for key in ("add", "update", "extra")}
                size = sum(c.size for c in data if c.action != "extra")
                self.set_status("preview", size=format_size(size), **counts)
            else:
                self.set_status("latest_status")
        elif data:
            self.failures = data
            self.progress["value"] = 100 * len(self.completed) / len(self.changes)
            self.set_status("failed", count=len(data))
        else:
            self.progress["value"] = 100
            self.set_status("finished", count=len(self.completed))
        self.controls()

    def poll(self):
        for _ in range(250):
            try:
                event, data = self.events.get_nowait()
            except Empty:
                break
            if event == "background":
                name, result, error = data
                self.jobs.pop(name)(result, error)
            elif event == "pair_pending":
                if "connect" in self.jobs and not self.stop.is_set():
                    self.set_status("pair_pending")
            elif event == "bytes":
                self.received = data
            elif event == "file":
                name, error = data
                if error is None:
                    self.completed.add(name)
                    self.failures.pop(name, None)
                else:
                    self.failures[name] = error
                self.write_log(f"{name}  {error or self.tr('done')}")
                self.render_row(name, "file_failed")
            else:
                self.finish(event, data)
        if self.closing:
            self.shutdown_server()
            if not self.busy and not self.server_active() and not self.jobs:
                self.root.destroy()
                return
        if self.busy and self.total:
            self.progress["value"] = min(99, 100 * self.received / self.total)
            rate = self.received / max(time.monotonic() - self.started, 0.1)
            self.speed.configure(text=f"{format_size(self.received)} / {format_size(self.total)}    {format_size(rate)}/s")
        if self.active_tab.get() == "server_tab":
            self.render_tasks()
        self.root.after(80, self.poll)

    def create_server(self, page):
        header = ttk.Frame(page)
        header.pack(fill="x", pady=(0, 10))
        self.start_button = ttk.Button(header, command=self.start_server, style="Primary.TButton")
        self.start_button.pack(side="right")
        self.server_status = ttk.Label(header, style="Heading.TLabel", wraplength=620)
        self.server_status.pack(side="left")
        self.create_modes(page)
        self.address = f"http://{self.server.host}:{self.server.port}"
        form = ttk.Frame(page)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        self.http_panel = ttk.Frame(page)
        self.http_panel.columnconfigure(1, weight=1)
        self.notice = ttk.Label(self.http_panel, foreground=BLUE)
        self.notice.grid(row=1, column=1, sticky="w")
        for parent, label, value, key, command in (
            (form, "uploads_dir", self.server.uploads_dir, "open_folder", self.open_folder),
            (self.http_panel, "listen_address", mask_ips(self.address), "copy", self.copy_address),
        ):
            self.label(parent, label).grid(row=0, column=0, sticky="w", padx=(0, 12))
            entry = ttk.Entry(parent)
            entry.insert(0, str(value))
            entry.state(["readonly"])
            entry.grid(row=0, column=1, sticky="ew", pady=4)
            self.button(parent, key, command).grid(row=0, column=2, sticky="ew", padx=(10, 0))
        self.create_pairing_panel(page)
        self.server_panes = ttk.Panedwindow(page, orient="horizontal")
        self.server_panes.pack(fill="both", expand=True, pady=(12, 0))
        for key, weight in (("current_tasks", 2), ("recent_requests", 3)):
            pane = ttk.Frame(self.server_panes)
            self.server_panes.add(pane, weight=weight)
            self.label(pane, key, "Strong.TLabel").pack(anchor="w", pady=(0, 6))
            if key == "current_tasks":
                self.create_task_cards(pane)
            else:
                self.request_log = self.log_widget(pane)
                self.request_log.configure(width=20)
                self.request_log.pack(fill="both", expand=True)
        self.change_mode()

    def copy_address(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.address)
        self.notice.configure(text=self.tr("copied"))

    def open_folder(self):
        try:
            if sys.platform == "win32":
                os.startfile(self.server.uploads_dir)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", self.server.uploads_dir])
        except OSError as error:
            messagebox.showerror(self.tr("open_folder"), str(error))

    def reload_whitelist(self):
        store = self.store

        def reload_all():
            self.server.whitelist.load_whitelist()
            if store:
                store.reload()

        self.background("whitelist", reload_all, self.whitelist_reloaded)
        self.device_selection()

    def whitelist_reloaded(self, _, error):
        self.device_selection()
        if error:
            messagebox.showerror(self.tr("reload_whitelist"), str(error))
            return
        self.whitelist_notice.configure(text=self.tr("reloaded"))
        if self.store and not self.busy:
            servers = self.store.servers()
            target = servers[-1] if servers else None
            if self.target != target:
                self.target = target
                self.transport = None
                self.invalidate()
        self.update_counts()
        self.refresh_devices()

    def approve_http(self, hwid, ip):
        prompt = self.tr("confirm_approve", hwid=mask_ips(hwid), ip=mask_ips(ip))
        if not messagebox.askyesno(self.tr("approve"), prompt, parent=self.root, default="no"):
            return
        self.background("whitelist", lambda: self.server.whitelist.approve(hwid), self.http_approved)
        self.device_selection()

    def http_approved(self, approved, error):
        self.device_selection()
        if error:
            messagebox.showerror(self.tr("approve"), str(error))
            return
        self.whitelist_notice.configure(text=self.tr("approved" if approved else "not_pending"))
        self.update_counts()

    def update_counts(self):
        self.background("counts", self.server.whitelist.snapshot, self.display_counts)

    def display_counts(self, data, error):
        if self.whitelist_error:
            self.whitelist_notice.configure(text="")
        self.whitelist_error = error
        if error:
            self.whitelist_notice.configure(text=mask_ips(str(error)))
            self.http_devices = {}
        else:
            pending, allowed = data
            self.http_devices = {
                "http:" + hwid: {"hwid": hwid, "ip": ip, "status": "pending"}
                for hwid, ip in pending.items()
            }
            for hwid in sorted(allowed):
                self.http_devices["http:" + hwid] = {"hwid": hwid, "ip": "—", "status": "trusted"}
        self.render_devices()

    def refresh_server(self):
        if self.closing:
            return
        self.server_controls()
        self.update_counts()
        self.refresh_devices()
        self.render_requests()
        self.root.after(1000, self.refresh_server)

    def create_task_cards(self, pane):
        canvas = tk.Canvas(pane, bg=BG, width=180, height=100, highlightthickness=0)
        scroll = ttk.Scrollbar(pane, command=canvas.yview)
        scroll.pack(side="right", fill="y")
        canvas.configure(yscrollcommand=scroll.set, yscrollincrement=20)
        canvas.pack(fill="both", expand=True)
        self.task_list = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, anchor="nw", window=self.task_list)
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(window, width=e.width))
        self.task_list.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        self.task_empty = ttk.Label(self.task_list, style="Muted.TLabel")
        self.task_cards = {}

    def render_tasks(self):
        tasks = self.current_server.tasks.snapshot() if self.current_server else {}
        state = (self.i18n.current_language, self.server_status.cget("text"), tasks)
        if state == self.last_tasks:
            return
        self.last_tasks = state
        for ip in self.task_cards.keys() - tasks.keys():
            self.task_cards.pop(ip).destroy()
        if not tasks:
            running = self.current_server and self.current_server.status == "server_running"
            self.task_empty.configure(text=self.tr("task_idle") if running else self.server_status.cget("text"))
            self.task_empty.pack(anchor="w", pady=10)
            return
        self.task_empty.pack_forget()
        for ip, group in tasks.items():
            if ip not in self.task_cards:
                self.task_cards[ip] = TaskCard(self.task_list)
                self.task_cards[ip].pack(fill="x", pady=(0, 8))
            self.task_cards[ip].render(ip, group, self.tr)

    def render_requests(self):
        recent = list(self.current_server.requests.copy()) if self.current_server else []
        if recent != self.last_requests:
            self.last_requests = recent
            self.request_log.configure(state="normal")
            self.request_log.delete("1.0", "end")
            self.request_log.insert("end", mask_ips("\n".join(reversed(recent))))
            self.request_log.configure(state="disabled")

    def create_options(self, page):
        self.label(page, "language_switch", "Strong.TLabel").pack(anchor="w", pady=(0, 12))
        self.languages = ttk.Frame(page)
        self.languages.pack(fill="x")
        for code, name in self.i18n.available_languages.items():
            ttk.Radiobutton(self.languages, text=name, variable=self.language, value=code,
                            command=self.switch_language).pack(side="left", padx=(0, 24))
        ttk.Separator(page).pack(fill="x", pady=12)
        self.label(page, "max_workers", "Strong.TLabel").pack(anchor="w")
        row = ttk.Frame(page)
        row.pack(fill="x", pady=12)
        self.workers_slider = tk.Scale(row, from_=1, to=32, variable=self.max_workers_var,
                                       orient="horizontal", showvalue=False, bg=BG, troughcolor="#dae5f3",
                                       highlightthickness=0, bd=0, activebackground=BLUE)
        self.workers_slider.pack(side="left", fill="x", expand=True)
        ttk.Label(row, textvariable=self.max_workers_var, width=4, anchor="e").pack(side="right")
        self.label(page, "concurrency_note", "Muted.TLabel").pack(anchor="w")
        self.label(page, "saved", "Muted.TLabel").pack(side="bottom", anchor="w")
        ttk.Separator(page).pack(fill="x", pady=12)
        self.create_device_whitelist(page)
        self.max_workers_var.trace_add("write", self.save_settings)

    def load_settings(self):
        try:
            data = json.loads(self.settings.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or data.get("language") not in self.i18n.available_languages
                    or type(data.get("workers")) is not int or not 1 <= data["workers"] <= 32):
                raise ValueError(str(self.settings))
            self.i18n.set_language(data["language"])
            self.max_workers_var.set(data["workers"])
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError) as error:
            messagebox.showwarning(self.tr("options_tab"), self.tr("operation_failed", detail=error))

    def save_settings(self, *_):
        data = {"language": self.language.get(), "workers": self.max_workers_var.get()}
        try:
            self.settings.parent.mkdir(parents=True, exist_ok=True)
            temp = self.settings.with_suffix(".tmp")
            temp.write_text(json.dumps(data), encoding="utf-8")
            temp.replace(self.settings)
        except OSError as error:
            messagebox.showerror(self.tr("options_tab"), str(error))

    def switch_language(self):
        self.i18n.set_language(self.language.get())
        self.translate()
        self.save_settings()

    def translate(self):
        for widget, key in self.labels:
            widget.configure(text=self.tr(key))
        for key in self.table["columns"]:
            self.table.heading(key, text=self.tr(key), anchor="e" if key == "size" else "w")
        key, values = self.status
        self.summary.configure(text=mask_ips(self.tr(key, **values)))
        self.notice.configure(text="")
        self.translate_pairing()
        if self.active_route:
            self.route_status.configure(text=self.tr("active_route", route=self.active_route))
        self.render_changes()
        self.controls()

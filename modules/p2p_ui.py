"""Tk connection and pairing controls shared by the client and server tabs."""

import ipaddress
import threading
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from .display import mask_ips
from .p2p_core import discover
from .p2p_pairing import PairingError, PairingStore, parse_invite, routes
from .p2p_transport import P2PClient, P2PServer


def route_label(route):
    host = mask_ips(route["host"])
    if ":" in route["host"]:
        host = f"[{host}]"
    return f'{host}:{route["port"]}'


class WhitelistPanel(ttk.Frame):
    def __init__(self, parent):
        super().__init__(parent)
        self.toggle_button = ttk.Button(self, command=self.toggle)
        self.toggle_button.pack(anchor="w")
        self.body = ttk.Frame(self)
        self.expanded = False
        self.summary = ""
        self.toggle()

    def update_summary(self, text):
        self.summary = text
        self.toggle_button.configure(text=("▾  " if self.expanded else "▸  ") + text)

    def toggle(self):
        self.expanded = not self.expanded
        if self.expanded:
            self.body.pack(fill="x")
        else:
            self.body.pack_forget()
        self.update_summary(self.summary)


def pairing_error(error):
    if isinstance(error, PairingError) and str(error) in (
        "invite_invalid", "invite_expired", "pair_denied", "cert_mismatch", "peer_unreachable", "pair_cancelled"
    ):
        return str(error)
    return "peer_unreachable" if isinstance(error, OSError) else "p2p_failed"


def run_background(events, name, task):
    try:
        result = task()
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, OverflowError) as error:
        events.put(("background", (name, None, error)))
    else:
        events.put(("background", (name, result, None)))


class P2PUI:
    def background(self, name, task, callback):
        """Run blocking work once per key; poll dispatches callbacks on the Tk thread."""
        if name not in self.jobs:
            self.jobs[name] = callback
            threading.Thread(target=run_background, args=(self.events, name, task), daemon=True).start()

    def init_pairing(self):
        self.store = None
        self.transport = None
        self.target = None
        self.background("identity", lambda: PairingStore(whitelist=self.server.whitelist), self.identity_ready)

    def identity_ready(self, store, error):
        if error:
            self.set_status("p2p_failed")
        else:
            self.store = store
            servers = store.servers()
            self.target = servers[-1] if servers else None
            self.refresh_devices()
        self.controls()
        self.server_controls()

    def create_connections(self, page):
        self.inputs = []
        form = ttk.Frame(page)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        self.discover_button = self.button(form, "discover", self.discover_lan)
        self.invite_input = tk.StringVar()
        entry = ttk.Entry(form, textvariable=self.invite_input, show="•", exportselection=False)
        self.pair_button = self.button(form, "preview_invite", self.preview_invite)
        self.label(form, "invite").grid(row=0, column=0, sticky="w", padx=(0, 10))
        entry.grid(row=0, column=1, sticky="ew", pady=2)
        self.pair_button.grid(row=0, column=2, padx=(10, 0))
        self.discover_button.grid(row=0, column=3, padx=(10, 0))
        self.label(form, "fallback_url").grid(row=1, column=0, sticky="w", padx=(0, 10))
        url = ttk.Entry(form, textvariable=self.server_url, exportselection=False)
        def update_url_mask(*_):
            value = self.server_url.get()
            url.configure(show="*" if "@" in value or mask_ips(value) != value else "")

        self.server_url.trace_add("write", update_url_mask)
        update_url_mask()
        url.grid(row=1, column=1, columnspan=3, sticky="ew", pady=2)
        self.route_status = ttk.Label(form, style="Muted.TLabel")
        self.route_status.grid(row=2, column=0, columnspan=4, sticky="w")
        self.route_status.grid_remove()
        self.inputs.extend((entry, url))

    def connection_controls(self):
        available = self.store is not None and not self.busy
        self.pair_button.state(["!disabled" if available else "disabled"])
        self.discover_button.state(["!disabled" if available and "discover" not in self.jobs else "disabled"])
        ready = self.target or self.server_url.get().strip()
        self.check_button.state(["!disabled" if ready and not self.busy and not self.invite_input.get().strip()
                                 else "disabled"])

    def discover_lan(self):
        self.background("discover", discover, self.show_hints)
        self.connection_controls()

    def show_hints(self, hints, error):
        self.connection_controls()
        if self.closing:
            return
        if error:
            text = self.tr("p2p_failed")
        elif hints:
            addresses = "\n".join(route_label({"host": host, "port": port}) for host, port in sorted(hints)[:12])
            text = self.tr("address_hints") + "\n\n" + addresses
        else:
            text = self.tr("no_hints")
        messagebox.showinfo(self.tr("discover"), text, parent=self.root)

    def preview_invite(self):
        try:
            target = parse_invite(self.invite_input.get())
        except (OSError, ValueError) as error:
            self.invite_input.set("")
            messagebox.showerror(self.tr("invite"), self.tr(pairing_error(error)), parent=self.root)
            return
        addresses = "\n".join(f'{self.tr(r["mode"])}  {route_label(r)}' for r in routes(target))
        prompt = self.tr("verify_server", addresses=addresses, fingerprint=target["fingerprint"])
        if messagebox.askyesno(self.tr("preview_invite"), prompt, parent=self.root, default="no"):
            self.connect_peer(target)

    def connect_peer(self, target):
        self.invite_input.set("")
        self.transport = None
        self.target = None
        self.invalidate()
        self.stop.clear()
        self.busy = True
        self.total = 0
        self.cancel_button.state(["!disabled"])
        self.controls()
        self.set_status("check_connection")
        store, stop, events = self.store, self.stop, self.events

        def connect():
            client = P2PClient(store, target)
            client.pair(stop, lambda: events.put(("pair_pending", None)))
            return client

        self.background("connect", connect, self.connected)

    def connected(self, result, error):
        self.busy = False
        if self.stop.is_set():
            self.set_status("pair_cancelled")
        elif isinstance(error, PairingError) and str(error) == "peer_unreachable" and self.server_url.get().strip():
            self.check()
            return
        elif error:
            self.set_status(pairing_error(error))
        else:
            self.transport = result
            self.target = result.target
            self.set_status("peer_connected", route=route_label(result.preferred))
        self.controls()

    def create_modes(self, page):
        self.current_server = None
        self.server_stopping = False
        self.server_error = None
        self.server_mode = tk.StringVar(value="auto")
        self.mode_inputs = []
        modes = ttk.Frame(page)
        modes.pack(fill="x", pady=(0, 6))
        for mode in ("auto", "lan", "http"):
            radio = ttk.Radiobutton(modes, variable=self.server_mode, value=mode, command=self.change_mode)
            self.text(radio, mode).pack(side="left", padx=(0, 16))
            self.mode_inputs.append(radio)

    def create_pairing_panel(self, page):
        self.pairing_panel = ttk.Frame(page)
        self.bind_port = tk.StringVar(value="9000")
        self.advertised_host = tk.StringVar()
        self.advertised_port = tk.StringVar()
        self.broadcast = tk.BooleanVar()
        form = ttk.Frame(self.pairing_panel)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        self.label(form, "port").grid(row=0, column=0, sticky="w")
        port = ttk.Entry(form, textvariable=self.bind_port, width=7)
        port.grid(row=0, column=1, sticky="w", padx=8)
        public = ttk.Entry(form, textvariable=self.advertised_host, show="*", exportselection=False)
        external = ttk.Entry(form, textvariable=self.advertised_port, width=7)
        self.public_widgets = (self.label(form, "optional_ipv4"), public, self.label(form, "port"), external)
        for column, widget in enumerate(self.public_widgets):
            widget.grid(row=1, column=column, sticky="ew", padx=(0, 8), pady=2)
        self.mode_inputs.extend((port, public, external))
        self.broadcast_box = self.text(ttk.Checkbutton(form, variable=self.broadcast), "broadcast")
        self.broadcast_box.grid(row=0, column=2, columnspan=2)
        self.mode_inputs.append(self.broadcast_box)
        self.invite_code = tk.StringVar()
        self.invite_revision = 0
        tools = ttk.Frame(self.pairing_panel)
        tools.pack(fill="x", pady=3)
        self.generate_button = self.button(tools, "generate_invite", self.generate_invite)
        self.generate_button.pack(side="left")
        self.countdown = ttk.Label(tools, style="Muted.TLabel")
        self.countdown.pack(side="left", padx=8)
        self.revoke_code = self.button(tools, "cancel_invite", self.cancel_invite)
        self.revoke_code.pack(side="right")
        self.copy_code = self.button(tools, "copy_invite", self.copy_invite)
        self.copy_code.pack(side="right", padx=8)
        ttk.Entry(tools, textvariable=self.invite_code, state="readonly", width=10, show="*", exportselection=False).pack(
            side="left", fill="x", expand=True)

    def create_device_whitelist(self, page):
        self.devices = {}
        self.http_devices = {}
        self.whitelist_error = None
        self.device_panel = WhitelistPanel(page)
        self.device_panel.pack(fill="x", pady=4)
        box = ttk.Frame(self.device_panel.body)
        box.pack(fill="x", pady=4)
        columns = ("protocol", "device_name", "source_ip", "fingerprint", "device_status")
        self.device_table = ttk.Treeview(box, columns=columns, show="headings", height=6, selectmode="browse")
        for key, width in zip(columns, (75, 130, 160, 240, 100)):
            self.device_table.column(key, width=width)
        scroll = ttk.Scrollbar(box, command=self.device_table.yview)
        scroll.pack(side="right", fill="y")
        self.device_table.configure(yscrollcommand=scroll.set)
        self.device_table.pack(fill="x")
        self.device_table.bind("<<TreeviewSelect>>", self.device_selection)
        actions = ttk.Frame(self.device_panel.body)
        actions.pack(fill="x")
        self.device_buttons = {}
        for action in ("approve", "reject", "rename", "revoke"):
            button = self.button(actions, "device_" + action, lambda a=action: self.device_action(a))
            button.pack(side="left", padx=(0, 8))
            self.device_buttons[action] = button
        self.reload_button = self.button(actions, "reload_whitelist", self.reload_whitelist)
        self.reload_button.pack(side="right")
        self.whitelist_notice = ttk.Label(self.device_panel.body, style="Muted.TLabel")
        self.whitelist_notice.pack(anchor="w", pady=4)

    def change_mode(self):
        self.server_error = None
        mode = self.server_mode.get()
        self.current_server = self.server if mode == "http" else None
        self.http_panel.pack_forget()
        self.pairing_panel.pack_forget()
        if mode == "http":
            self.http_panel.pack(fill="x", before=self.server_panes)
            self.update_counts()
        else:
            self.pairing_panel.pack(fill="x", before=self.server_panes)
            for widget in self.public_widgets:
                if mode == "auto":
                    widget.grid()
                else:
                    widget.grid_remove()
        self.server_controls()
        self.render_requests()

    def server_active(self):
        return any(key in self.jobs for key in ("server", "stop_server", "prepare_server"))

    def server_controls(self):
        active = self.server_active()
        http = self.server_mode.get() == "http"
        for widget in self.mode_inputs:
            widget.state(["disabled" if active else "!disabled"])
        status = self.current_server.status if self.current_server else "server_stopped"
        if active and self.server_stopping:
            status = "server_stopping"
        elif active and status == "server_stopped":
            status = "server_starting"
        running = active and status == "server_running"
        self.start_button.configure(text=self.tr("stop_server" if active else "start_server"))
        enabled = running if active else http or self.store is not None
        self.start_button.state(["!disabled" if enabled else "disabled"])
        text = self.tr(self.server_error or status)
        if self.current_server and self.current_server.error:
            text = self.tr("server_failed", detail=self.tr(self.current_server.error))
        self.server_status.configure(text=mask_ips(text))
        self.generate_button.state(["!disabled" if running and not http and "invite" not in self.jobs else "disabled"])
        if not running:
            self.display_invite(0)

    def start_server(self):
        if self.server_active():
            self.shutdown_server()
            return
        self.server_error = None
        self.server_stopping = False
        mode = self.server_mode.get()
        if mode == "http":
            self.server_ready(self.server, None)
            return
        public = self.advertised_host.get().strip() if mode == "auto" else ""
        try:
            port = int(self.bind_port.get())
            external = int(self.advertised_port.get().strip() or port) if public else port
            if public:
                address = ipaddress.IPv4Address(public)
                if address.is_multicast or address.is_unspecified:
                    raise ValueError
            if not (1 <= port <= 65535 and 1 <= external <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showerror(self.tr("start_server"), self.tr("invalid_endpoint"), parent=self.root)
            return
        args = (self.store, self.server.uploads_dir, mode, "", port, public, external, self.broadcast.get())
        self.current_server = None
        self.background("prepare_server", lambda: P2PServer(*args), self.server_ready)
        self.server_controls()

    def server_ready(self, server, error):
        if error:
            self.server_error = "invalid_endpoint"
        elif not self.closing:
            self.current_server = server
            self.background("server", server.start, self.server_finished)
        self.server_controls()

    def server_finished(self, _, error):
        if error:
            self.server_error = "p2p_failed"
        self.server_controls()

    def shutdown_server(self):
        if ("server" in self.jobs and self.current_server.status == "server_running"
                and not self.server_stopping):
            self.server_stopping = True
            self.background("stop_server", self.current_server.stop, self.server_finished)
            self.server_controls()

    def generate_invite(self):
        self.display_invite(0)
        self.background("invite", self.current_server.create_invite, self.invite_ready)
        self.server_controls()

    def cancel_invite(self):
        self.display_invite(0)
        self.background("invite", self.store.cancel_invite, self.invite_ready)
        self.server_controls()

    def invite_ready(self, code, error):
        self.invite_revision += 1
        if error:
            messagebox.showerror(self.tr("invite"), self.tr(pairing_error(error)), parent=self.root)
        if code and self.server_active():
            self.invite_code.set(code)
        self.server_controls()
        self.refresh_devices()

    def display_invite(self, remaining):
        if not remaining:
            self.invite_code.set("")
        visible = bool(self.invite_code.get())
        self.countdown.configure(text=f"{remaining // 60:02}:{remaining % 60:02}" if visible else "")
        for button in (self.copy_code, self.revoke_code):
            button.state(["!disabled" if visible else "disabled"])

    def copy_invite(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.invite_code.get())

    def refresh_devices(self):
        if self.store:
            store = self.store
            revision = self.invite_revision
            self.background("devices", lambda: (store.devices(), store.invite_remaining(), revision),
                            self.devices_ready)

    def devices_ready(self, data, error):
        if error:
            self.display_invite(0)
            return
        rows, remaining, revision = data
        self.devices = {d["fingerprint"]: d for d in rows}
        self.render_devices()
        if revision != self.invite_revision:
            self.refresh_devices()
        elif "invite" not in self.jobs:
            self.display_invite(remaining if self.server_active() else 0)

    def render_devices(self):
        table = self.device_table
        rows = {**self.devices, **self.http_devices}
        pending = sum(d["status"] == "pending" for d in rows.values())
        self.device_panel.update_summary(self.tr("whitelist_summary", pending=pending, trusted=len(rows) - pending))
        for key in table.get_children():
            if key not in rows:
                table.delete(key)
        for index, key in enumerate(sorted(rows, key=lambda k: rows[k]["status"] != "pending")):
            device = rows[key]
            if not table.exists(key):
                table.insert("", index, iid=key)
            elif table.index(key) != index:
                table.move(key, "", index)
            table.item(key, values=("HTTP" if "hwid" in device else "P2P", mask_ips(device.get("name", "—")),
                                    mask_ips(device["ip"]), mask_ips(device.get("hwid", key)),
                                    self.tr("device_" + device["status"])))
        self.device_selection()

    def device_selection(self, event=None):
        selected = self.device_table.selection()
        key = selected[0] if selected else None
        device = self.devices.get(key) or self.http_devices.get(key)
        busy = "whitelist" in self.jobs
        self.reload_button.state(["disabled" if busy else "!disabled"])
        for action, button in self.device_buttons.items():
            status = "pending" if action in ("approve", "reject") else "trusted"
            available = action == "approve" and not busy if key in self.http_devices else "device" not in self.jobs
            enabled = device and device["status"] == status and available
            button.state(["!disabled" if enabled else "disabled"])

    def device_action(self, action):
        fp, = self.device_table.selection()
        if fp in self.http_devices:
            device = self.http_devices[fp]
            if action == "approve" and device["status"] == "pending":
                self.approve_http(device["hwid"], device["ip"])
            return
        device = self.devices[fp]
        title = self.tr("device_" + action)
        description = self.tr("verify_device", name=mask_ips(device["name"]), ip=mask_ips(device["ip"]), fingerprint=fp)
        args = (fp,)
        if action == "rename":
            name = simpledialog.askstring(title, description, initialvalue=mask_ips(device["name"]), parent=self.root)
            if not name:
                return
            args = (fp, name)
        elif not messagebox.askyesno(title, title + "?\n\n" + description, parent=self.root, default="no"):
            return
        operation = getattr(self.store, action)
        self.background("device", lambda: operation(*args), self.device_updated)
        self.device_selection()

    def device_updated(self, _, error):
        if error:
            messagebox.showerror(self.tr("server_tab"), self.tr(pairing_error(error)), parent=self.root)
        self.refresh_devices()

    def translate_pairing(self):
        for key in self.device_table["columns"]:
            title = self.tr(key) + " / HWID" if key == "fingerprint" else self.tr(key)
            self.device_table.heading(key, text=title, anchor="w")
        self.render_devices()
        self.server_controls()
        self.update_counts()

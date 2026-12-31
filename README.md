# SmallCloud
[[繁體中文]](README.zh-tw.md) [[简体中文]](README.zh-cn.md) [[英文]](README.md)  

SmallCloud is a file synchronization system built with a Flask server and a Tkinter client. It supports:

- P2P/HTTP connections between client and server
- HWID-based allowlisting
- File synchronization via the `uploads/` directory
- Automatic generation of `whitelist.txt` and `uploads/` on first launch
- Traditional Chinese, Simplified Chinese, and English UI

## Project Structure

- `_v1.0-Deprecated/`: v1.0 release (deprecated)
- `main.py`: Application entry point
- `modules/`: Core application modules
- `lang/`: Localization files
- `requirements.txt`: Python dependencies

## Installation & Launch

```bash
pip install -r requirements.txt
python main.py
```

> The server is stopped by default. Switching tabs does not start or stop the service—stop the active service before changing connection modes.

## Interface & Settings

- **Client tab**: Enter an invite code or HTTP fallback URL, choose a sync folder, preview changes, and run synchronization.
- **Server tab**: Choose a connection mode (Auto / LAN / HTTP), manage pairing invites, and monitor live status. Active requests are grouped into task cards by source IP (showing worker thread count, transfer progress, and speed), with the latest 100 log entries on the right.
- **Options tab**: Switch UI language (Traditional Chinese / Simplified Chinese / English), configure the max download threads (1–32), and manage the P2P and HTTP allowlists. Pending requests appear at the top; approvals apply only to the selected certificate or HWID.

Language and thread settings are automatically saved to `~/.smallcloud/settings.json`.

## Connection Modes

### Direct P2P (Default)

Uses numeric IP addresses with TLS 1.3 mutual certificate pinning—no external DNS, signaling, STUN, TURN, or relay services.

1. **Start the server**: Place files to sync in `uploads/`, confirm the TCP port, and start. Auto mode detects and binds available IPv4/IPv6 addresses; if using IPv4 port forwarding, you can also specify a public IPv4 address and external port. LAN-only mode is also available.
2. **Generate an invite code**: Copy and share it over a trusted channel. The invite contains the addresses, public certificate, and a one-time secret, and expires after 10 minutes. Regenerating, revoking, or stopping the server invalidates any unused code.
3. **Pair and approve**: Paste the invite on the client, confirm the preview, and send the pairing request. The administrator must approve the matching P2P entry under Options. Unapproved devices cannot read the manifest or download files.
4. **Connect and revoke**: The client reuses the most recently paired server; use a new invite code to switch servers. Revoking a device in the allowlist immediately disconnects it.

**Routing & Security Behavior**
- Auto mode packs all available addresses into a single invite. The client tries them in order—LAN → IPv6 → public IPv4—and prefers the route that succeeds.
- Certificate mismatches or authorization failures abort immediately without trying other addresses or falling back to HTTP.
- LAN broadcast announces only the service port and never grants device access.
- Direct connections are not guaranteed if both peers are behind CGNAT with no reachable address. Firewalls and IPv4 port forwarding must be configured manually.

### HTTP Compatibility Mode

1. Select **HTTP** on the Server tab and start (listens on `http://127.0.0.1:5000` by default with 32 worker threads and a fresh random token generated on every startup).
2. Place files to sync in `uploads/`.
3. Unauthorized requests are denied and recorded in `whitelist.txt`. Review the HWID in the allowlist under Options, select it, and click **Allow Device** to authorize it immediately.

> HTTP mode transfers data in plaintext without encryption. Use it only on trusted local networks or behind a secure tunnel such as Cloudflare Tunnel.

## Client Sync Workflow

1. **Source selection**: Connects to the most recently paired P2P server first. The HTTP fallback URL is used only when unpaired or when all P2P routes are unreachable (leave blank to disable).
2. **Choose directory**: Select the local target folder for synchronization.
3. **Preview changes**: Click **Check Updates** to verify the sync source and inspect file differences. No local files are modified during this step, and all subsequent downloads and retries stay bound to the previewed source.
4. **Apply sync**: Click **Start Sync**. Downloaded files replace existing ones only after passing size and SHA-256 verification.
   - **Remove extra files**: Local-only files are kept by default; they are deleted only after all downloads succeed if cleanup is checked and confirmed.
   - **Cancel & retry**: Stopping keeps already-completed files. If any transfers fail, inspect the log and retry the failed items.

## Allowlist & Key Management

- **`whitelist.txt`** (next to `main.py` or the packaged executable):
  - Plain HWID lines: authorized HTTP devices
  - `# HTTP-PENDING`: pending HTTP requests
  - `# P2P`: authorized P2P devices and paired server records
  - Do not remove these prefixes, and never share this file or place it inside the sync folder. Unapproved P2P requests are valid only while connected.
- **`~/.smallcloud/p2p/identity.pem`**: Local P2P private identity key—keep it private and never share it.
- **Automatic migration**: On first launch of the new version, legacy `whitelist_pending.txt` and `~/.smallcloud/p2p/peers.json` files are automatically imported, then renamed with a `.migrated` suffix as backups and no longer read.

## Privacy

The UI preserves loopback, private LAN, and link-local addresses while automatically masking public IPs, URL credentials, and pairing codes. Copy actions still output the real connection details.

## Tech Stack

- **GUI / Client**: `tkinter` (Python standard library), `requests`
- **HTTP Server**: `Flask`, `waitress`
- **P2P / System**: `cryptography`, `psutil`

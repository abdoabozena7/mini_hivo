"""Launch Studio against one authenticated local Mini Hivo service.

Web mode uses the checkout's installed Vite dependencies and opens the browser
with a single-use ticket. Relaunch Studio to authenticate a fresh page load.
Desktop mode uses a release binary or the locally installed Tauri CLI. Headless
checks need neither and report readiness without printing the service token.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
STUDIO = ROOT / "apps" / "studio"
TAURI = STUDIO / "src-tauri"
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from hivo.desktop.process_supervisor import (  # noqa: E402
    ManagedServiceProcess, poll_managed_process, spawn_managed_process, terminate_process_tree,
)

_BOOTSTRAP_TICKET_ENV = "HIVO_STUDIO_BOOTSTRAP_TICKET"

_VITE_LAUNCH = r"""
import { createServer } from 'vite';

const { port, ticket } = JSON.parse(process.env.HIVO_STUDIO_BROWSER_LAUNCH);
delete process.env.HIVO_STUDIO_BROWSER_LAUNCH;
const endpoint = `http://127.0.0.1:${port}/api/bootstrap-exchange`;
const entry = '<script type="module" src="/src/main.tsx"></script>';
const bootstrap = `<script type="module">
async function startStudio() {
  const url = new URL(location.href);
  const fragment = new URLSearchParams(url.hash.slice(1));
  const ticket = fragment.get('hivo_bootstrap');
  if (fragment.has('hivo_bootstrap')) {
    url.hash = '';
    history.replaceState(history.state, '', url);
  }
  if (!window.__HIVO_BOOTSTRAP__) {
    if (!ticket) throw new Error('Missing Studio launch ticket');
    const response = await fetch(${JSON.stringify(endpoint)}, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ticket }), cache: 'no-store', credentials: 'omit',
      referrerPolicy: 'no-referrer', redirect: 'error',
    });
    if (!response.ok) throw new Error('Studio bootstrap rejected');
    window.__HIVO_BOOTSTRAP__ = await response.json();
  }
  await import('/src/main.tsx');
}
startStudio().catch(() => {
  document.getElementById('root').textContent = 'Could not start Studio. Relaunch Studio from the terminal.';
});
</script>`;
const server = await createServer({
  server: {
    host: '127.0.0.1', port: port === 1420 ? 1421 : 1420, strictPort: true, cors: false,
    open: '/#hivo_bootstrap=' + encodeURIComponent(ticket),
    headers: { 'X-Frame-Options': 'DENY', 'Referrer-Policy': 'no-referrer' },
  },
  plugins: [{
    name: 'studio-launch-bootstrap',
    transformIndexHtml: {
      order: 'pre',
      handler: (html) => html.replace(entry, bootstrap),
    },
  }],
});
await server.listen();
server.printUrls();
"""


def _default_app_data_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "MiniHivoDesktop"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "MiniHivo"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "mini-hivo"


def _port(value: str) -> int:
    port = int(value)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 0 and 65535")
    return port


def _web_command() -> list[str]:
    node = shutil.which("node")
    if node is None or not (STUDIO / "node_modules" / "vite").is_dir():
        raise RuntimeError("Web launch requires Node.js and installed Studio dependencies (npm ci in apps/studio)")
    return [node, "--input-type=module", "--eval", _VITE_LAUNCH]


def _desktop_command() -> list[str]:
    binary = "mini-hivo-desktop.exe" if os.name == "nt" else "mini-hivo-desktop"
    target = os.environ.get("CARGO_TARGET_DIR")
    release = (STUDIO / target if target else TAURI / "target") / "release" / binary
    if release.is_file():
        return [str(release)]
    cli = STUDIO / "node_modules" / "@tauri-apps" / "cli" / "tauri.js"
    if (node := shutil.which("node")) is not None and cli.is_file():
        return [node, str(cli), "dev"]
    if (cargo := shutil.which("cargo")) is not None and shutil.which("cargo-tauri"):
        return [cargo, "tauri", "dev"]
    raise RuntimeError("Desktop launch requires a Tauri release binary or a locally installed Tauri CLI")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--web", action="store_true", help="Serve Studio with Vite (default)")
    mode.add_argument("--desktop", action="store_true", help="Launch the native Tauri app")
    parser.add_argument("--headless-check", action="store_true", help="Check service readiness and exit")
    parser.add_argument("--port", type=_port, default=0, help="Service port; 0 selects a free port (default)")
    parser.add_argument("--app-data-dir", type=Path, default=_default_app_data_dir())
    args = parser.parse_args(argv)

    received_signal = None

    def request_exit(signum, _frame):
        nonlocal received_signal
        if received_signal is None:
            received_signal = signum

    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)
    try:
        with ExitStack() as stack:
            for signum in signals:
                previous = signal.signal(signum, request_exit)
                stack.callback(signal.signal, signum, previous)
            if not args.headless_check:
                command = _desktop_command() if args.desktop else _web_command()
            service = ManagedServiceProcess(app_data_dir=args.app_data_dir, port=args.port, cwd=ROOT)
            stack.callback(service.stop)
            ticket = secrets.token_urlsafe(32) if not (args.desktop or args.headless_check) else None
            previous_ticket = os.environ.pop(_BOOTSTRAP_TICKET_ENV, None)
            try:
                if ticket is not None:
                    os.environ[_BOOTSTRAP_TICKET_ENV] = ticket
                service.start(cancelled=lambda: received_signal is not None)
            finally:
                os.environ.pop(_BOOTSTRAP_TICKET_ENV, None)
                if previous_ticket is not None:
                    os.environ[_BOOTSTRAP_TICKET_ENV] = previous_ticket
            if received_signal is not None:
                return 128 + received_signal
            handshake = service.handshake
            assert handshake is not None
            if args.headless_check:
                print(json.dumps({
                    "ready": True, "base_url": service.base_url, "port": handshake.port,
                    "pid": handshake.pid, "protocol_version": handshake.protocol_version,
                }), flush=True)
                return 0

            env = os.environ.copy()
            env.pop(_BOOTSTRAP_TICKET_ENV, None)
            if args.desktop:
                env["HIVO_STUDIO_HANDSHAKE_FILE"] = str(service.handshake_path)
            else:
                env["HIVO_STUDIO_BROWSER_LAUNCH"] = json.dumps({"port": handshake.port, "ticket": ticket})
            ui, job = spawn_managed_process(command, cwd=STUDIO, env=env)
            stack.callback(terminate_process_tree, ui, job=job)
            while received_signal is None:
                if (code := poll_managed_process(ui, job)) is not None:
                    return code if code >= 0 else 128 - code
                if not service.is_alive():
                    raise RuntimeError("Desktop service exited while Studio was running")
                time.sleep(0.1)
            return 128 + received_signal
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        if received_signal is None:
            print(f"Studio launch failed: {error}", file=sys.stderr)
            return 1
        return 128 + received_signal


if __name__ == "__main__":
    raise SystemExit(main())

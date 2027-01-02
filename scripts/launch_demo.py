"""Windows demo launcher. Run from launch_demo.bat in the project root."""
import argparse
import hashlib
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def prepare_backend(root, run=subprocess.run):
    env = root / ".jiuwen-venv"
    python = str(env / "Scripts/python.exe")
    marker = env / "demo-requirements.sha256"
    requirements = root / "requirements-openjiuwen.txt"
    digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
    if not marker.exists() or marker.read_text() != digest:
        marker.unlink(missing_ok=True)
        run([python, "-m", "pip", "install", "-r", str(requirements)], cwd=root, check=True)
        run([python, "-m", "pip", "check"], cwd=root, check=True)
        marker.write_text(digest)


def frontend_digest(front):
    digest = hashlib.sha256()
    paths = [front / name for name in ("package.json", "package-lock.json", "index.html", "vite.config.js")]
    for folder in ("src", "public"):
        paths.extend(sorted(p for p in (front / folder).rglob("*") if p.is_file()))
    for name in ("predict_requests.json", "thermal_routes.json"):
        sample = front.parent / "data" / "synthetic" / name
        if sample.is_file():
            paths.append(sample)
    for path in paths:
        digest.update(path.relative_to(front.parent).as_posix().encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def has_assets(dist):
    index = dist / "index.html"
    if not index.is_file():
        return False
    assets = re.findall(r'''(?:src|href)=["']/([a-zA-Z0-9_./-]+)["']''', index.read_text(encoding="utf-8"))
    return any(a.endswith(".js") for a in assets) and all((dist / a).is_file() for a in assets)


def prepare_frontend(front, run=subprocess.run, npm=None):
    dist = front / "dist"
    marker = dist / ".demo-build"
    digest = frontend_digest(front)
    if marker.exists() and marker.read_text() == digest and has_assets(dist):
        return
    npm = npm or shutil.which("npm.cmd")
    if not npm:
        raise RuntimeError("Install Node.js 20.19+ with npm and reopen the terminal.")
    marker.unlink(missing_ok=True)
    run([npm, "ci", "--no-audit", "--no-fund"], cwd=front, check=True)
    run([npm, "run", "build"], cwd=front, check=True)
    if not has_assets(dist):
        raise RuntimeError("Vite did not produce the expected frontend-vue/dist assets.")
    marker.write_text(digest)


def open_when_ready(server, url):
    for _ in range(600):
        if server.started:
            webbrowser.open(url)
            return
        time.sleep(0.1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--backend-only", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--thermal-live", action="store_true",
                        help="Online thermal review console with a new temporary database")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    if not (3, 11) <= sys.version_info[:2] <= (3, 13):
        raise RuntimeError("Use Python 3.11, 3.12 or 3.13 for .jiuwen-venv.")
    if args.prepare:
        prepare_backend(ROOT)
        if not args.backend_only:
            prepare_frontend(ROOT / "frontend-vue")
        return

    sys.path.insert(0, str(ROOT))
    from core import agent_openjiuwen
    from core.llm import LLMConfig
    from demo_api import app, create_app, resolve_agent_engine

    if not agent_openjiuwen.available():
        raise RuntimeError("openJiuwen import failed. Check .jiuwen-venv and requirements-openjiuwen.txt.")
    print("openJiuwen import OK. Engine:", resolve_agent_engine(None))
    if args.backend_only:
        return
    config = LLMConfig.from_env()
    print("LLM configured. Connectivity untested." if config.enabled else "LLM disabled. Local scoring only.")
    if args.thermal_live and not config.enabled:
        raise RuntimeError("Online review requires a model. Configure llm.env.bat first.")
    if args.check:
        print("CHECK OK. No server started or model request sent.")
        return

    if args.thermal_live:
        print("Temporary session. Use synthetic orders only. Saving orders may incur model fees.")
        with TemporaryDirectory(prefix="powerops-thermal-", ignore_cleanup_errors=True) as tmp:
            isolated = create_app(Path(tmp) / "thermal.sqlite3", llm_config=config, agent_engine="openjiuwen")
            serve(isolated, args, "?thermal=live")
    else:
        serve(app, args)


def serve(app, args, query=""):
    import uvicorn

    url = f"http://127.0.0.1:{args.port}/{query}"
    print("Open", url, "after startup. Press Ctrl+C to stop.")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port))
    if not args.no_browser:
        threading.Thread(target=open_when_ready, args=(server, url), daemon=True).start()
    server.run()
    if not server.started:
        raise RuntimeError("Server did not start. Check the log and try --port 8001.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))

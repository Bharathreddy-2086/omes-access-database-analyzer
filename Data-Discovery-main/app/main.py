"""Single entry point for the OMES portable executable."""
import os
import sys
import threading
import webbrowser
from pathlib import Path


def _exe_dir() -> Path:
    """Folder that contains omes.exe (or the script during dev)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def _bundle_dir() -> Path:
    """PyInstaller extraction temp dir (data files live here when frozen)."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent.parent


def _setup_env(exe_dir: Path, bundle_dir: Path, estate_root: Path | None, port: int) -> None:
    # JARs and Java runtime sit NEXT TO the exe (not inside the bundle)
    java_bin  = exe_dir / "runtime" / "java" / "bin"
    java_dir  = exe_dir / "app" / "java"

    # Config/schema/sample_estate are embedded inside the bundle
    app_dir       = bundle_dir / "app"
    frontend_dist = app_dir / "frontend" / "dist"
    sample_estate = app_dir / "sample_estate"

    root     = estate_root or sample_estate
    root_str = str(root)

    if "OMES_ALLOWED_ESTATE_ROOTS" not in os.environ:
        os.environ["OMES_ALLOWED_ESTATE_ROOTS"] = root_str
    os.environ.pop("OMES_AUTO_DISCOVER_ROOTS", None)
    os.environ["OMES_FRONTEND_DIST"]        = str(frontend_dist)
    data_dir = Path(os.environ.get("OMES_DATA_DIR", exe_dir / "app" / "output")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["OMES_DATA_DIR"]             = str(data_dir)
    os.environ["OMES_PORT"]                 = str(port)
    # Tell the Java subprocess where the JARs are
    os.environ["OMES_JAVA_DIR"]             = str(java_dir)

    current_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{java_bin}{os.pathsep}{current_path}"

    app_str = str(app_dir)
    if app_str not in sys.path:
        sys.path.insert(0, app_str)
    cli_str = str(app_dir / "cli")
    if cli_str not in sys.path:
        sys.path.insert(0, cli_str)


def _open_browser(port: int) -> None:
    import time
    time.sleep(2)
    webbrowser.open(f"http://127.0.0.1:{port}/")


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="OMES Access Estate Review")
    parser.add_argument("--estate-root", default=None)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    if os.environ.get("OMES_ENV", "development").lower() != "production":
        if args.host not in {"localhost", "127.0.0.1", "::1"}:
            raise SystemExit("Development mode only listens on localhost; configure production auth before exposing it")

    exe_dir    = _exe_dir()
    bundle_dir = _bundle_dir()
    estate_root = Path(args.estate_root).resolve() if args.estate_root else None
    _setup_env(exe_dir, bundle_dir, estate_root, args.port)

    print("OMES Access Estate Review")
    print(f"Open http://{args.host}:{args.port}/")
    print("Press Ctrl+C to stop.\n")

    if not args.no_browser:
        threading.Thread(target=_open_browser, args=(args.port,), daemon=True).start()

    import uvicorn
    uvicorn.run(
        "review.api:app",
        app_dir=str(bundle_dir / "app"),
        host=args.host,
        port=args.port,
    )


if __name__ == "__main__":
    main()

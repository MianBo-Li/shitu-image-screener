"""Local-only image review application. Run with Python 3.10+ and Pillow."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import mimetypes
import os
from pathlib import Path
import secrets
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from PIL import Image, ImageOps, UnidentifiedImageError

from store import Store


PROGRAM_DIR = Path(__file__).resolve().parent
# In a frozen distribution __file__ points into _internal, whereas all user
# records must live beside the executable and survive application upgrades.
WORKSPACE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else PROGRAM_DIR.parent
LOG = logging.getLogger("image_screener")


class Application:
    def __init__(self, data_dir: Path, archive_dir: Path):
        self.data_dir = data_dir.resolve()
        self.archive_dir = archive_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = self.data_dir / "thumbnails"
        self.cache_dir.mkdir(exist_ok=True)
        self.store = Store(self.data_dir, self.archive_dir)
        self.store.recover_pending()
        self.token = secrets.token_urlsafe(32)
        self.jobs: dict[str, dict] = {}
        self.jobs_lock = threading.RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="file-work")
        self.thumb_slots = threading.BoundedSemaphore(4)
        self.thumb_locks = [threading.Lock() for _ in range(64)]
        self.config_lock = threading.Lock()
        try:
            self.config = json.loads((self.data_dir / "settings.json").read_text("utf-8"))
            if not isinstance(self.config, dict):
                self.config = {}
        except (OSError, ValueError):
            self.config = {}

    def remember_dataset(self, dataset_id: int):
        with self.config_lock:
            self.config["active_dataset_id"] = dataset_id
            temporary = self.data_dir / "settings.json.tmp"
            temporary.write_text(json.dumps(self.config, ensure_ascii=False), "utf-8")
            os.replace(temporary, self.data_dir / "settings.json")

    def default_root(self):
        datasets = self.store.datasets()
        active = self.config.get("active_dataset_id")
        for dataset in datasets:
            if dataset["id"] == active:
                return dataset["root"]
        folders = sorted(p for p in WORKSPACE.iterdir() if p.is_dir()
                         and not p.name.startswith(".")
                         and p.name not in {"image_screener", "screener_data", "screened_out", "needs_review", "_internal", "licenses", "releases", "test_results"})
        for folder in folders:
            if "人行道" in folder.name:
                return str(folder)
        return str(folders[0] if folders else WORKSPACE)

    def busy(self):
        with self.jobs_lock:
            return next((j for j in self.jobs.values() if j["state"] == "running"), None)

    def ensure_classification_allowed(self):
        current = self.busy()
        if current and current["kind"] != "scan":
            raise ValueError("文件整理正在进行，请完成后再修改分类。")

    def start_job(self, kind: str, action, **metadata):
        with self.jobs_lock:
            if self.busy():
                raise ValueError("已有扫描或文件整理任务正在执行，请等待完成。")
            job_id = uuid.uuid4().hex
            job = dict(id=job_id, state="running", kind=kind, result=None,
                       message={"scan": "正在扫描目录，已发现的图片可以先开始筛选。",
                                "archive": "正在归档排除和待确认图片…", "restore": "正在恢复图片…"}[kind],
                       started_at=time.time(), **metadata)
            self.jobs[job_id] = job

        def run():
            try:
                result = action()
                with self.jobs_lock:
                    job.update(state="done", result=result, message="操作完成", finished_at=time.time())
            except Exception as exc:
                LOG.exception("Background %s failed", kind)
                with self.jobs_lock:
                    job.update(state="error", message=str(exc), finished_at=time.time())

        self.executor.submit(run)
        return {"job_id": job_id}

    def job(self, job_id: str):
        with self.jobs_lock:
            if job_id not in self.jobs:
                raise FileNotFoundError("任务不存在，请重新加载页面。")
            result = dict(self.jobs[job_id])
        if result["kind"] == "scan" and not result.get("dataset_id"):
            for dataset in self.store.datasets():
                if os.path.normcase(dataset["root"]) == os.path.normcase(result["root"]):
                    result["dataset_id"] = dataset["id"]
                    break
        if result.get("dataset_id") and result["kind"] == "scan":
            result["progress"] = self.store.stats(result["dataset_id"])
        return result

    def image_path(self, image_id: int):
        record = self.store.get_image(image_id)
        path = Path(record["current_path"])
        resolved = path.resolve()
        dataset = self.store.dataset(record["dataset_id"])
        root = Path(dataset["root"]).resolve()
        allowed = [root] if record["location"] != "archived" else [Path(record["archive_root"])] if record["archive_root"] else []
        if not any(resolved.is_relative_to(base.resolve()) for base in allowed) or path.is_symlink():
            raise ValueError("图片路径超出已登记目录。")
        if not resolved.is_file():
            self.store.set_image_error(image_id, "原始文件不存在")
            raise FileNotFoundError("图片文件不存在，请重新扫描目录。")
        return record, resolved

    def thumbnail(self, image_id: int):
        record, path = self.image_path(image_id)
        read_error = str(record.get("error") or "").startswith(("图片无法解码：", "原始文件不存在"))
        info = path.stat()
        cache_key = hashlib.sha256(f"{path}|{info.st_size}|{info.st_mtime_ns}|640-v1".encode()).hexdigest()
        target = self.cache_dir / f"{cache_key}.jpg"
        if target.is_file():
            if read_error:
                self.store.set_image_error(image_id, None)
            return target
        lock = self.thumb_locks[int(cache_key[:6], 16) % len(self.thumb_locks)]
        with lock, self.thumb_slots:
            if target.is_file():
                if read_error:
                    self.store.set_image_error(image_id, None)
                return target
            try:
                with Image.open(path) as image:
                    image = ImageOps.exif_transpose(image)
                    image.thumbnail((640, 640), Image.Resampling.LANCZOS)
                    if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                        rgba = image.convert("RGBA")
                        rgb = Image.new("RGB", rgba.size, "white")
                        rgb.paste(rgba, mask=rgba.getchannel("A"))
                        image = rgb
                    else:
                        image = image.convert("RGB")
                    temporary = target.with_suffix(".tmp")
                    image.save(temporary, format="JPEG", quality=85)
                    os.replace(temporary, target)
                if read_error:
                    self.store.set_image_error(image_id, None)
            except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
                self.store.set_image_error(image_id, "图片无法解码：" + str(exc)[:180])
                raise ValueError("图片无法解码，请检查原文件。") from exc
        return target


def public(value):
    """Do not expose arbitrary internal path properties on ordinary image responses."""
    if isinstance(value, list):
        return [public(v) for v in value]
    if isinstance(value, dict):
        return {k: public(v) for k, v in value.items() if k != "current_path"}
    return value


class Handler(BaseHTTPRequestHandler):
    server_version = "ImageScreener/1.0"

    @property
    def app(self):
        return self.server.app

    def log_message(self, fmt, *args):
        if str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            LOG.warning(fmt, *args)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        super().end_headers()

    def json_response(self, value, status=200):
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def file_response(self, path: Path, mime=None, cache=False):
        with path.open("rb") as stream:
            self.send_response(200)
            self.send_header("Content-Type", mime or mimetypes.guess_type(path.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
            self.send_header("Cache-Control", "private, max-age=86400" if cache else "no-cache")
            self.end_headers()
            while chunk := stream.read(256 * 1024):
                self.wfile.write(chunk)

    def check_request(self, write=False):
        expected = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        if self.headers.get("Host", "") not in expected:
            raise PermissionError("仅接受本机地址访问。")
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{host}" for host in expected}:
            raise PermissionError("请求来源不允许。")
        if write and not secrets.compare_digest(self.headers.get("X-Session-Token", ""), self.app.token):
            raise PermissionError("页面会话已失效，请刷新页面后重试。")

    def do_GET(self):
        self.handle_call(False)

    def do_POST(self):
        self.handle_call(True)

    def handle_call(self, write):
        try:
            self.check_request(write)
            parsed = urlsplit(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            query = parse_qs(parsed.query)
            if write:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= 1024 * 1024:
                    raise ValueError("请求数据过大。")
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("请求必须为 JSON 对象。")
                return self.post(parts, body)
            return self.get(parts, query)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except PermissionError as exc:
            self.json_response({"error": str(exc)}, 403)
        except FileNotFoundError as exc:
            self.json_response({"error": str(exc)}, 404)
        except (ValueError, TypeError, KeyError) as exc:
            self.json_response({"error": str(exc)}, 400)
        except Exception:
            LOG.exception("Request failed: %s", self.path)
            self.json_response({"error": "操作未完成，请查看运行窗口或 screener_data 中的日志。"}, 500)

    def get(self, parts, query):
        app = self.app
        if not parts:
            return self.file_response(PROGRAM_DIR / "static" / "index.html", "text/html; charset=utf-8")
        if parts in (["app.css"], ["app.js"]) or (len(parts) == 2 and parts[0] == "static" and parts[1] in {"app.css", "app.js"}):
            filename = parts[-1]
            return self.file_response(PROGRAM_DIR / "static" / filename,
                                      "text/css; charset=utf-8" if filename.endswith("css") else "text/javascript; charset=utf-8")
        if parts == ["static", "app-info.json"]:
            return self.file_response(PROGRAM_DIR / "static" / "app-info.json", "application/json; charset=utf-8")
        brand_assets = {"logo.svg": "image/svg+xml", "app-icon.svg": "image/svg+xml", "app-icon.ico": "image/vnd.microsoft.icon"}
        if ((len(parts) == 3 and parts[:2] == ["static", "brand"]) or (len(parts) == 2 and parts[0] == "brand")) and parts[-1] in brand_assets:
            return self.file_response(PROGRAM_DIR / "static" / "brand" / parts[-1], brand_assets[parts[-1]])
        if parts == ["favicon.ico"]:
            return self.file_response(PROGRAM_DIR / "static" / "brand" / "app-icon.ico", "image/vnd.microsoft.icon")
        if parts == ["api", "bootstrap"]:
            datasets = app.store.datasets()
            active = app.config.get("active_dataset_id")
            if not any(d["id"] == active for d in datasets):
                active = datasets[-1]["id"] if datasets else None
            return self.json_response(dict(token=app.token, default_root=app.default_root(),
                                           datasets=datasets, active_dataset_id=active, scan=app.busy()))
        if len(parts) == 3 and parts[:2] == ["api", "jobs"]:
            return self.json_response(app.job(parts[2]))
        if len(parts) >= 3 and parts[:2] == ["api", "datasets"]:
            dataset_id = int(parts[2])
            app.store.dataset(dataset_id)
            if len(parts) == 3:
                return self.json_response(app.store.dataset(dataset_id))
            if len(parts) == 4:
                route = parts[3]
                if route == "stats":
                    return self.json_response(app.store.stats(dataset_id))
                if route == "images":
                    return self.json_response(public(app.store.list_images(
                        dataset_id, status=query.get("status", ["all"])[0],
                        search=query.get("search", [""])[0][:300],
                        page=int(query.get("page", [1])[0]),
                        page_size=int(query.get("page_size", [60])[0]),
                        after_path=query.get("after_path", [""])[0])))
                if route == "batches":
                    return self.json_response({"items": app.store.batches(dataset_id)})
        if len(parts) == 3 and parts[:2] == ["api", "batches"]:
            return self.json_response({"items": app.store.batch_items(parts[2])})
        if len(parts) == 4 and parts[:2] == ["api", "images"]:
            image_id = int(parts[2])
            if parts[3] == "thumb":
                return self.file_response(app.thumbnail(image_id), "image/jpeg", cache=True)
            if parts[3] == "file":
                _, path = app.image_path(image_id)
                return self.file_response(path)
        raise FileNotFoundError("页面或接口不存在。")

    def post(self, parts, body):
        app = self.app
        if parts == ["api", "pick-directory"]:
            # A native picker is created only when explicitly requested by the user.
            if app.busy():
                raise ValueError("请等待当前任务完成后选择目录。")
            try:
                import tkinter
                from tkinter import filedialog
                root = tkinter.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                try:
                    suggested = body.get("initial", "") if isinstance(body, dict) else ""
                    suggested = Path(str(suggested)).expanduser() if suggested else Path(app.default_root())
                    while not suggested.is_dir() and suggested != suggested.parent:
                        suggested = suggested.parent
                    path = filedialog.askdirectory(parent=root, title="选择文件夹", initialdir=str(suggested))
                finally:
                    root.destroy()
            except Exception as exc:
                raise ValueError("目录选择器不可用，请在路径框中粘贴文件夹完整路径。") from exc
            return self.json_response({"path": path})
        if parts == ["api", "scan"]:
            root = Path(str(body.get("root", "")).strip().strip('"')).expanduser()
            if not str(body.get("root", "")).strip() or not root.is_absolute() or not root.is_dir():
                raise ValueError("请输入存在的本地文件夹完整路径。")
            root = root.resolve()
            if root == Path(root.anchor) or str(root).startswith("\\\\"):
                raise ValueError("请选择本地图片文件夹，不要选择整个磁盘或网络路径。")
            if root.is_relative_to(PROGRAM_DIR) or root.is_relative_to(app.data_dir) or root.is_relative_to(app.archive_dir):
                raise ValueError("请勿选择程序、缓存或归档目录。")

            def scan():
                dataset = app.store.scan(str(root))
                app.remember_dataset(dataset["id"])
                return {"dataset": dataset}

            return self.json_response(app.start_job("scan", scan, root=str(root)))
        if len(parts) == 4 and parts[:2] == ["api", "datasets"]:
            dataset_id = int(parts[2])
            app.store.dataset(dataset_id)
            route = parts[3]
            if route == "mark":
                with app.jobs_lock:
                    app.ensure_classification_allowed()
                    ids = body.get("ids", [])
                    if not isinstance(ids, list) or not ids or len(ids) > 1000 or any(type(i) is not int for i in ids):
                        raise ValueError("请选择 1 至 1000 张图片。")
                    result = app.store.mark(dataset_id, ids, str(body.get("status", "")))
                app.remember_dataset(dataset_id)
                return self.json_response(public(result))
            if route == "undo":
                with app.jobs_lock:
                    app.ensure_classification_allowed()
                    result = app.store.undo(dataset_id)
                return self.json_response(public(result))
            if route == "view":
                view = body.get("view", {})
                if not isinstance(view, dict):
                    raise ValueError("视图设置格式不正确。")
                if "after_path" in view:
                    app.store.validate_after_path(view["after_path"])
                allowed = {"page", "page_size", "status", "search", "thumb_size", "auto_advance", "after_path", "reject_root", "unsure_root"}
                view = {k: v for k, v in view.items() if k in allowed and isinstance(v, (str, int, bool, float))}
                result = app.store.save_view(dataset_id, view)
                app.remember_dataset(dataset_id)
                return self.json_response(result)
            if route == "archive-preview":
                with app.jobs_lock:
                    if app.busy():
                        raise ValueError("请先等待扫描或文件整理任务完成。")
                    reject = app.store.archive_preview(dataset_id, "reject", body.get("reject_root"))
                    unsure = app.store.archive_preview(dataset_id, "unsure", body.get("unsure_root"))
                    previews = [{"status": category, "preview_token": value["preview_token"], "count": value["count"]}
                                for category, value in (("reject", reject), ("unsure", unsure))]
                    return self.json_response({"reject_root": reject["archive_root"],
                                               "unsure_root": unsure["archive_root"],
                                               "reject_count": reject["count"], "unsure_count": unsure["count"],
                                               "count": reject["count"] + unsure["count"],
                                               "ready": reject["ready"] + unsure["ready"],
                                               "problems": reject["problems"] + unsure["problems"],
                                               "items": reject["items"] + unsure["items"],
                                               "previews": previews, "preview_token": reject["preview_token"],
                                               "archive_root": reject["archive_root"]})
            if route == "archive":
                previews = body.get("previews")
                if previews is None:
                    token = str(body.get("preview_token", ""))
                    previews = [{"status": "reject", "preview_token": token}] if token else []
                if not isinstance(previews, list) or len(previews) > 2 or any(not isinstance(p, dict) for p in previews):
                    raise ValueError("归档预览格式不正确，请重新预览")
                categories = [p.get("status") for p in previews]
                if len(set(categories)) != len(categories) or any(c not in {"reject", "unsure"} for c in categories):
                    raise ValueError("归档预览分类不正确，请重新预览")
                if any(not isinstance(p.get("preview_token"), str) or not p["preview_token"] for p in previews):
                    raise ValueError("请先预览要归档的图片")
                metadata = {"dataset_id": dataset_id}
                if "continue_after_path" in body:
                    metadata["continue_after_path"] = app.store.validate_after_path(body["continue_after_path"])
                keep_ids = body.get("keep_unreviewed_ids", [])
                if not isinstance(keep_ids, list) or len(keep_ids) > 1000 or any(type(value) is not int for value in keep_ids):
                    raise ValueError("本页保留清单格式不正确")
                if not previews and not keep_ids and "continue_after_path" not in metadata:
                    raise ValueError("请先预览要归档的图片")

                def archive():
                    app.store.validate_archive_previews(dataset_id, previews)
                    results = [app.store.archive_execute(dataset_id, p["preview_token"])
                               for p in previews]
                    batch_ids = [r["batch_id"] for r in results if r["batch_id"] is not None]
                    result = {"batch_ids": batch_ids,
                              "batch_id": batch_ids[0] if batch_ids else None,
                              "moved": sum(r["moved"] for r in results),
                              "failed": sum(r["failed"] for r in results),
                              "items": [item for r in results for item in r["items"]]}
                    result["kept"] = app.store.keep_unreviewed(dataset_id, keep_ids)
                    if "continue_after_path" in metadata:
                        view = app.store.dataset(dataset_id)["view"]
                        view.update(after_path=metadata["continue_after_path"], page=1,
                                    status="unreviewed", search="")
                        app.store.save_view(dataset_id, view)
                    return result

                return self.json_response(app.start_job("archive", archive, **metadata))
        if len(parts) == 4 and parts[:2] == ["api", "batches"] and parts[3] == "restore":
            return self.json_response(app.start_job("restore", lambda: app.store.restore(parts[2])))
        raise FileNotFoundError("接口不存在。")

def make_server(app, port=8765):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.app = app
    return server


def acquire_instance_lock(data_dir):
    """Keep recovery from racing another running instance using the same database."""
    handle = (data_dir / "instance.lock").open("a+b")
    # Reading a byte already locked by another process fails on Windows too.
    # stat is safe before attempting the nonblocking lock.
    if os.fstat(handle.fileno()).st_size == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def main():
    parser = argparse.ArgumentParser(description="本地图片筛选工具")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", type=Path, default=WORKSPACE / "screener_data")
    parser.add_argument("--archive-dir", type=Path, default=WORKSPACE / "screened_out")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.self_test:
        import tkinter
        import PIL
        assets = [PROGRAM_DIR / "static" / name for name in ("index.html", "app.js", "app.css")]
        if not all(path.is_file() for path in assets):
            raise RuntimeError("Application assets are missing")
        tcl = tkinter.Tcl()
        with Image.new("RGB", (16, 12), "green") as sample:
            sample.thumbnail((8, 8), Image.Resampling.LANCZOS)
        print(json.dumps({"ok": True, "frozen": bool(getattr(sys, "frozen", False)),
                          "workspace": str(WORKSPACE), "pillow": PIL.__version__,
                          "tcl": tcl.eval("info patchlevel")}, ensure_ascii=True))
        return
    args.data_dir.mkdir(parents=True, exist_ok=True)
    instance_lock = acquire_instance_lock(args.data_dir)
    if instance_lock is None:
        try:
            address = json.loads((args.data_dir / "running.json").read_text("utf-8"))["url"]
            if not address.startswith("http://127.0.0.1:") or not address.rsplit(":", 1)[-1].isdigit():
                raise ValueError("Invalid running address")
        except (OSError, ValueError, KeyError):
            address = None
        print(f"Image Screener is already running. {address or 'Check the existing window.'}", flush=True)
        if address and not args.no_browser:
            webbrowser.open(address)
        return
    handler = RotatingFileHandler(args.data_dir / "application.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.setLevel(logging.INFO)
    LOG.addHandler(handler)
    LOG.addHandler(logging.StreamHandler())
    app = Application(args.data_dir, args.archive_dir)
    server = None
    for port in range(args.port, args.port + 20):
        try:
            server = make_server(app, port)
            break
        except OSError as exc:
            if exc.errno not in (48, 98, 10048):
                raise
    if server is None:
        raise RuntimeError("本地端口被占用，请关闭旧窗口后重新启动。")
    address = f"http://127.0.0.1:{server.server_port}"
    (args.data_dir / "running.json").write_text(json.dumps({"url": address}), "utf-8")
    print(f"\nImage Screener is running: {address}\nKeep this window open. Press Ctrl+C to stop.\n", flush=True)
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(address)).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("Stopping after pending file operations finish...", flush=True)
    finally:
        server.server_close()
        app.executor.shutdown(wait=True)
        instance_lock.close()


if __name__ == "__main__":
    main()

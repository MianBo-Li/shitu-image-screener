"""Verify an extracted bundle using disposable fixtures and an isolated PATH."""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import time
import uuid
import zipfile

from PIL import Image


ROOT = Path(__file__).resolve().parent.parent


def verify(archive_path: Path):
    base = ROOT / "test_results" / "交付验收 空格" / uuid.uuid4().hex[:12]
    extracted = base / "解压后的工具"
    extracted.mkdir(parents=True)
    checks = []
    with zipfile.ZipFile(archive_path) as archive:
        for entry in archive.infolist():
            if not (extracted / entry.filename).resolve().is_relative_to(extracted.resolve()):
                raise AssertionError("Unsafe archive path")
            assert not {"screener_data", "screened_out", "needs_review", "test_results"}.intersection(Path(entry.filename).parts)
            assert Path(entry.filename).suffix not in {".sqlite3", ".db"}
        archive.extractall(extracted)
    executables = list(extracted.rglob("ImageScreener.exe"))
    assert len(executables) == 1
    executable = executables[0]
    package = executable.parent
    assert (package / "_internal" / "python311.dll").is_file()
    assert (package / "使用说明.txt").is_file()
    assert (package / "_internal" / "third_party_licenses" / "Python-LICENSE.txt").is_file()
    checks.append("clean_zip_contains_runtime_and_licenses_without_user_data")
    environment = dict(os.environ)
    for key in list(environment):
        if key.upper().startswith("PYTHON") or key.upper() in {"VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV"}:
            del environment[key]
    environment["PATH"] = str(Path(environment.get("SystemRoot", r"C:\Windows")) / "System32")
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    diagnostics = subprocess.run([str(executable), "--self-test"], cwd=base, env=environment,
                                 creationflags=creationflags, capture_output=True, timeout=60, check=True)
    self_test = json.loads(diagnostics.stdout)
    assert self_test["ok"] and self_test["frozen"]
    assert Path(self_test["workspace"]) == package.resolve()
    checks.append("embedded_python_pillow_tcl_and_static_assets_work_with_isolated_path")
    fixture = base / "图片副本"
    fixture.mkdir()
    hashes = {}
    for index, color in enumerate(("red", "green", "blue", "yellow"), 1):
        path = fixture / f"图片_{index}.png"
        Image.new("RGB", (60 + index, 45), color).save(path)
        hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    process = None
    address = None
    log_path = base / "bundle.log"

    def request(path, body=None):
        from urllib.parse import urlsplit
        url = urlsplit(address)
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=10)
        headers = {}
        if body is not None:
            headers = {"Content-Type": "application/json", "X-Session-Token": bootstrap["token"]}
        connection.request("POST" if body is not None else "GET", path,
                           json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None, headers)
        result = connection.getresponse()
        content = result.read()
        status = result.status
        connection.close()
        assert status == 200, (path, status, content[:500])
        return json.loads(content) if path.startswith("/api/") and not path.endswith(("/thumb", "/file", ".csv")) else content

    def start():
        nonlocal process, address
        with log_path.open("ab") as log:
            process = subprocess.Popen([str(executable), "--no-browser", "--port", "8935"], cwd=base,
                                       env=environment, creationflags=creationflags, stdout=log, stderr=log)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError(log_path.read_text("utf-8", errors="replace"))
            try:
                address = json.loads((package / "screener_data" / "running.json").read_text("utf-8"))["url"]
                return request("/api/bootstrap")
            except (OSError, ValueError, AssertionError):
                time.sleep(0.1)
        raise AssertionError("Bundle startup timed out")

    def stop():
        nonlocal process
        if process is not None and process.poll() is None:
            # All file-operation jobs have completed before stopping the fixture process.
            process.terminate()
            process.wait(timeout=15)
        process = None

    def wait_job(job_id):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            job = request("/api/jobs/" + job_id)
            if job["state"] == "done":
                return job["result"]
            assert job["state"] != "error", job
            time.sleep(0.1)
        raise AssertionError("Bundle job timed out")

    try:
        bootstrap = start()
        assert bootstrap["datasets"] == []
        assert not (base / "screener_data").exists()
        assert b'max="1200"' in request("/")
        assert '使用教程' in request("/").decode("utf-8")
        assert '导出 CSV' not in request("/").decode("utf-8")
        assert b"scrollIntoView" in request("/static/app.js")
        version = json.loads((package / "VERSION.json").read_text("utf-8"))
        assert json.loads(request("/static/app-info.json"))["version"] == version["app_version"]
        assert '绵绵用心，事事有方。' in request("/").decode("utf-8")
        assert '李绵博' in request("/").decode("utf-8")
        page = request("/").decode("utf-8")
        script = request("/app.js").decode("utf-8")
        assert 'href="app.css"' in page and 'src="app.js"' in page
        assert '请先启动拾图' in page and "location.protocol==='file:'" in script
        assert b'<svg' in request('/brand/logo.svg')
        for name in ("logo.svg", "app-icon.svg"):
            assert b'<svg' in request('/static/brand/' + name)
        assert request('/favicon.ico') == (package / '_internal/static/brand/app-icon.ico').read_bytes()
        checks.append("brand_assets_tutorial_and_version_are_served")
        checks.append("starts_from_unrelated_cwd_and_saves_beside_executable")
        duplicate = subprocess.run([str(executable), "--no-browser"], cwd=base, env=environment,
                                   creationflags=creationflags, capture_output=True, timeout=30)
        assert duplicate.returncode == 0
        assert b"already running" in duplicate.stdout
        checks.append("double_launch_reuses_existing_instance")
        scanned = wait_job(request("/api/scan", {"root": str(fixture)})["job_id"])
        did = scanned["dataset"]["id"]
        prefix = f"/api/datasets/{did}"
        items = request(prefix + "/images")["items"]
        assert len(items) == 4
        for item in items:
            assert request(f"/api/images/{item['id']}/thumb").startswith(b"\xff\xd8")
        checks.append("scans_unicode_paths_and_reads_thumbnails")
        request(prefix + "/mark", {"ids": [items[0]["id"]], "status": "keep"})
        request(prefix + "/mark", {"ids": [items[1]["id"]], "status": "unsure"})
        request(prefix + "/undo", {})
        request(prefix + "/mark", {"ids": [items[1]["id"]], "status": "reject"})
        request(prefix + "/view", {"view": {"page": 1, "page_size": 60, "thumb_size": 1200, "status": "all"}})
        preview = request(prefix + "/archive-preview", {})
        result = wait_job(request(prefix + "/archive", {"preview_token": preview["preview_token"],
                          "continue_after_path": items[2]["relative_path"],
                          "keep_unreviewed_ids": [items[2]["id"]]})["job_id"])
        assert result["moved"] == 1 and result["failed"] == 0 and result["kept"] == 1
        assert (package / "screened_out").is_dir()
        assert request(prefix + "/stats")["archived"] == 1
        checks.append("classification_undo_archive_move_and_page_keep_work")
        batch_id = result["batch_id"]
        stop()
        bootstrap = start()
        assert request(prefix + "/stats")["keep"] == 2
        assert request(prefix + "/stats")["archived"] == 1
        assert request(prefix)["view"]["thumb_size"] == 1200
        assert request(prefix)["view"]["after_path"] == items[2]["relative_path"]
        assert request(prefix)["view"]["status"] == "unreviewed"
        from urllib.parse import urlencode
        continued = request(prefix + "/images?" + urlencode({"status": "unreviewed", "after_path": items[2]["relative_path"]}))
        assert [item["id"] for item in continued["items"]] == [items[3]["id"]]
        checks.append("classification_archive_history_and_view_survive_restart")
        checks.append("archive_continuation_bookmark_survives_restart")
        custom_unsure = base / "自选待确认目录"
        request(prefix + "/mark", {"ids": [items[3]["id"]], "status": "unsure"})
        unsure_preview = request(prefix + "/archive-preview", {"unsure_root": str(custom_unsure)})
        assert unsure_preview["unsure_count"] == 1 and unsure_preview["reject_count"] == 0
        assert unsure_preview["unsure_root"] == str(custom_unsure)
        unsure_result = wait_job(request(prefix + "/archive", {
            "previews": unsure_preview["previews"], "continue_after_path": items[3]["relative_path"],
            "keep_unreviewed_ids": []})["job_id"])
        assert unsure_result["moved"] == 1 and unsure_result["failed"] == 0
        assert custom_unsure.is_dir() and request(prefix + "/stats")["archived"] == 2
        checks.append("custom_unsure_destination_moves_in_separate_restorable_batch")
        archived_reject = request(prefix + "/images?status=reject")["items"]
        archived_unsure = request(prefix + "/images?status=unsure")["items"]
        assert [(item["id"], item["location"]) for item in archived_reject] == [(items[1]["id"], "archived")]
        assert [(item["id"], item["location"]) for item in archived_unsure] == [(items[3]["id"], "archived")]
        assert archived_unsure[0]["archive_root"] == str(custom_unsure)
        assert request(prefix + "/images?status=all")["total"] == 2
        for item in archived_reject + archived_unsure:
            assert request(f"/api/images/{item['id']}/thumb").startswith(b"\xff\xd8")
        checks.append("archived_categories_remain_browsable_without_reentering_all_filter")
        unsure_restored = wait_job(request(f"/api/batches/{unsure_result['batch_ids'][0]}/restore", {})["job_id"])
        assert unsure_restored["restored"] == 1 and unsure_restored["failed"] == 0
        restored = wait_job(request(f"/api/batches/{batch_id}/restore", {})["job_id"])
        assert restored["restored"] == 1 and restored["failed"] == 0
        for name, expected in hashes.items():
            assert hashlib.sha256((fixture / name).read_bytes()).hexdigest() == expected
        checks.append("restore_preserves_original_fixture_bytes")
    finally:
        stop()
    report = {"ok": True, "archive": str(archive_path), "executable": str(executable),
              "checks": checks, "runtime": self_test,
              "limitation": "Verified on the current Windows machine with isolated PATH; not a separate clean Windows VM."}
    (base / "verification.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
    print(json.dumps(report, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    verify(parser.parse_args().archive.resolve())

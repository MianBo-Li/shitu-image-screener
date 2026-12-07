"""Behavioral checks. Fixtures and file moves are confined to temporary copies."""
from __future__ import annotations

import hashlib
import http.client
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image

from server import Application, WORKSPACE, acquire_instance_lock, make_server
from store import Store


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary_root = WORKSPACE / "test_results"
        temporary_root.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="screener-", dir=temporary_root)
        self.base = Path(self.temporary.name).resolve()
        self.root = self.base / "图片"
        self.root.mkdir()
        self.write_image("a.png", "red")
        self.write_image("sub/a.png", "blue")
        self.write_image("中文.png", "green")
        self.data = self.base / "data"
        self.archive = self.base / "archive"
        self.store = Store(self.data, self.archive)
        self.dataset = self.store.scan(str(self.root))
        self.did = self.dataset["id"]

    def tearDown(self):
        self.temporary.cleanup()

    def write_image(self, relative, color):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (43, 31), color).save(path)
        return path

    def items(self):
        return self.store.list_images(self.did)["items"]

    def digest(self, path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class StoreTests(Fixture):
    def test_status_filters_show_active_and_archived_without_changing_all(self):
        archived_reject, archived_unsure, remaining = self.items()
        self.write_image("z_reject.png", "yellow")
        self.write_image("z_unsure.png", "purple")
        self.store.scan(str(self.root))
        active_reject = self.store.list_images(self.did, search="z_reject.png")["items"][0]
        active_unsure = self.store.list_images(self.did, search="z_unsure.png")["items"][0]
        self.store.mark(self.did, [archived_reject["id"]], "reject")
        self.store.mark(self.did, [archived_unsure["id"]], "unsure")
        for status, selected in (("reject", archived_reject), ("unsure", archived_unsure)):
            preview = self.store.archive_preview(self.did, status)
            self.assertEqual(self.store.archive_execute(self.did, preview["preview_token"])["moved"], 1)
            self.store.mark(self.did, [active_reject["id"] if status == "reject" else active_unsure["id"]], status)
            listing = self.store.list_images(self.did, status=status, page_size=1)
            self.assertEqual(listing["total"], 2)
            self.assertEqual(listing["pages"], 2)
            items = [self.store.list_images(self.did, status=status, page_size=1, page=page)["items"][0]
                     for page in (1, 2)]
            self.assertEqual({item["location"] for item in items}, {"active", "archived"})
            archived = next(item for item in items if item["location"] == "archived")
            self.assertEqual(archived["id"], selected["id"])
            self.assertEqual(Path(archived["archive_root"]),
                             self.archive if status == "reject" else self.base / "needs_review")
            self.assertTrue(Path(archived["current_path"]).is_file())
            self.assertIsNone(next(item for item in items if item["location"] == "active")["archive_root"])
            self.assertEqual(self.store.list_images(self.did, status=status,
                             search=selected["relative_path"])["total"], 1)
        self.assertEqual(self.store.list_images(self.did, status="all")["total"], 3)
        self.assertEqual(self.store.list_images(self.did, status="unreviewed")["total"], 1)
        self.assertEqual(self.store.get_image(remaining["id"])["location"], "active")

    def test_separate_archive_destinations_restore_both_categories(self):
        first, second, _ = self.items()
        reject_root = self.base / "排除目标"
        unsure_root = self.base / "待确认目标"
        original = {item["id"]: self.digest(self.root / item["relative_path"])
                    for item in (first, second)}
        self.store.mark(self.did, [first["id"]], "reject")
        self.store.mark(self.did, [second["id"]], "unsure")
        previews = [self.store.archive_preview(self.did, status, destination)
                    for status, destination in (("reject", reject_root), ("unsure", unsure_root))]
        self.assertEqual([p["count"] for p in previews], [1, 1])
        batches = [self.store.archive_execute(self.did, p["preview_token"]) for p in previews]
        self.assertEqual([b["moved"] for b in batches], [1, 1])
        history = self.store.batches(self.did)
        self.assertEqual({b["category"] for b in history}, {"reject", "unsure"})
        self.assertEqual({self.store.batch_items(b["batch_id"])[0]["image_status"] for b in batches},
                         {"reject", "unsure"})
        for item, root in ((first, reject_root), (second, unsure_root)):
            record = self.store.get_image(item["id"])
            self.assertEqual(record["location"], "archived")
            self.assertEqual(Path(record["archive_root"]), root)
            self.assertEqual(self.digest(record["current_path"]), original[item["id"]])
        self.store.scan(str(self.root))
        self.assertEqual(self.store.stats(self.did)["archived"], 2)
        for batch in batches:
            self.assertEqual(self.store.restore(batch["batch_id"])["restored"], 1)
        for item in (first, second):
            self.assertEqual(self.digest(self.root / item["relative_path"]), original[item["id"]])

    def test_archive_destination_must_be_outside_source(self):
        for status in ("reject", "unsure"):
            with self.assertRaises(ValueError):
                self.store.archive_preview(self.did, status, self.root / "output")

    def test_archive_continuation_starts_after_reviewed_batch(self):
        first, boundary, following = self.items()
        # The first picture was viewed but intentionally left unclassified.
        # A global "first unreviewed" query would incorrectly revisit it.
        self.store.mark(self.did, [boundary["id"]], "reject")
        preview = self.store.archive_preview(self.did)
        self.assertEqual(self.store.archive_execute(self.did, preview["preview_token"])["moved"], 1)
        result = self.store.list_images(self.did, status="unreviewed", after_path=boundary["relative_path"])
        self.assertEqual([i["id"] for i in result["items"]], [following["id"]])
        self.assertEqual(result["total"], 1)
        self.assertEqual(self.store.get_image(first["id"])["status"], "unreviewed")
        self.assertEqual(self.store.list_images(self.did, status="unreviewed")["total"], 2)

    def test_continuation_paginates_without_duplicates_or_skips(self):
        for index in range(8):
            self.write_image(f"z_{index:02}.png", "blue")
        self.store.scan(str(self.root))
        all_items = self.items()
        boundary = all_items[2]["relative_path"]
        expected = [i["id"] for i in all_items if i["relative_path"] > boundary]
        result = self.store.list_images(self.did, after_path=boundary, page_size=3)
        actual = []
        for page in range(1, result["pages"] + 1):
            actual.extend(i["id"] for i in self.store.list_images(self.did, after_path=boundary, page_size=3, page=page)["items"])
        self.assertEqual(actual, expected)

    def test_duplicate_instance_reuses_existing_process(self):
        first = acquire_instance_lock(self.data)
        self.assertIsNotNone(first)
        try:
            second = acquire_instance_lock(self.data)
            if second is not None:
                second.close()
            self.assertIsNone(second)
        finally:
            first.close()
        third = acquire_instance_lock(self.data)
        self.assertIsNotNone(third)
        third.close()

    def test_filter_pagination_and_literal_search(self):
        self.assertEqual(self.store.stats(self.did)["total"], 3)
        all_items = self.items()
        self.assertEqual(len(self.store.list_images(self.did, page_size=1)["items"]), 1)
        self.store.mark(self.did, [all_items[0]["id"]], "keep")
        self.assertEqual(self.store.list_images(self.did, status="keep")["total"], 1)
        self.assertEqual(self.store.list_images(self.did, search="中文")["total"], 1)
        self.assertEqual(self.store.list_images(self.did, search="%")["total"], 0)

    def test_bulk_undo_is_durable_and_restores_mixed_states(self):
        first, second, _ = self.items()
        self.store.mark(self.did, [first["id"]], "keep")
        self.store.mark(self.did, [first["id"], second["id"]], "reject")
        reopened = Store(self.data, self.archive)
        reopened.undo(self.did)
        self.assertEqual(reopened.get_image(first["id"])["status"], "keep")
        self.assertEqual(reopened.get_image(second["id"])["status"], "unreviewed")

    def test_classification_does_not_touch_original_files(self):
        before = {p: (self.digest(p), p.stat().st_mtime_ns) for p in self.root.rglob("*.png")}
        self.store.mark(self.did, [item["id"] for item in self.items()], "reject")
        self.assertEqual(before, {p: (self.digest(p), p.stat().st_mtime_ns) for p in before})

    def test_cross_dataset_batch_is_atomic(self):
        other = self.base / "other"
        other.mkdir()
        Image.new("RGB", (10, 10), "black").save(other / "other.png")
        did2 = self.store.scan(str(other))["id"]
        foreign = self.store.list_images(did2)["items"][0]["id"]
        own = self.items()[0]["id"]
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.store.mark(self.did, [own, foreign], "reject")
        self.assertEqual(self.store.get_image(own)["status"], "unreviewed")

    def test_rescan_preserves_existing_and_resets_changed_content(self):
        items = self.items()
        self.store.mark(self.did, [i["id"] for i in items], "keep")
        changed = items[0]
        self.write_image(changed["relative_path"], "yellow")
        self.store.scan(str(self.root))
        self.assertEqual(self.store.get_image(changed["id"])["status"], "unreviewed")
        self.assertEqual(self.store.get_image(items[1]["id"])["status"], "keep")
        # An undo from before the external file change must not classify its replacement.
        try:
            self.store.undo(self.did)
        except ValueError:
            pass
        self.assertEqual(self.store.get_image(changed["id"])["status"], "unreviewed")

    def test_missing_files_are_distinct_from_classification(self):
        item = self.items()[0]
        self.store.mark(self.did, [item["id"]], "keep")
        (self.root / item["relative_path"]).unlink()
        self.store.scan(str(self.root))
        record = self.store.get_image(item["id"])
        self.assertEqual(record["location"], "missing")
        self.assertEqual(record["status"], "keep")
        self.assertEqual(self.store.stats(self.did)["missing"], 1)

    def test_archive_and_restore_preserve_paths_and_bytes(self):
        selected = [i for i in self.items() if i["relative_path"].replace("\\", "/").endswith("a.png")]
        hashes = {i["id"]: self.digest(self.root / i["relative_path"]) for i in selected}
        self.store.mark(self.did, list(hashes), "reject")
        preview = self.store.archive_preview(self.did)
        self.assertEqual(preview["count"], 2)
        result = self.store.archive_execute(self.did, preview["preview_token"])
        self.assertEqual(result["moved"], 2)
        self.assertEqual(self.store.stats(self.did)["archived"], 2)
        self.assertEqual(self.store.stats(self.did)["total"], 1)
        self.store.scan(str(self.root))
        self.assertEqual(self.store.stats(self.did)["archived"], 2)
        for iid, digest in hashes.items():
            self.assertEqual(self.digest(self.store.get_image(iid)["current_path"]), digest)
        restored = self.store.restore(result["batch_id"])
        self.assertEqual(restored["restored"], 2)
        for item in selected:
            self.assertEqual(self.digest(self.root / item["relative_path"]), hashes[item["id"]])
            self.assertEqual(self.store.get_image(item["id"])["status"], "reject")

    def test_archive_does_not_expand_beyond_preview(self):
        a, b, _ = self.items()
        self.store.mark(self.did, [a["id"]], "reject")
        preview = self.store.archive_preview(self.did)
        self.store.mark(self.did, [b["id"]], "reject")
        result = self.store.archive_execute(self.did, preview["preview_token"])
        self.assertEqual(result["moved"], 1)
        self.assertTrue((self.root / b["relative_path"]).is_file())

    def test_preview_revalidates_status_and_file_identity(self):
        a, b, _ = self.items()
        self.store.mark(self.did, [a["id"], b["id"]], "reject")
        preview = self.store.archive_preview(self.did)
        self.store.mark(self.did, [a["id"]], "keep")
        self.write_image(b["relative_path"], "pink")
        result = self.store.archive_execute(self.did, preview["preview_token"])
        self.assertEqual(result["moved"], 0)
        self.assertEqual(result["failed"], 2)
        self.assertTrue((self.root / a["relative_path"]).exists())
        self.assertTrue((self.root / b["relative_path"]).exists())

    def test_archive_conflict_never_overwrites(self):
        item = self.items()[0]
        self.store.mark(self.did, [item["id"]], "reject")
        preview = self.store.archive_preview(self.did)
        target = Path(preview["items"][0]["target"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"existing target")
        result = self.store.archive_execute(self.did, preview["preview_token"])
        self.assertEqual(result["moved"], 0)
        self.assertEqual(target.read_bytes(), b"existing target")
        self.assertTrue((self.root / item["relative_path"]).exists())

    def test_restore_conflict_leaves_both_files_intact(self):
        item = self.items()[0]
        self.store.mark(self.did, [item["id"]], "reject")
        preview = self.store.archive_preview(self.did)
        batch = self.store.archive_execute(self.did, preview["preview_token"])
        target = Path(self.store.get_image(item["id"])["current_path"])
        original = self.root / item["relative_path"]
        original.write_bytes(b"new original")
        result = self.store.restore(batch["batch_id"])
        self.assertEqual(result["restored"], 0)
        self.assertEqual(original.read_bytes(), b"new original")
        self.assertTrue(target.is_file())

    def test_view_and_error_state_persist(self):
        view = dict(page=2, page_size=40, status="unsure", search="中文", thumb_size=210, auto_advance=False)
        self.store.save_view(self.did, view)
        reopened = Store(self.data, self.archive)
        self.assertEqual(reopened.dataset(self.did)["view"], view)
        item = self.items()[0]
        self.store.set_image_error(item["id"], "图片损坏")
        self.assertEqual(self.store.list_images(self.did, status="error")["total"], 1)
        self.assertEqual(self.store.get_image(item["id"])["status"], "unreviewed")

    def test_interrupted_archive_reconciles_completed_move_on_restart(self):
        item = self.items()[0]
        self.store.mark(self.did, [item["id"]], "reject")
        preview = self.store.archive_preview(self.did)
        with patch.object(self.store, "_finish", side_effect=RuntimeError("simulated abrupt shutdown")):
            with self.assertRaises(RuntimeError):
                self.store.archive_execute(self.did, preview["preview_token"])
        self.assertFalse((self.root / item["relative_path"]).exists())
        reopened = Store(self.data, self.archive)
        result = reopened.recover_pending()
        self.assertEqual(sum(row["recovered"] for row in result), 1)
        self.assertEqual(reopened.get_image(item["id"])["location"], "archived")
        batch = reopened.batches(self.did)[0]
        self.assertEqual(reopened.restore(str(batch["id"]))["restored"], 1)

    def test_interrupted_restore_reconciles_completed_move_on_restart(self):
        item = self.items()[0]
        self.store.mark(self.did, [item["id"]], "reject")
        preview = self.store.archive_preview(self.did)
        batch = self.store.archive_execute(self.did, preview["preview_token"])
        with patch.object(self.store, "_finish", side_effect=RuntimeError("simulated abrupt shutdown")):
            with self.assertRaises(RuntimeError):
                self.store.restore(batch["batch_id"])
        reopened = Store(self.data, self.archive)
        self.assertEqual(sum(row["recovered"] for row in reopened.recover_pending()), 1)
        self.assertEqual(reopened.get_image(item["id"])["location"], "active")
        self.assertEqual(reopened.batches(self.did)[0]["restored"], 1)

    def test_interrupted_move_before_rename_leaves_source_retryable(self):
        item = self.items()[0]
        self.store.mark(self.did, [item["id"]], "reject")
        preview = self.store.archive_preview(self.did)
        with patch.object(self.store, "_move", side_effect=RuntimeError("simulated shutdown before rename")):
            with self.assertRaises(RuntimeError):
                self.store.archive_execute(self.did, preview["preview_token"])
        reopened = Store(self.data, self.archive)
        self.assertEqual(sum(row["recovered"] for row in reopened.recover_pending()), 0)
        self.assertTrue((self.root / item["relative_path"]).exists())
        retry = reopened.archive_preview(self.did)
        self.assertEqual(reopened.archive_execute(self.did, retry["preview_token"])["moved"], 1)

    def test_conflicting_recovery_does_not_guess_or_overwrite(self):
        item = self.items()[0]
        self.store.mark(self.did, [item["id"]], "reject")
        preview = self.store.archive_preview(self.did)
        with patch.object(self.store, "_move", side_effect=RuntimeError("simulated shutdown")):
            with self.assertRaises(RuntimeError):
                self.store.archive_execute(self.did, preview["preview_token"])
        target = Path(preview["items"][0]["target"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"ambiguous external file")
        reopened = Store(self.data, self.archive)
        result = reopened.recover_pending()
        self.assertFalse(result[0]["recovered"])
        self.assertTrue(reopened.get_image(item["id"])["error"])
        self.assertTrue((self.root / item["relative_path"]).exists())
        self.assertEqual(target.read_bytes(), b"ambiguous external file")


class HttpTests(Fixture):
    def setUp(self):
        super().setUp()
        self.app = Application(self.data, self.archive)
        self.httpd = make_server(self.app, 0)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()
        self.app.executor.shutdown(wait=True)
        super().tearDown()

    def request(self, path, method="GET", body=None, token=True, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=10)
        all_headers = {"Content-Type": "application/json"}
        if token:
            all_headers["X-Session-Token"] = self.app.token
        all_headers.update(headers or {})
        connection.request(method, path, json.dumps(body).encode() if body is not None else None, all_headers)
        response = connection.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        connection.close()
        return result

    def test_session_and_origin_protection(self):
        path = f"/api/datasets/{self.did}/mark"
        body = dict(ids=[self.items()[0]["id"]], status="keep")
        self.assertEqual(self.request(path, "POST", body, token=False)[0], 403)
        self.assertEqual(self.request(path, "POST", body, headers={"Origin": "https://external.example"})[0], 403)
        self.assertEqual(self.request("/api/bootstrap", headers={"Host": "external.example"})[0], 403)
        self.assertEqual(self.request(path, "POST", body)[0], 200)

    def test_thumbnail_and_original(self):
        iid = self.items()[0]["id"]
        status, headers, data = self.request(f"/api/images/{iid}/thumb")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        self.assertTrue(data.startswith(b"\xff\xd8"))
        self.assertEqual(self.request(f"/api/images/{iid}/file")[0], 200)
        self.assertEqual(self.request(f"/api/datasets/{self.did}/export.csv")[0], 404)

    def test_cached_thumbnail_clears_only_read_errors(self):
        iid = self.items()[0]["id"]
        self.assertEqual(self.request(f"/api/images/{iid}/thumb")[0], 200)
        self.store.set_image_error(iid, "原始文件不存在")
        self.assertEqual(self.request(f"/api/images/{iid}/thumb")[0], 200)
        self.assertIsNone(self.store.get_image(iid)["error"])
        self.store.set_image_error(iid, "中断恢复需人工核对：源与目标同时存在")
        self.assertEqual(self.request(f"/api/images/{iid}/thumb")[0], 200)
        self.assertTrue(self.store.get_image(iid)["error"].startswith("中断恢复需人工核对"))

    def test_bad_image_is_reported_without_classifying_it(self):
        (self.root / "bad.png").write_bytes(b"not an image")
        self.store.scan(str(self.root))
        item = self.store.list_images(self.did, search="bad.png")["items"][0]
        self.assertEqual(self.request(f"/api/images/{item['id']}/thumb")[0], 400)
        self.assertEqual(self.store.stats(self.did)["errors"], 1)
        self.assertEqual(self.store.get_image(item["id"])["status"], "unreviewed")

    def test_async_archive_restore_round_trip(self):
        iid = self.items()[0]["id"]
        base = f"/api/datasets/{self.did}"
        self.assertEqual(self.request(base + "/mark", "POST", {"ids": [iid], "status": "reject"})[0], 200)
        status, _, raw = self.request(base + "/archive-preview", "POST", {})
        self.assertEqual(status, 200)
        preview = json.loads(raw)
        status, _, raw = self.request(base + "/archive", "POST", {"preview_token": preview["preview_token"]})
        self.assertEqual(status, 200)
        result = self.wait_job(json.loads(raw)["job_id"])
        self.assertEqual(result["moved"], 1)
        self.assertEqual(self.request(base + "/export.csv")[0], 404)
        self.assertEqual(self.request(f"/api/images/{iid}/thumb")[0], 200)
        status, _, raw = self.request(f"/api/batches/{result['batch_id']}/restore", "POST", {})
        self.assertEqual(status, 200)
        restored = self.wait_job(json.loads(raw)["job_id"])
        self.assertEqual(restored["restored"], 1)

    def test_combined_archive_to_selected_destinations_and_file_serving(self):
        first, second, _ = self.items()
        base = f"/api/datasets/{self.did}"
        reject_root = self.base / "reject-choice"
        unsure_root = self.base / "unsure-choice"
        self.store.mark(self.did, [first["id"]], "reject")
        self.store.mark(self.did, [second["id"]], "unsure")
        status, _, raw = self.request(base + "/archive-preview", "POST", {
            "reject_root": str(reject_root), "unsure_root": str(unsure_root)})
        self.assertEqual(status, 200)
        preview = json.loads(raw)
        self.assertEqual((preview["reject_count"], preview["unsure_count"]), (1, 1))
        self.assertEqual({item["status"] for item in preview["items"]}, {"reject", "unsure"})
        status, _, raw = self.request(base + "/archive", "POST", {"previews": preview["previews"]})
        self.assertEqual(status, 200)
        result = self.wait_job(json.loads(raw)["job_id"])
        self.assertEqual(result["moved"], 2)
        self.assertEqual(len(result["batch_ids"]), 2)
        for category, image_id, destination in (("reject", first["id"], reject_root),
                                                ("unsure", second["id"], unsure_root)):
            status, _, raw = self.request(base + "/images?status=" + category)
            self.assertEqual(status, 200)
            listed = json.loads(raw)
            self.assertEqual([item["id"] for item in listed["items"]], [image_id])
            self.assertEqual(listed["items"][0]["location"], "archived")
            self.assertEqual(listed["items"][0]["archive_root"], str(destination))
            self.assertEqual(self.request(f"/api/images/{image_id}/file")[0], 200)
        self.assertEqual(json.loads(self.request(base + "/images?status=all")[2])["total"], 1)
        self.assertEqual(self.request(f"/api/images/{first['id']}/thumb")[0], 200)
        self.assertEqual(self.request(f"/api/images/{second['id']}/thumb")[0], 200)
        for batch_id in result["batch_ids"]:
            self.assertEqual(self.store.restore(batch_id)["restored"], 1)

    def test_keep_only_archive_can_advance_without_moves(self):
        first, second, _ = self.items()
        base = f"/api/datasets/{self.did}"
        status, _, raw = self.request(base + "/archive-preview", "POST", {})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["count"], 0)
        status, _, raw = self.request(base + "/archive", "POST", {
            "previews": [], "keep_unreviewed_ids": [first["id"]],
            "continue_after_path": second["relative_path"]})
        self.assertEqual(status, 200)
        result = self.wait_job(json.loads(raw)["job_id"])
        self.assertEqual((result["moved"], result["kept"], result["batch_ids"]), (0, 1, []))
        self.assertEqual(self.store.get_image(first["id"])["status"], "keep")

    def test_archive_keeps_only_current_page_unreviewed_ids(self):
        first, second, third = self.items()
        prefix = f"/api/datasets/{self.did}"
        self.store.mark(self.did, [first["id"]], "reject")
        preview = json.loads(self.request(prefix + "/archive-preview", "POST", {})[2])
        status, _, raw = self.request(prefix + "/archive", "POST", {
            "preview_token": preview["preview_token"],
            "continue_after_path": second["relative_path"],
            "keep_unreviewed_ids": [second["id"]]})
        self.assertEqual(status, 200)
        result = self.wait_job(json.loads(raw)["job_id"])
        self.assertEqual((result["moved"], result["kept"]), (1, 1))
        self.assertEqual(self.store.get_image(second["id"])["status"], "keep")
        self.assertEqual(self.store.get_image(third["id"])["status"], "unreviewed")
        self.assertEqual(self.store.get_image(first["id"])["location"], "archived")

    def test_archive_persists_continuation_even_without_browser_followup(self):
        from urllib.parse import urlencode
        first, boundary, following = self.items()
        prefix = f"/api/datasets/{self.did}"
        self.store.save_view(self.did, dict(page=19, status="reject", search="old", thumb_size=1200))
        self.store.mark(self.did, [first["id"]], "reject")
        status, _, raw = self.request(prefix + "/archive-preview", "POST", {})
        self.assertEqual(status, 200)
        preview = json.loads(raw)
        status, _, raw = self.request(prefix + "/archive", "POST", {
            "preview_token": preview["preview_token"], "continue_after_path": boundary["relative_path"]})
        self.assertEqual(status, 200)
        job_id = json.loads(raw)["job_id"]
        self.assertEqual(self.wait_job(job_id)["moved"], 1)
        reopened = Store(self.data, self.archive)
        view = reopened.dataset(self.did)["view"]
        self.assertEqual(view["page"], 1)
        self.assertEqual(view["status"], "unreviewed")
        self.assertEqual(view["search"], "")
        self.assertEqual(view["after_path"], boundary["relative_path"])
        self.assertEqual(view["thumb_size"], 1200)
        status, _, raw = self.request(prefix + "/images?" + urlencode({"status": "unreviewed", "after_path": view["after_path"]}))
        self.assertEqual(status, 200)
        self.assertEqual([i["id"] for i in json.loads(raw)["items"]], [following["id"]])

    def wait_job(self, job_id):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status, _, raw = self.request("/api/jobs/" + job_id)
            self.assertEqual(status, 200)
            job = json.loads(raw)
            if job["state"] == "done":
                return job["result"]
            if job["state"] == "error":
                self.fail(job["message"])
            time.sleep(0.02)
        self.fail("Background file operation timed out")


if __name__ == "__main__":
    unittest.main(verbosity=2)

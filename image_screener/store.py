"""Persistent image review state and journaled, reversible file moves."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


STATUSES = {"unreviewed", "keep", "reject", "unsure"}
EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _inside(path: Path, root: Path):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _links(path: Path):
    """Reject symlinks and Windows junction/reparse points, including parents."""
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"不支持符号链接或目录联接：{part}")


def _identity(path: Path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"不是普通文件：{path}")
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns,
            "dev": info.st_dev, "ino": "i:" + str(info.st_ino)}


def _expected(row):
    return {key: row[key] for key in ("size", "mtime_ns", "dev", "ino")}


class Store:
    def __init__(self, data_dir: Path, archive_dir: Path):
        self.data_dir = Path(data_dir).absolute().resolve()
        self.archive_dir = Path(archive_dir).absolute().resolve()
        self.program_dir = Path(__file__).resolve().parent
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "screener.sqlite3"
        self._write_lock = threading.RLock()
        self._scan_lock = threading.Lock()
        with self._connection() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS datasets (
                    id INTEGER PRIMARY KEY, root TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL, created_at TEXT NOT NULL,
                    scanned_at TEXT, view TEXT NOT NULL DEFAULT '{}',
                    scanning INTEGER NOT NULL DEFAULT 0, scan_error TEXT
                );
                CREATE TABLE IF NOT EXISTS images (
                    id INTEGER PRIMARY KEY, dataset_id INTEGER NOT NULL,
                    relative_path TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'unreviewed',
                    location TEXT NOT NULL DEFAULT 'active', current_path TEXT NOT NULL,
                    size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
                    dev INTEGER NOT NULL, ino INTEGER NOT NULL,
                    generation INTEGER NOT NULL DEFAULT 1, error TEXT,
                    updated_at TEXT NOT NULL, scan_token TEXT, archive_batch INTEGER
                );
                CREATE INDEX IF NOT EXISTS image_dataset ON images(dataset_id,location,relative_path);
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY, dataset_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL, changes TEXT NOT NULL,
                    undone INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY, image_id INTEGER,
                    event TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS previews (
                    token TEXT PRIMARY KEY, dataset_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL, archive_root TEXT NOT NULL,
                    batch_key TEXT NOT NULL, items TEXT NOT NULL,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    category TEXT NOT NULL DEFAULT 'reject'
                );
                CREATE TABLE IF NOT EXISTS batches (
                    id INTEGER PRIMARY KEY, dataset_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL, archive_root TEXT NOT NULL,
                    batch_key TEXT NOT NULL, preview_token TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'running'
                );
                CREATE TABLE IF NOT EXISTS transfers (
                    id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL,
                    image_id INTEGER NOT NULL, kind TEXT NOT NULL,
                    parent_id INTEGER, source TEXT NOT NULL, target TEXT NOT NULL,
                    identity_json TEXT NOT NULL, generation INTEGER NOT NULL,
                    phase TEXT NOT NULL DEFAULT 'pending', error TEXT,
                    restored INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, completed_at TEXT
                );
            """)
            if not any(row[1] == "category" for row in db.execute("PRAGMA table_info(previews)")):
                db.execute("ALTER TABLE previews ADD COLUMN category TEXT NOT NULL DEFAULT 'reject'")

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(str(self.db_path), timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=30000")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _dataset_row(db, dataset_id):
        row = db.execute("SELECT * FROM datasets WHERE id=?", (dataset_id,)).fetchone()
        if row is None:
            raise ValueError("数据集不存在")
        result = dict(row)
        result["view"] = json.loads(result["view"])
        return result

    def datasets(self):
        with self._connection() as db:
            ids = [row[0] for row in db.execute("SELECT id FROM datasets ORDER BY id DESC")]
            return [self._dataset_row(db, value) for value in ids]

    def dataset(self, dataset_id):
        with self._connection() as db:
            return self._dataset_row(db, dataset_id)

    def _archive_root(self, root: Path, status="reject", requested=None):
        if status not in {"reject", "unsure"}:
            raise ValueError("只能归档排除或待确认图片")
        if requested is not None and str(requested).strip():
            archive = Path(str(requested).strip().strip('"')).expanduser()
            if not archive.is_absolute():
                raise ValueError("归档地址必须是本地文件夹的完整路径")
            if ".." in archive.parts:
                raise ValueError("归档地址不能包含上级目录跳转")
            archive = archive.absolute()
        else:
            archive = self.archive_dir if status == "reject" else self.archive_dir.parent / "needs_review"
            if _inside(archive, root):
                archive = root.parent / ("screened_out" if status == "reject" else "needs_review")
        _links(archive)
        archive = archive.resolve()
        if _inside(archive, root):
            raise ValueError("归档目录必须位于原图目录之外")
        if archive == Path(archive.anchor) or str(archive).startswith("\\\\"):
            raise ValueError("请选择本地文件夹，不要选择整个磁盘或网络路径")
        if archive.exists() and not archive.is_dir():
            raise ValueError("归档地址不是文件夹")
        if _inside(archive, self.data_dir) or _inside(archive, self.program_dir):
            raise ValueError("归档目录不能位于程序或缓存目录内")
        # Check the existing ancestor without creating files during preview.
        ancestor = archive
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        if root.stat().st_dev != ancestor.stat().st_dev:
            raise ValueError("第一版只支持同一磁盘归档，当前归档目录与原图跨磁盘")
        return archive

    def scan(self, root: str):
        source = Path(root).expanduser().absolute()
        _links(source)
        source = source.resolve(strict=True)
        if not source.is_dir():
            raise ValueError("请选择存在的图片文件夹")
        with self._connection() as db:
            known_archives = [Path(row[0]) for row in db.execute(
                "SELECT archive_root FROM batches UNION SELECT archive_root FROM previews")]
        if any(_inside(source, protected) for protected in [self.data_dir, self.program_dir, self.archive_dir, *known_archives]):
            raise ValueError("不能扫描程序、缓存或归档文件夹")
        token = uuid.uuid4().hex
        with self._scan_lock:
            with self._write_lock, self._connection() as db:
                db.execute("INSERT OR IGNORE INTO datasets(root,name,created_at) VALUES(?,?,?)",
                           (str(source), source.name or str(source), _now()))
                dataset_id = db.execute("SELECT id FROM datasets WHERE root=?", (str(source),)).fetchone()[0]
                db.execute("UPDATE datasets SET scanning=1,scan_error=NULL WHERE id=?", (dataset_id,))
            excluded = [self.data_dir, self.archive_dir, self.program_dir, source.parent / "screened_out", *known_archives]
            pending = []
            errors = []

            def write_chunk():
                if not pending:
                    return
                with self._write_lock, self._connection() as db:
                    for path, identity in pending:
                        # A scan may overlap an archive or an external replacement.
                        try:
                            _links(path)
                            identity = _identity(path)
                        except (OSError, ValueError) as error:
                            errors.append(f"{path}: {error}")
                            continue
                        relative = path.relative_to(source).as_posix()
                        row = db.execute("SELECT * FROM images WHERE dataset_id=? AND relative_path=? "
                                         "AND location IN ('active','missing') ORDER BY id DESC LIMIT 1",
                                         (dataset_id, relative)).fetchone()
                        if row is None:
                            db.execute("INSERT INTO images(dataset_id,relative_path,current_path,size,mtime_ns,dev,ino,"
                                       "updated_at,scan_token) VALUES(?,?,?,?,?,?,?,?,?)",
                                       (dataset_id, relative, str(path), identity['size'], identity['mtime_ns'],
                                        identity['dev'], identity['ino'], _now(), token))
                        elif _expected(row) != identity:
                            db.execute("INSERT INTO audit(image_id,event,detail,created_at) VALUES(?,?,?,?)",
                                       (row['id'], 'file_changed', _json(dict(row)), _now()))
                            db.execute("UPDATE images SET status='unreviewed',location='active',current_path=?,"
                                       "size=?,mtime_ns=?,dev=?,ino=?,generation=generation+1,error=NULL,"
                                       "updated_at=?,scan_token=?,archive_batch=NULL WHERE id=?",
                                       (str(path), identity['size'], identity['mtime_ns'], identity['dev'], identity['ino'],
                                        _now(), token, row['id']))
                        else:
                            db.execute("UPDATE images SET error=CASE WHEN location='missing' THEN NULL ELSE error END,"
                                       "location='active',current_path=?,scan_token=? WHERE id=?",
                                       (str(path), token, row['id']))
                pending.clear()

            try:
                def scan_error(error):
                    errors.append(str(error))

                for directory, dirs, files in os.walk(source, followlinks=False, onerror=scan_error):
                    base = Path(directory)
                    safe_dirs = []
                    for name in sorted(dirs):
                        candidate = base / name
                        try:
                            _links(candidate)
                            if not any(_inside(candidate, omitted) for omitted in excluded):
                                safe_dirs.append(name)
                        except (OSError, ValueError):
                            continue
                    dirs[:] = safe_dirs
                    for name in sorted(files):
                        path = base / name
                        if path.suffix.lower() not in EXTENSIONS:
                            continue
                        try:
                            _links(path)
                            pending.append((path, _identity(path)))
                        except (OSError, ValueError) as error:
                            errors.append(f"{path}: {error}")
                        if len(pending) >= 100:
                            write_chunk()
                write_chunk()
                with self._write_lock, self._connection() as db:
                    # An incomplete traversal cannot prove that unseen files are missing.
                    if not errors:
                        unseen = db.execute("SELECT id,current_path FROM images WHERE dataset_id=? AND location='active' "
                                            "AND (scan_token IS NULL OR scan_token<>?)", (dataset_id, token)).fetchall()
                        for row in unseen:
                            if not Path(row['current_path']).is_file():
                                db.execute("UPDATE images SET location='missing',error='扫描时未找到原文件',updated_at=? WHERE id=?",
                                           (_now(), row['id']))
                    db.execute("UPDATE datasets SET scanning=0,scanned_at=?,scan_error=? WHERE id=?",
                               (_now(), '\n'.join(errors[:30]) or None, dataset_id))
            except BaseException as error:
                with self._write_lock, self._connection() as db:
                    db.execute("UPDATE datasets SET scanning=0,scan_error=? WHERE id=?", (str(error), dataset_id))
                raise
        return self.dataset(dataset_id)

    def stats(self, dataset_id):
        with self._connection() as db:
            self._dataset_row(db, dataset_id)
            result = {key: 0 for key in ('total', 'unreviewed', 'keep', 'reject', 'unsure', 'errors', 'archived', 'missing')}
            for row in db.execute("SELECT location,status,COUNT(*) AS n,SUM(error IS NOT NULL) AS e "
                                  "FROM images WHERE dataset_id=? GROUP BY location,status", (dataset_id,)):
                if row['location'] == 'active':
                    result['total'] += row['n']
                    result[row['status']] += row['n']
                    result['errors'] += row['e']
                else:
                    result[row['location']] += row['n']
            return result

    @staticmethod
    def validate_after_path(after_path):
        if not isinstance(after_path, str) or len(after_path) > 4096:
            raise ValueError("继续浏览位置必须为不超过 4096 字符的字符串")
        return after_path

    def list_images(self, dataset_id, status='all', search='', page=1, page_size=60, after_path=''):
        self.validate_after_path(after_path)
        if status not in STATUSES | {'all', 'error'}:
            raise ValueError("无效筛选状态")
        page_size = max(1, min(200, int(page_size)))
        page = max(1, int(page))
        where = "i.dataset_id=? AND i.location IN ('active','archived')" if status in {'reject', 'unsure'} else "i.dataset_id=? AND i.location='active'"
        args = [dataset_id]
        if status == 'error':
            where += ' AND i.error IS NOT NULL'
        elif status != 'all':
            where += ' AND i.status=?'
            args.append(status)
        if search:
            where += " AND instr(lower(i.relative_path),lower(?))>0"
            args.append(search)
        if after_path:
            where += " AND i.relative_path COLLATE BINARY > ?"
            args.append(after_path)
        with self._connection() as db:
            self._dataset_row(db, dataset_id)
            total = db.execute('SELECT COUNT(*) FROM images i WHERE ' + where, args).fetchone()[0]
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, pages)
            items = [dict(row) for row in db.execute('SELECT i.*,b.archive_root FROM images i '
                     'LEFT JOIN batches b ON b.id=i.archive_batch WHERE ' + where +
                     ' ORDER BY i.relative_path COLLATE BINARY,i.id LIMIT ? OFFSET ?',
                     [*args, page_size, (page - 1) * page_size])]
            return {'items': items, 'total': total, 'page': page, 'page_size': page_size,
                    'pages': pages, 'after_path': after_path}

    def get_image(self, image_id):
        with self._connection() as db:
            row = db.execute("SELECT i.*,d.root FROM images i JOIN datasets d ON d.id=i.dataset_id WHERE i.id=?",
                             (image_id,)).fetchone()
            if row is None:
                raise FileNotFoundError("图片记录不存在")
            result = dict(row)
            result['archive_root'] = None
            if result['archive_batch']:
                batch = db.execute("SELECT archive_root FROM batches WHERE id=?", (result['archive_batch'],)).fetchone()
                if batch:
                    result['archive_root'] = batch[0]
            return result

    def mark(self, dataset_id, ids, status):
        if status not in STATUSES:
            raise ValueError("无效分类状态")
        ids = list(dict.fromkeys(int(value) for value in ids))
        if len(ids) > 10000:
            raise ValueError("单次分类数量过多")
        changed = []
        with self._write_lock, self._connection() as db:
            self._dataset_row(db, dataset_id)
            rows = []
            for image_id in ids:
                row = db.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
                if row is None or row['dataset_id'] != dataset_id or row['location'] != 'active':
                    raise ValueError("分类失败：包含其他数据集、已归档或缺失的图片，请刷新列表")
                rows.append(row)
            for row in rows:
                if row['status'] != status:
                    changed.append({'id': row['id'], 'before': row['status'], 'after': status,
                                    'generation': row['generation']})
                    db.execute("UPDATE images SET status=?,updated_at=? WHERE id=?", (status, _now(), row['id']))
            if changed:
                db.execute("INSERT INTO history(dataset_id,created_at,changes) VALUES(?,?,?)",
                           (dataset_id, _now(), _json(changed)))
        return {'changed': len(changed), 'items': [self.get_image(value) for value in ids], 'stats': self.stats(dataset_id)}

    def keep_unreviewed(self, dataset_id, ids):
        """Keep only still-unreviewed active images from the confirmed page."""
        ids = list(dict.fromkeys(ids))
        if len(ids) > 1000 or any(type(value) is not int for value in ids):
            raise ValueError("本页保留清单格式不正确")
        changed = []
        with self._write_lock, self._connection() as db:
            self._dataset_row(db, dataset_id)
            for image_id in ids:
                row = db.execute("SELECT id,dataset_id,status,location,generation FROM images WHERE id=?", (image_id,)).fetchone()
                if row is None or row['dataset_id'] != dataset_id:
                    raise ValueError("本页保留清单含有其他数据集的图片")
                if row['location'] == 'active' and row['status'] == 'unreviewed':
                    changed.append({'id': image_id, 'before': 'unreviewed', 'after': 'keep',
                                    'generation': row['generation']})
            for change in changed:
                db.execute("UPDATE images SET status='keep',updated_at=? WHERE id=?", (_now(), change['id']))
            if changed:
                db.execute("INSERT INTO history(dataset_id,created_at,changes) VALUES(?,?,?)",
                           (dataset_id, _now(), _json(changed)))
        return len(changed)

    def undo(self, dataset_id):
        restored = []
        skipped = 0
        with self._write_lock, self._connection() as db:
            self._dataset_row(db, dataset_id)
            history = db.execute("SELECT * FROM history WHERE dataset_id=? AND undone=0 ORDER BY id DESC LIMIT 1",
                                 (dataset_id,)).fetchone()
            if history:
                changes = json.loads(history['changes'])
                for change in changes:
                    row = db.execute("SELECT * FROM images WHERE id=?", (change['id'],)).fetchone()
                    if row is not None and row['location'] == 'archived':
                        skipped += 1
                        continue
                    if row is None or row['location'] != 'active' or row['generation'] != change['generation'] or row['status'] != change['after']:
                        raise ValueError("无法撤销：图片已变化、缺失或分类冲突；原记录保留，未修改任何分类")
                    restored.append(change)
                for change in restored:
                    db.execute("UPDATE images SET status=?,updated_at=? WHERE id=?", (change['before'], _now(), change['id']))
                db.execute("UPDATE history SET undone=1 WHERE id=?", (history['id'],))
        return {'changed': len(restored), 'skipped': skipped,
                'items': [self.get_image(value['id']) for value in restored], 'stats': self.stats(dataset_id)}

    def save_view(self, dataset_id, view):
        if not isinstance(view, dict) or len(_json(view)) > 20000:
            raise ValueError("浏览位置格式错误")
        if 'after_path' in view:
            self.validate_after_path(view['after_path'])
        with self._write_lock, self._connection() as db:
            self._dataset_row(db, dataset_id)
            db.execute("UPDATE datasets SET view=? WHERE id=?", (_json(view), dataset_id))
        return view

    def set_image_error(self, image_id, error):
        with self._write_lock, self._connection() as db:
            db.execute("UPDATE images SET error=? WHERE id=?", (str(error)[:2000] if error else None, image_id))

    @staticmethod
    def _checked_file(path, base, expected=None):
        path, base = Path(path).absolute(), Path(base).absolute()
        if not _inside(path, base):
            raise ValueError("文件路径超出登记目录")
        _links(path)
        if not _inside(path.resolve(), base.resolve()):
            raise ValueError("文件路径超出登记目录")
        identity = _identity(path)
        if expected is not None and identity != expected:
            raise ValueError("文件自预览或扫描后已发生变化，请重新扫描并复核")
        return identity

    def archive_preview(self, dataset_id, status="reject", destination=None):
        dataset = self.dataset(dataset_id)
        root = Path(dataset['root'])
        _links(root)
        archive_root = self._archive_root(root, status, destination)
        key = datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:10]
        target_root = archive_root / f"dataset_{dataset_id}" / key
        token = uuid.uuid4().hex
        items = []
        with self._write_lock, self._connection() as db:
            for row in db.execute("SELECT * FROM images WHERE dataset_id=? AND location='active' AND status=? "
                                  "ORDER BY relative_path COLLATE BINARY,id", (dataset_id, status)):
                source = root / row['relative_path']
                target = target_root / row['relative_path']
                problem = None
                try:
                    self._checked_file(source, root, _expected(row))
                    _links(target)
                    if target.exists():
                        raise ValueError("目标文件已存在，不会覆盖")
                except (OSError, ValueError) as error:
                    problem = str(error)
                items.append({'image_id': row['id'], 'relative_path': row['relative_path'],
                              'source': str(source), 'target': str(target), 'problem': problem,
                              'identity': _expected(row), 'generation': row['generation'], 'status': row['status']})
            db.execute("INSERT INTO previews(token,dataset_id,created_at,archive_root,batch_key,items,category) VALUES(?,?,?,?,?,?,?)",
                       (token, dataset_id, _now(), str(archive_root), key, _json(items), status))
        return {'count': len(items), 'items': items, 'archive_root': str(archive_root), 'status': status,
                'preview_token': token, 'ready': sum(not item['problem'] for item in items),
                'problems': sum(bool(item['problem']) for item in items)}

    def _journal(self, batch_id, image, kind, source, target, identity, parent_id=None):
        with self._connection() as db:
            cursor = db.execute("INSERT INTO transfers(batch_id,image_id,kind,parent_id,source,target,identity_json,"
                                "generation,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                (batch_id, image['id'], kind, parent_id, str(source), str(target),
                                 _json(identity), image['generation'], _now()))
            return cursor.lastrowid

    def _finish(self, transfer_id, success, error=None):
        with self._connection() as db:
            row = db.execute("SELECT * FROM transfers WHERE id=?", (transfer_id,)).fetchone()
            if row is None:
                raise ValueError("移动记录不存在")
            if success:
                if row['kind'] == 'archive':
                    db.execute("UPDATE images SET location='archived',current_path=?,archive_batch=?,error=NULL,updated_at=? "
                               "WHERE id=? AND generation=?", (row['target'], row['batch_id'], _now(), row['image_id'], row['generation']))
                else:
                    db.execute("UPDATE images SET location='active',current_path=?,archive_batch=NULL,error=NULL,updated_at=? "
                               "WHERE id=? AND generation=?", (row['target'], _now(), row['image_id'], row['generation']))
                    db.execute("UPDATE transfers SET restored=1 WHERE id=?", (row['parent_id'],))
            db.execute("UPDATE transfers SET phase=?,error=?,completed_at=? WHERE id=?",
                       ('success' if success else 'failed', error, _now(), transfer_id))

    @staticmethod
    def _move(source: Path, target: Path, source_root: Path, target_root: Path, identity):
        Store._checked_file(source, source_root, identity)
        if not _inside(target.absolute(), target_root.absolute()):
            raise ValueError("目标文件超出归档目录")
        _links(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        _links(target)
        if target.exists():
            raise FileExistsError("目标文件已存在，不会覆盖")
        if source.stat().st_dev != target.parent.stat().st_dev:
            raise ValueError("不支持跨磁盘移动")
        # Windows rename fails if target exists. POSIX rename would overwrite.
        if os.name == 'nt':
            os.rename(source, target)
        else:
            os.link(source, target, follow_symlinks=False)
            if _identity(source) != identity or _identity(target) != identity:
                raise ValueError("移动期间文件发生变化，请人工核对源和目标")
            source.unlink()
        if _identity(target) != identity:
            raise ValueError("移动后文件身份不符，请人工核对")

    def validate_archive_previews(self, dataset_id, previews):
        with self._connection() as db:
            for entry in previews:
                row = db.execute("SELECT category,consumed FROM previews WHERE token=? AND dataset_id=?",
                                 (entry['preview_token'], dataset_id)).fetchone()
                if row is None or row['consumed'] or row['category'] != entry['status']:
                    raise ValueError("归档预览已失效或分类不一致，请重新预览")

    def archive_execute(self, dataset_id, preview_token):
        results = []
        with self._write_lock:
            dataset = self.dataset(dataset_id)
            root = Path(dataset['root'])
            with self._connection() as db:
                preview = db.execute("SELECT * FROM previews WHERE token=? AND dataset_id=?", (preview_token, dataset_id)).fetchone()
                if preview is None or preview['consumed']:
                    raise ValueError("归档预览不存在或已执行，请重新预览")
                archive_root = Path(preview['archive_root'])
                snapshot = json.loads(preview['items'])
                category = preview['category']
                if any(item['status'] != category for item in snapshot):
                    raise ValueError("归档预览分类不一致，请重新预览")
                if self._archive_root(root, category, archive_root) != archive_root:
                    raise ValueError("归档目录不可用，请重新预览")
                if not snapshot:
                    db.execute("UPDATE previews SET consumed=1 WHERE token=?", (preview_token,))
                    return {'batch_id': None, 'moved': 0, 'failed': 0, 'items': []}
                cursor = db.execute("INSERT INTO batches(dataset_id,created_at,archive_root,batch_key,preview_token) VALUES(?,?,?,?,?)",
                                    (dataset_id, _now(), str(archive_root), preview['batch_key'], preview_token))
                batch_id = cursor.lastrowid
                db.execute("UPDATE previews SET consumed=1 WHERE token=?", (preview_token,))
            for item in snapshot:
                image = self.get_image(item['image_id'])
                source, target = Path(item['source']), Path(item['target'])
                transfer_id = self._journal(batch_id, image, 'archive', source, target, item['identity'])
                try:
                    if image['dataset_id'] != dataset_id or image['location'] != 'active' or image['status'] != item['status'] or item['status'] not in {'reject', 'unsure'}:
                        raise ValueError("图片分类或位置已变化，未移动")
                    if image['generation'] != item['generation'] or _expected(image) != item['identity']:
                        raise ValueError("文件记录已变化，请重新扫描并复核")
                    if item['problem']:
                        raise ValueError("预览存在问题，请重新预览：" + item['problem'])
                    self._move(source, target, root, archive_root, item['identity'])
                except (OSError, ValueError) as error:
                    self._finish(transfer_id, False, str(error))
                    results.append({'image_id': image['id'], 'relative_path': item['relative_path'],
                                    'status': 'failed', 'error': str(error), 'source': str(source), 'target': str(target)})
                else:
                    self._finish(transfer_id, True)
                    results.append({'image_id': image['id'], 'relative_path': item['relative_path'],
                                    'status': 'moved', 'error': None, 'source': str(source), 'target': str(target)})
            with self._connection() as db:
                db.execute("UPDATE batches SET state='complete' WHERE id=?", (batch_id,))
        moved = sum(item['status'] == 'moved' for item in results)
        return {'batch_id': batch_id, 'moved': moved, 'failed': len(results) - moved, 'items': results}

    def batches(self, dataset_id):
        with self._connection() as db:
            self._dataset_row(db, dataset_id)
            batches = [dict(row) for row in db.execute(
                "SELECT b.*,COALESCE(p.category,'reject') AS category FROM batches b "
                "LEFT JOIN previews p ON p.token=b.preview_token WHERE b.dataset_id=? ORDER BY b.id DESC",
                (dataset_id,))]
            for batch in batches:
                counts = db.execute("SELECT COUNT(*) AS count,"
                                    "COALESCE(SUM(phase='success' AND restored=0),0) AS moved,"
                                    "COALESCE(SUM(restored=1),0) AS restored,"
                                    "COALESCE(SUM(phase='failed'),0) AS failed,"
                                    "COALESCE(SUM(phase='pending'),0) AS pending "
                                    "FROM transfers WHERE batch_id=? AND kind='archive'", (batch['id'],)).fetchone()
                batch.update(dict(counts))
            return batches

    def batch_items(self, batch_id):
        with self._connection() as db:
            if db.execute("SELECT id FROM batches WHERE id=?", (batch_id,)).fetchone() is None:
                raise ValueError("归档批次不存在")
            rows = [dict(row) for row in db.execute("SELECT t.*,i.relative_path,i.status AS image_status "
                    "FROM transfers t JOIN images i ON i.id=t.image_id "
                    "WHERE t.batch_id=? AND t.kind='archive' ORDER BY t.id", (batch_id,))]
            for row in rows:
                row['status'] = 'restored' if row['restored'] else ('moved' if row['phase'] == 'success' else row['phase'])
                recent = db.execute("SELECT phase,error FROM transfers WHERE parent_id=? ORDER BY id DESC LIMIT 1", (row['id'],)).fetchone()
                row['restore_error'] = recent['error'] if recent and recent['phase'] == 'failed' else None
            return rows

    def restore(self, batch_id):
        batch_id = int(batch_id)
        results = []
        with self._write_lock:
            with self._connection() as db:
                batch = db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
                if batch is None:
                    raise ValueError("归档批次不存在")
                batch = dict(batch)
            dataset = self.dataset(batch['dataset_id'])
            root = Path(dataset['root'])
            archive_root = Path(batch['archive_root'])
            for item in self.batch_items(batch_id):
                if item['phase'] != 'success' or item['restored']:
                    continue
                image = self.get_image(item['image_id'])
                identity = json.loads(item['identity_json'])
                source, target = Path(item['target']), Path(item['source'])
                transfer_id = self._journal(batch_id, image, 'restore', source, target, identity, item['id'])
                try:
                    if image['location'] != 'archived' or image['archive_batch'] != batch_id or image['generation'] != item['generation']:
                        raise ValueError("图片位置或身份已变化，未恢复")
                    self._move(source, target, archive_root, root, identity)
                except (OSError, ValueError) as error:
                    self._finish(transfer_id, False, str(error))
                    results.append({'image_id': image['id'], 'relative_path': image['relative_path'], 'status': 'failed', 'error': str(error)})
                else:
                    self._finish(transfer_id, True)
                    results.append({'image_id': image['id'], 'relative_path': image['relative_path'], 'status': 'restored', 'error': None})
        restored = sum(item['status'] == 'restored' for item in results)
        return {'batch_id': batch_id, 'restored': restored, 'failed': len(results) - restored, 'items': results}

    def recover_pending(self):
        results = []
        with self._write_lock:
            with self._connection() as db:
                transfers = [dict(row) for row in db.execute("SELECT * FROM transfers WHERE phase='pending' ORDER BY id")]
                db.execute("UPDATE datasets SET scanning=0,scan_error='上次扫描被中断，请重新扫描' WHERE scanning=1")
            for item in transfers:
                source, target = Path(item['source']), Path(item['target'])
                expected = json.loads(item['identity_json'])
                success = False
                error = None
                try:
                    image = self.get_image(item['image_id'])
                    if image['generation'] != item['generation'] or _expected(image) != expected:
                        raise ValueError("文件记录身份已变化，需要人工核对")
                    expected_location = 'active' if item['kind'] == 'archive' else 'archived'
                    if image['location'] != expected_location or Path(image['current_path']) != source:
                        raise ValueError("图片记录位置已变化，需要人工核对")
                    if item['kind'] == 'archive' and image['status'] not in {'reject', 'unsure'}:
                        raise ValueError("图片分类已变化，需要人工核对")
                    dataset = self.dataset(image['dataset_id'])
                    with self._connection() as db:
                        batch = db.execute("SELECT * FROM batches WHERE id=?", (item['batch_id'],)).fetchone()
                    source_root = Path(dataset['root']) if item['kind'] == 'archive' else Path(batch['archive_root'])
                    target_root = Path(batch['archive_root']) if item['kind'] == 'archive' else Path(dataset['root'])
                    _links(source)
                    _links(target)
                    if source.exists() and not target.exists():
                        self._checked_file(source, source_root, expected)
                        error = "上次操作在移动前中断，文件仍在原处，可重新操作"
                    elif target.exists() and not source.exists():
                        self._checked_file(target, target_root, expected)
                        success = True
                    else:
                        raise ValueError("源与目标同时存在或同时缺失，无法自动判定，请人工核对")
                except (OSError, ValueError, TypeError) as caught:
                    error = "中断恢复需人工核对：" + str(caught)
                    self.set_image_error(item['image_id'], error)
                self._finish(item['id'], success, error)
                results.append({'transfer_id': item['id'], 'recovered': success, 'error': error})
            with self._connection() as db:
                db.execute("UPDATE batches SET state='complete' WHERE state='running' AND NOT EXISTS "
                           "(SELECT 1 FROM transfers WHERE transfers.batch_id=batches.id AND phase='pending')")
        return results


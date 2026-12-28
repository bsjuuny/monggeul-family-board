"""접속 제한·완전 삭제·암호화 백업 회귀 시험. 합성 데이터와 임시 DB만 쓴다."""
from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "tools"))
import app  # noqa: E402
import privacy  # noqa: E402
import board_store as bs  # noqa: E402
import purge_deleted  # noqa: E402
from test_v2 import OWNER_PW, V2Server, digest, notice_body  # noqa: E402

MARK = "합성표식가나다"


def rows_with_mark(db: Path, mark: str = MARK) -> int:
    conn = sqlite3.connect(str(db))
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return sum(1 for t in tables for row in conn.execute(f'SELECT * FROM "{t}"') if any(mark in str(v) for v in row))
    finally:
        conn.close()


def bytes_with_mark(db: Path) -> bool:
    files = [db, db.with_name(db.name + "-wal")]
    return any(MARK.encode() in f.read_bytes() for f in files if f.exists())


def marked_notice(n: int = 1) -> dict:
    dg = digest(f"{MARK} 숲 체험", "2031-05-10", supplies=[{"text": f"{MARK} 물통", "date": "2031-05-10", "for": "dropoff"}],
                pickupChange={"date": "2031-05-10", "time": "13:00", "text": f"{MARK} 하원", "early": True})
    return notice_body(f"원문 {MARK} {n}", "2031-05-01", dg, storeOriginal=True)


class AccessTests(unittest.TestCase):
    def test_allow_networks(self):
        nets = app.parse_allow_networks("192.168.0.0/24, 10.0.0.5")
        for ip in ("127.0.0.1", "192.168.0.20", "10.0.0.5", "::ffff:192.168.0.20"):
            self.assertTrue(app._client_allowed(ip, nets), ip)
        for ip in ("192.168.1.20", "10.0.0.6", "8.8.8.8"):
            self.assertFalse(app._client_allowed(ip, nets), ip)
        # 설정이 없으면 기존처럼 사설 IP 전체
        self.assertEqual(app.parse_allow_networks(None), ())
        self.assertTrue(app._client_allowed("192.168.1.20", ()))
        self.assertFalse(app._client_allowed("8.8.8.8", ()))
        with self.assertRaises(ValueError):
            app.parse_allow_networks("집 전체")

    @unittest.skipUnless(shutil.which("openssl"), "openssl 없음")
    def test_optional_tls_sets_secure_cookie(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            key, cert = str(Path(tmp) / "k.pem"), str(Path(tmp) / "c.pem")
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                            "-keyout", key, "-out", cert], check=True, capture_output=True)
            db = Path(tmp) / "t.sqlite3"
            with redirect_stdout(io.StringIO()):
                server = app.make_server(app.Config(db_path=db, dist_dir=Path(tmp), tls_cert=cert, tls_key=key), "127.0.0.1", 0)
            app.create_user(db, "owner", OWNER_PW, "owner")
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                ctx = ssl.create_default_context(cafile=cert)
                ctx.check_hostname = False
                with redirect_stderr(io.StringIO()):
                    conn = http.client.HTTPSConnection("127.0.0.1", server.server_address[1], context=ctx, timeout=10)
                    conn.request("POST", "/api/login", json.dumps({"id": "owner", "password": OWNER_PW}), {"Content-Type": "application/json"})
                    res = conn.getresponse()
                    res.read()
                    conn.close()
                self.assertEqual(res.status, 200)
                self.assertIn("; Secure", res.getheader("Set-Cookie"))
            finally:
                server.shutdown()
                server.server_close()

    def test_tls_needs_both_files(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            with self.assertRaises(ValueError), redirect_stdout(io.StringIO()):
                app.make_server(app.Config(db_path=Path(tmp) / "t.sqlite3", dist_dir=Path(tmp), tls_cert="x"), "127.0.0.1", 0)


class PhoneMaskTests(unittest.TestCase):
    def test_shared_samples(self):
        # 공지톡 tests/phone-samples.json 과 같은 목록
        for text, expected in json.loads((HERE / "phone_samples.json").read_text(encoding="utf-8")):
            self.assertEqual(privacy.PHONE_RE.sub(privacy.PHONE_MASK, text), expected, text)


class PlainCookieTests(V2Server):
    def test_http_cookie_has_no_secure(self):
        self.owner.cookies.clear()
        _, _, headers = self.owner.request("POST", "/api/login", {"id": "owner", "password": OWNER_PW})
        self.assertNotIn("Secure", headers["Set-Cookie"])


class FullDeleteTests(V2Server):
    def create(self, body):
        status, res, _ = self.owner.request("POST", "/api/notices", body)
        self.assertEqual(status, 201, res)
        return res["notice"]["id"]

    def test_delete_removes_content_everywhere(self):
        nid = self.create(marked_notice())
        self.assertGreater(rows_with_mark(self.db), 0)
        status, _, _ = self.owner.request("DELETE", f"/api/notices/{nid}")
        self.assertEqual(status, 200)
        self.assertEqual(rows_with_mark(self.db), 0)
        self.assertFalse(bytes_with_mark(self.db), "DB·WAL 파일에 지운 내용이 남음")
        # 백업 → 복원이 깨지지 않는다
        self.put_doc({"familyName": "합성"})
        _, backup, _ = self.owner.request("GET", "/api/backup")
        status, res, _ = self.owner.request("POST", "/api/restore", backup)
        self.assertEqual(status, 200, res)

    def test_same_source_can_be_saved_again_after_delete(self):
        body = {**marked_notice(), "sourceId": "src-1"}
        nid = self.create(body)
        self.owner.request("DELETE", f"/api/notices/{nid}")
        again = self.create(body)
        self.assertEqual(again, nid)
        _, n, _ = self.owner.request("GET", f"/api/notices/{nid}")
        self.assertIn(MARK, n["title"])

    def test_manual_items_are_removed(self):
        status, prep, _ = self.owner.request("POST", "/api/preparations", {"text": f"{MARK} 준비", "date": "2031-05-10", "kind": "dropoff"})
        self.assertEqual(status, 201, prep)
        status, _, _ = self.owner.request("PATCH", f"/api/preparations/{prep['id']}", {"deleted": True})
        self.assertEqual(status, 200)
        status, exc, _ = self.owner.request("POST", "/api/commute/exceptions", {"date": "2031-05-10", "kind": "closed", "note": f"{MARK} 휴원", "childId": "c1"})
        self.assertEqual(status, 201, exc)
        self.owner.request("DELETE", f"/api/commute/exceptions/{exc['id']}")
        self.assertEqual(rows_with_mark(self.db), 0)

    def test_purge_tool_is_dry_run_by_default(self):
        nid = self.create(marked_notice())
        conn = app.connect(self.db)
        try:  # 예전 코드의 삭제(표시만) 흉내
            conn.execute("UPDATE notices SET deleted_at=? WHERE id=?", (bs.now_iso(), nid))
            conn.execute("INSERT INTO audit_log(at, login_id, action, detail) VALUES('2000-01-01T00:00:00.000Z','x','old','')")
        finally:
            conn.close()
        before = rows_with_mark(self.db)
        report = purge_deleted.purge(self.db)
        self.assertEqual((report["deleted"], report["audit"]), (1, 1))
        self.assertEqual(rows_with_mark(self.db), before)
        purge_deleted.purge(self.db, apply=True)
        self.assertEqual(rows_with_mark(self.db), 0)
        after = purge_deleted.purge(self.db)
        self.assertEqual((after["deleted"], after["audit"]), (0, 0))

    def test_purge_notice_age_is_opt_in(self):
        self.create(notice_body("옛 공지", "2020-01-01", digest(f"{MARK} 옛 행사", "2020-01-02")))
        self.create(notice_body("새 공지", "2031-01-01", digest("새 행사", "2031-01-02")))
        self.assertEqual(purge_deleted.purge(self.db, apply=True)["expired"], 0)
        self.assertGreater(rows_with_mark(self.db), 0)
        self.assertEqual(purge_deleted.purge(self.db, apply=True, notice_days=365)["expired"], 1)
        self.assertEqual(rows_with_mark(self.db), 0)

    def test_purge_skips_notices_linked_to_calendar(self):
        nid = self.create(notice_body("옛 공지", "2020-01-01", digest(f"{MARK} 옛 행사", "2020-01-02",
                                      events=[{"title": f"{MARK} 행사", "date": "2020-01-02"}])))
        conn = app.connect(self.db)
        try:
            linked = conn.execute("UPDATE notice_events SET calendar_event_id='cal-1' WHERE notice_id=?", (nid,)).rowcount
        finally:
            conn.close()
        self.assertEqual(linked, 1)
        before = rows_with_mark(self.db)
        for apply in (False, True):
            report = purge_deleted.purge(self.db, apply=apply, notice_days=365)
            self.assertEqual((report["expired"], report["linked"]), (0, 1))
            self.assertEqual(rows_with_mark(self.db), before)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(purge_deleted.main(["--db", str(self.db), "--notice-days", "365"]), 0)
        self.assertIn("건너뛴 공지 1건", out.getvalue())

    def test_vacuum_is_separate_and_refused_while_server_runs(self):
        with self.assertRaises(ValueError):
            purge_deleted.purge(self.db, vacuum=True)
        with self.assertRaises(ValueError):  # 시험 서버가 떠 있는 포트
            purge_deleted.purge(self.db, apply=True, vacuum=True, port=self.port_in_use())

    def port_in_use(self) -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()
        self.addCleanup(s.close)
        return s.getsockname()[1]


class BackupRetentionTests(unittest.TestCase):
    def test_encrypted_backups_only_with_backup_days(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "t.sqlite3"
            app.init_db(db)
            folder = Path(tmp) / "encrypted-backups"
            folder.mkdir()
            old, new, other = folder / "family-old.sqlite3.gpg", folder / "family-new.sqlite3.gpg", folder / "note.txt"
            for f in (old, new, other):
                f.write_bytes(b"x")
            for f in (old, other):
                os.utime(f, (0, 0))
            self.assertEqual(purge_deleted.purge(db, apply=True)["backups"], 0)
            self.assertEqual(purge_deleted.purge(db, backup_days=90)["backups"], 1)
            self.assertTrue(old.exists())
            self.assertEqual(purge_deleted.purge(db, apply=True, backup_days=90)["backups"], 1)
            self.assertEqual(sorted(p.name for p in folder.iterdir()), ["family-new.sqlite3.gpg", "note.txt"])

    def test_newest_backup_is_kept_even_if_expired(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "t.sqlite3"
            app.init_db(db)
            names = ["encrypted-backups/family-a.sqlite3.gpg", "backups/b.sqlite3", "encrypted-backups/family-c.sqlite3.gpg"]
            for stamp, name in enumerate(names, 1):
                f = Path(tmp) / name
                f.parent.mkdir(exist_ok=True)
                f.write_bytes(b"x")
                os.utime(f, (stamp * 1000, stamp * 1000))
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(purge_deleted.main(["--db", str(db), "--backup-days", "90"]), 0)
            self.assertIn("지울 백업: b.sqlite3, family-a.sqlite3.gpg", out.getvalue())
            self.assertIn("남기는 백업 1개", out.getvalue())
            self.assertTrue(all((Path(tmp) / n).exists() for n in names))
            for _ in range(2):
                purge_deleted.purge(db, apply=True, backup_days=90)
                self.assertEqual([n for n in names if (Path(tmp) / n).exists()], [names[2]])

    def test_locked_database_is_reported_without_traceback(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "t.sqlite3"
            app.init_db(db)
            err = io.StringIO()
            with mock.patch.object(purge_deleted, "purge", side_effect=sqlite3.OperationalError("locked")), redirect_stderr(err):
                self.assertEqual(purge_deleted.main(["--db", str(db)]), 1)
            self.assertIn("사용 중", err.getvalue())


class VacuumTests(unittest.TestCase):
    def test_vacuum_removes_old_content_from_free_pages(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "t.sqlite3"
            app.init_db(db)
            conn = sqlite3.connect(str(db), isolation_level=None)
            conn.execute("PRAGMA secure_delete=OFF")  # 예전 서버처럼 빈 공간에 남긴다
            conn.executemany("INSERT INTO audit_log(at, login_id, action, detail) VALUES('2999-01-01','x','t',?)",
                             [(MARK * 100,)] * 50)
            conn.execute("DELETE FROM audit_log")
            conn.close()
            self.assertTrue(bytes_with_mark(db))
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                free = s.getsockname()[1]
            holder = app.connect(db)
            holder.execute("SELECT count(*) FROM audit_log").fetchone()
            with self.assertRaises(ValueError):  # 다른 연결이 DB를 열고 있다
                purge_deleted.purge(db, apply=True, vacuum=True, port=free)
            holder.close()
            purge_deleted.purge(db, apply=True)  # 기본 동작은 VACUUM 을 하지 않는다
            self.assertTrue(bytes_with_mark(db))
            purge_deleted.purge(db, apply=True, vacuum=True, port=free)
            self.assertFalse(bytes_with_mark(db))


def _has_gpg() -> bool:
    return bool(shutil.which("sh") and shutil.which("gpg"))


class EncryptedBackupTests(unittest.TestCase):
    @unittest.skipUnless(_has_gpg(), "sh·gpg 없음")
    def test_backup_is_encrypted_and_leaves_no_plaintext(self):
        script = (HERE.parent.parent / "scripts" / "backup-encrypted.sh").as_posix()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            db, out, pw = root / "family.sqlite3", root / "out", root / "pw"
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE t(v)")
            conn.execute("INSERT INTO t VALUES(?)", (MARK,))
            conn.commit()
            conn.close()
            pw.write_text("synthetic-pass-phrase", encoding="ascii")
            gnupg = root / "gnupg"
            gnupg.mkdir()
            # Windows 시험(Git Bash)에서도 돌도록 상대 경로만 쓴다
            env = {**os.environ, "MGFB_DB": "family.sqlite3", "MGFB_BACKUP_PASSFILE": "pw", "GNUPGHOME": "gnupg"}
            subprocess.run(["sh", script, "out"], cwd=tmp, env=env, check=True, capture_output=True, timeout=60)
            files = list(out.glob("*.gpg"))
            self.assertEqual(len(files), 1)
            self.assertNotIn(MARK.encode(), files[0].read_bytes())
            self.assertEqual(list(root.glob(".backup-*")), [])
            subprocess.run(["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase-file", "pw", "-o", "restore.sqlite3",
                            "-d", f"out/{files[0].name}"], cwd=tmp, env=env, check=True, capture_output=True, timeout=60)
            conn = sqlite3.connect(str(root / "restore.sqlite3"))
            try:
                self.assertEqual(conn.execute("SELECT v FROM t").fetchone()[0], MARK)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()

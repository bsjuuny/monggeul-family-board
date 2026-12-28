#!/usr/bin/env python3
"""예전에 '삭제'로 표시만 된 내용과 오래된 기록을 정리한다. 기본은 건수만 보고하고, --apply 일 때만 지운다.

    python tablet_server/tools/purge_deleted.py                      # 건수만
    python tablet_server/tools/purge_deleted.py --apply              # 삭제 표시 내용 + 오래된 작업 기록 정리
    python tablet_server/tools/purge_deleted.py --notice-days 365    # 날짜가 지난 지 365일 넘은 공지도 대상
    python tablet_server/tools/purge_deleted.py --backup-days 90     # 90일 넘은 DB 백업 파일(암호화본 포함)도 대상
    python tablet_server/tools/purge_deleted.py --apply --vacuum     # 서버를 끈 상태에서 DB 빈 공간까지 비운다

캘린더 일정과 연결된 공지는 --notice-days 대상이어도 건너뛴다(화면에서 연결을 먼저 정리).

지운 내용은 되살릴 수 없다. 건수와 백업 파일 이름만 출력한다(내용은 출력하지 않는다).
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import board_store as bs  # noqa: E402

DEFAULT_DB = Path.home() / "monggeul-family-board-data" / "family.sqlite3"


def _targets(conn: sqlite3.Connection, audit_days: int, notice_days: Optional[int]) -> Dict[str, list]:
    blank = bs.DELETED_TITLE
    deleted = [r[0] for r in conn.execute(
        "SELECT id FROM notices n WHERE deleted_at IS NOT NULL AND (title != ? OR original_text IS NOT NULL"
        " OR EXISTS (SELECT 1 FROM notice_history h WHERE h.notice_id = n.id AND h.snapshot IS NOT NULL)"
        " OR EXISTS (SELECT 1 FROM prep_items p WHERE p.notice_id = n.id)"
        " OR EXISTS (SELECT 1 FROM commute_exceptions c WHERE c.notice_id = n.id))", (blank,))]
    expired: List[str] = []
    linked: List[str] = []
    if notice_days is not None:
        limit = bs.add_days(bs.today_kst(), -notice_days)
        for nid, digest, status in conn.execute("SELECT id, digest, status FROM notices WHERE deleted_at IS NULL"):
            last = bs.notice_last_date(json.loads(digest))
            if status != "pending_analysis" and last and last < limit:
                has_link = conn.execute("SELECT 1 FROM notice_events WHERE notice_id = ? AND calendar_event_id IS NOT NULL LIMIT 1", (nid,)).fetchone()
                (linked if has_link else expired).append(nid)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=audit_days)).strftime("%Y-%m-%dT%H:%M:%S")
    manual = [(t, r[0]) for t in ("prep_items", "commute_exceptions")
              for r in conn.execute(f"SELECT id FROM {t} WHERE deleted_at IS NOT NULL AND notice_id IS NULL")]
    audit = [r[0] for r in conn.execute("SELECT id FROM audit_log WHERE at < ?", (cutoff,))]
    return {"deleted": deleted, "expired": expired, "linked": linked, "manual": manual, "audit": audit}


def _backups(folder: Path, days: Optional[int]) -> Tuple[List[Path], List[Path]]:
    """(지울 백업, 남길 백업). 기간이 지났어도 가장 새 백업 1개는 남긴다."""
    if days is None:
        return [], []
    limit = time.time() - days * 86400
    files = (list((folder / "backups").glob("*.sqlite3")) + list(folder.glob("*.before-restore-*"))
             # scripts/backup-encrypted.sh 의 기본 폴더. 다른 폴더를 지정해 만든 것은 직접 정리한다.
             + list((folder / "encrypted-backups").glob("*.sqlite3.gpg")))
    files = sorted((p for p in files if p.is_file()), key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    old = [p for p in files[1:] if p.stat().st_mtime < limit]
    return old, [p for p in files if p not in old]


def _server_running(db: Path, port: int) -> bool:
    """확인 가능한 범위: 이 기기의 서버 포트가 열려 있거나, 다른 연결이 DB를 잡고 있는 경우."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return True
    conn = sqlite3.connect(str(db), timeout=0.5, isolation_level=None)
    try:
        conn.execute("PRAGMA locking_mode=EXCLUSIVE")
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError:
        return True
    finally:
        conn.close()


def purge(db: Path, apply: bool = False, audit_days: int = 365, notice_days: Optional[int] = None,
          backup_days: Optional[int] = None, vacuum: bool = False, port: int = 8787) -> Dict[str, Any]:
    if vacuum and not apply:
        raise ValueError("--vacuum 은 --apply 와 함께 써 주세요.")
    if vacuum and _server_running(db, port):
        raise ValueError("서버가 켜져 있어요. 서버(자동 재시작 포함)를 끄고 실행해 주세요. 아무것도 지우지 않았어요.")
    uri = db.resolve().as_uri() + ("" if apply else "?mode=ro")
    conn = sqlite3.connect(uri, uri=True, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA secure_delete=ON")
        if apply:
            conn.execute("BEGIN IMMEDIATE")
        try:
            t = _targets(conn, audit_days, notice_days)
            if apply:
                stamp = bs.now_iso()
                for nid in t["expired"]:
                    conn.execute("UPDATE notices SET deleted_at=?, version=version+1, updated_at=?, updated_by='retention' WHERE id=?", (stamp, stamp, nid))
                for nid in t["deleted"] + t["expired"]:
                    bs.scrub_notice(conn, nid)
                for table, rid in t["manual"]:
                    conn.execute(f"DELETE FROM {table} WHERE id = ?", (rid,))
                conn.executemany("DELETE FROM audit_log WHERE id = ?", [(i,) for i in t["audit"]])
                conn.execute("COMMIT")
        except Exception:
            if apply:
                conn.execute("ROLLBACK")
            raise
        if vacuum:
            conn.execute("VACUUM")
        if apply:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    backups, kept = _backups(db.parent, backup_days)
    if apply:
        for p in backups:
            p.unlink()
    return {**{k: len(v) for k, v in t.items()}, "backups": len(backups),
            "backup_files": [p.name for p in backups], "kept_files": [p.name for p in kept]}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="삭제 표시 내용·오래된 기록 정리(기본은 건수만)")
    ap.add_argument("--db", default=os.environ.get("MGFB_DB", str(DEFAULT_DB)))
    ap.add_argument("--apply", action="store_true", help="실제로 지운다(되살릴 수 없음)")
    ap.add_argument("--audit-days", type=int, default=365, help="작업 기록 보유 일수")
    ap.add_argument("--notice-days", type=int, help="마지막 날짜가 이만큼 지난 공지도 지운다(기본: 안 함)")
    ap.add_argument("--backup-days", type=int, help="이만큼 지난 DB 백업 파일도 지운다(기본: 안 함)")
    ap.add_argument("--vacuum", action="store_true", help="DB를 다시 써서 빈 공간의 옛 내용까지 없앤다(--apply 와 함께, 서버를 끄고)")
    ap.add_argument("--port", type=int, default=8787, help="--vacuum 전에 서버가 떠 있는지 확인할 포트")
    args = ap.parse_args(argv)
    db = Path(args.db).expanduser()
    if not db.is_file():
        print(f"DB가 없어요: {db}", file=sys.stderr)
        return 1
    if any(v is not None and v < 1 for v in (args.audit_days, args.notice_days, args.backup_days)):
        print("일수는 1 이상이어야 해요.", file=sys.stderr)
        return 1
    try:
        c = purge(db, args.apply, args.audit_days, args.notice_days, args.backup_days, args.vacuum, args.port)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    except sqlite3.OperationalError:
        print("DB가 사용 중이라 끝내지 못했어요. 서버(자동 재시작 포함)를 끄고 다시 실행해 주세요.", file=sys.stderr)
        return 1
    print(("지웠어요" if args.apply else "지울 대상(아직 지우지 않았어요, --apply 로 실행)") +
          f": 삭제한 공지의 남은 내용 {c['deleted']}건, 기간 지난 공지 {c['expired']}건, 직접 지운 항목 {c['manual']}건,"
          f" 작업 기록 {c['audit']}건, 백업 파일 {c['backups']}개")
    if args.backup_days is not None:
        print(("지운 백업: " if args.apply else "지울 백업: ") + (", ".join(c["backup_files"]) or "없음"))
        print(f"남기는 백업 {len(c['kept_files'])}개(가장 새 것은 기간이 지나도 남겨요): " + (", ".join(c["kept_files"]) or "없음"))
    if c["linked"]:
        print(f"캘린더 일정과 연결돼 건너뛴 공지 {c['linked']}건: 화면에서 캘린더 연결을 먼저 정리한 뒤 다시 실행해 주세요.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

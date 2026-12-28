#!/data/data/com.termux/files/usr/bin/sh
# DB 전체를 암호화해 백업한다. 평문 사본은 앱 전용 폴더에만 잠깐 만들고 바로 지운다.
#   sh scripts/backup-encrypted.sh [저장할 폴더]      (Termux: pkg install gnupg)
# 복원: 서버를 끄고  gpg -d -o restore.sqlite3 family-....sqlite3.gpg
#       python tablet_server/app.py --restore-db restore.sqlite3  →  rm restore.sqlite3
# 자동 실행(cron)에서는 MGFB_BACKUP_PASSFILE 에 암호 파일 경로를 준다(권한 600, 백업 폴더 밖).
set -eu
umask 077
DB=${MGFB_DB:-$HOME/monggeul-family-board-data/family.sqlite3}
OUT=${1:-$HOME/monggeul-family-board-data/encrypted-backups}
[ -f "$DB" ] || { echo "DB가 없어요: $DB" >&2; exit 1; }
command -v gpg >/dev/null 2>&1 || { echo "gpg 가 없어요: pkg install gnupg" >&2; exit 1; }
mkdir -p "$OUT"
TMP=$(mktemp "$(dirname "$DB")/.backup-XXXXXX")
trap 'rm -f "$TMP"' EXIT INT TERM
python -c 'import sqlite3, sys
s = sqlite3.connect(sys.argv[1]); d = sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()' "$DB" "$TMP"
FILE="$OUT/family-$(date +%Y%m%d-%H%M%S).sqlite3.gpg"
if [ -n "${MGFB_BACKUP_PASSFILE:-}" ]; then
  gpg --batch --pinentry-mode loopback --passphrase-file "$MGFB_BACKUP_PASSFILE" --symmetric --cipher-algo AES256 -o "$FILE" "$TMP"
else
  gpg --symmetric --cipher-algo AES256 -o "$FILE" "$TMP"
fi
echo "암호화 백업: $FILE"

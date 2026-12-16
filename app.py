"""옐로리본 가이드 — backend.

83곳 식당 목록 · 찜/가본/메모 · 별점 리뷰 · 관리자 편집(추가·수정·숨김)을 한 곳에 담는다.
SQLite 한 파일(DATA_DIR/yr.db)에 저장하고, 변경은 BEGIN IMMEDIATE 안에서 읽고-고쳐-쓴다.

권한
- 보기·리뷰 작성: 앱을 연 사람 누구나. 사람은 앱이 붙여 주는 X-User 로 구분한다.
- 식당 추가·수정·숨김: 방장(X-User-Role=owner) 또는 방장이 발급한 코드로 등록한 관리자만.
"""

import hashlib
import io
import json
import os
import re
import sqlite3
import time
import zipfile
from pathlib import Path

from flask import Flask, Response, jsonify, request

import seed_places as SEED

try:  # 설치 파일(.zip) 사본이 스스로를 다시 내줄 수 있게 넣어 두는 원본 상자
    import bundle_source as BUNDLE_SOURCE
except Exception:  # noqa: BLE001
    BUNDLE_SOURCE = None

app = Flask(__name__)

VERSION = SEED.VERSION
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "_data"
)
DB_PATH = os.path.join(DATA_DIR, "yr.db")
BUNDLE_NAME = "yellow-ribbon.zip"
BUNDLE_PAGE = "index.html"


# ---------------------------------------------------------------- 저장소
def connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=8000")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS places(
  no INTEGER PRIMARY KEY, name TEXT NOT NULL, sub TEXT DEFAULT '', desc TEXT DEFAULT '',
  addr TEXT DEFAULT '', price TEXT DEFAULT '', badges TEXT DEFAULT '[]', note TEXT DEFAULT '',
  region TEXT DEFAULT 'near', hidden INTEGER DEFAULT 0, edited INTEGER DEFAULT 0,
  upd_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS reviews(
  id INTEGER PRIMARY KEY AUTOINCREMENT, no INTEGER NOT NULL, uid TEXT NOT NULL,
  author TEXT DEFAULT '', rating INTEGER DEFAULT 0, text TEXT DEFAULT '', ts TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_reviews_no ON reviews(no);
CREATE TABLE IF NOT EXISTS marks(
  uid TEXT NOT NULL, no INTEGER NOT NULL, liked INTEGER DEFAULT 0, visited INTEGER DEFAULT 0,
  memo TEXT DEFAULT '', ts TEXT DEFAULT '', PRIMARY KEY(uid, no)
);
CREATE TABLE IF NOT EXISTS admins(
  uid TEXT PRIMARY KEY, name TEXT DEFAULT '', added_at TEXT DEFAULT '', by_uid TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS history(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT DEFAULT '', uid TEXT DEFAULT '',
  who TEXT DEFAULT '', action TEXT DEFAULT '', target TEXT DEFAULT '', detail TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS app_visitors(
  user_id TEXT PRIMARY KEY, name TEXT DEFAULT '', role TEXT DEFAULT '',
  first_seen REAL DEFAULT 0, last_seen REAL DEFAULT 0
);
"""


def get_meta(conn, key, default=""):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row["v"] if row else default


def set_meta(conn, key, value):
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (key, str(value)))


def seed_fingerprint():
    raw = json.dumps([[p["no"], p["name"], p["sub"], p["desc"], p["addr"], p["price"],
                       p["badges"], p["note"], p["region"]] for p in SEED.PLACES],
                     ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def ensure_seeded(conn):
    conn.executescript(SCHEMA)
    fp = seed_fingerprint()
    if get_meta(conn, "seed_fp") == fp:
        return
    with conn:  # 한 트랜잭션
        for p in SEED.PLACES:
            row = conn.execute("SELECT edited FROM places WHERE no=?", (p["no"],)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO places(no,name,sub,desc,addr,price,badges,note,region,hidden,edited,upd_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,0,0,?)",
                    (p["no"], p["name"], p["sub"], p["desc"], p["addr"], p["price"],
                     json.dumps(p["badges"], ensure_ascii=False), p["note"], p["region"], now()))
            elif not row["edited"]:
                conn.execute(
                    "UPDATE places SET name=?,sub=?,desc=?,addr=?,price=?,badges=?,note=?,region=?"
                    " WHERE no=? AND edited=0",
                    (p["name"], p["sub"], p["desc"], p["addr"], p["price"],
                     json.dumps(p["badges"], ensure_ascii=False), p["note"], p["region"], p["no"]))
        set_meta(conn, "seed_fp", fp)
        set_meta(conn, "version", VERSION)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def uid_of():
    return (request.headers.get("X-User") or "").strip()[:80]


def role_of():
    return (request.headers.get("X-User-Role") or "").strip().lower()


def is_owner():
    return role_of() == "owner"


# ---------------------------------------------------------------- 사용자 수 (방장만)
# 정상 호출(owner·member)이 올 때마다 사람별로 한 줄씩 남긴다. 익명(viewer)은 넣지 않는다.
def record_visitor(conn, uid, role, name=""):
    uid = (uid or "").strip()
    if not uid or role not in ("owner", "member"):
        return
    ts = time.time()
    try:
        conn.execute(
            "INSERT INTO app_visitors(user_id,name,role,first_seen,last_seen) VALUES(?,?,?,?,?)"
            " ON CONFLICT(user_id) DO UPDATE SET last_seen=excluded.last_seen,"
            " role=CASE WHEN app_visitors.role='owner' THEN 'owner' ELSE excluded.role END,"
            " name=CASE WHEN excluded.name!='' THEN excluded.name ELSE app_visitors.name END",
            (uid, (name or "").strip()[:24], role, ts, ts),
        )
        conn.commit()
    except sqlite3.OperationalError:
        pass


def owner_stats(conn):
    """방장 화면에만 내려 줄 사용자 수. total_users = 본인 포함, member_users = 본인 외."""
    rows = conn.execute("SELECT user_id, role FROM app_visitors").fetchall()
    members = sum(1 for r in rows if (r["role"] or "") != "owner")
    return {"total_users": len(rows), "member_users": members}


def seed_app_visitors(conn):
    """처음 한 번: 이 앱을 이미 쓰던 사람(리뷰·찜·관리자·기록의 uid)을 사용자 수에 채운다."""
    if get_meta(conn, "migr_app_visitors") == "1":
        return
    uids = set()
    for table in ("reviews", "marks", "admins", "history"):
        try:
            for r in conn.execute("SELECT DISTINCT uid FROM %s WHERE uid<>''" % table):
                if r["uid"]:
                    uids.add(r["uid"])
        except sqlite3.OperationalError:
            continue
    ts = time.time()
    for uid in uids:
        try:
            conn.execute(
                "INSERT INTO app_visitors(user_id,name,role,first_seen,last_seen)"
                " VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO NOTHING",
                (uid, "", "member", ts, ts),
            )
        except sqlite3.OperationalError:
            pass
    set_meta(conn, "migr_app_visitors", "1")
    conn.commit()


@app.before_request
def _touch_app_visitor():
    """이 앱을 여는 정상 호출마다 그 사람을 사용자 수에 남긴다 (익명은 빠진다)."""
    if not request.path.startswith("/api/"):
        return None
    uid = uid_of()
    role = role_of()
    if not uid or role not in ("owner", "member"):
        return None
    try:
        conn = connect()
        try:
            ensure_seeded(conn)
            record_visitor(conn, uid, role)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001  (사용자 수 기록 때문에 요청을 막지 않는다)
        pass
    return None


def is_admin(conn, uid):
    if is_owner():
        return True
    if not uid:
        return False
    return conn.execute("SELECT 1 FROM admins WHERE uid=?", (uid,)).fetchone() is not None


def admin_name(conn, uid):
    row = conn.execute("SELECT name FROM admins WHERE uid=?", (uid,)).fetchone()
    return (row["name"] if row else "") or ""


def log(conn, uid, who, action, target, detail=""):
    conn.execute("INSERT INTO history(ts,uid,who,action,target,detail) VALUES(?,?,?,?,?,?)",
                 (now(), uid, who, action, target, detail))


# ---------------------------------------------------------------- 값 다듬기
def min_price(price_text):
    """'1.5만원(점심에는 …)', '7천원 ~ 2.8만원', '라떼 3.9천원' → 시작가(원)."""
    s = (price_text or "").replace(",", "")
    found = []
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(만원|천원)", s):
        try:
            v = float(num)
        except ValueError:
            continue
        found.append(int(v * 10000) if unit == "만원" else int(v * 1000))
    return min(found) if found else 0


def place_payload(row, review_counts, admin):
    item = {
        "no": row["no"],
        "name": row["name"],
        "sub": row["sub"],
        "desc": row["desc"],
        "addr": row["addr"],
        "price": row["price"],
        "badges": json.loads(row["badges"] or "[]"),
        "note": row["note"],
        "region": row["region"],
        "minPrice": min_price(row["price"]),
        "hidden": int(row["hidden"] or 0),
        "rc": review_counts.get(row["no"], (0, 0))[0],
        "ravg": review_counts.get(row["no"], (0, 0))[1],
    }
    if admin:
        item["edited"] = int(row["edited"] or 0)
        item["updAt"] = row["upd_at"] or ""
    return item


def review_counts(conn):
    out = {}
    for r in conn.execute("SELECT no, COUNT(*) c, AVG(rating) a FROM reviews GROUP BY no"):
        out[r["no"]] = (r["c"], round(r["a"] or 0, 1))
    return out


# ---------------------------------------------------------------- 읽기
@app.get("/api/load")
def api_load():
    """앱을 열 때마다 처음 받는 값. 누구에게나 같은 내용(숨김 여부만 표시)."""
    conn = connect()
    try:
        ensure_seeded(conn)
        rc = review_counts(conn)
        rows = conn.execute("SELECT * FROM places WHERE no>0 ORDER BY no").fetchall()
        counts = {}
        for r in conn.execute(
                "SELECT region, COUNT(*) c FROM places WHERE hidden=0 GROUP BY region"):
            counts[r["region"]] = r["c"]
        counts["all"] = sum(counts.values())
        regions = [{"key": k, "label": lb, "count": counts.get(k, 0)} for k, lb, _lo, _hi in SEED.REGIONS]
        total_reviews = conn.execute("SELECT COUNT(*) c FROM reviews").fetchone()["c"]
        return jsonify(
            ok=True,
            version=VERSION,
            edition=SEED.EDITION,
            regions=regions,
            total=counts["all"],
            places=[place_payload(r, rc, False) for r in rows],
            preface=SEED.PREFACE,
            updates=SEED.UPDATES,
            reviewTotal=total_reviews,
        )
    finally:
        conn.close()


@app.get("/api/me")
def api_me():
    """이 사람의 기록(찜·가본·메모)과 권한."""
    conn = connect()
    try:
        ensure_seeded(conn)
        uid = uid_of()
        marks = {}
        mine = []
        if uid:
            for r in conn.execute("SELECT * FROM marks WHERE uid=?", (uid,)):
                marks[str(r["no"])] = {"liked": int(r["liked"] or 0),
                                       "visited": int(r["visited"] or 0),
                                       "memo": r["memo"] or ""}
            for r in conn.execute("SELECT id,no,rating,text,ts FROM reviews WHERE uid=? ORDER BY id DESC", (uid,)):
                mine.append({"id": r["id"], "no": r["no"], "rating": r["rating"],
                             "text": r["text"], "ts": r["ts"]})
        admin = is_admin(conn, uid)
        if is_owner():
            seed_app_visitors(conn)
            record_visitor(conn, uid, "owner")
        elif role_of() == "member":
            record_visitor(conn, uid, "member")
        return jsonify(ok=True, uid=uid, role=role_of() or ("owner" if is_owner() else "member"),
                       isOwner=is_owner(), isAdmin=admin, adminName=admin_name(conn, uid),
                       marks=marks, myReviews=mine, version=VERSION,
                       **({"owner_stats": owner_stats(conn)} if is_owner() else {}))
    finally:
        conn.close()


@app.get("/api/reviews")
def api_reviews():
    conn = connect()
    try:
        ensure_seeded(conn)
        try:
            no = int(request.args.get("no") or 0)
        except ValueError:
            no = 0
        uid = uid_of()
        rows = conn.execute(
            "SELECT id,no,uid,author,rating,text,ts FROM reviews WHERE no=? ORDER BY id DESC LIMIT 200",
            (no,)).fetchall()
        items = []
        for r in rows:
            name = r["author"] or "익명"
            items.append({"id": r["id"], "author": name, "rating": r["rating"], "text": r["text"],
                          "ts": r["ts"], "mine": bool(uid) and r["uid"] == uid,
                          "adminMine": bool(uid) and r["uid"] == uid})
        avg = conn.execute("SELECT COUNT(*) c, AVG(rating) a FROM reviews WHERE no=?", (no,)).fetchone()
        return jsonify(ok=True, no=no, items=items, count=avg["c"], avg=round(avg["a"] or 0, 1))
    finally:
        conn.close()


# ---------------------------------------------------------------- 쓰기
@app.post("/api/mark")
def api_mark():
    uid = uid_of()
    if not uid:
        return jsonify(ok=False, error="no_user"), 400
    body = request.get_json(silent=True) or {}
    try:
        no = int(body.get("no") or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="bad_no"), 400
    conn = connect()
    try:
        ensure_seeded(conn)
        if not conn.execute("SELECT 1 FROM places WHERE no=?", (no,)).fetchone():
            return jsonify(ok=False, error="no_place"), 404
        with conn:
            row = conn.execute("SELECT * FROM marks WHERE uid=? AND no=?", (uid, no)).fetchone()
            liked = int(row["liked"]) if row else 0
            visited = int(row["visited"]) if row else 0
            memo = (row["memo"] if row else "") or ""
            if "liked" in body:
                liked = 1 if body.get("liked") else 0
            if "visited" in body:
                visited = 1 if body.get("visited") else 0
            if "memo" in body:
                memo = str(body.get("memo") or "")[:300]
            conn.execute(
                "INSERT INTO marks(uid,no,liked,visited,memo,ts) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(uid,no) DO UPDATE SET liked=excluded.liked,"
                " visited=excluded.visited, memo=excluded.memo, ts=excluded.ts",
                (uid, no, liked, visited, memo, now()))
        return jsonify(ok=True, no=no, liked=liked, visited=visited, memo=memo)
    finally:
        conn.close()


@app.post("/api/reviews")
def api_reviews_add():
    uid = uid_of()
    if not uid:
        return jsonify(ok=False, error="no_user"), 400
    body = request.get_json(silent=True) or {}
    try:
        no = int(body.get("no") or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="bad_no"), 400
    try:
        rating = int(body.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0
    rating = max(1, min(5, rating)) if rating else 0
    text = str(body.get("text") or "").strip()[:300]
    author = str(body.get("author") or "").strip()[:20]
    if not text and not rating:
        return jsonify(ok=False, error="empty"), 400
    conn = connect()
    try:
        ensure_seeded(conn)
        if not conn.execute("SELECT 1 FROM places WHERE no=?", (no,)).fetchone():
            return jsonify(ok=False, error="no_place"), 404
        with conn:
            cur = conn.execute(
                "INSERT INTO reviews(no,uid,author,rating,text,ts) VALUES(?,?,?,?,?,?)",
                (no, uid, author, rating, text, now()))
            rid = cur.lastrowid
        return jsonify(ok=True, id=rid, no=no, author=author or "익명",
                       rating=rating, text=text, ts=now())
    finally:
        conn.close()


@app.post("/api/reviews/delete")
def api_reviews_delete():
    uid = uid_of()
    if not uid:
        return jsonify(ok=False, error="no_user"), 400
    body = request.get_json(silent=True) or {}
    try:
        rid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="bad_id"), 400
    conn = connect()
    try:
        ensure_seeded(conn)
        row = conn.execute("SELECT uid FROM reviews WHERE id=?", (rid,)).fetchone()
        if not row:
            return jsonify(ok=False, error="no_review"), 404
        if row["uid"] != uid and not is_admin(conn, uid):
            return jsonify(ok=False, error="forbidden"), 403
        with conn:
            conn.execute("DELETE FROM reviews WHERE id=?", (rid,))
        return jsonify(ok=True)
    finally:
        conn.close()


# ---------------------------------------------------------------- 관리자
def current_code(conn):
    code = get_meta(conn, "admin_code")
    if not code:
        code = "%06d" % (int(hashlib.sha256((get_meta(conn, "seed") + VERSION +
                                             str(time.time())).encode()).hexdigest()[:8], 16) % 1000000)
        set_meta(conn, "admin_code", code)
        conn.commit()
    return code


@app.get("/api/admin/code")
def api_admin_code():
    """방장만: 관리자 등록 코드를 발급·확인."""
    if not is_owner():
        return jsonify(ok=False, error="forbidden"), 403
    conn = connect()
    try:
        ensure_seeded(conn)
        code = current_code(conn)
        admins = [{"name": r["name"] or "관리자", "at": r["added_at"]}
                  for r in conn.execute("SELECT name, added_at FROM admins ORDER BY added_at")]
        return jsonify(ok=True, code=code, admins=admins)
    finally:
        conn.close()


@app.post("/api/admin/code")
def api_admin_code_new():
    """방장만: 코드를 새로 발급(이전 코드 폐기)."""
    if not is_owner():
        return jsonify(ok=False, error="forbidden"), 403
    conn = connect()
    try:
        ensure_seeded(conn)
        code = "%06d" % (int(hashlib.sha256(str(time.time()).encode()).hexdigest()[:8], 16) % 1000000)
        with conn:
            set_meta(conn, "admin_code", code)
            log(conn, uid_of(), "방장", "코드 발급", "관리자 코드", "")
        return jsonify(ok=True, code=code)
    finally:
        conn.close()


@app.post("/api/admin/join")
def api_admin_join():
    """코드를 아는 사람(정준영)을 관리자로 등록."""
    uid = uid_of()
    if not uid:
        return jsonify(ok=False, error="no_user"), 400
    body = request.get_json(silent=True) or {}
    code = re.sub(r"\D", "", str(body.get("code") or ""))
    name = str(body.get("name") or "").strip()[:20] or "관리자"
    conn = connect()
    try:
        ensure_seeded(conn)
        if not code or code != current_code(conn):
            return jsonify(ok=False, error="bad_code"), 403
        with conn:
            conn.execute(
                "INSERT INTO admins(uid,name,added_at,by_uid) VALUES(?,?,?,?)"
                " ON CONFLICT(uid) DO UPDATE SET name=excluded.name",
                (uid, name, now(), "code"))
            log(conn, uid, name, "관리자 등록", "코드", "")
        return jsonify(ok=True, isAdmin=True, name=name)
    finally:
        conn.close()


PLACE_FIELDS = ("name", "sub", "desc", "addr", "price", "note", "region")


@app.post("/api/admin/place")
def api_admin_place():
    uid = uid_of()
    conn = connect()
    try:
        ensure_seeded(conn)
        if not is_admin(conn, uid):
            return jsonify(ok=False, error="forbidden"), 403
        body = request.get_json(silent=True) or {}
        action = str(body.get("action") or "save")
        who = admin_name(conn, uid) or ("방장" if is_owner() else "관리자")
        if action in ("hide", "show", "delete"):
            try:
                no = int(body.get("no") or 0)
            except (TypeError, ValueError):
                return jsonify(ok=False, error="bad_no"), 400
            row = conn.execute("SELECT name FROM places WHERE no=?", (no,)).fetchone()
            if not row:
                return jsonify(ok=False, error="no_place"), 404
            with conn:
                if action == "delete":
                    conn.execute("DELETE FROM places WHERE no=?", (no,))
                    log(conn, uid, who, "삭제", "%s(%d)" % (row["name"], no), "")
                else:
                    hidden = 1 if action == "hide" else 0
                    conn.execute("UPDATE places SET hidden=?, edited=1, upd_at=? WHERE no=?",
                                 (hidden, now(), no))
                    log(conn, uid, who, "숨김" if hidden else "다시 표시",
                        "%s(%d)" % (row["name"], no), "")
            return jsonify(ok=True, no=no, hidden=(1 if action == "hide" else 0))

        # save: 새 식당 또는 기존 식당 수정
        try:
            no = int(body.get("no") or 0)
        except (TypeError, ValueError):
            no = 0
        name = str(body.get("name") or "").strip()[:60]
        if not name:
            return jsonify(ok=False, error="no_name"), 400
        values = {k: str(body.get(k) or "").strip()[:400] for k in PLACE_FIELDS}
        values["name"] = name
        badges = [b for b in (body.get("badges") or []) if b in ("blue", "michelin")]
        region = values.get("region") or "near"
        if region not in [r[0] for r in SEED.REGIONS]:
            region = "near"
        if no <= 0:  # 새 식당 — 번호는 가장 큰 번호 다음
            top = conn.execute("SELECT MAX(no) m FROM places").fetchone()["m"] or 0
            no = int(top) + 1
            with conn:
                conn.execute(
                    "INSERT INTO places(no,name,sub,desc,addr,price,badges,note,region,hidden,edited,upd_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,0,1,?)",
                    (no, name, values["sub"], values["desc"], values["addr"], values["price"],
                     json.dumps(badges, ensure_ascii=False), values["note"], region, now()))
                log(conn, uid, who, "추가", name, "번호 %d" % no)
            return jsonify(ok=True, no=no)
        if not conn.execute("SELECT 1 FROM places WHERE no=?", (no,)).fetchone():
            return jsonify(ok=False, error="no_place"), 404
        with conn:
            conn.execute(
                "UPDATE places SET name=?,sub=?,desc=?,addr=?,price=?,badges=?,note=?,region=?,"
                " edited=1, upd_at=? WHERE no=?",
                (name, values["sub"], values["desc"], values["addr"], values["price"],
                 json.dumps(badges, ensure_ascii=False), values["note"], region, now(), no))
            log(conn, uid, who, "수정", name, "번호 %d" % no)
        return jsonify(ok=True, no=no)
    finally:
        conn.close()


@app.get("/api/admin/history")
def api_admin_history():
    uid = uid_of()
    conn = connect()
    try:
        ensure_seeded(conn)
        if not is_admin(conn, uid):
            return jsonify(ok=False, error="forbidden"), 403
        rows = conn.execute(
            "SELECT ts,who,action,target,detail FROM history ORDER BY id DESC LIMIT 40").fetchall()
        return jsonify(ok=True, items=[dict(r) for r in rows])
    finally:
        conn.close()


# ---------------------------------------------------------------- 설치 파일
def bundle_files_from_disk(root):
    out = []
    for name in ("app.py", "seed_places.py", "bundle_source.py", "index.html", "README.md"):
        p = root / name
        if p.exists():
            out.append((name, p))
    return out


def bundle_bytes_from_source():
    files = {}
    if BUNDLE_SOURCE is None:
        return files
    for name in getattr(BUNDLE_SOURCE, "NAMES", []):
        try:
            files[name] = BUNDLE_SOURCE.read(name)
        except Exception:  # noqa: BLE001
            continue
    return files


@app.get("/api/bundle")
def api_bundle():
    root = Path(__file__).resolve().parent
    buf = io.BytesIO()
    written = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name, path in bundle_files_from_disk(root):
            zf.writestr(name, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
            written.append(name)
        for name, data in sorted(bundle_bytes_from_source().items()):
            if name in written:
                continue
            zf.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
            written.append(name)
    if BUNDLE_PAGE not in written or "app.py" not in written:
        return jsonify(ok=False, message="설치 파일로 담을 원본을 찾지 못했어요."), 500
    return Response(buf.getvalue(), mimetype="application/zip",
                    headers={"Content-Disposition": "attachment; filename=%s" % BUNDLE_NAME,
                             "Cache-Control": "no-store"})


@app.get("/api/health")
def api_health():
    conn = connect()
    try:
        ensure_seeded(conn)
        n = conn.execute("SELECT COUNT(*) c FROM places").fetchone()["c"]
        return jsonify(ok=True, version=VERSION, places=n,
                       reviews=conn.execute("SELECT COUNT(*) c FROM reviews").fetchone()["c"])
    finally:
        conn.close()


with app.app_context():
    try:
        _c = connect()
        ensure_seeded(_c)
        _c.close()
    except Exception:  # noqa: BLE001
        pass

if __name__ == "__main__":
    app.run(port=5077, debug=False)

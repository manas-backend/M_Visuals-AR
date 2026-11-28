"""WebAR platforma - backend (FastAPI).

Vazifalari:
  * administrator uchun login (JWT)
  * loyihalar (albomlar) va ularning rasm-video juftliklari (targets)
  * targets.mind faylini qabul qilish (brauzerda kompilyatsiya qilinadi)
  * videolarni FFmpeg bilan siqish (H.264, faststart) va saqlash
  * saqlash: mahalliy disk yoki Cloudflare R2 (S3 mos)
  * QR-kod (SVG / PNG)
  * admin va mijoz (skayner) sahifalarini berish
"""
from __future__ import annotations

import asyncio
import hmac
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import jwt
import qrcode
import qrcode.image.svg
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------
# Sozlamalar (.env yoki muhit o'zgaruvchilari)
# --------------------------------------------------------------------------
def _load_env_file() -> None:
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env_file()

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "changeme")
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")  # masalan https://ar.domen.uz
DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "data")).resolve()
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "500"))
MAX_TARGETS = int(os.environ.get("MAX_TARGETS", "100"))
TOKEN_HOURS = int(os.environ.get("TOKEN_HOURS", "12"))

R2_ENDPOINT = os.environ.get("R2_ENDPOINT", "")  # https://<account>.r2.cloudflarestorage.com
R2_BUCKET = os.environ.get("R2_BUCKET", "")
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_PUBLIC_URL = os.environ.get("R2_PUBLIC_URL", "").rstrip("/")  # https://cdn.domen.uz
USE_R2 = all([R2_ENDPOINT, R2_BUCKET, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_PUBLIC_URL])

MEDIA_DIR = DATA_DIR / "media"
TMP_DIR = DATA_DIR / "tmp"
for d in (DATA_DIR, MEDIA_DIR, TMP_DIR):
    d.mkdir(parents=True, exist_ok=True)

# JWT sirini diskda saqlaymiz - server qayta yoqilsa ham tokenlar yaroqli qoladi
_secret_file = DATA_DIR / ".jwt_secret"
if not _secret_file.exists():
    _secret_file.write_text(secrets.token_hex(32))
    os.chmod(_secret_file, 0o600)
JWT_SECRET = os.environ.get("JWT_SECRET") or _secret_file.read_text().strip()

if ADMIN_PASSWORD == "changeme":
    print("!! OGOHLANTIRISH: ADMIN_PASSWORD o'rnatilmagan (standart 'changeme'). .env faylida o'zgartiring!")


# --------------------------------------------------------------------------
# Ma'lumotlar bazasi (SQLite)
# --------------------------------------------------------------------------
DB_PATH = DATA_DIR / "webar.db"


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                slug TEXT NOT NULL UNIQUE,
                created_at INTEGER NOT NULL,
                version INTEGER NOT NULL DEFAULT 0,
                mind_key TEXT
            );
            CREATE TABLE IF NOT EXISTS targets (
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                idx INTEGER NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                aspect REAL NOT NULL,
                video_key TEXT,
                PRIMARY KEY (project_id, idx)
            );
            """
        )
        cols = [r[1] for r in c.execute("PRAGMA table_info(targets)").fetchall()]
        if "image_key" not in cols:
            c.execute("ALTER TABLE targets ADD COLUMN image_key TEXT")


init_db()


# --------------------------------------------------------------------------
# Saqlash (disk yoki R2)
# --------------------------------------------------------------------------
_s3 = None


def _s3_client():
    global _s3
    if _s3 is None:
        import boto3

        _s3 = boto3.client(
            "s3",
            endpoint_url=R2_ENDPOINT,
            aws_access_key_id=R2_ACCESS_KEY_ID,
            aws_secret_access_key=R2_SECRET_ACCESS_KEY,
            region_name="auto",
        )
    return _s3


def store_file(src: Path, key: str, content_type: str) -> None:
    """Faylni saqlash joyiga qo'yadi (src o'chiriladi)."""
    if USE_R2:
        _s3_client().upload_file(
            str(src),
            R2_BUCKET,
            key,
            ExtraArgs={"ContentType": content_type, "CacheControl": "public, max-age=31536000, immutable"},
        )
        src.unlink(missing_ok=True)
    else:
        dst = MEDIA_DIR / key
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), dst)


def delete_prefix(prefix: str) -> None:
    if USE_R2:
        s3 = _s3_client()
        resp = s3.list_objects_v2(Bucket=R2_BUCKET, Prefix=prefix)
        objs = [{"Key": o["Key"]} for o in resp.get("Contents", [])]
        if objs:
            s3.delete_objects(Bucket=R2_BUCKET, Delete={"Objects": objs})
    else:
        shutil.rmtree(MEDIA_DIR / prefix.rstrip("/"), ignore_errors=True)


def public_media_url(key: str, version: int, request: Request) -> str:
    if USE_R2:
        return f"{R2_PUBLIC_URL}/{key}?v={version}"
    return f"{base_url(request)}/media/{key}?v={version}"


def base_url(request: Request) -> str:
    if BASE_URL:
        return BASE_URL
    # Nginx orqasida X-Forwarded-* sarlavhalari bilan to'g'ri ishlaydi
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc))
    return f"{proto}://{host}"


# --------------------------------------------------------------------------
# Autentifikatsiya
# --------------------------------------------------------------------------
def make_token() -> str:
    now = int(time.time())
    return jwt.encode({"sub": "admin", "iat": now, "exp": now + TOKEN_HOURS * 3600}, JWT_SECRET, algorithm="HS256")


def require_admin(request: Request) -> None:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(401, "Kirish talab qilinadi")
    try:
        jwt.decode(auth[7:], JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "Token yaroqsiz yoki muddati tugagan")


# --------------------------------------------------------------------------
# Yordamchi funksiyalar
# --------------------------------------------------------------------------
def new_slug() -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"  # chalkash belgilarsiz (l, i, o, 0, 1)
    return "".join(secrets.choice(alphabet) for _ in range(8))


async def save_upload(up: UploadFile, dst: Path, limit_mb: int) -> int:
    size = 0
    limit = limit_mb * 1024 * 1024
    with open(dst, "wb") as f:
        while chunk := await up.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                f.close()
                dst.unlink(missing_ok=True)
                raise HTTPException(413, f"Fayl {limit_mb} MB dan katta")
            f.write(chunk)
    return size


def _run_ffmpeg(cmd: list[str]) -> tuple[int, str]:
    import subprocess

    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900)
    except FileNotFoundError:
        raise HTTPException(
            500,
            "FFmpeg topilmadi. Uni o'rnating (Windows: 'winget install Gyan.FFmpeg', Ubuntu: 'sudo apt install ffmpeg'), "
            "so'ng terminalni va serverni qayta ishga tushiring.",
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(422, "Videoni siqish juda uzoq davom etdi")
    return r.returncode, r.stderr.decode("utf-8", "ignore")[-400:]


async def compress_video(src: Path, dst: Path) -> None:
    """Videoni mobil brauzer uchun optimallashtiradi: H.264, AAC, faststart."""
    cmd = [
        "ffmpeg", "-y", "-i", str(src),
        "-vf", "scale='min(720,iw)':-2",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
        "-maxrate", "1800k", "-bufsize", "3600k",
        "-profile:v", "main", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k", "-ac", "2",
        "-movflags", "+faststart",
        str(dst),
    ]
    # Oqimda ishlatamiz: Windows da asyncio subprocess ishlamasligi mumkin
    code, tail = await asyncio.to_thread(_run_ffmpeg, cmd)
    if code != 0 or not dst.exists():
        # Ba'zi videolarda audio oqimi yo'q yoki nostandart bo'ladi - audiosiz qayta urinib ko'ramiz
        cmd2 = [c for c in cmd if c not in ("-c:a", "aac", "-b:a", "96k", "-ac", "2")]
        cmd2.insert(-1, "-an")
        code, tail = await asyncio.to_thread(_run_ffmpeg, cmd2)
        if code != 0 or not dst.exists():
            raise HTTPException(422, f"Videoni siqib bo'lmadi (FFmpeg): {tail}")


def get_project(c: sqlite3.Connection, pid: int) -> sqlite3.Row:
    row = c.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
    if not row:
        raise HTTPException(404, "Loyiha topilmadi")
    return row


def project_summary(c: sqlite3.Connection, row: sqlite3.Row, request: Request) -> dict:
    t = c.execute(
        "SELECT COUNT(*) n, SUM(video_key IS NOT NULL) v FROM targets WHERE project_id = ?", (row["id"],)
    ).fetchone()
    total, ready = t["n"] or 0, t["v"] or 0
    return {
        "id": row["id"],
        "name": row["name"],
        "slug": row["slug"],
        "created_at": row["created_at"],
        "targets": total,
        "videos_ready": ready,
        "ready": bool(row["mind_key"]) and total > 0 and total == ready,
        "url": f"{base_url(request)}/v/{row['slug']}",
    }


# --------------------------------------------------------------------------
# Ilova
# --------------------------------------------------------------------------
app = FastAPI(title="WebAR platforma", docs_url=None, redoc_url=None, openapi_url=None)


class LoginBody(BaseModel):
    password: str


class ProjectBody(BaseModel):
    name: str


@app.post("/api/login")
async def login(body: LoginBody):
    if not hmac.compare_digest(body.password.encode(), ADMIN_PASSWORD.encode()):
        await asyncio.sleep(1.0)  # brute-force'ni sekinlashtirish
        raise HTTPException(401, "Parol noto'g'ri")
    return {"token": make_token(), "expires_in": TOKEN_HOURS * 3600}


@app.get("/api/projects", dependencies=[Depends(require_admin)])
def list_projects(request: Request):
    with db() as c:
        rows = c.execute("SELECT * FROM projects ORDER BY id DESC").fetchall()
        return [project_summary(c, r, request) for r in rows]


@app.post("/api/projects", dependencies=[Depends(require_admin)])
def create_project(body: ProjectBody, request: Request):
    name = body.name.strip()
    if not name or len(name) > 120:
        raise HTTPException(400, "Albom nomi 1-120 belgidan iborat bo'lishi kerak")
    with db() as c:
        for _ in range(10):
            slug = new_slug()
            try:
                cur = c.execute(
                    "INSERT INTO projects (name, slug, created_at) VALUES (?, ?, ?)", (name, slug, int(time.time()))
                )
                break
            except sqlite3.IntegrityError:
                continue
        else:
            raise HTTPException(500, "Slug yaratib bo'lmadi")
        return project_summary(c, get_project(c, cur.lastrowid), request)


class RenameBody(BaseModel):
    name: str


@app.get("/api/projects/{pid}", dependencies=[Depends(require_admin)])
def get_project_detail(pid: int, request: Request):
    with db() as c:
        row = get_project(c, pid)
        targets = c.execute(
            "SELECT idx, label, aspect, image_key, video_key FROM targets WHERE project_id = ? ORDER BY idx", (pid,)
        ).fetchall()
    v = row["version"]
    return {
        "id": row["id"],
        "name": row["name"],
        "slug": row["slug"],
        "targets": [
            {
                "index": t["idx"],
                "label": t["label"] or f"Rasm #{t['idx'] + 1}",
                "image_url": public_media_url(t["image_key"], v, request) if t["image_key"] else None, "video_url": public_media_url(t["video_key"], v, request) if t["video_key"] else None,
            }
            for t in targets
        ],
    }


@app.patch("/api/projects/{pid}", dependencies=[Depends(require_admin)])
def rename_project(pid: int, body: RenameBody):
    name = body.name.strip()
    if not name or len(name) > 120:
        raise HTTPException(400, "Albom nomi 1-120 belgidan iborat bo'lishi kerak")
    with db() as c:
        get_project(c, pid)
        c.execute("UPDATE projects SET name = ? WHERE id = ?", (name, pid))
    return {"ok": True}


@app.delete("/api/projects/{pid}", dependencies=[Depends(require_admin)])
def delete_project(pid: int):
    with db() as c:
        row = get_project(c, pid)
        c.execute("DELETE FROM projects WHERE id = ?", (pid,))
    delete_prefix(f"{row['slug']}/")
    return {"ok": True}


@app.post("/api/projects/{pid}/targets", dependencies=[Depends(require_admin)])
async def upload_targets(
    pid: int,
    mind: UploadFile = File(...),
    aspects: str = Form(...),  # JSON: [h/w, ...] - har bir rasm uchun
    labels: str = Form("[]"),  # JSON: fayl nomlari
):
    """targets.mind faylini qabul qiladi va targetlar ro'yxatini (qayta) yaratadi."""
    try:
        aspects_l = [float(a) for a in json.loads(aspects)]
        labels_l = [str(x)[:120] for x in json.loads(labels)]
    except (ValueError, TypeError):
        raise HTTPException(400, "aspects/labels noto'g'ri JSON")
    if not aspects_l or len(aspects_l) > MAX_TARGETS:
        raise HTTPException(400, f"Rasmlar soni 1..{MAX_TARGETS} bo'lishi kerak")
    if any(not (0.05 < a < 20) for a in aspects_l):
        raise HTTPException(400, "Rasm nisbati noto'g'ri")
    labels_l += [""] * (len(aspects_l) - len(labels_l))

    with db() as c:
        row = get_project(c, pid)
    tmp = TMP_DIR / f"{secrets.token_hex(8)}.mind"
    try:
        await save_upload(mind, tmp, MAX_UPLOAD_MB)
        key = f"{row['slug']}/targets.mind"
        await asyncio.to_thread(store_file, tmp, key, "application/octet-stream")
    finally:
        tmp.unlink(missing_ok=True)

    with db() as c:
        c.execute("DELETE FROM targets WHERE project_id = ?", (pid,))
        c.executemany(
            "INSERT INTO targets (project_id, idx, label, aspect) VALUES (?, ?, ?, ?)",
            [(pid, i, labels_l[i], a) for i, a in enumerate(aspects_l)],
        )
        c.execute("UPDATE projects SET mind_key = ?, version = ? WHERE id = ?", (key, int(time.time()), pid))
    return {"ok": True, "targets": len(aspects_l)}


@app.post("/api/projects/{pid}/images/{idx}", dependencies=[Depends(require_admin)])
async def upload_target_image(pid: int, idx: int, image: UploadFile = File(...)):
    """Targetning asl rasm nusxasini saqlaydi (keyinchalik qayta kompilyatsiya qilish uchun)."""
    with db() as c:
        row = get_project(c, pid)
        t = c.execute("SELECT 1 FROM targets WHERE project_id = ? AND idx = ?", (pid, idx)).fetchone()
        if not t:
            raise HTTPException(404, "Target topilmadi")
    tmp = TMP_DIR / f"{secrets.token_hex(8)}.png"
    try:
        await save_upload(image, tmp, MAX_UPLOAD_MB)
        key = f"{row['slug']}/img_{idx:03d}.png"
        await asyncio.to_thread(store_file, tmp, key, "image/png")
    finally:
        tmp.unlink(missing_ok=True)
    orig_name = (image.filename or f"rasm_{idx+1}.png")[:120]
    with db() as c:
        c.execute("UPDATE targets SET image_key = ?, label = ? WHERE project_id = ? AND idx = ?", (key, orig_name, pid, idx))
        c.execute("UPDATE projects SET version = ? WHERE id = ?", (int(time.time()), pid))
    return {"ok": True}


@app.put("/api/projects/{pid}/mind", dependencies=[Depends(require_admin)])
async def replace_mind_only(
    pid: int,
    mind: UploadFile = File(...),
    aspects: str = Form(...),
    labels: str = Form(...),
    old_indices: str = Form("[]"),
):
    """Mavjud videolar o'chirilmagan holda faqat yangilangan targets.mind va nisbatlarni saqlaydi."""
    aspects_l = [float(a) for a in json.loads(aspects)]
    labels_l = [str(x)[:120] for x in json.loads(labels)]
    old_idx_l = [int(x) for x in json.loads(old_indices)]
    if len(old_idx_l) < len(aspects_l):
        old_idx_l += [-1] * (len(aspects_l) - len(old_idx_l))
    with db() as c:
        row = get_project(c, pid)
    tmp = TMP_DIR / f"{secrets.token_hex(8)}.mind"
    try:
        await save_upload(mind, tmp, MAX_UPLOAD_MB)
        key = f"{row['slug']}/targets.mind"
        await asyncio.to_thread(store_file, tmp, key, "application/octet-stream")
    finally:
        tmp.unlink(missing_ok=True)
    with db() as c:
        old_rows = c.execute("SELECT idx, image_key, video_key FROM targets WHERE project_id = ?", (pid,)).fetchall()
        old_map = {r["idx"]: (r["image_key"], r["video_key"]) for r in old_rows}
        c.execute("DELETE FROM targets WHERE project_id = ?", (pid,))
        for i, (asp, lbl, src_i) in enumerate(zip(aspects_l, labels_l, old_idx_l)):
            img_k, vid_k = old_map.get(src_i, (None, None))
            c.execute(
                "INSERT INTO targets (project_id, idx, label, aspect, image_key, video_key) VALUES (?, ?, ?, ?, ?, ?)",
                (pid, i, lbl, asp, img_k, vid_k),
            )
        c.execute("UPDATE projects SET mind_key = ?, version = ? WHERE id = ?", (key, int(time.time()), pid))
    return {"ok": True}


@app.post("/api/projects/{pid}/videos/{idx}", dependencies=[Depends(require_admin)])
async def upload_video(pid: int, idx: int, video: UploadFile = File(...)):
    """Bitta targetga video biriktiradi: serverda FFmpeg bilan siqadi va saqlaydi."""
    with db() as c:
        row = get_project(c, pid)
        t = c.execute("SELECT 1 FROM targets WHERE project_id = ? AND idx = ?", (pid, idx)).fetchone()
        if not t:
            raise HTTPException(404, "Bunday target yo'q - avval targets.mind ni yuklang")
    raw = TMP_DIR / f"{secrets.token_hex(8)}.upload"
    out = TMP_DIR / f"{secrets.token_hex(8)}.mp4"
    try:
        size_in = await save_upload(video, raw, MAX_UPLOAD_MB)
        await compress_video(raw, out)
        size_out = out.stat().st_size
        key = f"{row['slug']}/{idx:03d}.mp4"
        await asyncio.to_thread(store_file, out, key, "video/mp4")
    finally:
        raw.unlink(missing_ok=True)
        out.unlink(missing_ok=True)
    with db() as c:
        c.execute("UPDATE targets SET video_key = ? WHERE project_id = ? AND idx = ?", (key, pid, idx))
        c.execute("UPDATE projects SET version = ? WHERE id = ?", (int(time.time()), pid))
    return {"ok": True, "bytes_in": size_in, "bytes_out": size_out}


def _make_qr(url: str, fmt: str) -> Response:
    if fmt == "svg":
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_Q, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
        buf = io.BytesIO()
        img.save(buf)
        return Response(buf.getvalue(), media_type="image/svg+xml")
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_Q, box_size=24, border=3)
    qr.add_data(url)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png")


@app.get("/api/projects/{pid}/qr.{fmt}", dependencies=[Depends(require_admin)])
def project_qr(pid: int, fmt: str, request: Request):
    if fmt not in ("svg", "png"):
        raise HTTPException(404)
    with db() as c:
        row = get_project(c, pid)
    return _make_qr(f"{base_url(request)}/v/{row['slug']}", fmt)


@app.get("/api/p/{slug}")
def public_project(slug: str, request: Request):
    """Mijoz skayneri uchun ochiq ma'lumot."""
    if not re.fullmatch(r"[a-z0-9]{4,32}", slug):
        raise HTTPException(404)
    with db() as c:
        row = c.execute("SELECT * FROM projects WHERE slug = ?", (slug,)).fetchone()
        if not row or not row["mind_key"]:
            raise HTTPException(404, "Albom topilmadi")
        targets = c.execute(
            "SELECT idx, label, aspect, image_key, video_key FROM targets WHERE project_id = ? ORDER BY idx", (row["id"],)
        ).fetchall()
    v = row["version"]
    return Response(
        json.dumps(
            {
                "name": row["name"],
                "mind_url": public_media_url(row["mind_key"], v, request),
                "targets": [
                    {
                        "index": t["idx"],
                        "label": t["label"],
                        "aspect": t["aspect"],
                        "image_url": public_media_url(t["image_key"], v, request) if t["image_key"] else None, "video_url": public_media_url(t["video_key"], v, request) if t["video_key"] else None,
                    }
                    for t in targets
                ],
            }
        ),
        media_type="application/json",
        headers={"Cache-Control": "no-cache"},
    )


# --------------------------------------------------------------------------
# Sahifalar va statik fayllar
# --------------------------------------------------------------------------
@app.get("/")
def index():
    return RedirectResponse("/admin")


@app.get("/admin")
def admin_page():
    return FileResponse(ROOT / "static" / "admin.html", headers={"Cache-Control": "no-cache"})


@app.get("/v/{slug}")
def viewer_page(slug: str):
    return FileResponse(ROOT / "static" / "viewer.html", headers={"Cache-Control": "no-cache"})


class CachedStatic(StaticFiles):
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "public, max-age=86400"
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp


app.mount("/media", CachedStatic(directory=MEDIA_DIR), name="media")
app.mount("/static", CachedStatic(directory=ROOT / "static"), name="static")

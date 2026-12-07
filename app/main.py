"""CardCatalog -- a library for the business cards you collect at conventions.

Run it on your own box and reach it over Tailscale. Everyone in the household
gets a profile; the artists themselves are shared, so when your partner scans a
card you both picked up, you add theirs instead of scanning it again, while
your wish lists, interest levels and notes stay your own. Each person has their
own read-only share link.
"""
import os
import secrets
import time

from fastapi import FastAPI, Request, UploadFile, File, HTTPException
from PIL import Image
from fastapi.responses import (HTMLResponse, RedirectResponse, JSONResponse,
                               PlainTextResponse, FileResponse, Response)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import db, exporter, importer, images, ocr, staging
from .db import (INTEREST_LABELS, PRIORITY_LABELS, STATUS_LABELS, STATUSES,
                 UPLOAD_DIR)

HERE = os.path.dirname(os.path.abspath(__file__))
IMPORT_STAGING = os.path.join(db.DATA_DIR, "import-staging")
PROFILE_COOKIE = "cc_profile"
COOKIE_YEARS = 60 * 60 * 24 * 365 * 2

app = FastAPI(title="CardCatalog", docs_url=None, redoc_url=None)
templates = Jinja2Templates(directory=os.path.join(HERE, "templates"))


@app.on_event("startup")
def _startup():
    db.init_db()
    os.makedirs(IMPORT_STAGING, exist_ok=True)
    staging.sweep()
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    _sweep_staging()


app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")


# ---------------------------------------------------------------- helpers

def _sweep_staging():
    """Drop staged CSVs older than an hour -- an abandoned import shouldn't linger."""
    cutoff = time.time() - 3600
    if not os.path.isdir(IMPORT_STAGING):
        return
    for fn in os.listdir(IMPORT_STAGING):
        path = os.path.join(IMPORT_STAGING, fn)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


def _profile(request, conn):
    """Whose library this request is for, or None if nobody has been chosen.

    A household of one shouldn't have to pick, so a single profile is used
    without asking. Beyond that the cookie decides, and an unknown or deleted
    id falls back to the picker rather than silently showing someone else's
    cards.
    """
    raw = request.cookies.get(PROFILE_COOKIE)
    if raw:
        found = db.get_profile(conn, _int_or(raw, 0))
        if found is not None:
            return found
    rows = db.all_profiles(conn)
    return rows[0] if len(rows) == 1 else None


def _to_picker():
    return RedirectResponse("/profiles", status_code=303)


def _ctx(request, **extra):
    base = {
        "request": request,
        "interest_labels": INTEREST_LABELS,
        "priority_labels": PRIORITY_LABELS,
        "status_labels": STATUS_LABELS,
        "statuses": STATUSES,
        "thumb": images.thumb_name,
        "profile": None,
        "profiles": [],
    }
    base.update(extra)
    return base


def _ctx_p(request, conn, profile, **extra):
    """Page context that knows whose library is on screen."""
    extra.setdefault("profile", profile)
    extra.setdefault("profiles", db.all_profiles(conn))
    return _ctx(request, **extra)


def _artist_rows(conn, profile_id, q="", tag="", interest="", sort="name"):
    """One person's library. The per-person columns come from the membership
    row, so two people can hold the same card and disagree about it."""
    sql = ["SELECT a.*, pa.interest, pa.notes, pa.met_at, pa.met_on, pa.booth",
           "FROM artists a",
           "JOIN profile_artists pa ON pa.artist_id = a.id AND pa.profile_id = ?"]
    params = [profile_id]
    where = []
    if tag:
        sql.append("JOIN artist_tags at ON at.artist_id = a.id "
                   "JOIN tags t ON t.id = at.tag_id")
        where.append("t.name = ?")
        params.append(tag.lower())
    if q:
        where.append("(a.name LIKE ? OR a.shop_name LIKE ? OR a.handle LIKE ? "
                     "OR pa.notes LIKE ? OR pa.met_at LIKE ?)")
        params += [f"%{q}%"] * 5
    if interest:
        where.append("pa.interest = ?")
        params.append(int(interest))
    if where:
        sql.append("WHERE " + " AND ".join(where))
    order = {
        "name": "a.name COLLATE NOCASE",
        "interest": "pa.interest, a.name COLLATE NOCASE",
        "recent": "pa.added_at DESC, a.id DESC",
        "con": "pa.met_at COLLATE NOCASE, a.name COLLATE NOCASE",
    }.get(sort, "a.name COLLATE NOCASE")
    sql.append("GROUP BY a.id ORDER BY " + order)

    rows = []
    for a in conn.execute(" ".join(sql), params).fetchall():
        agg = conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(price), 0) s FROM wishlist_items "
            "WHERE artist_id=? AND profile_id=? AND status='want'",
            (a["id"], profile_id)).fetchone()
        rows.append({
            "a": a,
            "tags": db.artist_tags(conn, a["id"]),
            "links": db.artist_links(conn, a["id"]),
            "want_count": agg["n"],
            "want_total": agg["s"],
            "also": db.holders(conn, a["id"], exclude=profile_id),
        })
    return rows


def _form_links(form):
    labels = form.getlist("link_label")
    urls = form.getlist("link_url")
    return list(zip(labels + [""] * len(urls), urls))[:len(urls)]


def _int_or(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _wants_autocrop(form):
    """True unless the form explicitly turned auto-crop off.

    A cleared checkbox posts nothing, so the template pairs it with a hidden
    "0"; presence of the checkbox's own "1" is what counts. Callers that send
    no autocrop field at all (the API, older clients) get the default: on.
    """
    values = form.getlist("autocrop")
    if not values:
        return True
    return "1" in values


async def _incoming_photo(form, side, auto_crop):
    """The new image for one side, if the form carries one.

    Returns {name, full, crop} or None. A staged token wins: it is the photo
    the user has already seen and possibly re-cropped by hand, so it is used
    exactly as rendered rather than auto-cropped a second time. A plain file
    upload (no JavaScript) still works and is auto-cropped on the way in.

    The untouched original is stored alongside the crop, and the corners it
    was cut at are recorded, so the crop can be reopened and redone later.
    """
    token = (form.get(f"{side}_token") or "").strip()
    if token and staging.valid_token(token):
        rendered, _cropped = staging.render(token)
        if rendered is not None:
            meta = staging._read_meta(token) or {}
            # Reopened from a photo already in storage? Keep that master copy
            # rather than re-encoding it on every re-crop.
            kept = meta.get("source") or ""
            if kept and images.load_upload(kept) is None:
                kept = ""
            full = kept or images.store_original(staging.load_original(token))
            shot = {"name": images.store_image(rendered), "full": full,
                    "crop": db.crop_json(meta.get("quad"), meta.get("rotate"))}
            staging.discard(token)
            return shot
        staging.discard(token)
    upload = form.get(f"card_{side}")
    if hasattr(upload, "read"):
        raw = await upload.read()
        if raw:
            name, _cropped = images.save_card_image(raw, auto_crop)
            if name:
                return {"name": name,
                        "full": images.store_original(images.decode(raw)),
                        "crop": ""}
    return None


def _price_or_none(value):
    value = (value or "").strip().replace("$", "").replace(",", "")
    if not value:
        return None
    try:
        return round(float(value), 2)
    except ValueError:
        return None


# ---------------------------------------------------------------- library

@app.get("/", response_class=HTMLResponse)
def index(request: Request, q: str = "", tag: str = "", interest: str = "",
          sort: str = "name", view: str = "grid"):
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        rows = _artist_rows(conn, me["id"], q, tag, interest, sort)
        totals = conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(price),0) s FROM wishlist_items "
            "WHERE status='want' AND profile_id=?", (me["id"],)).fetchone()
        mine = conn.execute("SELECT COUNT(*) c FROM profile_artists WHERE profile_id=?",
                            (me["id"],)).fetchone()["c"]
        return templates.TemplateResponse(request, "index.html", _ctx_p(
            request, conn, me, rows=rows, tags=db.all_tags(conn, me["id"]),
            q=q, tag=tag, interest=interest, sort=sort, view=view,
            artist_count=mine,
            pool_count=len(db.elsewhere_in_pool(conn, me["id"], limit=999)),
            want_count=totals["n"], want_total=totals["s"],
        ))


@app.get("/artists/new", response_class=HTMLResponse)
def artist_new(request: Request):
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        return templates.TemplateResponse(request, "artist_form.html", _ctx_p(
            request, conn, me, artist=None, mine=None, tags=[], links=[],
            all_tags=db.all_tags(conn)))


@app.get("/artists/{artist_id}", response_class=HTMLResponse)
def artist_detail(request: Request, artist_id: int):
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        a = conn.execute("SELECT * FROM artists WHERE id=?", (artist_id,)).fetchone()
        if not a:
            raise HTTPException(404, "No such artist")
        mine = db.membership(conn, me["id"], artist_id)
        items = conn.execute(
            "SELECT * FROM wishlist_items WHERE artist_id=? AND profile_id=? "
            "ORDER BY CASE status WHEN 'want' THEN 0 ELSE 1 END, priority, id",
            (artist_id, me["id"])).fetchall()
        open_total = sum(i["price"] or 0 for i in items if i["status"] == "want")
        return templates.TemplateResponse(request, "artist.html", _ctx_p(
            request, conn, me, a=a, mine=mine,
            also=db.holders(conn, artist_id, exclude=me["id"]),
            tags=db.artist_tags(conn, artist_id),
            links=db.artist_links(conn, artist_id), items=items,
            open_total=open_total))


@app.get("/artists/{artist_id}/edit", response_class=HTMLResponse)
def artist_edit(request: Request, artist_id: int):
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        a = conn.execute("SELECT * FROM artists WHERE id=?", (artist_id,)).fetchone()
        if not a:
            raise HTTPException(404, "No such artist")
        mine = db.membership(conn, me["id"], artist_id)
        if mine is None:
            return RedirectResponse(f"/artists/{artist_id}", status_code=303)
        return templates.TemplateResponse(request, "artist_form.html", _ctx_p(
            request, conn, me, artist=a, mine=mine,
            also=db.holders(conn, artist_id, exclude=me["id"]),
            tags=db.artist_tags(conn, artist_id),
            links=db.artist_links(conn, artist_id), all_tags=db.all_tags(conn)))


@app.post("/artists")
async def artist_create(request: Request):
    form = await request.form()
    name = (form.get("name") or "").strip()
    if not name:
        return RedirectResponse("/artists/new?error=name", status_code=303)

    auto_crop = _wants_autocrop(form)
    front = await _incoming_photo(form, "front", auto_crop)
    back = await _incoming_photo(form, "back", auto_crop)

    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        cur = conn.execute(
            "INSERT INTO artists (name, shop_name, handle, card_front, card_back, "
            "front_full, back_full, front_crop, back_crop, ocr_text) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (name, (form.get("shop_name") or "").strip(),
             (form.get("handle") or "").strip().lstrip("@"),
             (front or {}).get("name", ""), (back or {}).get("name", ""),
             (front or {}).get("full", ""), (back or {}).get("full", ""),
             (front or {}).get("crop", ""), (back or {}).get("crop", ""),
             (form.get("ocr_text") or "").strip()))
        artist_id = cur.lastrowid
        db.add_to_library(
            conn, me["id"], artist_id,
            interest=_int_or(form.get("interest"), 2),
            notes=(form.get("notes") or "").strip(),
            met_at=(form.get("met_at") or "").strip(),
            met_on=(form.get("met_on") or "").strip(),
            booth=(form.get("booth") or "").strip())
        db.set_artist_tags(conn, artist_id, importer._split_tags(form.get("tags") or ""))
        db.set_artist_links(conn, artist_id, _form_links(form))
    return RedirectResponse(f"/artists/{artist_id}", status_code=303)


@app.post("/artists/{artist_id}")
async def artist_update(request: Request, artist_id: int):
    form = await request.form()
    name = (form.get("name") or "").strip()
    if not name:
        return RedirectResponse(f"/artists/{artist_id}/edit?error=name", status_code=303)

    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        a = conn.execute("SELECT * FROM artists WHERE id=?", (artist_id,)).fetchone()
        if not a:
            raise HTTPException(404, "No such artist")
        if db.membership(conn, me["id"], artist_id) is None:
            # Not your card. Editing it would change it for whoever does hold it.
            return RedirectResponse(f"/artists/{artist_id}", status_code=303)

        auto_crop = _wants_autocrop(form)
        photo = {"front": {"name": a["card_front"], "full": a["front_full"],
                           "crop": a["front_crop"]},
                 "back": {"name": a["card_back"], "full": a["back_full"],
                          "crop": a["back_crop"]}}
        for side in ("front", "back"):
            was = photo[side]
            shot = await _incoming_photo(form, side, auto_crop)
            if shot:
                # Only unlink what the new shot actually replaces -- a re-crop
                # reuses the same original, and deleting it would throw away
                # the thing that makes the next re-crop possible.
                if was["name"] != shot["name"]:
                    images.delete_card_image(was["name"])
                if was["full"] and was["full"] != shot["full"]:
                    images.delete_card_image(was["full"])
                photo[side] = shot
            elif form.get(f"remove_card_{side}"):
                images.delete_card_image(was["name"])
                images.delete_card_image(was["full"])
                photo[side] = {"name": "", "full": "", "crop": ""}

        conn.execute(
            "UPDATE artists SET name=?, shop_name=?, handle=?, card_front=?, "
            "card_back=?, front_full=?, back_full=?, front_crop=?, back_crop=?, "
            "updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (name, (form.get("shop_name") or "").strip(),
             (form.get("handle") or "").strip().lstrip("@"),
             photo["front"]["name"], photo["back"]["name"],
             photo["front"]["full"], photo["back"]["full"],
             photo["front"]["crop"], photo["back"]["crop"], artist_id))
        db.update_membership(
            conn, me["id"], artist_id,
            interest=_int_or(form.get("interest"), 2),
            notes=(form.get("notes") or "").strip(),
            met_at=(form.get("met_at") or "").strip(),
            met_on=(form.get("met_on") or "").strip(),
            booth=(form.get("booth") or "").strip())
        db.set_artist_tags(conn, artist_id, importer._split_tags(form.get("tags") or ""))
        db.set_artist_links(conn, artist_id, _form_links(form))
    return RedirectResponse(f"/artists/{artist_id}", status_code=303)


@app.post("/artists/{artist_id}/delete")
def artist_delete(request: Request, artist_id: int):
    """Take this artist out of *your* library.

    The card itself only disappears when nobody else holds it. Deleting your
    copy must never delete your partner's.
    """
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        for filename in db.remove_from_library(conn, me["id"], artist_id):
            images.delete_card_image(filename)
    return RedirectResponse("/", status_code=303)


@app.post("/artists/{artist_id}/adopt")
def artist_adopt(request: Request, artist_id: int):
    """Add a card someone else on this server already scanned."""
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        if conn.execute("SELECT 1 FROM artists WHERE id=?", (artist_id,)).fetchone():
            db.add_to_library(conn, me["id"], artist_id)
    return RedirectResponse(f"/artists/{artist_id}", status_code=303)


@app.get("/shared", response_class=HTMLResponse)
def shared_pool(request: Request, q: str = ""):
    """Cards the other people here hold that you don't."""
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        found = db.elsewhere_in_pool(conn, me["id"], q.strip(), limit=200)
        rows = [{"a": a, "tags": db.artist_tags(conn, a["id"]),
                 "who": db.holders(conn, a["id"])} for a in found]
        return templates.TemplateResponse(request, "shared.html", _ctx_p(
            request, conn, me, rows=rows, q=q))


@app.get("/api/pool")
def api_pool(request: Request, q: str = ""):
    """Used by the add-card form to say 'someone already scanned this one'."""
    q = q.strip()
    if len(q) < 3:
        return JSONResponse({"matches": []})
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return JSONResponse({"matches": []})
        out = []
        for a in db.elsewhere_in_pool(conn, me["id"], q, limit=5):
            out.append({
                "id": a["id"], "name": a["name"], "handle": a["handle"],
                "shop_name": a["shop_name"],
                "thumb": images.thumb_name(a["card_front"]),
                "who": [w["name"] for w in db.holders(conn, a["id"])],
            })
        return JSONResponse({"matches": out})


# ---------------------------------------------------------------- wishlist

@app.get("/wishlist", response_class=HTMLResponse)
def wishlist(request: Request, status: str = "want", sort: str = "priority",
             con: str = "", budget: str = ""):
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        where, params = ["i.profile_id = ?"], [me["id"]]
        if status and status != "all":
            where.append("i.status = ?")
            params.append(status)
        if con:
            where.append("i.target_con = ?")
            params.append(con)
        clause = "WHERE " + " AND ".join(where)
        order = {
            "priority": "i.priority, a.name COLLATE NOCASE",
            "price_desc": "i.price IS NULL, i.price DESC",
            "price_asc": "i.price IS NULL, i.price ASC",
            "artist": "a.name COLLATE NOCASE, i.priority",
        }.get(sort, "i.priority, a.name COLLATE NOCASE")

        items = conn.execute(
            f"SELECT i.*, a.name AS artist, a.card_front, a.handle "
            f"FROM wishlist_items i JOIN artists a ON a.id = i.artist_id "
            f"{clause} ORDER BY {order}", params).fetchall()
        total = sum(i["price"] or 0 for i in items)
        unpriced = sum(1 for i in items if i["price"] is None)
        cons = [r["target_con"] for r in conn.execute(
            "SELECT DISTINCT target_con FROM wishlist_items "
            "WHERE target_con <> '' AND profile_id=? ORDER BY target_con",
            (me["id"],))]
        return templates.TemplateResponse(request, "wishlist.html", _ctx_p(
            request, conn, me, items=items, total=total, unpriced=unpriced,
            status=status, sort=sort, con=con, cons=cons,
            budget=_price_or_none(budget), share_token=me["share_token"]))


@app.post("/artists/{artist_id}/items")
async def item_create(request: Request, artist_id: int):
    form = await request.form()
    title = (form.get("title") or "").strip()
    if not title:
        return RedirectResponse(f"/artists/{artist_id}?error=title", status_code=303)
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        db.add_to_library(conn, me["id"], artist_id)
        conn.execute(
            "INSERT INTO wishlist_items (profile_id, artist_id, title, url, price, "
            "priority, status, target_con, notes) VALUES (?,?,?,?,?,?,?,?,?)",
            (me["id"], artist_id, title, (form.get("url") or "").strip(),
             _price_or_none(form.get("price")), _int_or(form.get("priority"), 2),
             (form.get("status") or "want"), (form.get("target_con") or "").strip(),
             (form.get("notes") or "").strip()))
    return RedirectResponse(f"/artists/{artist_id}", status_code=303)


@app.post("/items/{item_id}")
async def item_update(request: Request, item_id: int):
    form = await request.form()
    back = form.get("back") or "/wishlist"
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        row = conn.execute(
            "SELECT artist_id FROM wishlist_items WHERE id=? AND profile_id=?",
            (item_id, me["id"])).fetchone()
        if not row:
            raise HTTPException(404, "No such item")
        conn.execute(
            "UPDATE wishlist_items SET title=?, url=?, price=?, priority=?, status=?, "
            "target_con=?, notes=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            ((form.get("title") or "").strip(), (form.get("url") or "").strip(),
             _price_or_none(form.get("price")), _int_or(form.get("priority"), 2),
             (form.get("status") or "want"), (form.get("target_con") or "").strip(),
             (form.get("notes") or "").strip(), item_id))
    return RedirectResponse(back, status_code=303)


@app.post("/items/{item_id}/status")
async def item_status(request: Request, item_id: int):
    form = await request.form()
    status = form.get("status") or "want"
    if status not in STATUSES:
        status = "want"
    back = form.get("back") or "/wishlist"
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        conn.execute("UPDATE wishlist_items SET status=?, "
                     "updated_at=CURRENT_TIMESTAMP WHERE id=? AND profile_id=?",
                     (status, item_id, me["id"]))
    return RedirectResponse(back, status_code=303)


@app.post("/items/{item_id}/delete")
async def item_delete(request: Request, item_id: int):
    form = await request.form()
    back = form.get("back") or "/wishlist"
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        conn.execute("DELETE FROM wishlist_items WHERE id=? AND profile_id=?",
                     (item_id, me["id"]))
    return RedirectResponse(back, status_code=303)


# ---------------------------------------------------------------- tags

@app.get("/tags", response_class=HTMLResponse)
def tags_page(request: Request):
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        return templates.TemplateResponse(request, "tags.html", _ctx_p(
            request, conn, me, tags=db.all_tags(conn, me["id"])))


@app.post("/tags/{tag_id}/rename")
async def tag_rename(request: Request, tag_id: int):
    form = await request.form()
    new = (form.get("name") or "").strip().lower()
    with db.db() as conn:
        if new:
            existing = conn.execute("SELECT id FROM tags WHERE name=? AND id<>?",
                                    (new, tag_id)).fetchone()
            if existing:
                # Merge into the tag that already owns this name.
                conn.execute(
                    "UPDATE OR IGNORE artist_tags SET tag_id=? WHERE tag_id=?",
                    (existing["id"], tag_id))
                conn.execute("DELETE FROM artist_tags WHERE tag_id=?", (tag_id,))
                conn.execute("DELETE FROM tags WHERE id=?", (tag_id,))
            else:
                conn.execute("UPDATE tags SET name=? WHERE id=?", (new, tag_id))
    return RedirectResponse("/tags", status_code=303)


@app.post("/tags/{tag_id}/delete")
def tag_delete(tag_id: int):
    with db.db() as conn:
        conn.execute("DELETE FROM tags WHERE id=?", (tag_id,))
    return RedirectResponse("/tags", status_code=303)


# ---------------------------------------------------------------- OCR

# Below this, a crop is still worth offering but not worth trusting silently.
SHAKY_CROP = 0.62


def _side_payload(token):
    """Current state of a staged photo, for the browser's crop editor."""
    meta = (staging._read_meta(token)
            or {"quad": None, "rotate": 0, "confidence": 0.0})
    original = staging.load_original(token)
    rendered, cropped = staging.render(token)
    return {
        "token": token,
        "quad": meta["quad"],
        "rotate": meta["rotate"],
        "cropped": cropped,
        # Detection confidence, so the browser can say when the crop is worth
        # a second look rather than presenting every guess as a fact.
        "confidence": round(meta["confidence"], 3),
        "unsure": bool(cropped and meta["quad"] is not None
                       and meta["confidence"] < SHAKY_CROP),
        "width": original.width if original else 0,
        "height": original.height if original else 0,
        "original_url": f"/staging/{token}/original.jpg",
        "crop_url": f"/staging/{token}/crop.jpg",
        "crop_w": rendered.width if rendered else 0,
        "crop_h": rendered.height if rendered else 0,
    }


@app.post("/scan")
async def scan_endpoint(request: Request):
    """Stage one or both sides of a card, auto-crop, read them, merge.

    The originals are kept server-side so the corners can be adjusted
    afterwards without re-uploading, and the response describes where the card
    was found so the browser can draw draggable corners over the photo.
    """
    form = await request.form()
    auto_crop = _wants_autocrop(form)

    uploads = {}
    for side in ("front", "back"):
        up = form.get(side)
        if hasattr(up, "read"):
            uploads[side] = up
    if not uploads and hasattr(form.get("card"), "read"):
        uploads["front"] = form.get("card")
    if not uploads:
        return JSONResponse({"error": "no image supplied"}, status_code=400)

    staging.sweep()
    readings, sides = {}, {}
    for side, up in uploads.items():
        raw = await up.read()
        if not raw:
            continue
        if len(raw) > 25 * 1024 * 1024:
            sides[side] = {"error": "image too large (25MB max)"}
            continue
        staged = staging.stage(raw, auto_crop)
        if staged is None:
            sides[side] = {"error": "could not read that image"}
            continue
        # Drop any photo this side had staged earlier in the same sitting.
        previous = form.get(f"{side}_token")
        if previous and previous != staged["token"]:
            staging.discard(previous)

        rendered, _cropped = staging.render(staged["token"])
        readings[side] = ocr.read_card(images.encode_jpeg(rendered))
        sides[side] = _side_payload(staged["token"])

    merged = ocr.merge_sides(readings.get("front"), readings.get("back"))
    if merged is None:
        return JSONResponse({"error": "no readable image", "sides": sides},
                            status_code=400)
    merged["sides"] = sides
    merged["ocr_available"] = ocr.OCR_AVAILABLE
    return JSONResponse(merged)


# Older single-field callers posted to /ocr; keep that working.
@app.post("/ocr")
async def ocr_endpoint(request: Request):
    return await scan_endpoint(request)


@app.post("/recrop")
async def recrop_endpoint(request: Request):
    """Re-cut a staged photo at corners the user dragged, or rotate it."""
    body = await request.json()
    token = (body or {}).get("token") or ""
    if not staging.valid_token(token) or staging.load_original(token) is None:
        return JSONResponse({"error": "that photo is no longer staged"},
                            status_code=404)
    # An explicit null means "use the whole photo"; leaving the key out
    # altogether means "leave the corners alone" -- which is what the rotate
    # button sends.
    quad = body["quad"] if "quad" in body else staging.get_quad(token)
    rotate = body.get("rotate")
    # Corners a person dragged are not a guess, however shaky the detector's
    # own attempt was, so they clear the "worth a check" warning.
    confidence = 1.0 if body.get("source") == "manual" else None
    if not staging.set_crop(token, quad, rotate, confidence):
        return JSONResponse({"error": "those corners don't make sense"},
                            status_code=400)
    return JSONResponse(_side_payload(token))


@app.post("/artists/{artist_id}/restage/{side}")
def restage_saved(request: Request, artist_id: int, side: str):
    """Reopen a saved card's original photo in the crop editor.

    This is what keeping the full photo buys: months later the crop can be
    redone from the real shot rather than from an already-cropped copy.
    """
    if side not in ("front", "back"):
        raise HTTPException(404, "No such side")
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return JSONResponse({"error": "pick a profile first"}, status_code=403)
        a = conn.execute("SELECT * FROM artists WHERE id=?", (artist_id,)).fetchone()
        if not a or db.membership(conn, me["id"], artist_id) is None:
            raise HTTPException(404, "No such artist")
        original = images.load_upload(a["%s_full" % side])
        if original is None:
            return JSONResponse(
                {"error": "the original photo for this side wasn't kept -- "
                          "cards added before originals were stored only have "
                          "the crop. Take a new photo to re-crop."},
                status_code=404)
        quad, rotate = db.read_crop(a["%s_crop" % side])
    staging.sweep()
    token = staging.stage_image(original, quad, rotate,
                                source=a["%s_full" % side])
    if token is None:
        return JSONResponse({"error": "could not reopen that photo"},
                            status_code=500)
    return JSONResponse(_side_payload(token))


@app.post("/unstage")
async def unstage_endpoint(request: Request):
    """Forget a staged photo -- the user removed it before saving."""
    body = await request.json()
    staging.discard((body or {}).get("token") or "")
    return JSONResponse({"ok": True})


@app.get("/staging/{token}/{what}.jpg")
def staging_image(token: str, what: str):
    if what not in ("original", "crop") or not staging.valid_token(token):
        raise HTTPException(404, "Not found")
    img = (staging.load_original(token) if what == "original"
           else staging.render(token)[0])
    if img is None:
        raise HTTPException(404, "Not found")
    preview = img.copy()
    preview.thumbnail((1100, 1100), Image.LANCZOS)
    return Response(content=images.encode_jpeg(preview, 82),
                    media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- import

@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request):
    return templates.TemplateResponse(request, "import.html", _ctx(
        request, stage="upload", fields=importer.TARGET_FIELDS,
        field_labels=importer.FIELD_LABELS))


@app.post("/import/preview", response_class=HTMLResponse)
async def import_preview(request: Request, csv_file: UploadFile = File(...)):
    raw = await csv_file.read()
    if not raw:
        return RedirectResponse("/import?error=empty", status_code=303)
    headers, rows, mapping = importer.sniff(raw)
    if not headers:
        return RedirectResponse("/import?error=parse", status_code=303)

    _sweep_staging()
    token = secrets.token_urlsafe(10)
    with open(os.path.join(IMPORT_STAGING, f"{token}.csv"), "wb") as fh:
        fh.write(raw)

    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        summary = importer.do_import(conn, headers, rows, mapping, me["id"],
                                     dry_run=True)

    return templates.TemplateResponse(request, "import.html", _ctx(
        request, stage="map", token=token, headers=headers,
        rows=rows[:12], row_count=len(rows), mapping=mapping,
        fields=importer.TARGET_FIELDS, field_labels=importer.FIELD_LABELS,
        summary=summary, filename=csv_file.filename))


@app.post("/import/commit", response_class=HTMLResponse)
async def import_commit(request: Request):
    form = await request.form()
    token = (form.get("token") or "").strip()
    # Token is generated server-side; refuse anything that isn't that shape.
    if not token or not token.replace("-", "").replace("_", "").isalnum():
        return RedirectResponse("/import?error=token", status_code=303)
    path = os.path.join(IMPORT_STAGING, f"{token}.csv")
    if not os.path.exists(path):
        return RedirectResponse("/import?error=expired", status_code=303)

    with open(path, "rb") as fh:
        raw = fh.read()
    headers, rows, _guess = importer.sniff(raw)
    mapping = {}
    for key, value in form.items():
        if key.startswith("col_") and value:
            mapping[key[4:]] = value

    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        summary = importer.do_import(conn, headers, rows, mapping, me["id"])
    os.remove(path)

    return templates.TemplateResponse(request, "import.html", _ctx(
        request, stage="done", summary=summary, row_count=len(rows)))


# ---------------------------------------------------------------- export

@app.get("/export/{which}.csv")
def export(request: Request, which: str, status: str = "want"):
    makers = {
        "sheet": lambda c, p: exporter.sheet_csv(c, p),
        "artists": lambda c, p: exporter.artists_csv(c, p),
        "wishlist": lambda c, p: exporter.wishlist_csv(c, p, status),
        "mywishlist": lambda c, p: exporter.mywishlist_csv(c, p),
    }
    if which not in makers:
        raise HTTPException(404, "Unknown export")
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        body = makers[which](conn, me["id"])
        stem = db.slugify(me["name"])
    return PlainTextResponse(body, media_type="text/csv", headers={
        "Content-Disposition":
            f'attachment; filename="cardcatalog-{stem}-{which}.csv"'})


@app.get("/export", response_class=HTMLResponse)
def export_page(request: Request):
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        return templates.TemplateResponse(request, "export.html", _ctx_p(
            request, conn, me, share_token=me["share_token"]))


# ---------------------------------------------------------------- sharing

@app.post("/share/rotate")
def share_rotate(request: Request):
    with db.db() as conn:
        me = _profile(request, conn)
        if me is None:
            return _to_picker()
        conn.execute("UPDATE profiles SET share_token=? WHERE id=?",
                     (secrets.token_urlsafe(12), me["id"]))
    return RedirectResponse("/export", status_code=303)


@app.get("/share/{token}", response_class=HTMLResponse)
def share_view(request: Request, token: str):
    """One person's open wants, read-only. Each profile has its own link, so
    handing yours out never exposes anyone else's library."""
    with db.db() as conn:
        owner = None
        for candidate in db.all_profiles(conn):
            if secrets.compare_digest(token, candidate["share_token"]):
                owner = candidate
                break
        if owner is None:
            raise HTTPException(404, "Not found")
        rows = conn.execute(
            "SELECT i.*, a.name AS artist, a.id AS aid, a.handle, a.card_front "
            "FROM wishlist_items i JOIN artists a ON a.id = i.artist_id "
            "WHERE i.status='want' AND i.profile_id=? "
            "ORDER BY i.priority, a.name COLLATE NOCASE, i.title",
            (owner["id"],)).fetchall()
        grouped = {}
        for r in rows:
            grouped.setdefault((r["aid"], r["artist"], r["handle"]), []).append(r)
        artist_links = {
            aid: db.artist_links(conn, aid) for (aid, _n, _h) in grouped
        }
        return templates.TemplateResponse(request, "share.html", _ctx(
            request, grouped=grouped, artist_links=artist_links, owner=owner,
            total=sum(r["price"] or 0 for r in rows), count=len(rows)))


# ---------------------------------------------------------------- profiles

@app.get("/profiles", response_class=HTMLResponse)
def profiles_page(request: Request, next: str = "/"):
    with db.db() as conn:
        rows = db.all_profiles(conn)
        current = _profile(request, conn)
        return templates.TemplateResponse(request, "profiles.html", _ctx(
            request, profiles=rows, profile=current, next=next,
            first_run=not rows))


@app.post("/profiles")
async def profile_create(request: Request):
    form = await request.form()
    name = (form.get("name") or "").strip()
    if not name:
        return RedirectResponse("/profiles?error=name", status_code=303)
    with db.db() as conn:
        new_id = db.create_profile(conn, name)
    # Whoever just made a profile is presumably about to use it.
    response = RedirectResponse(form.get("next") or "/", status_code=303)
    _set_profile_cookie(response, new_id)
    return response


@app.post("/profiles/{profile_id}/use")
async def profile_use(request: Request, profile_id: int):
    form = await request.form()
    with db.db() as conn:
        if db.get_profile(conn, profile_id) is None:
            return _to_picker()
    response = RedirectResponse(form.get("next") or "/", status_code=303)
    _set_profile_cookie(response, profile_id)
    return response


@app.post("/profiles/{profile_id}/rename")
async def profile_rename(request: Request, profile_id: int):
    form = await request.form()
    with db.db() as conn:
        db.rename_profile(conn, profile_id, form.get("name") or "")
    return RedirectResponse("/profiles", status_code=303)


@app.post("/profiles/{profile_id}/delete")
async def profile_delete(request: Request, profile_id: int):
    """Remove a person. Cards nobody else holds go with them; shared ones stay."""
    form = await request.form()
    if (form.get("confirm") or "").strip().lower() != "delete":
        return RedirectResponse("/profiles?error=confirm", status_code=303)
    with db.db() as conn:
        for filename in db.delete_profile(conn, profile_id):
            images.delete_card_image(filename)
        remaining = db.all_profiles(conn)
    response = RedirectResponse("/profiles", status_code=303)
    if str(profile_id) == (request.cookies.get(PROFILE_COOKIE) or ""):
        if remaining:
            _set_profile_cookie(response, remaining[0]["id"])
        else:
            response.delete_cookie(PROFILE_COOKIE)
    return response


def _set_profile_cookie(response, profile_id):
    response.set_cookie(PROFILE_COOKIE, str(profile_id), max_age=COOKIE_YEARS,
                        httponly=True, samesite="lax", path="/")


# ---------------------------------------------------------------- uploads

@app.get("/uploads/{filename}")
def upload(filename: str):
    if "/" in filename or "\\" in filename or filename.startswith("."):
        raise HTTPException(404, "Not found")
    path = os.path.join(UPLOAD_DIR, filename)
    if not os.path.isfile(path):
        raise HTTPException(404, "Not found")
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=31536000"})


@app.get("/healthz")
def healthz():
    return {"ok": True, "ocr": ocr.OCR_AVAILABLE}

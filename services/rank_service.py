# services/rank_service.py
"""
Ranking position tracking + "Congratulations" cards.

* user_position_state      last seen position + last trend (up/down) per user
* position_card_images     generated card images (url + user id)
* rank_notifications       the notification rows (no image: the notifications page draws a
                           gold / silver / bronze / dark circle from the position number)

sync_country_position_changes(country) compares every user's CURRENT position
with the last one we saw. A change sets the trend arrow; moving up into the top 35,
dropping inside it, or dropping OUT of it creates a notification. The notification is
stamped with the moment the position actually changed, not the moment it was written.
"""
import os
import sys
import io
import uuid
import threading
import traceback
from datetime import datetime

from models.db import db
import services.storage_service as storage     # local folder (Termux) or Cloudinary (Render)

TOP_LIMIT = 35
TREND_TTL_HOURS = 24
DOWN_COOLDOWN_MIN = 30   # at most one 'you dropped' notification per user per 30 min
CARD_W, CARD_H = 1080, 2000   # tall: fills a phone card; key content stays in the centre ~65%

_tables_ready = False


def _log(msg):
    try:
        print(msg, file=sys.stderr, flush=True)
    except Exception:
        pass


def ordinal(n):
    n = int(n)
    if 10 <= n % 100 <= 20:
        suf = "th"
    else:
        suf = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


# ---------------------------------------------------------------- tables
def ensure_tables(cursor):
    global _tables_ready
    if _tables_ready:
        return
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_position_state (
            user_id INT NOT NULL PRIMARY KEY,
            country VARCHAR(100) NULL,
            last_position INT NULL,
            trend VARCHAR(4) NULL,
            trend_at DATETIME NULL,
            best_position INT NULL,
            peak_likes INT NULL,
            last_down_notified DATETIME NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS position_card_images (
            id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            position INT NOT NULL,
            country VARCHAR(100) NULL,
            image_url VARCHAR(255) NOT NULL,
            direction VARCHAR(4) NOT NULL DEFAULT 'up',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_pci_user (user_id, position)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS rank_notifications (
            id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            position INT NOT NULL,
            previous_position INT NULL,
            message VARCHAR(255) NULL,
            image_url VARCHAR(255) NULL,
            is_read TINYINT(1) NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_rn_user (user_id, is_read)
        )
    """)
    # migrations for tables created by earlier versions
    for tbl, col, ddl in (
        ("user_position_state", "best_position", "INT NULL"),
        ("user_position_state", "peak_likes", "INT NULL"),
        ("user_position_state", "last_down_notified", "DATETIME NULL"),
        ("position_card_images", "direction", "VARCHAR(4) NOT NULL DEFAULT 'up'"),
    ):
        try:
            cursor.execute(
                "SELECT COUNT(*) AS c FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s", (tbl, col))
            row = cursor.fetchone()
            if not (row and int(row["c"]) > 0):
                cursor.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")
        except Exception as e:
            _log(f"migration {tbl}.{col} skipped: {e}")
    _tables_ready = True


# ---------------------------------------------------------------- image
_FONT_CANDIDATES = [
    "static/fonts/Poppins-Bold.ttf",
    "static/fonts/Inter-Bold.ttf",
    "/usr/share/fonts/truetype/google-fonts/Poppins-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
]


def _font(size):
    from PIL import ImageFont
    for p in _FONT_CANDIDATES:
        try:
            if os.path.exists(p):
                return ImageFont.truetype(p, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size)   # Pillow >= 10.1
    except Exception:
        return ImageFont.load_default()


_MEDALS = {
    1: {"top": (255, 226, 120), "bottom": (214, 150, 20), "ring": (255, 244, 190), "text": (92, 56, 0),  "glow": (255, 200, 60)},
    2: {"top": (236, 240, 246), "bottom": (150, 158, 172), "ring": (255, 255, 255), "text": (52, 58, 70), "glow": (200, 210, 230)},
    3: {"top": (232, 160, 100), "bottom": (150, 84, 36),  "ring": (250, 205, 160), "text": (70, 34, 8),  "glow": (230, 140, 70)},
}
_DARK = {"top": (78, 86, 112), "bottom": (26, 30, 46), "ring": (140, 150, 185), "text": (255, 255, 255), "glow": (108, 76, 255)}


def _text_w(draw, text, font):
    b = draw.textbbox((0, 0), text, font=font)
    return b[2] - b[0], b[3] - b[1]


def _centered(draw, y, text, font, fill):
    w, h = _text_w(draw, text, font)
    draw.text(((CARD_W - w) / 2, y), text, font=font, fill=fill)
    return h


def _wrap(draw, text, font, max_w):
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if _text_w(draw, t, font)[0] <= max_w or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


SHEET_TOP = 1060          # where the white bottom sheet starts
SHEET_RADIUS = 96


def render_card(position, fullname, country=None, when=None, direction="up", stamp=None):
    """Congratulation card (1080x2000).

    Top: dark gradient with a huge medal (gold / silver / bronze / dark) whose number is
    centred both ways in that area. Bottom: a white sheet with rounded top corners that
    carries the big bold title, sub text, date/time and the bold full name, and, at the
    very bottom, a thin line with the (c) Pinswipe watermark under it."""
    from PIL import Image, ImageDraw, ImageFilter

    pal = _MEDALS.get(int(position), _DARK)

    # ---- dark top area: vertical gradient
    bg = Image.new("RGB", (CARD_W, CARD_H))
    px = ImageDraw.Draw(bg)
    for y in range(SHEET_TOP + SHEET_RADIUS):
        t = y / float(SHEET_TOP)
        px.line([(0, y), (CARD_W, y)], fill=(int(10 + 14 * t), int(10 + 16 * t), int(24 + 34 * t)))

    # ---- medal geometry: centred horizontally AND vertically in the dark area
    cx, cy, r = CARD_W // 2, SHEET_TOP // 2, 320

    # glow behind the medal (drawn small, blurred, scaled up: cheap on a phone)
    sc = 4
    glow = Image.new("RGB", (CARD_W // sc, CARD_H // sc), (0, 0, 0))
    ImageDraw.Draw(glow).ellipse(
        [(cx - r - 90) // sc, (cy - r - 90) // sc, (cx + r + 90) // sc, (cy + r + 90) // sc], fill=pal["glow"])
    glow = glow.filter(ImageFilter.GaussianBlur(120 // sc)).resize((CARD_W, CARD_H), Image.BILINEAR)
    bg = Image.blend(bg, Image.composite(glow, bg, glow.convert("L")), 0.55)
    d = ImageDraw.Draw(bg)

    # medal: outer ring + vertical-gradient disc + inner ring
    d.ellipse([cx - r - 20, cy - r - 20, cx + r + 20, cy + r + 20], fill=pal["ring"])
    disc = Image.new("RGB", (2 * r, 2 * r))
    dd = ImageDraw.Draw(disc)
    for y in range(2 * r):
        t = y / (2 * r - 1)
        c = tuple(int(pal["top"][i] + (pal["bottom"][i] - pal["top"][i]) * t) for i in range(3))
        dd.line([(0, y), (2 * r, y)], fill=c)
    mask = Image.new("L", (2 * r, 2 * r), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, 2 * r - 1, 2 * r - 1], fill=255)
    bg.paste(disc, (cx - r, cy - r), mask)
    d = ImageDraw.Draw(bg)
    d.ellipse([cx - r + 30, cy - r + 30, cx + r - 30, cy + r - 30], outline=pal["ring"], width=7)

    # position number: as large as fits, centred on the medal both ways
    num = str(int(position))
    size = 400 if len(num) == 1 else (330 if len(num) == 2 else 250)
    f = _font(size)
    bb = d.textbbox((0, 0), num, font=f)
    d.text((cx - (bb[0] + bb[2]) / 2, cy - (bb[1] + bb[3]) / 2), num, font=f, fill=pal["text"])

    # ---- white bottom sheet with rounded top-left / top-right corners
    d.rounded_rectangle([0, SHEET_TOP, CARD_W, CARD_H + SHEET_RADIUS], radius=SHEET_RADIUS, fill=(255, 255, 255))

    INK, SOFT, MUTED = (20, 22, 31), (74, 80, 102), (122, 128, 148)
    down = (direction == "down")
    y = SHEET_TOP + 118

    title = "You just dropped" if down else "Congratulations"
    f_title = _font(116)
    while _text_w(d, title, f_title)[0] > 940 and f_title.size > 60:
        f_title = _font(f_title.size - 4)
    y += _centered(d, y, title, f_title, INK) + 54

    sub = (f"You are now at the {ordinal(position)} position" if down
           else f"You have successfully reached the {ordinal(position)} position")
    if country:
        sub += f" in {country}"
    sub += "."
    f_sub = _font(54)
    for line in _wrap(d, sub, f_sub, 880):
        y += _centered(d, y, line, f_sub, SOFT) + 20
    y += 18

    if not stamp:     # the app sends the text it shows on screen (in the user's own time); else the stored time
        when = when or datetime.now()
        stamp = "On " + when.strftime("%d %b %Y, ") + when.strftime("%I:%M %p").lstrip("0")
    y += _centered(d, y, stamp, _font(44), MUTED) + 84

    name = (fullname or "").strip() or "Pinswipe user"
    f_name = _font(104)
    if _text_w(d, name, f_name)[0] > 900:
        # long name: two big lines instead of one small line
        f_name = _font(96)
        name_lines = _wrap(d, name, f_name, 900)
        while (len(name_lines) > 2 or any(_text_w(d, ln, f_name)[0] > 900 for ln in name_lines)) and f_name.size > 36:
            f_name = _font(f_name.size - 4)
            name_lines = _wrap(d, name, f_name, 900)
    else:
        name_lines = [name]
    # never let the name run into the watermark line: shrink until the block fits
    line_y = CARD_H - 150
    def _block_h(lines, font):
        return sum(_text_w(d, ln, font)[1] + 22 for ln in lines)
    while y + _block_h(name_lines, f_name) > line_y - 50 and f_name.size > 36:
        f_name = _font(f_name.size - 4)
        name_lines = _wrap(d, name, f_name, 900)
    for ln in name_lines:
        y += _centered(d, y, ln, f_name, INK) + 22

    # ---- watermark: a thin line, then (c) Pinswipe, right at the bottom
    d.line([(150, line_y), (CARD_W - 150, line_y)], fill=(222, 225, 234), width=3)
    _centered(d, line_y + 34, "\u00a9 Pinswipe", _font(38), (150, 155, 172))
    return bg


def create_card_image(user_id, position, fullname, country=None, static_dir=None, direction="up", when=None, stamp=None):
    """Renders the card and stores it (Cloudinary or local disk). Returns the URL to save.
    `static_dir` is kept only so old callers keep working."""
    img = render_card(position, fullname, country, when=when, direction=direction, stamp=stamp)
    fname = f"rank_{int(user_id)}_{int(position)}_{uuid.uuid4().hex[:8]}.png"
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return storage.save_bytes("position_cards", fname, buf.getvalue())


# ---------------------------------------------------------------- sync
def _allows_rank_notifications(cursor, user_id):
    try:
        from routes.notification_helper import _user_allows
        return _user_allows(cursor, user_id, "notify_updates", default=True)
    except Exception:
        return True


def _static_dir():
    try:
        from flask import current_app
        return current_app.static_folder
    except Exception:
        return None


def _make_cards(ups, country, static_dir=None):
    """Inserts the rank notifications (no card image any more: the notifications page
    draws a medal circle from `position`). Each row is stamped with the time the position
    really changed. (Name kept so old callers keep working.)"""
    conn = None
    try:
        conn = db.get_connection()
        for uid, pos, last, fullname, direction, when in ups:
            try:
                with conn.cursor() as cursor:
                    ensure_tables(cursor)
                    if not _allows_rank_notifications(cursor, uid):
                        continue
                    where = f" in {country}" if country else ""
                    if direction == "out":
                        msg = f"You just dropped below the top {TOP_LIMIT}{where}"
                    elif direction == "down":
                        msg = f"You dropped to {ordinal(pos)} place{where}"
                    else:
                        msg = f"You moved up to {ordinal(pos)} place{where}"
                    if when is not None:
                        cursor.execute(
                            "INSERT INTO rank_notifications "
                            "(user_id, position, previous_position, message, image_url, created_at) "
                            "VALUES (%s,%s,%s,%s,NULL,%s)",
                            (uid, pos, last, msg, when))
                    else:
                        cursor.execute(
                            "INSERT INTO rank_notifications "
                            "(user_id, position, previous_position, message, image_url) "
                            "VALUES (%s,%s,%s,%s,NULL)",
                            (uid, pos, last, msg))
                conn.commit()
                _log(f"rank notification user={uid} {last}->{pos} ({direction})")
            except Exception as e:
                _log(f"rank notification failed user={uid}: {e}")
                traceback.print_exc(file=sys.stderr)
                try:
                    conn.rollback()
                except Exception:
                    pass
    except Exception as e:
        _log(f"_make_cards failed: {e}")
    finally:
        if conn:
            try:
                db.return_connection(conn)
            except Exception:
                pass


def sync_country_position_changes(country, background_cards=True, static_dir=None):
    """Call after a country's positions were recalculated.

    Position state / arrows are updated right here (fast SQL). The slow part
    (drawing the PNG + notification) runs in a background thread when
    background_cards=True, so no request ever waits for it.

    Notifications:
      * UP   -> card + notification when the user lands in the top 35 AND the
                move was earned by new likes: total_likes must exceed the user's
                all-time peak (peak_likes). Holding a position before does not
                matter, but like -> unlike -> like (same likes coming back) can
                never beat the peak, so it never produces a card.
      * DOWN -> notification when the user drops but is STILL inside the top 35, and a
                "You just dropped below the top 35" notification when the drop takes
                them OUT of it. At most one of these per DOWN_COOLDOWN_MIN minutes per user.
    A conditional UPDATE makes concurrent syncs award each move only once.
    """
    if not country:
        return 0
    conn = None
    notes = []
    try:
        conn = db.get_connection()
        with conn.cursor() as cursor:
            ensure_tables(cursor)
            cursor.execute("""
                SELECT ur.user_id, ur.position, ur.total_likes,
                       ps.last_position, ps.peak_likes,
                       TIMESTAMPDIFF(MINUTE, ps.last_down_notified, NOW()) AS down_age_min,
                       u.fullname
                FROM user_rankings ur
                JOIN users u ON u.id = ur.user_id
                LEFT JOIN user_position_state ps ON ps.user_id = ur.user_id
                WHERE ur.country = %s AND ur.position IS NOT NULL
                  AND (u.is_banned = 0 OR u.is_banned IS NULL)
                  AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
            """, (country,))
            rows = cursor.fetchall()
            # the moment these position changes are detected = when they really happened
            cursor.execute("SELECT NOW() AS t")
            event_time = (cursor.fetchone() or {}).get("t")
            for r in rows:
                uid, pos = int(r["user_id"]), int(r["position"])
                total = int(r.get("total_likes") or 0)
                last = r.get("last_position")
                if last is None:
                    cursor.execute(
                        "INSERT INTO user_position_state (user_id, country, last_position, peak_likes) "
                        "VALUES (%s,%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE country=VALUES(country), "
                        "last_position=COALESCE(last_position, VALUES(last_position)), "
                        "peak_likes=COALESCE(peak_likes, VALUES(peak_likes))",
                        (uid, country, pos, total))
                    continue
                last = int(last)
                peak = r.get("peak_likes")
                peak = int(peak) if peak is not None else total
                if pos == last:
                    if r.get("peak_likes") is None or total > peak:
                        cursor.execute(
                            "UPDATE user_position_state SET peak_likes=%s WHERE user_id=%s",
                            (max(peak, total), uid))
                    continue
                trend = "up" if pos < last else "down"
                # compare-and-set: only one concurrent sync wins this transition
                cursor.execute(
                    "UPDATE user_position_state SET last_position=%s, country=%s, trend=%s, trend_at=NOW(), "
                    "peak_likes=GREATEST(COALESCE(peak_likes, %s), %s) "
                    "WHERE user_id=%s AND last_position=%s",
                    (pos, country, trend, total, total, uid, last))
                if cursor.rowcount == 0:
                    continue
                if trend == "up":
                    if pos <= TOP_LIMIT and total > peak:
                        notes.append((uid, pos, last, r.get("fullname"), "up", event_time))
                else:
                    age = r.get("down_age_min")
                    cooled = (age is None or int(age) >= DOWN_COOLDOWN_MIN)
                    if cooled and pos <= TOP_LIMIT:
                        cursor.execute(
                            "UPDATE user_position_state SET last_down_notified=NOW() WHERE user_id=%s", (uid,))
                        notes.append((uid, pos, last, r.get("fullname"), "down", event_time))
                    elif cooled and last <= TOP_LIMIT < pos:
                        # fell OUT of the top 35
                        cursor.execute(
                            "UPDATE user_position_state SET last_down_notified=NOW() WHERE user_id=%s", (uid,))
                        notes.append((uid, pos, last, r.get("fullname"), "out", event_time))
        conn.commit()
    except Exception as e:
        _log(f"sync_country_position_changes({country}) failed: {e}")
        traceback.print_exc(file=sys.stderr)
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn:
            try:
                db.return_connection(conn)
            except Exception:
                pass

    if not notes:
        return 0
    sd = static_dir or _static_dir()
    if background_cards:
        threading.Thread(target=_make_cards, args=(notes, country, sd), daemon=True).start()
    else:
        _make_cards(notes, country, sd)
    return len(notes)


# --- fire-and-forget version for the like/unlike requests -------------------
_glock = threading.Lock()
_running = set()
_pending = set()


def _runner(country, static_dir):
    while True:
        try:
            sync_country_position_changes(country, background_cards=False, static_dir=static_dir)
        except Exception as e:
            _log(f"schedule_sync runner error: {e}")
        with _glock:
            if country in _pending:
                _pending.discard(country)
                continue
            _running.discard(country)
            return


def schedule_sync(country):
    """Returns immediately. Runs the whole sync (incl. card drawing) in a thread;
    bursts of likes for the same country are coalesced."""
    if not country:
        return
    with _glock:
        if country in _running:
            _pending.add(country)
            return
        _running.add(country)
    threading.Thread(target=_runner, args=(country, _static_dir()), daemon=True).start()


def _stamp(ca):
    return ca.strftime("%Y-%m-%d %H:%M:%S") if hasattr(ca, "strftime") else str(ca)


def get_card_for_position(conn, cursor, user_id, position, country=None):
    """The details of the user's most recent card for EXACTLY their current position
    (position 1 -> a card showing 1, position 2 -> a card showing 2 ...).
    Nothing is drawn here: the app shows the card itself from these details, and the PNG is only
    made when the user taps Download (see make_card_image). image_url stays '' until then.
    If there is no card for this position yet (and it is inside the top 35) the row is added now."""
    if not position or int(position) > TOP_LIMIT:
        return None
    position = int(position)
    try:
        ensure_tables(cursor)
        sel = ("SELECT id, position, image_url, country, direction, created_at FROM position_card_images "
               "WHERE user_id=%s AND position=%s ORDER BY id DESC LIMIT 1")
        cursor.execute(sel, (user_id, position))
        row = cursor.fetchone()
        if not row:
            cursor.execute(
                "INSERT INTO position_card_images (user_id, position, country, image_url, direction) "
                "VALUES (%s,%s,%s,'','up')", (user_id, position, country))
            conn.commit()
            cursor.execute(sel, (user_id, position))
            row = cursor.fetchone()
        if not row:
            return None
        cursor.execute("SELECT fullname FROM users WHERE id=%s", (user_id,))
        u = cursor.fetchone() or {}
        return {
            "id": int(row["id"]),
            "position": int(row["position"]),
            "url": row["image_url"] or None,
            "country": row.get("country") or country,
            "direction": row.get("direction") or "up",
            "fullname": (u.get("fullname") or "").strip(),
            "created_at": _stamp(row["created_at"]),
        }
    except Exception as e:
        _log(f"get_card_for_position failed: {e}")
        return None


def make_card_image(conn, cursor, user_id, card_id, country_name=None, stamp=None):
    """Draws the PNG of one of the user's cards the first time it is asked for (Download),
    stores it and remembers the URL. Later calls return the stored one. None when the card is not theirs."""
    ensure_tables(cursor)
    sel = ("SELECT id, position, image_url, country, direction, created_at FROM position_card_images "
           "WHERE id=%s AND user_id=%s")
    cursor.execute(sel, (card_id, user_id))
    row = cursor.fetchone()
    if not row:
        return None
    if row["image_url"]:
        return row["image_url"]
    cursor.execute("SELECT fullname FROM users WHERE id=%s", (user_id,))
    u = cursor.fetchone() or {}
    when = row["created_at"] if hasattr(row["created_at"], "strftime") else None
    url = create_card_image(user_id, int(row["position"]), u.get("fullname"),
                            country_name or row.get("country"), direction=row.get("direction") or "up", when=when,
                            stamp=stamp)
    cursor.execute("UPDATE position_card_images SET image_url=%s WHERE id=%s AND image_url=''", (url, card_id))
    conn.commit()
    cursor.execute(sel, (card_id, user_id))                 # two taps at once: both get the stored one
    again = cursor.fetchone()
    return (again or {}).get("image_url") or url


def get_trend(cursor, user_id):
    """'up' | 'down' | None — only for TREND_TTL_HOURS after the change."""
    try:
        ensure_tables(cursor)
        cursor.execute(
            "SELECT trend FROM user_position_state WHERE user_id=%s AND trend IS NOT NULL "
            "AND trend_at > DATE_SUB(NOW(), INTERVAL %s HOUR)", (user_id, TREND_TTL_HOURS))
        row = cursor.fetchone()
        return row["trend"] if row else None
    except Exception as e:
        _log(f"get_trend failed: {e}")
        return None 
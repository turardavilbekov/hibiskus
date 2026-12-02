"""
Кубок факультетов — сайт для тематических сайкл-тренировок.

Запуск:
    pip install -r requirements.txt
    python main.py
Затем открыть http://127.0.0.1:5000

Пароль админки задаётся переменной окружения ADMIN_PASSWORD
(по умолчанию — "alohomora", обязательно смените перед публикацией).

База данных: локально — файл SQLite hibiskus.db. Если задана переменная
DATABASE_URL (postgres://...), используется PostgreSQL — так нужно на
хостингах с временным диском (Render free и т.п.).
"""
import hmac
import os
import random
import secrets
import sqlite3
from datetime import date
from functools import wraps
from pathlib import Path

from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   session, url_for)

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("HIBISKUS_DB", BASE_DIR / "hibiskus.db"))
DATABASE_URL = os.environ.get("DATABASE_URL", "")
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
SECRET_FILE = BASE_DIR / ".secret_key"

SITE_NAME = "Кубок факультетов"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "alohomora")

# ---------- Правила начисления очков ----------
POINTS_PER_KM = 1                     # очков за каждый километр тренировки
PLACE_POINTS = [50, 40, 32, 26, 22, 18, 15, 12, 10, 8]  # 1-е, 2-е, ... место в соревновании
PARTICIPATION_POINTS = 5              # за участие, если место ниже списка выше

HOUSES = {
    "gryffindor": {"name": "Гриффиндор", "color": "#9b1c1f", "accent": "#e3b04b",
                   "emblem": "Лев", "motto": "Смелость и отвага"},
    "slytherin": {"name": "Слизерин", "color": "#1f6b45", "accent": "#c9ced6",
                  "emblem": "Змея", "motto": "Хитрость и амбиции"},
    "ravenclaw": {"name": "Когтевран", "color": "#2c4a8c", "accent": "#c79a5b",
                  "emblem": "Орёл", "motto": "Ум и мудрость"},
    "hufflepuff": {"name": "Пуффендуй", "color": "#d9a628", "accent": "#2a221c",
                   "emblem": "Барсук", "motto": "Трудолюбие и верность"},
}

HAT_PHRASES = [
    "Хм-м-м... Интересно, очень интересно...",
    "Вижу крепкие ноги и упрямый характер...",
    "Выносливости хоть отбавляй...",
    "А как насчёт подъёмов в гору?..",
    "Каденс ровный, дыхание спокойное...",
    "Да... Пожалуй, я знаю, куда тебя отправить!",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS riders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    house TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS trainings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS training_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    training_id INTEGER NOT NULL REFERENCES trainings(id) ON DELETE CASCADE,
    rider_id INTEGER NOT NULL REFERENCES riders(id) ON DELETE CASCADE,
    km REAL NOT NULL,
    UNIQUE (training_id, rider_id)
);
CREATE TABLE IF NOT EXISTS competitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    date TEXT NOT NULL,
    distance_km REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id INTEGER NOT NULL REFERENCES competitions(id) ON DELETE CASCADE,
    rider_id INTEGER NOT NULL REFERENCES riders(id) ON DELETE CASCADE,
    time_sec REAL NOT NULL,
    UNIQUE (competition_id, rider_id)
);
"""

PG_SCHEMA = (SCHEMA
             .replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
             .replace("TEXT NOT NULL DEFAULT (datetime('now'))", "TIMESTAMP NOT NULL DEFAULT now()")
             .replace("REAL", "DOUBLE PRECISION"))


def load_secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    if SECRET_FILE.exists():
        return SECRET_FILE.read_text().strip()
    key = secrets.token_hex(32)
    SECRET_FILE.write_text(key)
    return key


app = Flask(__name__)
app.config.update(SECRET_KEY=load_secret_key(), SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_HTTPONLY=True)


# ---------- База данных ----------
if USE_PG:
    import psycopg
    from psycopg.rows import dict_row
    IntegrityError = (sqlite3.IntegrityError, psycopg.errors.IntegrityError)
else:
    IntegrityError = sqlite3.IntegrityError


class Database:
    """Тонкая обёртка: один и тот же SQL (с плейсхолдерами ?) для SQLite и PostgreSQL."""

    def __init__(self):
        if USE_PG:
            self.conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        else:
            self.conn = sqlite3.connect(DB_PATH)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys = ON")

    @staticmethod
    def _sql(sql):
        return sql.replace("?", "%s") if USE_PG else sql

    def execute(self, sql, params=()):
        return self.conn.execute(self._sql(sql), params)

    def executemany(self, sql, seq):
        self.conn.cursor().executemany(self._sql(sql), seq)

    def insert(self, sql, params=()):
        """INSERT и вернуть id новой строки."""
        if USE_PG:
            return self.conn.execute(self._sql(sql) + " RETURNING id", params).fetchone()["id"]
        return self.conn.execute(sql, params).lastrowid

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()


def get_db():
    if "db" not in g:
        g.db = Database()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = Database()
    try:
        schema = PG_SCHEMA if USE_PG else SCHEMA
        for statement in schema.split(";"):
            if statement.strip():
                db.execute(statement)
        db.commit()
    finally:
        db.close()


# ---------- Вспомогательное ----------
def parse_km(value):
    value = (value or "").strip().replace(",", ".")
    if not value:
        return None
    km = float(value)  # ValueError при мусоре
    if km < 0 or km > 1000:
        raise ValueError
    return km


def parse_time(value):
    """'мм:сс', 'ч:мм:сс', допускаются доли секунды ('12:34.5'). Одно число = минуты."""
    value = (value or "").strip().replace(",", ".")
    if not value:
        return None
    parts = value.split(":")
    if len(parts) > 3 or any(p.strip() == "" for p in parts):
        raise ValueError
    nums = [float(p) for p in parts]
    if any(n < 0 for n in nums):
        raise ValueError
    if len(nums) == 1:
        total = nums[0] * 60
    else:
        if any(n >= 60 for n in nums[1:]):
            raise ValueError
        total = 0.0
        for n in nums:
            total = total * 60 + n
    if total <= 0:
        raise ValueError
    return round(total, 1)


@app.template_filter("time")
def fmt_time(sec):
    if sec is None:
        return ""
    whole = int(sec)
    frac = round(sec - whole, 1)
    h, rem = divmod(whole, 3600)
    m, s = divmod(rem, 60)
    out = f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
    if frac:
        out += f".{int(round(frac * 10))}"
    return out


@app.template_filter("km")
def fmt_km(value):
    value = value or 0
    return f"{value:.2f}".rstrip("0").rstrip(".")


@app.template_filter("dmy")
def fmt_date(iso):
    try:
        y, m, d = iso.split("-")
        return f"{d}.{m}.{y}"
    except (ValueError, AttributeError):
        return iso


@app.context_processor
def inject_globals():
    return {"HOUSES": HOUSES, "SITE_NAME": SITE_NAME, "is_admin": session.get("admin", False)}


def choose_house():
    """Шляпа старается держать факультеты примерно равными по численности."""
    counts = {h: 0 for h in HOUSES}
    for row in get_db().execute("SELECT house, COUNT(*) c FROM riders GROUP BY house"):
        if row["house"] in counts:
            counts[row["house"]] = row["c"]
    least = min(counts.values())
    return random.choice([h for h, c in counts.items() if c == least])


def place_points(place):
    return PLACE_POINTS[place - 1] if place <= len(PLACE_POINTS) else PARTICIPATION_POINTS


def ranked_results(competition_id):
    rows = get_db().execute(
        """SELECT res.rider_id, res.time_sec, r.name, r.house, c.distance_km
           FROM results res JOIN riders r ON r.id = res.rider_id
           JOIN competitions c ON c.id = res.competition_id
           WHERE res.competition_id = ? ORDER BY res.time_sec""",
        (competition_id,)).fetchall()
    ranked, prev_time, place = [], None, 0
    for i, row in enumerate(rows, start=1):
        if row["time_sec"] != prev_time:
            place, prev_time = i, row["time_sec"]
        speed = row["distance_km"] / row["time_sec"] * 3600 if row["time_sec"] else 0
        ranked.append({**dict(row), "place": place, "points": place_points(place), "speed": speed})
    return ranked


def compute_stats():
    db = get_db()
    riders = {}
    for row in db.execute(
            """SELECT r.id, r.name, r.house, COALESCE(SUM(e.km), 0) AS km, COUNT(e.id) AS sessions
               FROM riders r LEFT JOIN training_entries e ON e.rider_id = r.id
               GROUP BY r.id"""):
        riders[row["id"]] = {**dict(row), "comp_points": 0, "medals": 0}

    for comp in db.execute("SELECT id FROM competitions").fetchall():
        for res in ranked_results(comp["id"]):
            rider = riders.get(res["rider_id"])
            if rider:
                rider["comp_points"] += res["points"]
                if res["place"] <= 3:
                    rider["medals"] += 1

    for r in riders.values():
        r["points"] = round(r["km"] * POINTS_PER_KM + r["comp_points"])

    houses = []
    for key, info in HOUSES.items():
        members = [r for r in riders.values() if r["house"] == key]
        members.sort(key=lambda r: r["points"], reverse=True)
        houses.append({
            "key": key, **info,
            "points": sum(r["points"] for r in members),
            "km": sum(r["km"] for r in members),
            "comp_points": sum(r["comp_points"] for r in members),
            "count": len(members),
            "members": members,
        })
    houses.sort(key=lambda h: h["points"], reverse=True)
    top = max((h["points"] for h in houses), default=0)
    for h in houses:
        h["fill"] = 0 if not top else max(4, round(h["points"] / top * 100))
    rider_list = sorted(riders.values(), key=lambda r: r["points"], reverse=True)
    return houses, rider_list


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not session.get("admin"):
            return redirect(url_for("admin_login", next=request.path))
        return view(*args, **kwargs)
    return wrapper


def all_riders():
    return get_db().execute("SELECT * FROM riders ORDER BY house, name").fetchall()


# ---------- Публичные страницы ----------
@app.route("/")
def index():
    houses, riders = compute_stats()
    db = get_db()
    trainings = db.execute(
        """SELECT t.*, COUNT(e.id) AS riders, COALESCE(SUM(e.km), 0) AS km
           FROM trainings t LEFT JOIN training_entries e ON e.training_id = t.id
           GROUP BY t.id ORDER BY t.date DESC, t.id DESC LIMIT 5""").fetchall()
    competitions = db.execute(
        "SELECT * FROM competitions ORDER BY date DESC, id DESC LIMIT 3").fetchall()
    podiums = {c["id"]: ranked_results(c["id"])[:3] for c in competitions}
    return render_template("index.html", houses=houses, riders=riders[:10],
                           trainings=trainings, competitions=competitions, podiums=podiums,
                           rules={"km": POINTS_PER_KM, "places": PLACE_POINTS,
                                  "part": PARTICIPATION_POINTS})


@app.route("/riders")
def riders_page():
    houses, _ = compute_stats()
    houses.sort(key=lambda h: list(HOUSES).index(h["key"]))
    return render_template("riders.html", houses=houses)


@app.route("/rider/<int:rider_id>")
def rider_page(rider_id):
    db = get_db()
    rider = db.execute("SELECT * FROM riders WHERE id = ?", (rider_id,)).fetchone()
    if not rider:
        abort(404)
    _, riders = compute_stats()
    stats = next(r for r in riders if r["id"] == rider_id)
    rank = [r["id"] for r in riders].index(rider_id) + 1
    trainings = db.execute(
        """SELECT t.date, t.title, e.km FROM training_entries e
           JOIN trainings t ON t.id = e.training_id
           WHERE e.rider_id = ? ORDER BY t.date DESC""", (rider_id,)).fetchall()
    comp_results = []
    for comp in db.execute("SELECT * FROM competitions ORDER BY date DESC"):
        for res in ranked_results(comp["id"]):
            if res["rider_id"] == rider_id:
                comp_results.append({"comp": comp, **res})
    return render_template("rider.html", rider=rider, stats=stats, rank=rank,
                           total=len(riders), trainings=trainings, comp_results=comp_results)


@app.route("/competitions")
def competitions_page():
    comps = get_db().execute("SELECT * FROM competitions ORDER BY date DESC, id DESC").fetchall()
    podiums = {c["id"]: ranked_results(c["id"])[:3] for c in comps}
    return render_template("competitions.html", competitions=comps, podiums=podiums)


@app.route("/competition/<int:comp_id>")
def competition_page(comp_id):
    comp = get_db().execute("SELECT * FROM competitions WHERE id = ?", (comp_id,)).fetchone()
    if not comp:
        abort(404)
    return render_template("competition.html", comp=comp, results=ranked_results(comp_id))


@app.route("/hat/<int:rider_id>")
def hat_page(rider_id):
    rider = get_db().execute("SELECT * FROM riders WHERE id = ?", (rider_id,)).fetchone()
    if not rider:
        abort(404)
    return render_template("hat.html", rider=rider, house=HOUSES[rider["house"]],
                           phrases=random.sample(HAT_PHRASES[:-1], 3) + HAT_PHRASES[-1:])


# ---------- Админ-панель ----------
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        if hmac.compare_digest(request.form.get("password", "").encode(), ADMIN_PASSWORD.encode()):
            session["admin"] = True
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/admin") else url_for("admin"))
        flash("Неверное заклинание. Попробуйте ещё раз.", "error")
    return render_template("admin_login.html")


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/admin")
@admin_required
def admin():
    db = get_db()
    trainings = db.execute(
        """SELECT t.*, COUNT(e.id) AS riders, COALESCE(SUM(e.km), 0) AS km
           FROM trainings t LEFT JOIN training_entries e ON e.training_id = t.id
           GROUP BY t.id ORDER BY t.date DESC, t.id DESC""").fetchall()
    competitions = db.execute(
        """SELECT c.*, COUNT(r.id) AS riders FROM competitions c
           LEFT JOIN results r ON r.competition_id = c.id
           GROUP BY c.id ORDER BY c.date DESC, c.id DESC""").fetchall()
    return render_template("admin.html", riders=all_riders(), trainings=trainings,
                           competitions=competitions, today=date.today().isoformat(),
                           default_password=ADMIN_PASSWORD == "alohomora")


@app.route("/admin/rider/add", methods=["POST"])
@admin_required
def admin_rider_add():
    name = " ".join(request.form.get("name", "").split())
    house = request.form.get("house", "hat")
    if not name:
        flash("Введите имя участника.", "error")
        return redirect(url_for("admin"))
    use_hat = house not in HOUSES
    if use_hat:
        house = choose_house()
    db = get_db()
    try:
        rider_id = db.insert("INSERT INTO riders (name, house) VALUES (?, ?)", (name, house))
        db.commit()
    except IntegrityError:
        db.rollback()
        flash(f"Участник «{name}» уже есть в списке.", "error")
        return redirect(url_for("admin"))
    if use_hat:
        return redirect(url_for("hat_page", rider_id=rider_id))
    flash(f"{name} зачислен(а) в {HOUSES[house]['name']}.", "ok")
    return redirect(url_for("admin"))


@app.route("/admin/rider/<int:rider_id>/update", methods=["POST"])
@admin_required
def admin_rider_update(rider_id):
    name = " ".join(request.form.get("name", "").split())
    house = request.form.get("house")
    if not name or house not in HOUSES:
        flash("Некорректные данные участника.", "error")
        return redirect(url_for("admin"))
    db = get_db()
    try:
        db.execute("UPDATE riders SET name = ?, house = ? WHERE id = ?", (name, house, rider_id))
        db.commit()
        flash(f"Данные участника «{name}» сохранены.", "ok")
    except IntegrityError:
        db.rollback()
        flash(f"Имя «{name}» уже занято.", "error")
    return redirect(url_for("admin"))


@app.route("/admin/rider/<int:rider_id>/delete", methods=["POST"])
@admin_required
def admin_rider_delete(rider_id):
    db = get_db()
    db.execute("DELETE FROM riders WHERE id = ?", (rider_id,))
    db.commit()
    flash("Участник удалён вместе с его результатами.", "ok")
    return redirect(url_for("admin"))


@app.route("/admin/training/new", methods=["GET", "POST"])
@app.route("/admin/training/<int:training_id>", methods=["GET", "POST"])
@admin_required
def admin_training(training_id=None):
    db = get_db()
    training = None
    if training_id is not None:
        training = db.execute("SELECT * FROM trainings WHERE id = ?", (training_id,)).fetchone()
        if not training:
            abort(404)
    riders = all_riders()

    if request.method == "POST":
        form = request.form
        t_date = form.get("date", "").strip()
        title = form.get("title", "").strip()
        entries, errors = [], []
        for r in riders:
            try:
                km = parse_km(form.get(f"km_{r['id']}"))
            except ValueError:
                errors.append(r["name"])
                continue
            if km:
                entries.append((r["id"], km))
        if not t_date:
            flash("Укажите дату тренировки.", "error")
        elif errors:
            flash("Некорректный километраж: " + ", ".join(errors), "error")
        elif not entries:
            flash("Не введено ни одного километража.", "error")
        else:
            if training is None:
                training_id = db.insert("INSERT INTO trainings (date, title) VALUES (?, ?)",
                                        (t_date, title))
            else:
                db.execute("UPDATE trainings SET date = ?, title = ? WHERE id = ?",
                           (t_date, title, training_id))
                db.execute("DELETE FROM training_entries WHERE training_id = ?", (training_id,))
            db.executemany("INSERT INTO training_entries (training_id, rider_id, km) VALUES (?, ?, ?)",
                           [(training_id, rid, km) for rid, km in entries])
            db.commit()
            total = sum(km for _, km in entries)
            flash(f"Тренировка сохранена: {len(entries)} участн., {fmt_km(total)} км.", "ok")
            return redirect(url_for("admin"))
        values = form.to_dict()
    else:
        values = {"date": date.today().isoformat(), "title": ""}
        if training:
            values = {"date": training["date"], "title": training["title"]}
            for e in db.execute("SELECT rider_id, km FROM training_entries WHERE training_id = ?",
                                (training_id,)):
                values[f"km_{e['rider_id']}"] = fmt_km(e["km"])
    return render_template("admin_training.html", training=training, riders=riders, values=values)


@app.route("/admin/training/<int:training_id>/delete", methods=["POST"])
@admin_required
def admin_training_delete(training_id):
    db = get_db()
    db.execute("DELETE FROM trainings WHERE id = ?", (training_id,))
    db.commit()
    flash("Тренировка удалена.", "ok")
    return redirect(url_for("admin"))


@app.route("/admin/competition/new", methods=["POST"])
@admin_required
def admin_competition_new():
    name = request.form.get("name", "").strip()
    c_date = request.form.get("date", "").strip()
    try:
        distance = parse_km(request.form.get("distance"))
    except ValueError:
        distance = None
    if not name or not c_date or not distance:
        flash("Для соревнования нужны название, дата и дистанция.", "error")
        return redirect(url_for("admin"))
    db = get_db()
    comp_id = db.insert("INSERT INTO competitions (name, date, distance_km) VALUES (?, ?, ?)",
                        (name, c_date, distance))
    db.commit()
    return redirect(url_for("admin_competition", comp_id=comp_id))


@app.route("/admin/competition/<int:comp_id>", methods=["GET", "POST"])
@admin_required
def admin_competition(comp_id):
    db = get_db()
    comp = db.execute("SELECT * FROM competitions WHERE id = ?", (comp_id,)).fetchone()
    if not comp:
        abort(404)
    riders = all_riders()

    if request.method == "POST":
        form = request.form
        name = form.get("name", "").strip()
        c_date = form.get("date", "").strip()
        try:
            distance = parse_km(form.get("distance"))
        except ValueError:
            distance = None
        results, errors = [], []
        for r in riders:
            try:
                t = parse_time(form.get(f"time_{r['id']}"))
            except ValueError:
                errors.append(r["name"])
                continue
            if t:
                results.append((r["id"], t))
        if not name or not c_date or not distance:
            flash("Нужны название, дата и дистанция.", "error")
        elif errors:
            flash("Некорректное время (формат мм:сс или ч:мм:сс): " + ", ".join(errors), "error")
        else:
            db.execute("UPDATE competitions SET name = ?, date = ?, distance_km = ? WHERE id = ?",
                       (name, c_date, distance, comp_id))
            db.execute("DELETE FROM results WHERE competition_id = ?", (comp_id,))
            db.executemany("INSERT INTO results (competition_id, rider_id, time_sec) VALUES (?, ?, ?)",
                           [(comp_id, rid, t) for rid, t in results])
            db.commit()
            flash(f"Результаты «{name}» сохранены ({len(results)} участн.).", "ok")
            return redirect(url_for("competition_page", comp_id=comp_id))
        values = form.to_dict()
    else:
        values = {"name": comp["name"], "date": comp["date"], "distance": fmt_km(comp["distance_km"])}
        for res in db.execute("SELECT rider_id, time_sec FROM results WHERE competition_id = ?",
                              (comp_id,)):
            values[f"time_{res['rider_id']}"] = fmt_time(res["time_sec"])
    return render_template("admin_competition.html", comp=comp, riders=riders, values=values)


@app.route("/admin/competition/<int:comp_id>/delete", methods=["POST"])
@admin_required
def admin_competition_delete(comp_id):
    db = get_db()
    db.execute("DELETE FROM competitions WHERE id = ?", (comp_id,))
    db.commit()
    flash("Соревнование удалено.", "ok")
    return redirect(url_for("admin"))


@app.errorhandler(404)
def not_found(_e):
    return render_template("404.html"), 404


init_db()

if __name__ == "__main__":
    if ADMIN_PASSWORD == "alohomora":
        print("ВНИМАНИЕ: используется пароль админки по умолчанию 'alohomora'. "
              "Задайте ADMIN_PASSWORD перед публикацией.")
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)),
            debug=os.environ.get("FLASK_DEBUG") == "1")

"""
Rainflow — ESP32-C3 network (C3 Control boards).

The board that has internet (the "internet board", set in the C3 Control app → 🌐 Net) posts a report
every minute to /api/v1/c3/report with header X-C3-Key: <network key>. A report carries that board's
status (all boards it hears, links, signal, firmware, location), the replies to server commands, and
every 10 minutes a Wi-Fi scan (the analyser). The reply holds commands for the board: any C3 Control
command (GET, MSG 0 hi, RCMD …, OTAURL <url> spread …).

The phone app uses the same key to read /api/v1/c3/state and queue commands (/api/v1/c3/command),
so it works "online" without being near a board.

Each board also becomes a device on Live data (temp, heap, signal to every other board …) once the
network is claimed, so charts, alerts and CSV export work there too.
"""
import json, datetime, re
from flask import Blueprint, render_template, request, jsonify, session, redirect, url_for, flash, abort, Response

c3 = Blueprint("c3", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS c3_nets(
  id INTEGER PRIMARY KEY, project_id INTEGER, name TEXT, key TEXT UNIQUE, claimed INTEGER DEFAULT 0,
  ts TEXT, last_seen TEXT, last_ip TEXT);
CREATE TABLE IF NOT EXISTS c3_boards(
  net_id INTEGER, board TEXT, nick TEXT, fw TEXT, last_seen TEXT, gw INTEGER DEFAULT 0,
  lat REAL, lon REAL, pname TEXT, via TEXT, rssi INTEGER, data TEXT, PRIMARY KEY(net_id, board));
CREATE TABLE IF NOT EXISTS c3_reports(
  id INTEGER PRIMARY KEY, net_id INTEGER, board TEXT, ts TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS c3_scans(
  id INTEGER PRIMARY KEY, net_id INTEGER, board TEXT, ts TEXT, ssid TEXT, rssi INTEGER, ch INTEGER, open INTEGER);
CREATE INDEX IF NOT EXISTS idx_c3_scans ON c3_scans(net_id, ts);
CREATE TABLE IF NOT EXISTS c3_events(
  id INTEGER PRIMARY KEY, net_id INTEGER, board TEXT, ts TEXT, t TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS idx_c3_events ON c3_events(net_id, id);
CREATE TABLE IF NOT EXISTS c3_radar(
  net_id INTEGER, ts TEXT, link TEXT, w REAL, j REAL, rs REAL, rssi REAL);
CREATE INDEX IF NOT EXISTS idx_c3_radar ON c3_radar(net_id, ts);
CREATE TABLE IF NOT EXISTS c3_cmds(
  id INTEGER PRIMARY KEY, net_id INTEGER, cmd TEXT, who TEXT, ts TEXT, delivered INTEGER DEFAULT 0, dts TEXT);
"""

OTA_URL = "https://github.com/3dworldfreenow/esp32c3/releases/download/latest/C3_Control-app.bin"
KEY_RE = re.compile(r"^[A-Za-z0-9_\-]{12,64}$")


def db():
    from app import db as _db
    return _db()


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ago(ts):
    if not ts: return "never"
    try:
        s = (datetime.datetime.now() - datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")).total_seconds()
    except ValueError:
        return ts
    if s < 90: return f"{int(s)} s ago"
    if s < 5400: return f"{int(s // 60)} min ago"
    if s < 172800: return f"{int(s // 3600)} h ago"
    return f"{int(s // 86400)} days ago"


def init_c3(con):
    con.executescript(SCHEMA); con.commit()


def login_required(f):
    from functools import wraps
    @wraps(f)
    def w(*a, **k):
        if "user" not in session:
            return redirect(url_for("login", next=request.path))
        return f(*a, **k)
    return w


def _err(code, msg):
    abort(Response(json.dumps({"ok": False, "error": msg}), code, {"Content-Type": "application/json"}))


def _net_by_key(create=False):
    key = (request.headers.get("X-C3-Key") or request.args.get("key") or "").strip()
    if not KEY_RE.match(key): _err(401, "missing or bad X-C3-Key")
    n = db().execute("SELECT * FROM c3_nets WHERE key=?", (key,)).fetchone()
    if n or not create: return n or _err(401, "unknown network key - send a report from the internet board first, or check the key")
    # first report from a new network: keep it, an admin claims it on the ESP32-C3 page
    if db().execute("SELECT COUNT(*) FROM c3_nets WHERE claimed=0").fetchone()[0] >= 20:
        _err(429, "too many unclaimed networks")
    db().execute("INSERT INTO c3_nets(project_id,name,key,claimed,ts) VALUES(?,?,?,0,?)", (None, "C3 network", key, now()))
    db().commit()
    return db().execute("SELECT * FROM c3_nets WHERE key=?", (key,)).fetchone()


def _net_for_user(nid):
    return db().execute("SELECT * FROM c3_nets WHERE id=? AND claimed=1", (nid,)).fetchone() or abort(404)


def _num(v):
    try: return float(v)
    except (TypeError, ValueError): return None


def _upsert_board(nid, board, **kw):
    d = db()
    row = d.execute("SELECT * FROM c3_boards WHERE net_id=? AND board=?", (nid, board)).fetchone()
    if not row:
        d.execute("INSERT INTO c3_boards(net_id,board) VALUES(?,?)", (nid, board))
    sets = {k: v for k, v in kw.items() if v is not None}
    if sets:
        d.execute("UPDATE c3_boards SET " + ",".join(f"{k}=?" for k in sets) + " WHERE net_id=? AND board=?",
                  list(sets.values()) + [nid, board])


def _live_device(net, board, nick):
    """the board as a Rainflow Live-data device (only for claimed networks)"""
    if not net["claimed"]: return None
    key = f"c3dev_{net['id']}_{board}"
    d = db()
    dev = d.execute("SELECT * FROM devices WHERE key=?", (key,)).fetchone()
    if not dev:
        d.execute("INSERT INTO devices(project_id,name,key,location,created_by,ts,notes) VALUES(?,?,?,?,?,?,?)",
                  (net["project_id"] or 1, f"C3 {board}" + (f" · {nick}" if nick and nick != board else ""), key,
                   "", "c3", now(), "ESP32-C3 board (C3 Control) - filled by the internet board's reports"))
        d.commit()
        dev = d.execute("SELECT * FROM devices WHERE key=?", (key,)).fetchone()
    return dev


@c3.route("/api/v1/c3/report", methods=["POST"])
def api_report():
    net = _net_by_key(create=True)
    j = request.get_json(silent=True, force=True) or {}
    t = now()
    d = db()
    me = str(j.get("board") or "")[:8].upper()
    st = j.get("data") if isinstance(j.get("data"), dict) else {}
    if not me: me = str(st.get("id", "?"))
    d.execute("UPDATE c3_nets SET last_seen=?, last_ip=? WHERE id=?",
              (t, request.headers.get("X-Forwarded-For", request.remote_addr), net["id"]))

    # the reporting (internet) board
    netinfo = st.get("net") or {}
    _upsert_board(net["id"], me, nick=st.get("nick"), fw=j.get("fw") or st.get("fw"), last_seen=t, gw=1,
                  lat=st.get("la"), lon=st.get("lo"), pname=st.get("pn"), via="internet",
                  rssi=netinfo.get("rssi"), data=json.dumps(st)[:20000])
    # everyone it hears
    peers = st.get("peers") or []
    for p in peers:
        pid = str(p.get("id", ""))[:8].upper()
        if not pid: continue
        age = int(p.get("age") or 0)
        seen = (datetime.datetime.now() - datetime.timedelta(seconds=age)).strftime("%Y-%m-%d %H:%M:%S")
        _upsert_board(net["id"], pid, nick=p.get("nick"), fw=p.get("fw"), last_seen=seen,
                      gw=1 if p.get("gw") == 1 else 0, lat=p.get("la"), lon=p.get("lo"), pname=p.get("pn"),
                      via=p.get("via"), rssi=p.get("rssi"), data=json.dumps(p)[:4000])
    d.execute("INSERT INTO c3_reports(net_id,board,ts,data) VALUES(?,?,?,?)", (net["id"], me, t, json.dumps(j)[:30000]))
    d.execute("DELETE FROM c3_reports WHERE net_id=? AND id < (SELECT COALESCE(MAX(id),0)-3000 FROM c3_reports WHERE net_id=?)",
              (net["id"], net["id"]))

    # Wi-Fi analyser
    scan = j.get("scan") if isinstance(j.get("scan"), dict) else None
    if scan and isinstance(scan.get("list"), list):
        d.executemany("INSERT INTO c3_scans(net_id,board,ts,ssid,rssi,ch,open) VALUES(?,?,?,?,?,?,?)",
                      [(net["id"], me, t, str(x.get("s", ""))[:40], int(x.get("r", 0)), int(x.get("c", 0)), int(x.get("o", 0)))
                       for x in scan["list"] if isinstance(x, dict)])
        d.execute("DELETE FROM c3_scans WHERE net_id=? AND ts < ?", (net["id"],
                  (datetime.datetime.now() - datetime.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")))

    # radar: 2-second summaries "age,rx,tx,w,j,rstd,rssi;..." (w/j x1e4, rstd/rssi x10)
    if isinstance(j.get("radar"), str) and j["radar"]:
        base = datetime.datetime.now()
        rows = []
        for rec in j["radar"].split(";")[:400]:
            f = rec.split(",")
            if len(f) != 7: continue
            try:
                ts = (base - datetime.timedelta(seconds=int(f[0]))).strftime("%Y-%m-%d %H:%M:%S")
                rows.append((net["id"], ts, f"{f[2]}>{f[1]}", int(f[3]) / 1e4, int(f[4]) / 1e4, int(f[5]) / 10, int(f[6]) / 10))
            except ValueError:
                continue
        d.executemany("INSERT INTO c3_radar(net_id,ts,link,w,j,rs,rssi) VALUES(?,?,?,?,?,?,?)", rows)
        d.execute("DELETE FROM c3_radar WHERE net_id=? AND ts < ?", (net["id"],
                  (datetime.datetime.now() - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")))
    if isinstance(j.get("rstate"), dict):
        d.execute("INSERT INTO c3_events(net_id,board,ts,t,data) SELECT ?,?,?,?,? WHERE NOT EXISTS "
                  "(SELECT 1 FROM c3_events WHERE id=(SELECT MAX(id) FROM c3_events WHERE net_id=? AND t='rstate') AND data=?)",
                  (net["id"], me, t, "rstate", json.dumps(dict(j["rstate"], t="rstate")), net["id"], json.dumps(dict(j["rstate"], t="rstate"))))

    # replies / chat / update progress the board collected for us
    for o in (j.get("out") or [])[:100]:
        if not isinstance(o, dict) or o.get("t") in ("st", "radar", "fch", "pkt"): continue
        d.execute("INSERT INTO c3_events(net_id,board,ts,t,data) VALUES(?,?,?,?,?)",
                  (net["id"], me, t, str(o.get("t", "")), json.dumps(o)[:4000]))
    d.execute("DELETE FROM c3_events WHERE net_id=? AND id < (SELECT COALESCE(MAX(id),0)-2000 FROM c3_events WHERE net_id=?)",
              (net["id"], net["id"]))
    d.commit()

    # numbers for Live data charts and alerts
    try:
        from iot import store_reading
        dev = _live_device(net, me, st.get("nick"))
        if dev:
            vals = {"temp": st.get("temp"), "heap_kb": st.get("heap"), "uptime_h": (st.get("up") or 0) / 3600.0,
                    "boards_heard": sum(1 for p in peers if p.get("via") != "lost"), "router_rssi": netinfo.get("rssi"),
                    "internet_ok": netinfo.get("ok")}
            for p in peers:
                if p.get("via") != "lost" and p.get("rssi"): vals["rssi_" + str(p.get("id"))] = p.get("rssi")
            store_reading(d, dev, {k: v for k, v in vals.items() if _num(v) is not None}, t)
    except Exception:
        pass

    # commands waiting for this network
    cmds = d.execute("SELECT id,cmd FROM c3_cmds WHERE net_id=? AND delivered=0 ORDER BY id LIMIT 8", (net["id"],)).fetchall()
    if cmds:
        d.execute(f"UPDATE c3_cmds SET delivered=1, dts=? WHERE id IN ({','.join('?' * len(cmds))})", [t] + [c["id"] for c in cmds])
        d.commit()
    return jsonify(ok=True, cmds=[c["cmd"] for c in cmds])


def _state(net):
    d = db()
    rows = d.execute("SELECT * FROM c3_boards WHERE net_id=? ORDER BY gw DESC, board", (net["id"],)).fetchall()
    newest = ""
    for r in rows:
        if r["fw"] and _ver(r["fw"]) > _ver(newest): newest = r["fw"]
    boards = []
    for r in rows:
        online = bool(r["last_seen"]) and (datetime.datetime.now() - datetime.datetime.strptime(r["last_seen"], "%Y-%m-%d %H:%M:%S")).total_seconds() < 300
        x = dict(id=r["board"], nick=r["nick"] or r["board"], fw=r["fw"] or "?", last_seen=r["last_seen"], ago=ago(r["last_seen"]),
                 online=online, gw=r["gw"], via=r["via"], rssi=r["rssi"], lat=r["lat"], lon=r["lon"], pname=r["pname"],
                 old=bool(r["fw"] and newest and _ver(r["fw"]) < _ver(newest)))
        if r["gw"] and r["via"] == "internet" and r["data"]:
            try:
                s = json.loads(r["data"])
                x.update(temp=s.get("temp"), heap=s.get("heap"), up=s.get("up"), net=s.get("net"), ch=s.get("ch"),
                         links=[dict(id=p.get("id"), via=p.get("via"), rssi=p.get("rssi"), en=p.get("en"), bt=p.get("bt"), wf=p.get("wf"))
                                for p in s.get("peers") or []])
            except ValueError:
                pass
        boards.append(x)
    last_scan = d.execute("SELECT MAX(ts) FROM c3_scans WHERE net_id=?", (net["id"],)).fetchone()[0]
    scan = [dict(r) for r in d.execute("SELECT board,ssid,rssi,ch,open FROM c3_scans WHERE net_id=? AND ts=? ORDER BY rssi DESC",
                                       (net["id"], last_scan)).fetchall()] if last_scan else []
    events = [dict(id=r["id"], board=r["board"], ts=r["ts"], t=r["t"], data=json.loads(r["data"]))
              for r in d.execute("SELECT * FROM c3_events WHERE net_id=? ORDER BY id DESC LIMIT 40", (net["id"],)).fetchall()]
    cmds = [dict(r) for r in d.execute("SELECT id,cmd,who,ts,delivered,dts FROM c3_cmds WHERE net_id=? ORDER BY id DESC LIMIT 15", (net["id"],)).fetchall()]
    return dict(ok=True, net=dict(id=net["id"], name=net["name"], last_seen=net["last_seen"], ago=ago(net["last_seen"]),
                                  claimed=net["claimed"]),
                newest_fw=newest, boards=boards, scan=scan, scan_ts=last_scan, events=events, cmds=cmds,
                note="" if net["last_seen"] else "No report yet")


def _ver(v):
    try: return tuple(int(x) for x in str(v).split("."))
    except ValueError: return (0,)


@c3.route("/api/v1/c3/state")
def api_state():
    return jsonify(_state(_net_by_key()))


def _queue(net, cmd, by):
    cmd = (cmd or "").strip().replace("\n", " ")
    if not cmd or len(cmd) > 210: _err(400, "command missing or too long")
    db().execute("INSERT INTO c3_cmds(net_id,cmd,who,ts) VALUES(?,?,?,?)", (net["id"], cmd, by, now())); db().commit()
    return db().execute("SELECT MAX(id) FROM c3_cmds WHERE net_id=?", (net["id"],)).fetchone()[0]


@c3.route("/api/v1/c3/command", methods=["POST"])
def api_command():
    net = _net_by_key()
    j = request.get_json(silent=True, force=True) or {}
    return jsonify(ok=True, queued=_queue(net, j.get("cmd"), "app"))


@c3.route("/api/v1/c3/scans")
def api_scans():
    """Wi-Fi analyser history: ?hours=24[&ssid=JioFiber]"""
    has_key = request.headers.get("X-C3-Key") or request.args.get("key")
    if has_key or "user" not in session: net = _net_by_key()
    else: net = _net_for_user(int(request.args.get("net", 0)))
    hours = min(float(request.args.get("hours", 24)), 24 * 30)
    since = (datetime.datetime.now() - datetime.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    q = "SELECT ts,board,ssid,rssi,ch,open FROM c3_scans WHERE net_id=? AND ts>=?"; a = [net["id"], since]
    if request.args.get("ssid"): q += " AND ssid=?"; a.append(request.args["ssid"])
    rows = db().execute(q + " ORDER BY ts LIMIT 20000", a).fetchall()
    return jsonify(ok=True, scans=[dict(r) for r in rows])


# ---------------------------------------------------------------- radar ----
LEVELS = [(3, "STILL"), (6, "TINY"), (12, "MOTION"), (1e9, "STRONG")]


def _radar(net, minutes):
    """per link: time series of wander (w), jitter (j), signal spread and a motion score
    (robust z of wander against the link's own quiet level: median + MAD of the last 30 min)"""
    d = db()
    now = datetime.datetime.now()
    since = (now - datetime.timedelta(minutes=max(minutes, 30))).strftime("%Y-%m-%d %H:%M:%S")
    show_from = (now - datetime.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    rows = d.execute("SELECT ts,link,w,j,rs,rssi FROM c3_radar WHERE net_id=? AND ts>=? ORDER BY ts", (net["id"], since)).fetchall()
    by = {}
    for r in rows: by.setdefault(r["link"], []).append(r)
    links, room = {}, {"score": 0, "level": "STILL"}
    for link, rs in by.items():
        ws = sorted(r["w"] for r in rs)
        med = ws[len(ws) // 2]
        mad = sorted(abs(x - med) for x in ws)[len(ws) // 2]
        scale = 1.4826 * mad + 0.0005
        pts = [r for r in rs if r["ts"] >= show_from]
        if minutes > 120 and len(pts) > 720:   # long spans: max per bucket so short moves stay visible
            step = len(pts) // 720 + 1
            pts = [max(pts[i:i + step], key=lambda r: r["w"]) for i in range(0, len(pts), step)]
        sc = [round(max(0.0, (r["w"] - med) / scale), 1) for r in pts]
        last = sc[-1] if sc else 0
        recent = [x for r, x in zip(pts, sc) if r["ts"] >= (now - datetime.timedelta(seconds=20)).strftime("%Y-%m-%d %H:%M:%S")]
        cur = max(recent) if recent else 0
        level = next(name for lim, name in LEVELS if cur < lim)
        links[link] = dict(t=[int(datetime.datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S").timestamp() * 1000) for r in pts], score=sc, w=[round(r["w"], 4) for r in pts],
                           rssi=[r["rssi"] for r in pts], level=level, now=cur, last_ts=pts[-1]["ts"] if pts else None)
        if cur >= room["score"]: room = {"score": cur, "level": level}
    st = d.execute("SELECT data,ts FROM c3_events WHERE net_id=? AND t='rstate' ORDER BY id DESC LIMIT 1", (net["id"],)).fetchone()
    last = d.execute("SELECT MAX(ts) FROM c3_radar WHERE net_id=?", (net["id"],)).fetchone()[0]
    fresh = bool(last) and (now - datetime.datetime.strptime(last, "%Y-%m-%d %H:%M:%S")).total_seconds() < 150
    return dict(ok=True, server_ms=int(now.timestamp() * 1000), links=links, room=room if fresh else {"score": 0, "level": "NO DATA"}, last=last, last_ago=ago(last),
                state=json.loads(st["data"]) if st else None, levels=[[lim, n] for lim, n in LEVELS[:-1]])


@c3.route("/api/v1/c3/radar")
def api_radar():
    return jsonify(_radar(_net_by_key(), min(int(request.args.get("minutes", 10)), 7 * 24 * 60)))


@c3.route("/c3/<int:nid>/radar")
@login_required
def page_radar(nid):
    return jsonify(_radar(_net_for_user(nid), min(int(request.args.get("minutes", 10)), 7 * 24 * 60)))


# ---------------------------------------------------------------- page ----
@c3.route("/c3")
@login_required
def page():
    nets = db().execute("SELECT * FROM c3_nets WHERE claimed=1 ORDER BY id").fetchall()
    waiting = db().execute("SELECT COUNT(*) FROM c3_nets WHERE claimed=0").fetchone()[0]
    return render_template("c3.html", nets=nets, waiting=waiting, ota_url=OTA_URL)


@c3.route("/c3/claim", methods=["POST"])
@login_required
def claim():
    key = request.form.get("key", "").strip()
    name = request.form.get("name", "").strip() or "C3 network"
    if not KEY_RE.match(key):
        flash("That does not look like a C3 key (copy it in the app: 🌐 Net → Copy key)."); return redirect(url_for("c3.page"))
    n = db().execute("SELECT * FROM c3_nets WHERE key=?", (key,)).fetchone()
    if n and n["claimed"]:
        flash("This network is already added."); return redirect(url_for("c3.page"))
    if n:
        db().execute("UPDATE c3_nets SET claimed=1, name=?, project_id=? WHERE id=?", (name, session.get("pid", 1), n["id"]))
    else:   # added before the board's first report
        db().execute("INSERT INTO c3_nets(project_id,name,key,claimed,ts) VALUES(?,?,?,1,?)", (session.get("pid", 1), name, key, now()))
    db().commit()
    try:
        from app import log_activity; log_activity("added C3 network", name, "/c3"); db().commit()
    except Exception:
        pass
    flash("Network added." + ("" if n else " It shows data after the internet board's next report (every minute)."))
    return redirect(url_for("c3.page"))


@c3.route("/c3/<int:nid>/json")
@login_required
def page_json(nid):
    return jsonify(_state(_net_for_user(nid)))


@c3.route("/c3/<int:nid>/cmd", methods=["POST"])
@login_required
def page_cmd(nid):
    net = _net_for_user(nid)
    j = request.get_json(silent=True) or request.form
    return jsonify(ok=True, queued=_queue(net, j.get("cmd"), session["user"]))


@c3.route("/c3/<int:nid>/<action>", methods=["POST"])
@login_required
def page_action(nid, action):
    net = _net_for_user(nid)
    if action == "rename":
        db().execute("UPDATE c3_nets SET name=? WHERE id=?", (request.form.get("name", "C3 network")[:60], net["id"]))
    elif action == "remove":
        for t in ("c3_boards", "c3_reports", "c3_scans", "c3_events", "c3_cmds"):
            db().execute(f"DELETE FROM {t} WHERE net_id=?", (net["id"],))
        db().execute("DELETE FROM c3_nets WHERE id=?", (net["id"],))
    db().commit()
    return redirect(url_for("c3.page"))

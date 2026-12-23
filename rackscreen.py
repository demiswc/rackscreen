#!/usr/bin/env python3
"""rackscreen: live rack status on a Nextion or TJC serial display, no flashing needed.
Read-only: it never changes anything on the servers. Standard library only."""
import fcntl, glob, hashlib, http.client, json, os, random, re, signal, socket, ssl, struct
import sys, termios, threading, time, tomllib

END = b"\xff\xff\xff"
BLACK, WHITE, GREEN, RED = 0, 65535, 1024, 63488
AMBER, GREY, DARKRED, CYAN = 64512, 33808, 22528, 2047
BAUDS = {9600: termios.B9600, 115200: termios.B115200}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- data
def tcp_ok(host, port, timeout=3):
    try:
        socket.create_connection((host, port), timeout).close()
        return True
    except OSError:
        return False


def api_get(cfg, path, scheme):
    """GET from Proxmox VE/PBS. The certificate is checked before the token is sent."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    c = http.client.HTTPSConnection(cfg["host"], cfg["port"], timeout=8, context=ctx)
    try:
        c.connect()
        fp = hashlib.sha256(c.sock.getpeercert(True)).hexdigest()
        if fp != cfg["fingerprint"].replace(":", "").lower():
            raise RuntimeError("certificate changed, update its fingerprint in the config")
        sep = "=" if scheme == "PVEAPIToken" else ":"
        c.request("GET", "/api2/json" + path, headers={
            "Authorization": f"{scheme}={cfg['token_id']}{sep}{cfg['secret']}"})
        r = c.getresponse()
        body = r.read()
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status} {r.reason}")
        return json.loads(body)["data"]
    finally:
        c.close()


def read_ups(cfg):
    with socket.create_connection((cfg["host"], cfg["port"]), 4) as s:
        s.sendall(f"LIST VAR {cfg['name']}\n".encode())
        f = s.makefile("r", errors="replace")
        out = {}
        for line in f:
            if line.startswith("ERR"):
                raise RuntimeError(line.strip())
            if line.startswith("END LIST"):
                break
            m = re.match(r'VAR \S+ (\S+) "(.*)"', line)
            if m:
                out[m[1]] = m[2]
    if "ups.status" not in out:
        raise RuntimeError("no ups.status")

    def num(k):
        try:
            return float(out[k])
        except (KeyError, ValueError):
            return None
    return {"flags": out["ups.status"].split(), "charge": num("battery.charge"),
            "runtime": num("battery.runtime"), "load": num("ups.load")}


def read_node(cfg):
    d = api_get(cfg, f"/nodes/{cfg['node']}/status", "PVEAPIToken")
    pct = lambda x: 100 * x["used"] / x["total"] if x.get("total") else None
    return {"cpu": 100 * d["cpu"], "ram": pct(d["memory"]),
            "disk": pct(d["rootfs"]), "uptime": d["uptime"]}


def read_backups(cfg):
    since = int(time.time()) - 72 * 3600
    tasks = api_get(cfg, f"/nodes/localhost/tasks?typefilter=backup&limit=500&since={since}",
                    "PBSAPIToken")
    latest = {}
    for t in sorted((t for t in tasks if t.get("endtime")), key=lambda t: t["endtime"]):
        if t.get("worker_type") != "backup":
            continue
        m = re.search(r"(vm|ct|host)/([\w.\-]+)", t.get("worker_id") or "")
        latest[m[0] if m else "?"] = t
    good = lambda t: t.get("status") == "OK" or str(t.get("status")).startswith("WARNINGS")
    return {"ok": [k for k, t in latest.items() if good(t)],
            "failed": [k for k, t in latest.items() if not good(t)],
            "last_ok": max((t["endtime"] for t in latest.values() if good(t)), default=None)}


class PiHole:
    """Pi-hole v6 API. Only ever reads. Logs in once and reuses the session."""
    def __init__(self, cfg):
        self.cfg, self.sid = cfg, None

    def _call(self, c, method, path, body=None):
        c.request(method, "/api" + path, body, {"X-FTL-SID": self.sid} if self.sid else {})
        r = c.getresponse()
        raw = r.read()
        return r.status, json.loads(raw) if raw else {}

    def _get(self, c, path):
        st, d = self._call(c, "GET", path)
        if st == 401:                       # session missing or expired
            self.sid = None
            st, d = self._call(c, "POST", "/auth", json.dumps({"password": self.cfg["password"]}))
            if st != 200 or not d["session"]["valid"]:
                raise RuntimeError(f"Pi-hole login refused (HTTP {st})")
            self.sid = d["session"]["sid"]
            st, d = self._call(c, "GET", path)
        if st != 200:
            raise RuntimeError(f"HTTP {st} from {path}")
        return d

    def read(self):
        ctx = ssl.create_default_context()  # Pi-hole replaces its own certificate every
        ctx.check_hostname = False          # few weeks, so it cannot be pinned
        ctx.verify_mode = ssl.CERT_NONE
        c = http.client.HTTPSConnection(self.cfg["host"], self.cfg["port"], timeout=8, context=ctx)
        try:
            q = self._get(c, "/stats/summary")["queries"]
            sy = self._get(c, "/info/system")["system"]
            ram = sy["memory"]["ram"]
            cpu = sy["cpu"].get("%cpu")
            return {"blocking": self._get(c, "/dns/blocking")["blocking"],
                    "queries": q["total"], "blocked": q["blocked"], "percent": q["percent_blocked"],
                    "cpu": max(0, cpu) if cpu is not None else None,
                    "ram": 100 * (ram["total"] - ram["available"]) / ram["total"],
                    "temp": self._get(c, "/info/sensors")["sensors"].get("cpu_temp"),
                    "uptime": sy["uptime"]}
        finally:
            c.close()

    def logout(self):
        if self.sid:
            try:
                c = http.client.HTTPSConnection(self.cfg["host"], self.cfg["port"], timeout=2,
                                                context=ssl._create_unverified_context())
                self._call(c, "DELETE", "/auth")
                c.close()
            except (OSError, ValueError, http.client.HTTPException):
                pass


def cpu_temp():
    best = None
    for n in glob.glob("/sys/class/hwmon/hwmon*/name"):
        try:
            if open(n).read().strip() not in ("coretemp", "k10temp"):
                continue
            for t in glob.glob(os.path.dirname(n) + "/temp*_input"):
                v = int(open(t).read()) / 1000
                best = v if best is None else max(best, v)
        except (OSError, ValueError):
            pass
    return best


def host_temp(cfg):
    """CPU temperature in C: "local" sensor, the rack-temp helper on another host, or none."""
    source = cfg.get("temp", "none")
    if source == "none":
        return None
    if source == "local":
        return cpu_temp()
    with socket.create_connection((cfg["host"], int(source)), 3) as s:
        s.settimeout(3)
        data = b""
        while len(data) < 64 and (chunk := s.recv(64)):
            data += chunk
    v = float(data)
    if not 0 < v < 130:
        raise RuntimeError(f"odd temperature {v}")
    return v


class State:
    """Latest readings. A reading that fails becomes None, never a stale value."""
    def __init__(self, cfg):
        self.cfg, self.up, self.fails = cfg, {}, {}
        self.ups = self.host1 = self.host2 = self.backups = self.pihole = None
        self.temp1 = self.temp2 = None
        self.pi_api = PiHole(cfg["pihole"]) if "pihole" in cfg else None
        self.on_batt_since = None
        self.errors = {}

    def attempt(self, name, fn, *a):
        try:
            val = fn(*a)
            if self.errors.pop(name, None):
                log(name, "recovered")
        except Exception as e:
            val = None
            msg = f"{type(e).__name__}: {e}"
            if self.errors.get(name) != msg:
                log(name, "failed:", msg)
            self.errors[name] = msg
        setattr(self, name, val)

    def reach(self, name, ok):
        self.fails[name] = 0 if ok else self.fails.get(name, 0) + 1
        if ok:
            self.up[name] = True
        elif self.fails[name] >= 2:         # two misses, so one blip is not an alarm
            self.up[name] = False

    def poll_ups(self):
        self.attempt("ups", read_ups, self.cfg["ups"])
        if self.ups:
            if "OB" in self.ups["flags"]:
                self.on_batt_since = self.on_batt_since or time.monotonic()
            else:
                self.on_batt_since = None

    def poll_hosts(self):
        c = self.cfg
        for n in ("host1", "host2"):
            self.reach(n, tcp_ok(c[n]["host"], c[n]["port"]))
            self.attempt(n, read_node, c[n])
        self.reach("pi", tcp_ok(c["pi"]["host"], c["pi"]["port"]))
        self.reach("net", any(tcp_ok(h, 443) for h in c["net"]["hosts"]))
        self.attempt("temp1", host_temp, c["host1"])
        self.attempt("temp2", host_temp, c["host2"])

    def poll_pihole(self):
        if self.pi_api:
            self.attempt("pihole", self.pi_api.read)

    def poll_backups(self):
        self.attempt("backups", read_backups, self.cfg["pbs"])

    def start(self):
        def loop(fn, every):
            while True:
                try:
                    fn()
                except Exception as e:
                    log("poller error:", repr(e))
                time.sleep(every)
        for fn, every in ((self.poll_ups, 5), (self.poll_hosts, 10), (self.poll_backups, 120),
                          (self.poll_pihole, 20)):
            threading.Thread(target=loop, args=(fn, every), daemon=True).start()

    def backup_state(self):
        """(text, colour, is_alarm)"""
        b = self.backups
        if not b:
            return "no data", AMBER, False
        if b["failed"]:
            return f"{len(b['failed'])} FAILED", WHITE, True
        if b["last_ok"] is None:
            return "NONE 3 DAYS", WHITE, True
        age = time.time() - b["last_ok"]
        if age > self.cfg["pbs"]["max_age_hours"] * 3600:
            return f"OLD {ago(age)}", WHITE, True
        return f"OK {ago(age)} ago", WHITE, False

    def on_battery(self):
        return bool(self.ups and "OB" in self.ups["flags"])

    def alarm(self):
        return self.on_battery() or self.backup_state()[2] or False in self.up.values()

    def healthy(self):
        """Everything answering and nothing wrong. A missing reading is not healthy."""
        return (not self.alarm() and len(self.up) == 4 and all(self.up.values())
                and all((self.ups, self.host1, self.host2, self.backups))
                and "OL" in self.ups["flags"] and not {"LB", "RB"} & set(self.ups["flags"])
                and (self.pi_api is None or bool(self.pihole and self.pihole["blocking"] == "enabled")))


# ---------------------------------------------------------------- pages
def ago(s):
    s = max(0, int(s))
    return f"{s//60}m" if s < 3600 else f"{s//3600}h" if s < 172800 else f"{s//86400}d"


def p(v, unit="%"):
    return "--" if v is None else f"{v:.0f}{unit}"


def heat(v, warn, bad):
    return GREY if v is None else RED if v >= bad else AMBER if v >= warn else WHITE


def ups_line(st):
    u = st.ups
    if not u:
        return "UPS no data", AMBER
    f = u["flags"]
    word = "BATTERY" if "OB" in f else "MAINS" if "OL" in f else " ".join(f)[:8]
    extra = " CRIT" if "LB" in f else " REPLACE" if "RB" in f else ""
    return f"UPS {p(u['charge'])} {word}{extra}", AMBER if extra else WHITE


def countdown(st):
    if st.on_batt_since is None:
        return ""
    left = st.cfg["ups"]["shutdown_minutes"] * 60 - (time.monotonic() - st.on_batt_since)
    return f"{int(left)//60}:{int(left)%60:02d}" if left > 0 else "0:00"


def label(st, n):
    return st.cfg[n]["label"].upper()[:5] if n in ("host1", "host2") else n.upper()


# A page is a list of cells: (x, y, w, h, text, text colour, background, centred)
def rows(lines, bg, y0):
    return [(4, y0 + i * 34, 392, 32, t, c, bg, 0) for i, (t, c) in enumerate(lines)]


def page_overview(st, bg):
    cells = []
    for i, n in enumerate(("host1", "host2", "pi", "net")):
        up = st.up.get(n)
        cells.append((5 + i * 98, 5, 92, 50, label(st, n), WHITE,
                      GREY if up is None else GREEN if up else RED, 1))
    u, (bt, bc, _) = st.ups, st.backup_state()
    l2 = (f"Load {p(u and u['load'])}  "
          f"{p(u['runtime'] / 60 if u and u['runtime'] is not None else None, ' min')}")
    l4 = f"CPU {p(st.host1 and st.host1['cpu'])} / {p(st.host2 and st.host2['cpu'])}"
    return cells + rows([ups_line(st), (l2, WHITE), ("Backup " + bt, bc), (l4, WHITE)], bg, 62)


def page_power(st, bg):
    u = st.ups
    if not u:
        lines = [("UPS", CYAN), ("UPS no data", AMBER), ("", 0), ("", 0), ("", 0)]
    else:
        rt = u["runtime"]
        lines = [("UPS", CYAN), ups_line(st),
                 (f"Runtime {p(rt / 60 if rt is not None else None, ' min')}", WHITE),
                 (f"Load    {p(u['load'])}", heat(u["load"], 70, 90)),
                 (f"Shutdown in ~{countdown(st)}" if st.on_battery() else "Mains OK"
                  if "OL" in u["flags"] else "Status " + " ".join(u["flags"])[:14], WHITE)]
    return rows(lines, bg, 4)


def page_servers(st, bg):
    cells = []

    def row(i, label, a, ca, b, cb):
        y = 4 + i * 32
        cells.extend([(4, y, 100, 32, label, CYAN, bg, 0), (110, y, 140, 32, a, ca, bg, 0),
                      (256, y, 140, 32, b, cb, bg, 0)])
    row(0, "", label(st, "host1"), CYAN, label(st, "host2"), CYAN)
    d, a = st.host1 or {}, st.host2 or {}
    for i, (lab, k, w, b) in enumerate((("CPU", "cpu", 80, 95), ("RAM", "ram", 85, 95),
                                        ("DISK", "disk", 80, 90)), 1):
        row(i, lab, p(d.get(k)), heat(d.get(k), w, b), p(a.get(k)), heat(a.get(k), w, b))
    t1, t2 = st.temp1, st.temp2
    row(4, "TEMP", "n/a" if t1 is None else p(t1, "C"), heat(t1, 80, 90),
        "n/a" if t2 is None else p(t2, "C"), heat(t2, 80, 90))
    row(5, "UP", ago(d["uptime"]) if d else "--", WHITE, ago(a["uptime"]) if a else "--", WHITE)
    return cells


def page_pi(st, bg):
    h = st.pihole
    if not h:
        why = "no data" if st.pi_api else "not set up"
        return rows([("PI-HOLE", CYAN), (why, AMBER), ("", 0), ("", 0), ("", 0)], bg, 4)
    on = h["blocking"] == "enabled"
    cells = rows([("PI-HOLE", CYAN), ("Blocking " + ("ON" if on else h["blocking"][:9]),
                                      WHITE if on else AMBER),
                  (f"Queries {h['queries']:,}", WHITE),
                  (f"Blocked {h['blocked']:,}  {p(h['percent'])}", WHITE),
                  (f"CPU {p(h['cpu'])}  RAM {p(h['ram'])}", heat(max(h["cpu"] or 0, h["ram"]), 85, 95)),
                  ], bg, 4)
    x, y = 4, 172
    return cells + [(x, y, 160, 32, f"Temp {p(h['temp'], 'C')}", heat(h["temp"], 70, 80), bg, 0),
                    (196, y, 160, 32, f"Up {ago(h['uptime'])}", WHITE, bg, 0)]


def page_backups(st, bg):
    b, (bt, bc, _) = st.backups, st.backup_state()
    lines = [("BACKUPS", CYAN), (bt, bc)]
    if b:
        lines.append(("Last " + (time.strftime("%d %b %H:%M", time.localtime(b["last_ok"]))
                                 if b["last_ok"] else "none"), WHITE))
        lines.append((f"{len(b['ok'])} ok  {len(b['failed'])} failed", WHITE))
        lines.append((" ".join(b["failed"])[:23], WHITE))
    lines += [("", 0)] * (5 - len(lines))
    return rows(lines, bg, 4)


PAGES = [page_overview, page_power, page_servers, page_pi, page_backups]


# ---------------------------------------------------------------- screensaver
# Small glyphs as strokes (x1 y1 x2 y2) in an 8 x 10 box: katakana, digits, symbols
GLYPHS = [[tuple(map(int, st)) for st in g.split()] for g in (
    "0272 7245 3429", "7135 4349", "3031 0272 0204 7258", "1262 3239 0868", "0272 5059 5209",
    "0272 3208 7269 6949", "1262 0565 3049", "2005 1262 6229", "2004 1272 4229", "1171 7178 0878",
    "0272 2026 5055 5529", "1132 0547 4771", "0161 6109 3568", "0373 2028 2878", "0114 7139",
    "2015 1161 6129 2454", "0474 6121 4139", "0114 3134 7129", "1161 0474 4429", "2029 2465",
    "0474 4049 4929", "1262 0878", "0161 6109 1357", "7019 1267", "7009", "2108 5178",
    "1019 1454 1979", "0171 7139", "0548 0530 3078", "1151 1454 0979", "3007 0777 5478",
    "6009 1356", "1161 0474 3139 3979", "0262 1038 7355", "1151 5158 0878", "0161 6169 0565 0969",
    "0474 1161 7429", "1016 6065 6529", "1019 1974 7469", "1171 1118 7178 1878", "0104 0171 7129",
    "0132 0969 6973",
    "1060 6069 6919 1910", "4049 4022", "1060 6064 6414 1419 1969", "1060 6069 6919 1464",
    "1014 1464 6069", "6010 1014 1464 6469 6919", "6010 1019 1969 6964 6414", "1060 6039",
    "1060 1019 1969 6069 1464", "6010 1014 1464 6069", "1565 4248", "1363 1666", "4142 4748")]


class Rain:
    """Falling green code, mostly small stroke glyphs with a few big bright digit columns.
    Only the leading and trailing ends of each streak are sent, to suit a slow serial link."""
    HEAD, GREENS = 59387, (2016, 1696, 1184, 736)
    BIG = "0123456789"

    def __init__(self):
        big = set(random.sample(range(1, 12), 4))
        self.cols, x, slot = [], 0, 0
        while x + 11 <= 400:
            wide = slot in big and x + 17 <= 400
            self.cols.append({
                "x": x, "big": wide, "rows": 11 if wide else 17,
                "every": random.uniform(0.16, 0.42), "due": time.monotonic() + random.uniform(0, 3),
                "drops": []})
            x += 18 if wide else 12
            slot += 1
        for c in self.cols:
            self.spawn(c)

    def spawn(self, c):
        c["drops"].append({"head": -1, "len": random.randint(c["rows"] // 2, c["rows"] + 3),
                           "colour": random.choice(self.GREENS[:2] if c["big"] else self.GREENS),
                           "last": None, "gap": random.randint(2, 7)})

    @staticmethod
    def draw(c, r, glyph, colour):
        x = c["x"]
        if c["big"]:                    # built-in font, transparent so rows can sit close
            return [f'xstr {x},{r * 20},16,32,0,{colour},0,1,1,3,"{glyph}"']
        y, (strokes, flip) = r * 14 + 2, glyph
        fx = (lambda v: 7 - v) if flip else (lambda v: v)
        return [f"line {x + 1 + fx(a)},{y + b},{x + 1 + fx(p)},{y + q},{colour}"
                for a, b, p, q in strokes]

    def step(self):
        out, now = [], time.monotonic()
        for c in self.cols:
            if now < c["due"]:
                continue
            c["due"] = now + c["every"]
            rows = c["rows"]
            for d in list(c["drops"]):
                d["head"] += 1
                h = d["head"]
                lit = d["colour"] >= 1696           # dim streaks have no white tip
                if d["last"] is not None and lit and h - 1 < rows:
                    out += self.draw(c, h - 1, d["last"], d["colour"])
                if h < rows:
                    d["last"] = (random.choice(self.BIG) if c["big"]
                                 else (random.choice(GLYPHS), random.random() < 0.5))
                    out += self.draw(c, h, d["last"], self.HEAD if lit else d["colour"])
                t = h - d["len"]
                if 0 <= t < rows:
                    out.append(f"fill {c['x']},{t * 20 + 6},17,20,0" if c["big"]
                               else f"fill {c['x']},{t * 14},12,14,0")
                if t == d["gap"]:
                    self.spawn(c)
                if t >= rows:
                    c["drops"].remove(d)
        return out


# ---------------------------------------------------------------- screen
class ScreenGone(Exception):
    pass


class Screen:
    def __init__(self, pattern):
        self.pattern, self.fd, self.buf, self.touched = pattern, None, b"", False
        self.restarted = self.held = False
        self.pressed = None

    def _speed(self, baud):
        a = termios.tcgetattr(self.fd)
        a[0] = a[1] = a[3] = 0
        a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        a[4] = a[5] = BAUDS[baud]
        a[6][termios.VMIN], a[6][termios.VTIME] = 0, 1
        termios.tcsetattr(self.fd, termios.TCSADRAIN, a)
        termios.tcflush(self.fd, termios.TCIFLUSH)
        self.buf = b""

    def _write(self, data):
        while data:
            try:
                n = os.write(self.fd, data)
            except BlockingIOError:
                time.sleep(0.01)
                continue
            data = data[n:]

    def _read(self):
        """Return complete frames that have arrived; note taps on the way past."""
        self.buf += os.read(self.fd, 256)
        frames = []
        while self.buf:
            fixed = {0x67: 9, 0x68: 9, 0x71: 8, 0x65: 7}.get(self.buf[0])
            if fixed:
                if len(self.buf) < fixed:
                    break
                fr, self.buf = self.buf[:fixed], self.buf[fixed:]
                if not fr.endswith(END):            # noise: resynchronise
                    self.buf = fr[1:] + self.buf
                    continue
            else:
                i = self.buf.find(END)
                if i < 0:
                    self.buf = self.buf[-200:]
                    break
                fr, self.buf = self.buf[:i + 3], self.buf[i + 3:]
            if fr[0] == 0x67 and fr[5] == 1:
                self.pressed = time.monotonic()
            elif fr[0] == 0x67 or fr[0] == 0x65 and fr[3] == 0:
                self.touched = True                 # finger lifted
                if fr[0] == 0x67 and self.pressed and time.monotonic() - self.pressed > 1.5:
                    self.held = True
            elif fr[0] == 0x88 or fr == b"\0\0\0" + END:
                self.restarted = True
            else:
                frames.append(fr)
        return frames

    def _hello(self):
        self._write(END + b"connect" + END)
        stop = time.monotonic() + 0.8
        while time.monotonic() < stop:
            for f in self._read():
                if b"comok" in f:
                    return f[f.find(b"comok"):-3].decode("ascii", "replace")
        return None

    def open(self):
        self.close()
        paths = sorted(glob.glob(self.pattern))
        if not paths:
            raise ScreenGone(f"no adapter matching {self.pattern}")
        self.fd = os.open(paths[0], os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        fcntl.fcntl(self.fd, fcntl.F_SETFL, 0)
        for baud in (9600, 115200):
            self._speed(baud)
            who = self._hello()
            if who:
                break
        else:
            raise ScreenGone("adapter found but the screen is not answering")
        if baud == 9600:                            # go faster until the next power cycle
            self._write(b"baud=115200" + END)
            time.sleep(0.2)
            self._speed(115200)
            if self._hello():
                baud = 115200
            else:
                self._speed(9600)
                if not self._hello():
                    raise ScreenGone("lost the screen while changing speed")
        log("screen connected at", baud, who)
        self.restarted = self.touched = self.held = False
        self.cmd("bkcmd=3")

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def cmd(self, c, strict=True):
        """Send one command and wait for its acknowledgement."""
        self._write(c.encode("ascii", "replace") + END)
        stop = time.monotonic() + 1
        while time.monotonic() < stop:
            for f in self._read():
                if f[0] in (0x01, 0x71):
                    return True
                if len(f) == 4:
                    if strict:
                        log(f"screen refused ({f[0]:#04x}):", c)
                    return False
        raise ScreenGone("no reply to: " + c)

    def burst(self, cmds):
        """Stream drawing commands, keeping its 1 KB buffer busy but never overfull."""
        waiting, stop = [], time.monotonic() + 2
        cmds = [c.encode("ascii") + END for c in cmds]
        while cmds or waiting:
            batch = []
            while cmds and sum(map(len, waiting)) + len(cmds[0]) < 600:
                waiting.append(cmds.pop(0))
                batch.append(waiting[-1])
            if batch:
                self._write(b"".join(batch))
            done = sum(1 for f in self._read() if len(f) == 4)
            if done:
                del waiting[:done]
                stop = time.monotonic() + 2
            elif time.monotonic() > stop:
                raise ScreenGone("no reply while drawing the screensaver")

    def cell(self, x, y, w, h, text, fg, bg, centre):
        text = text.replace("\\", "/").replace('"', "'")
        if text:
            self.cmd(f'xstr {x},{y},{w},{h},0,{fg},{bg},{centre},1,1,"{text}"')
        else:
            self.cmd(f"fill {x},{y},{w},{h},{bg}")

    def stay_awake(self, brightness):
        for c in ("ussp=0", "thsp=0", "sleep=0", "sendxy=1", f"dim={brightness}"):
            self.cmd(c, strict=False)


# ---------------------------------------------------------------- main
def notify(msg):
    addr = os.environ.get("NOTIFY_SOCKET")
    if addr:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(msg.encode(), "\0" + addr[1:] if addr[0] == "@" else addr)


def run(cfg):
    st, scr = State(cfg), Screen(cfg["screen"]["device"])
    st.start()
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())
    notify("READY=1")
    page, shown, bg_shown, page_time, refresh, was_batt = 0, {}, None, 0, 0, False
    connected, complaint = False, None
    idle_limit = float(cfg["screen"].get("screensaver_minutes", 1)) * 60
    rain, rain_start, last_used, bad_since = None, 0, time.monotonic(), None
    while not stop.is_set():
        notify("WATCHDOG=1")
        now = time.monotonic()
        try:
            if not connected:
                scr.open()
                connected, complaint, shown, bg_shown, refresh = True, None, {}, None, 0
                rain, last_used, page = None, now, 0
            if scr.restarted:
                raise ScreenGone("screen restarted")
            if now >= refresh:                      # once a minute: repaint everything
                scr.stay_awake(cfg["screen"]["brightness"])
                shown, refresh = {}, now + 60
            # The rain means "all is well": trouble always brings the dashboard back
            bad_since = None if st.healthy() else bad_since or now
            if rain and now - rain_start < 1:       # ignore the end of the press that began it
                scr.touched = scr.held = False
            if rain and (scr.touched or st.alarm() or bad_since and now - bad_since > 30):
                rain, last_used, page, bg_shown = None, now, 0, None
                scr.touched = scr.held = False
            elif not rain and not bad_since and (scr.held or idle_limit and now - last_used > idle_limit):
                rain, rain_start = Rain(), now
                scr.touched = scr.held = False
                scr.cmd("cls 0")
                shown = {}
            if scr.touched:
                last_used = now
            scr.held = False
            if rain:
                scr.burst(rain.step())
                spare = 0.03 - (time.monotonic() - now)
                if spare > 0:
                    stop.wait(spare)
                scr._read()
                continue
            batt = st.on_battery()
            if batt and not was_batt:
                page, page_time, bg_shown = 1, now, None
            was_batt = batt
            if scr.touched:
                scr.touched = False
                page, page_time, bg_shown = (page + 1) % len(PAGES), now, None
            home = 1 if batt else 0
            if page != home and now - page_time > 60:
                page, bg_shown = home, None
            bg = DARKRED if st.alarm() else BLACK
            if bg != bg_shown:
                scr.cmd(f"cls {bg}")
                shown, bg_shown = {}, bg
            foot = [(4, 206, 160, 32, time.strftime("%H:%M:%S"), GREY if bg == BLACK else WHITE, bg, 0),
                    (330, 206, 66, 32, f"{page + 1}/{len(PAGES)}", GREY if bg == BLACK else WHITE, bg, 0)]
            for c in PAGES[page](st, bg) + foot:
                if shown.get(c[:2]) != c:           # only send what changed
                    scr.cell(*c)
                    shown[c[:2]] = c
                if scr.touched:
                    break
            until = time.monotonic() + (0 if scr.touched else 0.5)
            while time.monotonic() < until and not scr.touched and not stop.is_set():
                scr._read()
        except (ScreenGone, OSError, termios.error) as e:
            connected = False
            if str(e) != complaint:
                log("screen:", e)
                complaint = str(e)
            stop.wait(3)
    if st.pi_api:
        st.pi_api.logout()
    if connected:
        try:                                        # never leave old numbers looking live
            scr.cmd("cls 0")
            scr.cell(4, 70, 392, 40, "DASHBOARD STOPPED", AMBER, BLACK, 1)
            scr.cell(4, 115, 392, 40, time.strftime("%d %b %H:%M:%S"), GREY, BLACK, 1)
        except (ScreenGone, OSError):
            pass


def check(cfg):
    st = State(cfg)
    for _ in range(2):
        st.poll_hosts()
    st.poll_ups(), st.poll_backups(), st.poll_pihole()
    if st.pi_api:
        st.pi_api.logout()
    for n in ("host1", "host2", "pi", "net"):
        print(f"{n:8} reachable: {'yes' if st.up.get(n) else 'NO'}")
    for n in ("host1", "host2", "ups", "backups") + (("pihole",) if st.pi_api else ()):
        v = getattr(st, n)
        print(f"{n:8} {'OK   ' + str(v) if v else 'FAIL ' + st.errors.get(n, '')}")
    for n in ("temp1", "temp2"):
        print(f"{n:8} {p(getattr(st, n), 'C')} {st.errors.get(n, '')}")
    print("adapter ", ", ".join(glob.glob(cfg["screen"]["device"])) or "NOT FOUND")


def fingerprint(host, port):
    pem = ssl.get_server_certificate((host, int(port)), timeout=8)
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fingerprint"]:
        print(fingerprint(*sys.argv[2:4]))
        sys.exit()
    cred = os.environ.get("CREDENTIALS_DIRECTORY")
    path = os.environ.get("RACKSCREEN_CONFIG") or (cred + "/config" if cred else "/etc/rackscreen.toml")
    with open(path, "rb") as f:
        conf = tomllib.load(f)
    check(conf) if "--check" in sys.argv else run(conf)

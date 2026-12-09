#!/usr/bin/env python3
"""
logpanel.py - "Roco logs", a small live log web panel (Python standard library only).

Shows in a browser, live:
  * the systemd journal (journalctl -f)       -> all services and system messages
  * every log file matching the search globs  -> ROS 2, AIMA, /var/log, anything you add

Safety design (it runs next to the robot's motion control):
  * read-only: never writes, changes or deletes anything on the robot
  * runs at low CPU and disk priority (nice 15, idle I/O class)
  * hard limits: lines per second, bytes read per tick, files followed,
    folders scanned, browser connections, memory used for history
  * no symlink following while searching folders, /proc /sys /dev skipped
  * a password (token) is required (PASSWORD setting below)

Made for the AgiBot X2 Ultra development computer (Jetson Orin NX, Ubuntu 22.04,
Python 3.10, user "agi"), works on any Linux with Python 3.8+.
Run it as the normal user - no sudo needed (the X2 sandbox does not allow it).

Run:   python3 ~/roco/logpanel.py
       python3 ~/roco/logpanel.py --add "/some/dir/**/*.log"
Open:  http://10.0.1.41:8090/?token=x2ultra
"""

# ============================ SETTINGS ============================
# Password for the web page. Change it here before you start the panel.
# (You can also set it at start: python3 logpanel.py --token something)
PASSWORD = "x2ultra"
# Web page port.
PORT = 8090
# ==================================================================

import argparse
import atexit
import fnmatch
import glob
import hmac
import html
import json
import os
import pwd
import queue
import re
import select
import socket
import subprocess
import sys
import threading
import time
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


# ---------------------------------------------------------------- helpers

def real_home():
    """Home of the real user, also when started with sudo (sudo sets HOME=/root)."""
    user = os.environ.get("SUDO_USER")
    if user and user != "root":
        try:
            return pwd.getpwnam(user).pw_dir
        except KeyError:
            pass
    return os.path.expanduser("~")


HOME = real_home()

# Small, known places only. Add more with --add.
DEFAULT_GLOBS = [
    HOME + "/.ros/log/**/*.log",
    HOME + "/aimdk/**/*.log",
    HOME + "/.aima/**/*.log",
    HOME + "/.aima/**/log/*",
    HOME + "/agibot/**/*.log",
    HOME + "/log/**/*.log",
    HOME + "/logs/**/*.log",
    "/var/log/*.log",
    "/var/log/*/*.log",
    "/opt/agibot/**/*.log",
    "/agibot/**/*.log",
]
# These only repeat what the journal already shows.
JOURNAL_DUPLICATES = {"/var/log/syslog", "/var/log/messages", "/var/log/kern.log",
                      "/var/log/auth.log", "/var/log/daemon.log", "/var/log/user.log"}
SKIP_DIRS = ("/proc", "/sys", "/dev", "/run", "/snap")

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
LEVEL_RE = [
    ("error", re.compile(r"\b(FATAL|CRIT(ICAL)?|ERR(OR)?|EMERG|ALERT|PANIC|Traceback|Exception)\b|\[E\]|\bE\d{4}\b", re.I)),
    ("warn", re.compile(r"\bWARN(ING)?\b|\[W\]|\bW\d{4}\b", re.I)),
    ("debug", re.compile(r"\b(DEBUG|TRACE)\b|\[D\]", re.I)),
]


def detect_level(line):
    for name, rx in LEVEL_RE:
        if rx.search(line):
            return name
    return "info"


def short_name(path):
    if path.startswith(HOME + "/"):
        return "~" + path[len(HOME):]
    return path


def expand(pattern, max_depth=8, max_dirs=4000):
    """Like glob(), but '**' never follows symlinks and has depth/size limits."""
    if "**" not in pattern:
        return glob.glob(pattern)
    base = pattern.split("**", 1)[0].rstrip("/") or "/"
    bases = glob.glob(base) if glob.has_magic(base) else [base]
    flat = pattern.replace("**/", "")  # '**' may also match zero folders
    out, seen_dirs = [], 0
    for b in bases:
        if not os.path.isdir(b) or os.path.islink(b):
            continue
        b_depth = b.rstrip("/").count("/")
        for root, dirs, names in os.walk(b, followlinks=False):
            seen_dirs += 1
            if seen_dirs > max_dirs:
                return out
            if any(root == d or root.startswith(d + "/") for d in SKIP_DIRS) or root.count("/") - b_depth >= max_depth:
                dirs[:] = []
            for n in names:
                p = os.path.join(root, n)
                if fnmatch.fnmatch(p, pattern) or fnmatch.fnmatch(p, flat):
                    out.append(p)
    return out


# ---------------------------------------------------------------- hub

class Hub:
    """Keeps recent lines in memory and sends new ones to open browser pages."""

    def __init__(self, keep, max_rate):
        self.buf = deque(maxlen=keep)
        self.clients = []
        self.lock = threading.Lock()
        self.next_id = int(time.time() * 1000)  # grows across restarts too
        self.echo = True
        self.max_rate = max_rate
        self.burst = max_rate * 10          # startup burst allowance
        self.tokens = float(self.burst)
        self.last = time.time()
        self.sec = int(self.last)
        self.dropped = 0

    def _add(self, src, msg, lvl=None):
        item = {"id": self.next_id, "t": time.time(), "src": src,
                "lvl": lvl or detect_level(msg), "msg": msg}
        self.next_id += 1
        self.buf.append(item)
        for q in self.clients:
            try:
                q.put_nowait(item)
            except queue.Full:
                q.missed += 1  # a slow page misses lines instead of slowing the robot

    def _roll_second(self):
        now = time.time()
        self.tokens = min(self.burst, self.tokens + (now - self.last) * self.max_rate)
        self.last = now
        if int(now) != self.sec:
            if self.dropped:
                self._add("logpanel", "skipped %d lines: logs came faster than %d lines/s"
                          % (self.dropped, self.max_rate), "warn")
            self.sec, self.dropped = int(now), 0

    def push(self, src, msg):
        msg = ANSI_RE.sub("", msg.rstrip("\r\n"))
        if not msg.strip():
            return
        if len(msg) > 4000:
            msg = msg[:4000] + " …[cut]"
        with self.lock:
            self._roll_second()
            if self.tokens < 1:
                self.dropped += 1
                return
            self.tokens -= 1
            self._add(src, msg)

    def note(self, msg, lvl="info"):
        with self.lock:
            self._add("logpanel", msg, lvl)
        if self.echo:
            print("[%s] %s" % (lvl, msg), flush=True)

    def tick(self):
        with self.lock:
            self._roll_second()

    def subscribe(self, max_clients):
        with self.lock:
            if len(self.clients) >= max_clients:
                return None, None
            q = queue.Queue(maxsize=20000)
            q.missed = 0
            self.clients.append(q)
            return q, list(self.buf)

    def unsubscribe(self, q):
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)


# ---------------------------------------------------------------- readers

JOURNAL_PROC = [None]


@atexit.register
def _stop_journal():
    p = JOURNAL_PROC[0]
    if p and p.poll() is None:
        p.terminate()


def journal_reader(hub, backlog_lines):
    n, delay = backlog_lines, 5
    while True:
        try:
            p = subprocess.Popen(
                ["journalctl", "-f", "-n", str(n), "-o", "short-iso", "--no-pager"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                text=True, errors="replace", bufsize=1)
        except FileNotFoundError:
            hub.note("journalctl not found - the system journal is not shown", "warn")
            return
        JOURNAL_PROC[0] = p
        started = time.time()
        for line in p.stdout:
            if "not seeing messages from other users" in line or "Hint: You are currently" in line:
                hub.note("journal: this user can only see its own journal messages "
                         "(ask AgiBot support to add the user to the systemd-journal group)", "warn")
                continue
            hub.push("journal", line)
        p.wait()
        if time.time() - started > 60:
            delay = 5
        hub.note("journalctl stopped (code %s), retrying in %d s" % (p.returncode, delay), "warn")
        time.sleep(delay)
        delay = min(delay * 2, 300)
        n = 0


class FileTailer:
    def __init__(self, hub, globs, skip, max_files, max_age_min, interval, rescan):
        self.hub = hub
        self.globs = globs
        self.skip = skip
        self.max_files = max_files
        self.max_age = max_age_min * 60
        self.interval = interval
        self.rescan = rescan
        self.backlog = 16000             # bytes shown from an existing file at start
        self.per_file = 256 * 1024       # max bytes read from one file per tick
        self.per_tick = 1024 * 1024      # max bytes read from all files per tick
        self.jump = 8 * 1024 * 1024      # if this far behind, skip to the end
        self.files = {}                  # path -> [inode, offset, partial]
        self.known = OrderedDict()       # path -> (inode, offset) of files let go
        self.bad = set()                 # unreadable paths (already reported)
        self.warned_limit = False

    def _start_offset(self, path, st):
        k = self.known.pop(path, None)
        if k and k[0] == st.st_ino and k[1] <= st.st_size:
            return k[1]
        return max(0, st.st_size - self.backlog)

    def scan(self):
        now = time.time()
        added = 0
        unreadable = []
        for g in self.globs:
            try:
                paths = expand(g)
            except OSError:
                continue
            for path in paths:
                if path in self.files or path in self.bad or path in self.skip:
                    continue
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if not os.path.isfile(path) or now - st.st_mtime > self.max_age:
                    continue
                if len(self.files) >= self.max_files:
                    if not self.warned_limit:
                        self.hub.note("following the maximum of %d files - more are ignored "
                                      "(use --max-files or a narrower --add)" % self.max_files, "warn")
                        self.warned_limit = True
                    return added
                try:
                    with open(path, "rb"):
                        pass
                except OSError as e:
                    self.bad.add(path)
                    if len(self.bad) > 5000:
                        self.bad.clear()
                    unreadable.append(short_name(path))
                    continue
                self.files[path] = [st.st_ino, self._start_offset(path, st), b""]
                added += 1
        if unreadable:
            self.hub.note("%d log file(s) are not readable for this user and are skipped: %s%s"
                          % (len(unreadable), ", ".join(unreadable[:5]),
                             " …" if len(unreadable) > 5 else ""), "warn")
        return added

    def release(self, path, forget=False):
        ino, off, _ = self.files.pop(path)
        if not forget:
            self.known[path] = (ino, off)
            while len(self.known) > 5000:
                self.known.popitem(last=False)
        self.warned_limit = False

    def poll(self):
        now = time.time()
        budget = self.per_tick
        for path, state in list(self.files.items()):
            if budget <= 0:
                break  # the rest is read next tick
            try:
                st = os.stat(path)
            except OSError:
                self.release(path, forget=True)  # deleted
                continue
            ino, off, part = state
            if st.st_ino != ino or st.st_size < off:  # rotated or truncated
                ino, off, part = st.st_ino, 0, b""
            if st.st_size == off:
                state[0], state[1] = ino, off
                if now - st.st_mtime > self.max_age:
                    self.release(path)  # idle: free the slot, remember position
                continue
            if st.st_size - off > self.jump:
                self.hub.note("%s grew too fast, skipped %d MB"
                              % (short_name(path), (st.st_size - off - self.backlog) >> 20), "warn")
                off, part = st.st_size - self.backlog, b""
            want = min(st.st_size - off, self.per_file, budget)
            try:
                with open(path, "rb") as f:
                    f.seek(off)
                    data = f.read(want)
                    off = f.tell()
            except OSError:
                continue
            budget -= len(data)
            data = part + data
            lines = data.split(b"\n")
            part = lines.pop()
            if len(part) > 16000:
                lines.append(part)
                part = b""
            src = short_name(path)
            for raw in lines:
                self.hub.push(src, raw.decode("utf-8", "replace"))
            self.files[path] = [ino, off, part]

    def run(self):
        self.scan()
        self.hub.note("following %d log files" % len(self.files))
        last = time.time()
        while True:
            try:
                if time.time() - last > self.rescan:
                    last = time.time()
                    n = self.scan()
                    if n:
                        self.hub.note("now following %d new log file(s)" % n)
                self.poll()
                self.hub.tick()
            except Exception as e:  # never let the reader thread die
                self.hub.note("file reader error: %r" % (e,), "error")
                time.sleep(2)
            time.sleep(self.interval)


# ---------------------------------------------------------------- web page

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Roco logs</title>
<style>
:root{--bg:#0f1115;--panel:#171a21;--line:#262a33;--text:#d7dae0;--dim:#7d8590;
--err:#ff6b6b;--warn:#f5c04a;--dbg:#6c7a89;--acc:#58a6ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:13px/1.45 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
display:flex;flex-direction:column;height:100vh}
header{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px 10px;background:var(--panel);border-bottom:1px solid var(--line)}
header b{font-family:system-ui,sans-serif;font-size:14px;margin-right:6px}
input,select,button{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:5px 8px;font:inherit}
input#q{flex:1;min-width:180px}
button{cursor:pointer}button.on{border-color:var(--acc);color:var(--acc)}
#stat{color:var(--dim);font-size:12px;margin-left:auto}
#dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--err);margin-right:5px}
#dot.ok{background:#3fb950}
main{display:flex;flex:1;min-height:0}
aside{width:260px;overflow:auto;border-right:1px solid var(--line);padding:8px;background:var(--panel);font-size:12px}
aside label{display:flex;gap:6px;align-items:center;padding:2px 0;cursor:pointer;word-break:break-all}
aside .cnt{color:var(--dim);margin-left:auto}
aside .tools{display:flex;gap:6px;margin-bottom:6px}
#log{flex:1;overflow:auto;padding:4px 0}
.r{display:flex;gap:10px;padding:1px 10px;white-space:pre-wrap;word-break:break-word}
.r:hover{background:#1c2029}
.r .t{color:var(--dim);flex:none}
.r .s{color:var(--acc);flex:none;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.r.error .m{color:var(--err)}.r.warn .m{color:var(--warn)}.r.debug .m{color:var(--dbg)}
mark{background:#634d00;color:inherit}
@media (max-width:700px){aside{display:none}.r .s{max-width:110px}}
</style></head><body>
<header>
  <b>Roco logs</b><span id="host" style="color:var(--dim)">__HOST__</span>
  <input id="q" placeholder="Search (text or /regex/)">
  <select id="lvl">
    <option value="debug">All levels</option>
    <option value="info" selected>Info and up</option>
    <option value="warn">Warnings and errors</option>
    <option value="error">Errors only</option>
  </select>
  <button id="pause">Pause</button>
  <button id="follow" class="on">Auto-scroll</button>
  <button id="clear">Clear</button>
  <button id="save">Download</button>
  <span id="stat"><span id="dot"></span><span id="st">connecting…</span></span>
</header>
<main>
  <aside>
    <div class="tools"><button id="all">All</button><button id="none">None</button></div>
    <div id="srcs"></div>
  </aside>
  <div id="log"></div>
</main>
<script>
const MAX=20000, TRIM=2000, RANK={debug:0,info:1,warn:2,error:3};
let rows=[]; const srcs=new Map(), hidden=new Set();
let paused=false, follow=true, pending=[], rx=null, minLvl=1, connected=false;
const $=id=>document.getElementById(id), logEl=$("log");
const token=new URLSearchParams(location.search).get("token")||"";

function fmt(t){const d=new Date(t*1000);return d.toTimeString().slice(0,8)+"."+String(d.getMilliseconds()).padStart(3,"0")}
function visible(r){
  if(RANK[r.lvl]<minLvl||hidden.has(r.src))return false;
  if(rx&&!rx.test(r.msg)&&!rx.test(r.src))return false;
  return true}
function el(r){
  const d=document.createElement("div");d.className="r "+r.lvl;
  const t=document.createElement("span");t.className="t";t.textContent=fmt(r.t);
  const s=document.createElement("span");s.className="s";s.textContent=r.src;s.title=r.src;
  const m=document.createElement("span");m.className="m";
  if(rx){const g=new RegExp(rx.source,"gi");let last=0,x,n=0;
    while((x=g.exec(r.msg))&&x[0].length&&n++<50){m.append(r.msg.slice(last,x.index));
      const k=document.createElement("mark");k.textContent=x[0];m.append(k);last=x.index+x[0].length}
    m.append(r.msg.slice(last))}else m.textContent=r.msg;
  d.append(t,s,m);r.el=d;return d}
function redraw(){
  const f=document.createDocumentFragment();
  for(const r of rows){r.el=null;if(visible(r))f.append(el(r))}
  logEl.replaceChildren(f);if(follow)logEl.scrollTop=logEl.scrollHeight}
function addSrc(name){
  const v=srcs.get(name);if(v){v.n++;return}
  const lab=document.createElement("label"),cb=document.createElement("input"),
        nm=document.createElement("span"),c=document.createElement("span");
  cb.type="checkbox";cb.checked=!hidden.has(name);
  cb.onchange=()=>{cb.checked?hidden.delete(name):hidden.add(name);redraw()};
  nm.textContent=name;c.className="cnt";lab.append(cb,nm,c);lab.dataset.n=name;
  srcs.set(name,{n:1,cb,c});
  const box=$("srcs"),after=[...box.children].find(x=>x.dataset.n.localeCompare(name)>0);
  box.insertBefore(lab,after||null)}
function ingest(batch){
  const f=document.createDocumentFragment();
  for(const r of batch){r.el=null;rows.push(r);addSrc(r.src);if(visible(r))f.append(el(r))}
  logEl.append(f);
  if(rows.length>MAX+TRIM){const old=rows.slice(0,rows.length-MAX);rows=rows.slice(rows.length-MAX);
    for(const r of old)if(r.el)r.el.remove()}
  if(follow)logEl.scrollTop=logEl.scrollHeight}
setInterval(()=>{for(const v of srcs.values())v.c.textContent=v.n;
  if(!paused&&pending.length){const b=pending;pending=[];ingest(b)}
  if(paused&&pending.length>MAX)pending=pending.slice(-MAX);
  if(connected)$("st").textContent=rows.length+" lines"+(paused?" · paused ("+pending.length+" waiting)":"")},400);

function connect(){
  const es=new EventSource("stream"+(token?"?token="+encodeURIComponent(token):""));
  es.onopen=()=>{connected=true;$("dot").className="ok"};
  es.onmessage=e=>{pending.push(JSON.parse(e.data))};
  es.addEventListener("full",()=>{connected=false;$("st").textContent="too many open pages - close one";es.close();setTimeout(connect,10000)});
  es.onerror=()=>{connected=false;$("dot").className="";$("st").textContent="disconnected, retrying…";
    if(es.readyState===2)setTimeout(connect,5000)};
}
$("q").oninput=e=>{const v=e.target.value.trim();
  try{rx=!v?null:(v.length>2&&v.startsWith("/")&&v.endsWith("/"))?new RegExp(v.slice(1,-1),"i"):new RegExp(v.replace(/[.*+?^${}()|[\]\\]/g,"\\$&"),"i")}catch{rx=null}
  redraw()};
$("lvl").onchange=e=>{minLvl=RANK[e.target.value];redraw()};
$("pause").onclick=e=>{paused=!paused;e.target.classList.toggle("on",paused);e.target.textContent=paused?"Resume":"Pause"};
$("follow").onclick=e=>{follow=!follow;e.target.classList.toggle("on",follow);if(follow)logEl.scrollTop=logEl.scrollHeight};
$("clear").onclick=()=>{rows=[];logEl.replaceChildren()};
$("all").onclick=()=>{hidden.clear();for(const v of srcs.values())v.cb.checked=true;redraw()};
$("none").onclick=()=>{for(const [k,v] of srcs){hidden.add(k);v.cb.checked=false}redraw()};
$("save").onclick=()=>{const txt=rows.filter(visible).map(r=>fmt(r.t)+"  "+r.src+"  "+r.msg).join("\n");
  const a=document.createElement("a");a.href=URL.createObjectURL(new Blob([txt],{type:"text/plain"}));
  a.download="roco-logs-"+new Date().toISOString().slice(0,19).replace(/:/g,"-")+".txt";a.click()};
logEl.onscroll=()=>{const atEnd=logEl.scrollHeight-logEl.scrollTop-logEl.clientHeight<30;
  if(!atEnd&&follow){follow=false;$("follow").classList.remove("on")}};
connect();
</script></body></html>
"""


def make_handler(hub, token, max_clients):
    token_b = token.encode()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 60  # a vanished browser cannot hold a thread forever

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="text/plain; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            given = parse_qs(u.query).get("token", [""])[0].encode("utf-8", "replace")
            if token_b and not hmac.compare_digest(given, token_b):
                time.sleep(0.5)  # slows down password guessing
                self._send(401, b"Wrong or missing password. Add ?token=YOUR_PASSWORD to the end of the address "
                                b"(the password is set at the top of logpanel.py)\n")
                return
            if u.path in ("/", "/index.html"):
                page = PAGE.replace("__HOST__", html.escape(socket.gethostname()))
                self._send(200, page.encode(), "text/html; charset=utf-8")
            elif u.path == "/stream":
                self.stream()
            else:
                self._send(404, b"Not found\n")

        def _client_gone(self):
            # the browser closed the page: the socket becomes readable with no data
            try:
                r, _, _ = select.select([self.connection], [], [], 0)
                return bool(r) and self.connection.recv(1, socket.MSG_PEEK) == b""
            except OSError:
                return True

        def stream(self):
            q, backlog = hub.subscribe(max_clients)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if q is None:
                self.wfile.write(b"event: full\ndata: x\n\n")
                self.close_connection = True
                return
            try:
                last = int(self.headers.get("Last-Event-ID") or 0)
            except ValueError:
                last = 0

            def enc(i):
                return b"id: %d\ndata: %s\n\n" % (i["id"], json.dumps(i).encode())
            try:
                self.wfile.write(b"retry: 3000\n\n")
                self.wfile.write(b"".join(enc(i) for i in backlog if i["id"] > last))
                self.wfile.flush()
                idle = 0
                while True:
                    if self._client_gone():
                        break
                    if q.missed:
                        n, q.missed = q.missed, 0
                        note = {"id": 0, "t": time.time(), "src": "logpanel", "lvl": "warn",
                                "msg": "this page missed %d lines (too many at once)" % n}
                        self.wfile.write(b"data: " + json.dumps(note).encode() + b"\n\n")
                    try:
                        chunk = [q.get(timeout=1)]
                        idle = 0
                        while len(chunk) < 500:
                            try:
                                chunk.append(q.get_nowait())
                            except queue.Empty:
                                break
                        self.wfile.write(b"".join(enc(i) for i in chunk))
                    except queue.Empty:
                        idle += 1
                        if idle % 10:
                            continue
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (OSError, ValueError):
                pass
            finally:
                hub.unsubscribe(q)
                self.close_connection = True

    return H


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16


# ---------------------------------------------------------------- main

def my_addresses():
    """IPv4 addresses of this machine, cable address (10.0.1.x) first."""
    ips = []
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5).stdout
        ips = [x for x in out.split() if x.count(".") == 3 and not x.startswith("127.")]
    except (OSError, subprocess.SubprocessError):
        pass
    if not ips:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("10.0.1.2", 9))  # no packet is sent
            ips = [s.getsockname()[0]]
            s.close()
        except OSError:
            ips = ["<robot-ip>"]
    ips.sort(key=lambda x: (not x.startswith("10.0.1."), x.startswith("172.17.")))
    return ips


def lower_priority():
    try:
        os.nice(15)
    except OSError:
        pass
    try:  # idle I/O class: only reads the disk when nothing else needs it
        subprocess.run(["ionice", "-c", "3", "-p", str(os.getpid())],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def main():
    ap = argparse.ArgumentParser(description="Roco logs - live log web panel")
    ap.add_argument("--host", default="0.0.0.0", help="address to listen on (default: all)")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--add", action="append", default=[], metavar="GLOB",
                    help='extra log files, e.g. --add "/var/aima/**/*.log" (repeatable)')
    ap.add_argument("--only", action="store_true", help="use only the --add globs, not the defaults")
    ap.add_argument("--no-journal", action="store_true", help="do not show the systemd journal")
    ap.add_argument("--token", default=PASSWORD, help="password for the page (default: PASSWORD at the top of this file)")
    ap.add_argument("--no-token", action="store_true", help="no password (only on a trusted cable network)")
    ap.add_argument("--keep", type=int, default=5000, help="history lines kept for newly opened pages")
    ap.add_argument("--max-files", type=int, default=200)
    ap.add_argument("--max-age", type=int, default=120,
                    help="ignore files not changed in this many minutes (default 120)")
    ap.add_argument("--max-rate", type=int, default=2000, help="max log lines per second (default 2000)")
    ap.add_argument("--max-clients", type=int, default=4, help="max open browser pages (default 4)")
    ap.add_argument("--interval", type=float, default=0.5, help="how often files are checked, seconds")
    ap.add_argument("--rescan", type=float, default=30, help="how often to look for new files, seconds")
    a = ap.parse_args()

    a.interval = max(0.2, a.interval)
    a.rescan = max(5.0, a.rescan)
    token = "" if a.no_token else a.token

    lower_priority()
    hub = Hub(max(100, min(a.keep, 50000)), max(50, a.max_rate))
    globs = ([] if a.only else DEFAULT_GLOBS) + a.add
    skip = set() if a.no_journal else set(JOURNAL_DUPLICATES)

    try:
        srv = Server((a.host, a.port), make_handler(hub, token, max(1, a.max_clients)))
    except OSError as e:
        if a.port < 1024:
            sys.exit("Cannot use port %d: ports below 1024 need root. Use for example --port 8090" % a.port)
        sys.exit("Cannot start on port %d: %s. Is Roco logs already running? "
                 "Stop it, or use another port: --port 8091" % (a.port, e.strerror))

    suffix = "/?token=" + token if token else "/"
    print("Roco logs is running. Open one of these in your browser:")
    for ip in my_addresses() if a.host == "0.0.0.0" else [a.host]:
        print("  http://%s:%d%s" % (ip, a.port, suffix))
    print("Reading logs of: %s   |   Stop with Ctrl+C" % HOME, flush=True)

    if not a.no_journal:
        threading.Thread(target=journal_reader, args=(hub, 300), daemon=True).start()
    tailer = FileTailer(hub, globs, skip, max(1, a.max_files), a.max_age, a.interval, a.rescan)
    threading.Thread(target=tailer.run, daemon=True).start()
    try:
        srv.serve_forever(poll_interval=1)
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()

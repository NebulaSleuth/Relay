# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""The relay's web pages: the relay manager in a browser.

    python relay.py --web 127.0.0.1:8080

Served by the relay itself (asyncio, the same statistics database), so
what a page shows is what the C64s see. Anyone may look at the games and
their leaderboards. A player logs in with a registered name and its token:
the 16 hex digits the C64 relay manager shows, or the player's VICX.ID
file (16 bytes: the name, then the token), which the browser reads on the
player's own machine and turns into the same two fields; the file itself is
never sent. Logged in, the player can rename the name (its results go with
it), remove its history in one game or all, and download a VICX.ID for the
name it has now: after a rename the old file names a name that no longer
exists, and the C64 would play as a guest until VICX.ID is replaced.

A session is a random cookie the relay keeps in memory for an hour
(HttpOnly, SameSite=Strict), and every form carries the session's own
check value as well. Five failed logins a minute from an address, then
nothing for that minute. The token travels as plainly as it does over UDP:
put the pages behind HTTPS (a reverse proxy) before they face the internet.
"""
import asyncio
import hashlib
import html
import ipaddress
import json
import re
import secrets
import sqlite3
import time
import urllib.parse
from email import policy
from email.parser import BytesParser
from pathlib import Path

import protocol as P
from registry import INPUT_SIZES, LOGO_MAX, LOGO_SIZE, check_logo, check_settings

HERE = Path(__file__).resolve().parent
LOGOS = HERE / "logos"                  # the operator's games' logos (CODE.png) and relay.png
GUIDE = HERE / "docs" / "guide.md"
TOOL = HERE / "tools" / "request.py"
SDK = HERE / "sdk"
SDK_FILES = {"relay.inc": "text/plain; charset=utf-8", "example.s": "text/plain; charset=utf-8",
             "example.cfg": "text/plain; charset=utf-8", "relay.h": "text/plain; charset=utf-8",
             "relay.c": "text/plain; charset=utf-8", "example.c": "text/plain; charset=utf-8",
             "relay.bas": "text/plain; charset=utf-8", "relay.prg": "application/octet-stream"}

SESSION_SECONDS = 3600
LOGIN_TRIES = 5                 # failed logins a minute from one address
REGISTER_TRIES = 3              # registration forms a minute from one address
MAX_BODY = 4096
REGISTER_BODY = LOGO_MAX + 8192 # the registration form: a logo and the fields
MAX_SESSIONS = 10000
CONTACT_LEN = 80
ADMIN_SECONDS = 1800
ADMIN_TRIES = 5                 # failed admin logins a minute from one address
ADMIN_TRIES_HOUR = 20           # ... an hour from everywhere, then none for the rest of the hour
ADMIN_FROM = "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
ADMIN_COOKIE = "relay_admin"
COOKIE = "relay_session"
FORM_COOKIE = "relay_form"      # the registration form's check value (no login there)

STYLE = """
:root{--bg:#0d0e24;--panel:#17193a;--panel2:#1f2250;--line:#2f3370;--text:#e6e8ff;--muted:#a0a6d8;
      --accent:#8f84ff;--cyan:#7fd3e0;--ok:#5fc27a;--bad:#e2685c}
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;margin:0;background:var(--bg);color:var(--text);
     line-height:1.5;background-image:radial-gradient(circle at 50% -20%,#2a2470 0,transparent 60%)}
.wrap{max-width:60rem;margin:0 auto;padding:0 1.25rem}
header.top{border-bottom:1px solid var(--line);background:rgba(13,14,36,.85)}
header.top .wrap{display:flex;flex-wrap:wrap;gap:.5rem 1.5rem;align-items:center;justify-content:space-between;
                 padding-top:.9rem;padding-bottom:.9rem}
header.top img{height:57px;display:block;border-radius:4px}
nav a{color:var(--muted);text-decoration:none;margin-left:1.1rem;font-weight:500}
nav a:hover,nav a.on{color:var(--text)}
nav a.cta{color:#fff;background:var(--accent);padding:.35rem .8rem;border-radius:6px}
main{padding:2rem 0 3rem}
h1{font-size:1.7rem;margin:0 0 1rem;letter-spacing:.01em}
h2{font-size:1.25rem;margin:2rem 0 .6rem;color:var(--cyan)}
h3{font-size:1.05rem;margin:1.6rem 0 .5rem}
h4{font-size:1rem;margin:1.4rem 0 .4rem;color:var(--cyan)}
a{color:var(--cyan)}
p.lead{font-size:1.1rem;color:var(--muted);max-width:44rem}
img.pix{image-rendering:pixelated;image-rendering:crisp-edges}
.games{display:grid;grid-template-columns:repeat(auto-fill,minmax(17rem,1fr));gap:1.2rem;margin:1.5rem 0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden;
      text-decoration:none;color:var(--text);display:flex;flex-direction:column;transition:transform .1s,border-color .1s}
.card:hover{transform:translateY(-2px);border-color:var(--accent)}
.card .art{background:#000;aspect-ratio:3/1;display:flex;align-items:center;justify-content:center}
.card .art img{width:100%;height:100%;object-fit:contain}
.card .art span{font:700 2rem ui-monospace,monospace;color:var(--accent);letter-spacing:.2em}
.card .info{padding:.8rem 1rem;display:flex;justify-content:space-between;align-items:baseline}
.card b{font-size:1.05rem}
.card small,.hint{color:var(--muted);font-size:.9rem}
.banner{background:#000;border:1px solid var(--line);border-radius:10px;max-width:36rem;margin-bottom:1rem}
.banner img{width:100%;display:block}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:1.2rem 1.4rem;margin:1.2rem 0}
.panel h2:first-child{margin-top:0}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(16rem,1fr));gap:1.2rem}
table{border-collapse:collapse;width:100%;margin:1rem 0;background:var(--panel);border:1px solid var(--line);
      border-radius:8px;overflow:hidden}
th,td{padding:.45rem .7rem;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{background:var(--panel2);color:var(--muted);font-weight:600;font-size:.9rem}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
tr:last-child td{border-bottom:0}
tr.me td{background:#3a3470;font-weight:600}
form.inline{display:inline}
fieldset{border:1px solid var(--line);background:var(--panel);border-radius:10px;margin:1rem 0;padding:1rem 1.4rem}
legend{color:var(--cyan);padding:0 .4rem}
label{display:block;margin:.6rem 0}
label span{display:inline-block;min-width:9rem;color:var(--muted)}
input[type=text],input[type=number],input[type=email],input[type=password]{font:1rem ui-monospace,monospace;padding:.4rem .5rem;
      background:#0b0c20;color:var(--text);border:1px solid var(--line);border-radius:6px}
input.up{text-transform:uppercase}
input[type=file]{color:var(--muted)}
button{font-size:1rem;padding:.45rem 1rem;cursor:pointer;background:var(--accent);color:#fff;border:0;border-radius:6px}
button:hover{filter:brightness(1.1)}
button.danger{background:#a33}
.msg,.err{padding:.7rem 1rem;border-radius:6px;margin:1rem 0}
.msg{background:#183a28;border-left:4px solid var(--ok)}
.err{background:#3d1d22;border-left:4px solid var(--bad)}
code{background:#0b0c20;border:1px solid var(--line);padding:0 .3rem;border-radius:4px;font-size:.92em}
pre{background:#0b0c20;border:1px solid var(--line);border-radius:8px;padding:.9rem 1rem;overflow:auto}
pre code{border:0;padding:0;background:none}
.doc table{font-size:.92rem}
.doc li{margin:.2rem 0}
.pager{display:flex;gap:1rem;align-items:center;color:var(--muted)}
footer{border-top:1px solid var(--line);color:var(--muted);font-size:.9rem;padding:1.2rem 0 2rem}
footer a{color:var(--muted)}
"""

LOGIN_JS = """
document.getElementById('idfile').addEventListener('change', async e => {
  const f = e.target.files[0]; if (!f) return;
  const b = new Uint8Array(await f.arrayBuffer());
  const note = document.getElementById('filenote');
  if (b.length < 16) { note.textContent = 'Not a VICX.ID: it is ' + b.length + ' bytes, 16 expected.'; return; }
  let name = ''; for (let i = 0; i < 8 && b[i]; i++) name += String.fromCharCode(b[i]);
  let tok = ''; for (let i = 8; i < 16; i++) tok += b[i].toString(16).padStart(2, '0');
  document.getElementById('name').value = name;
  document.getElementById('token').value = tok.toUpperCase();
  note.textContent = /^0+$/.test(tok) ? 'This VICX.ID holds a guest name with no token: register it on the C64 first.'
                                       : 'Read ' + name + ' from the file.';
});
"""


class Web:
    """The pages, for one Relay (its stats and catalog)."""

    def __init__(self, relay, admin=None, admin_from=ADMIN_FROM, proxy=False):
        """admin: the file with the admin password's hash (admin-password
        writes it), or None for no admin pages; admin_from: the networks the
        admin pages answer (anywhere else they don't exist); proxy: behind
        an HTTPS reverse proxy on this machine, whose X-Forwarded-For (its
        last address) is the visitor's address and X-Forwarded-Proto says
        HTTPS (then the cookies are Secure)."""
        self.relay = relay
        self.proxy = proxy
        self.admin_file = Path(admin) if admin else None
        self.admin_from = [ipaddress.ip_network(n.strip(), strict=False) for n in admin_from.split(",") if n.strip()]
        self.admins = {}        # admin session id -> {"check", "until"}
        self.admin_failed = {}  # IP address -> (minute, failed admin logins)
        self.admin_failed_hour = (0, 0)     # (hour, failed admin logins from anywhere)
        self.sessions = {}      # session id -> {"name", "check", "until"}
        self.failed = {}        # IP address -> (minute, failed logins)
        self.registers = {}     # IP address -> (minute, registration forms)
        self.server = None

    async def start(self, host, port):
        self.server = await asyncio.start_server(self.handle, host, port)
        return self.server.sockets[0].getsockname()[1]

    def close(self):
        if self.server:
            self.server.close()

    # --- HTTP ------------------------------------------------------------------
    async def handle(self, reader, writer):
        try:
            status, headers, body = await asyncio.wait_for(self.serve(reader, writer), 10)
        except (asyncio.TimeoutError, ConnectionError, ValueError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError):
            status, headers, body = 400, {}, b"bad request"
        except Exception as e:                      # (a bug or the database: answer, log, go on)
            self.relay.log("web_error", error=f"{type(e).__name__}: {e}")
            status, headers, body = 500, {}, b"server error"
        try:
            head = [f"HTTP/1.1 {status} {STATUS_TEXT.get(status, '')}",
                    "Connection: close", f"Content-Length: {len(body)}",
                    "X-Content-Type-Options: nosniff", "Referrer-Policy: same-origin",
                    "Content-Security-Policy: default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
                    "script-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"]
            headers.setdefault("Content-Type", "text/html; charset=utf-8")
            head += [f"{k}: {v}" for k, v in headers.items()]
            writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + body)
            await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    async def serve(self, reader, writer):
        line = (await reader.readuntil(b"\r\n")).decode("latin-1").split()
        if len(line) != 3:
            raise ValueError("request line")
        method, target = line[0], line[1]
        headers = {}
        while True:
            h = await reader.readuntil(b"\r\n")
            if h == b"\r\n":
                break
            if len(headers) > 50:
                raise ValueError("headers")
            k, _, v = h.decode("latin-1").partition(":")
            headers[k.strip().lower()] = v.strip()
        url = urllib.parse.urlsplit(target)
        ip = (writer.get_extra_info("peername") or ("?",))[0]
        secure = False
        if self.proxy and ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):    # (the HTTPS proxy's word)
            fwd = headers.get("x-forwarded-for", "").split(",")[-1].strip()
            if fwd:
                ip = fwd
            secure = headers.get("x-forwarded-proto", "") == "https"
        status, hd, body = await self.route(method, url, headers, reader, ip)
        if secure and "Set-Cookie" in hd:
            hd["Set-Cookie"] += "; Secure"
        return status, hd, body

    async def route(self, method, url, headers, reader, ip):
        if url.path.startswith("/admin") and not self.admin_open(ip):
            return 404, {"Content-Type": "text/plain"}, b"not found"     # (as if there were none)
        length = int(headers.get("content-length", "0") or 0)
        if length < 0 or length > (REGISTER_BODY if url.path in ("/register", "/admin/logo") else MAX_BODY):
            return 413, {"Content-Type": "text/plain"}, b"too large"
        body = await reader.readexactly(length) if length else b""
        query = dict(urllib.parse.parse_qsl(url.query))
        ctype = headers.get("content-type", "")
        files = {}
        if method == "POST" and ctype.lower().startswith("multipart/form-data"):
            form, files = multipart(ctype, body)
        else:
            form = dict(urllib.parse.parse_qsl(body.decode("latin-1"))) if method == "POST" else {}
        jar = cookies(headers.get("cookie", ""))
        sid = jar.get(COOKIE)
        sess = self.session(sid)
        if url.path.startswith("/admin"):
            aid = jar.get(ADMIN_COOKIE)
            adm = self.admin_session(aid)
            if method == "POST" and url.path != "/admin/login" and (
                    not adm or not same(form.get("check", ""), adm["check"])):
                return self.redirect("/admin")
            route = ROUTES.get((method, url.path))
            if route is None or (not adm and url.path not in ("/admin", "/admin/login")):
                return self.redirect("/admin") if route else (404, {"Content-Type": "text/plain"}, b"not found")
            out = route(self, adm=adm, aid=aid, query=query, form=form, files=files, ip=ip)
            return await out if asyncio.iscoroutine(out) else out      # (the password pages: scrypt)
        if method == "POST" and url.path == "/register":
            if not jar.get(FORM_COOKIE) or not same(form.get("form", ""), jar[FORM_COOKIE]):
                return self.page("Expired", "<p class=err>The form had expired. "
                                 "<a href='/register'>Please fill it in again.</a></p>", sess, 403)
        elif method == "POST" and (not sess or not same(form.get("check", ""), sess["check"])) \
                and url.path != "/login":
            return self.page("Expired", "<p class=err>Your session has ended. Please log in again.</p>", None, 403)
        if method == "GET" and url.path.startswith("/docs/sdk/"):
            return self.sdk_file(url.path[len("/docs/sdk/"):])
        route = ROUTES.get((method, url.path))
        if route is None:
            return self.page("Not found", "<p>There is no such page.</p>", sess, 404)
        return route(self, sess=sess, sid=sid, query=query, form=form, files=files, ip=ip, jar=jar)

    def session(self, sid):
        s = self.sessions.get(sid) if sid else None
        if s and s["until"] < time.time():
            del self.sessions[sid]
            return None
        return s

    def page(self, title, content, sess, status=200, headers=None, heading=True):
        nav = ('<a href="/">Games</a><a href="/docs">Developers</a>'
               + (f'<a href="/me">{esc(sess["name"])}</a>' if sess else '<a href="/login">Log in</a>')
               + '<a class=cta href="/register">Register a game</a>')
        h1 = f"<h1>{esc(title)}</h1>" if heading else ""
        body = (f"<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
                f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                f"<title>{esc(title)} · C64 Relay</title><style>{STYLE}</style></head><body>"
                f"<header class=top><div class=wrap><a href='/'><img class=pix src='/relay.png' alt='C64 Relay'></a>"
                f"<nav>{nav}</nav></div></header><main><div class=wrap>{h1}{content}</div></main>"
                f"<footer><div class=wrap>C64 Relay: lobbies, lockstep and leaderboards for networked C64 games. "
                f"<a href='/docs'>Developers' guide</a> · <a href='/register'>Register a game</a></div></footer>"
                f"</body></html>")
        return status, dict(headers or {}), body.encode()

    # --- logos and files ------------------------------------------------------
    def logo_bytes(self, game):
        """A game's logo (PNG) or None: the operator's own games' from logos/,
        an approved game's from the registry."""
        if game in self.relay.own:
            f = LOGOS / f"{game}.png"
            return f.read_bytes() if f.is_file() else None
        if game in self.relay.catalog:
            try:
                return self.relay.registry.logo(game)
            except sqlite3.Error:
                return None
        return None

    def logo(self, query, **_):
        game = P.clean_game(query.get("game", "").encode("ascii", "replace")) or ""
        data = self.logo_bytes(game) if game else None
        if data is None:
            return 404, {"Content-Type": "text/plain"}, b"no logo"
        return 200, {"Content-Type": "image/png", "Cache-Control": "public, max-age=600"}, data

    def site_logo(self, **_):
        f = LOGOS / "relay.png"
        if not f.is_file():
            return 404, {"Content-Type": "text/plain"}, b"no logo"
        return 200, {"Content-Type": "image/png", "Cache-Control": "public, max-age=3600"}, f.read_bytes()

    def sdk_file(self, name):
        """One of the SDK's files (sdk/), as a download."""
        kind = SDK_FILES.get(name)
        f = SDK / name
        if not kind or not f.is_file():
            return 404, {"Content-Type": "text/plain"}, b"not here"
        return 200, {"Content-Type": kind, "Content-Disposition": f'attachment; filename="{name}"'}, f.read_bytes()

    def tool(self, **_):
        if not TOOL.is_file():
            return 404, {"Content-Type": "text/plain"}, b"not here"
        return 200, {"Content-Type": "text/x-python; charset=utf-8",
                     "Content-Disposition": 'attachment; filename="request.py"'}, TOOL.read_bytes()

    def docs_page(self, sess, **_):
        intro = ("<div class=cols><div class=panel><h2>Put your game on the relay</h2>"
                 "<p>The guide below covers everything: what the relay does, every message byte by byte, "
                 "lockstep, names, leaderboards and the limits.</p>"
                 "<p><a href='/register'>Register your game</a> when it is ready to test.</p></div>"
                 "<div class=panel><h2>Downloads and help</h2>"
                 "<p><b>Assembly</b> (ca65): <a href='/docs/sdk/relay.inc'>relay.inc</a>, and DOTS, a whole "
                 "lockstep game: <a href='/docs/sdk/example.s'>example.s</a> "
                 "(<a href='/docs/sdk/example.cfg'>example.cfg</a>).</p>"
                 "<p><b>C</b> (cc65): <a href='/docs/sdk/relay.h'>relay.h</a>, "
                 "<a href='/docs/sdk/relay.c'>relay.c</a>, and a leaderboard: "
                 "<a href='/docs/sdk/example.c'>example.c</a>.</p>"
                 "<p><b>BASIC</b>: a leaderboard, <a href='/docs/sdk/relay.bas'>relay.bas</a> "
                 "(text) or <a href='/docs/sdk/relay.prg'>relay.prg</a> (LOAD and RUN).</p>"
                 "<p><a href='/docs/request.py'>request.py</a>: asks the relay to register a game from a PC "
                 "(Python 3, nothing else needed).</p>"
                 "<p>Questions, problems or a setting your game needs: ask the operator where you found "
                 "this relay. Give your game's code.</p></div></div>")
        try:
            doc = markdown(GUIDE.read_text(encoding="utf-8"))
        except OSError:
            doc = "<p>The guide is not installed on this relay.</p>"
        return self.page("Developers", intro + f"<div class=doc>{doc}</div>", sess)

    @staticmethod
    def redirect(where, headers=None):
        return 303, {"Location": where, **(headers or {})}, b""

    # --- pages ---------------------------------------------------------------
    def games_page(self, sess, **_):
        cards = ""
        for g, t, _s, _o, n in self.relay.game_rows():
            art = (f"<img class=pix src='/logo?game={g}' alt='{esc(t)}'>" if self.logo_bytes(g)
                   else f"<span>{esc(g)}</span>")
            cards += (f"<a class=card href='/board?game={g}'><div class=art>{art}</div>"
                      f"<div class=info><b>{esc(t)}</b><small>{n} ranked · <code>{esc(g)}</code></small></div></a>")
        return self.page("Games", (
            "<p class=lead>Networked C64 games meet here: quick match or a private group, lockstep play "
            "through the relay, and a leaderboard for every game. Pick a game for its high scores.</p>"
            f"<div class=games>{cards}</div>"
            "<div class=panel><h2>Making a networked C64 game?</h2><p>Any lockstep game for 2 to 4 players with "
            "an input of 1, 2 or 4 bytes a step can use the relay. Read the <a href='/docs'>developers' guide</a>, then "
            "<a href='/register'>register your game</a>.</p></div>"), sess)

    def board_page(self, sess, query, **_):
        game = P.clean_game(query.get("game", "").encode("ascii", "replace")) or ""
        cfg = self.relay.catalog.get(game)
        if cfg is None:
            return self.page("No such game", "<p>The relay has no leaderboard for that game.</p>", sess, 404)
        rows = self.relay.stats.board(game)
        pages = max(1, -(-len(rows) // 20))
        asked = query.get("page", "1")
        n = min(max(1, int(asked) if asked.isdigit() and len(asked) < 6 else 1), pages)
        me = sess["name"] if sess else None
        sc, ot = esc(cfg.get("score", "Score").title()), esc(cfg.get("other", "Other").title())
        out = (f"<table><tr><th class=n>#</th><th>Name</th><th class=n>Wins</th><th class=n>{sc}</th>"
               f"<th class=n>{ot}</th><th class=n>Matches</th></tr>")
        for rank, name, matches, wins, score, other, _ in rows[(n - 1) * 20:n * 20]:
            out += (f"<tr{' class=me' if name == me else ''}><td class=n>{rank}</td><td>{esc(name)}</td>"
                    f"<td class=n>{wins}</td><td class=n>{score}</td><td class=n>{other}</td>"
                    f"<td class=n>{matches}</td></tr>")
        out += "</table>" if rows else "</table><p>Nobody has a recorded match yet.</p>"
        nav = []
        if n > 1:
            nav.append(f"<a href='/board?game={game}&page={n - 1}'>Previous</a>")
        nav.append(f"Page {n} of {pages}")
        if n < pages:
            nav.append(f"<a href='/board?game={game}&page={n + 1}'>Next</a>")
        title = cfg.get("title", game)
        top = (f"<div class=banner><img class=pix src='/logo?game={game}' alt='{esc(title)}'></div>"
               if self.logo_bytes(game) else "")
        return self.page(f"{title} high scores", top + f"<h1>{esc(title)} high scores</h1>" + out
                         + f"<div class=pager>{' · '.join(nav)}</div>", sess, heading=False)

    # --- registering a game ----------------------------------------------------
    def register_page(self, sess, jar, error="", values=None, **_):
        v = {"code": "", "title": "", "min": "2", "max": "4", "rate": "25", "delay": "2", "input": "1", "contact": "",
             **(values or {})}
        token = jar.get(FORM_COOKIE) if jar.get(FORM_COOKIE, "").isalnum() else secrets.token_hex(16)
        err = f"<p class=err>{esc(error)}</p>" if error else ""
        lo, hi = LOGO_SIZE
        sizes = "".join(f"<option value={n}{' selected' if str(n) == v['input'] else ''}>{n} byte"
                        f"{'s' if n > 1 else ''}</option>" for n in INPUT_SIZES)
        content = err + f"""
<p class=lead>Ask for your game to be registered. Its code is how the relay knows it; once the operator
approves it, it gets quick match, recorded results and a leaderboard, with its logo on this site.</p>
<div class=panel><p>While the request is pending your game can already be tested in private lobbies (a
GROUP code). Nothing is recorded until it is approved. The <a href='/docs#11-registering-your-game'>guide</a>
explains it all. You can also ask from a PC with <a href='/docs/request.py'>request.py</a>.</p></div>
<form method=post action=/register enctype=multipart/form-data>
<input type=hidden name=form value='{esc(token)}'>
<fieldset><legend>Your game</legend>
<label><span>Code</span> <input class=up type=text name=code value='{esc(v["code"])}' maxlength=4 size=6 required
  pattern='[A-Za-z0-9]{{4}}'> <small class=hint>4 characters, A-Z and 0-9, as your game sends it</small></label>
<label><span>Title</span> <input type=text name=title value='{esc(v["title"])}' maxlength=16 size=20 required>
  <small class=hint>1-16 characters</small></label>
<label><span>Players</span> <input type=number name=min value='{esc(v["min"])}' min=2 max=4 required> to
  <input type=number name=max value='{esc(v["max"])}' min=2 max=4 required></label>
<label><span>Steps a second</span> <input type=number name=rate value='{esc(v["rate"])}' min=1 max=50 required>
  <small class=hint>1-50; 25 is every second PAL frame</small></label>
<label><span>Input delay</span> <input type=number name=delay value='{esc(v["delay"])}' min=0 max=8 required>
  <small class=hint>steps, 0-8</small></label>
<label><span>Input</span> <select name=input>{sizes}</select>
  <small class=hint>a player's input each step: 1 byte (7 bits: a joystick) unless the game needs more</small></label>
<label><span>Logo</span> <input type=file name=logo accept=image/png>
  <small class=hint>optional: a PNG, at most {LOGO_MAX // 1024} KB, each side {lo}-{hi} pixels;
  shown about 3:1 (for example 384 x 128)</small></label>
<label><span>Contact</span> <input type=text name=contact value='{esc(v["contact"])}' maxlength={CONTACT_LEN}
  size=36> <small class=hint>optional: how the operator can reach you (a forum name, for example); only the
  operator sees it</small></label>
</fieldset><button>Send the request</button></form>"""
        return self.page("Register a game", content, sess, headers={
            "Set-Cookie": f"{FORM_COOKIE}={token}; Path=/register; HttpOnly; SameSite=Strict; Max-Age=3600"})

    def register(self, sess, form, files, ip, jar, **_):
        values = {k: form.get(k, "") for k in ("code", "title", "min", "max", "rate", "delay", "input", "contact")}

        def again(why):
            return self.register_page(sess, jar, why, values)
        minute = int(time.time() // 60)
        m, n = self.registers.get(ip, (minute, 0))
        if m == minute and n >= REGISTER_TRIES:
            return again("Too many requests from here. Wait a minute.")
        self.registers[ip] = (minute, (n if m == minute else 0) + 1)
        if len(self.registers) > MAX_SESSIONS:
            self.registers = {k: x for k, x in self.registers.items() if x[0] == minute}
        code = values["code"].strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{4}", code):
            return again("The code is 4 characters, A-Z and 0-9.")
        try:
            settings = {"title": values["title"].strip(), "players": [int(values["min"]), int(values["max"])],
                        "rate": int(values["rate"]), "delay": int(values["delay"]),
                        "input": int(values["input"] or 1)}
        except ValueError:
            return again("Players, steps a second, input delay and input are whole numbers.")
        contact = " ".join(values["contact"].split())[:CONTACT_LEN]
        if contact and not all(" " <= c <= "~" for c in contact):
            return again("The contact is plain ASCII text.")
        logo = files.get("logo") or None
        if logo is not None:
            why = check_logo(logo)
            if why:
                return again(f"Logo: {why}.")
        reg = self.relay.registry
        try:
            if code in self.relay.own:
                st = "approved"
            else:
                st, settings = reg.request(code, settings, f"web {ip}")
                if st == "new":
                    reg.set_extras(code, logo=logo, contact=contact or None)
        except (sqlite3.Error, ValueError) as e:
            self.relay.log("registry_error", error=str(e), game=code)
            return again("The relay could not store that just now. Please try again.")
        if st == "new":
            self.relay.pending[code] = settings
        self.relay.log("web_request", game=code, status=st, logo=bool(logo and st == "new"), addr=ip)
        if st == "bad":
            why = check_settings({**settings})
            return again(f"Those settings can't be used: {why or 'check them'}.")
        if st == "full":
            return again("There are too many pending requests (from here, or in all). Try again later.")
        text = {"new": f"{code} is registered as pending. The operator will look at it; meanwhile your game "
                       f"can play in private lobbies, unrecorded.",
                "pending": f"{code} has been requested already and awaits approval. Nothing was changed.",
                "approved": f"{code} is already registered.",
                "denied": f"{code} was denied. Choose another code."}[st]
        cls = "err" if st == "denied" else "msg"
        return self.page("Register a game", f"<p class={cls}>{esc(text)}</p>"
                         "<p><a href='/docs'>The developers' guide</a> · <a href='/'>The games</a></p>", sess)

    def login_page(self, sess, error="", **_):
        err = f"<p class=err>{esc(error)}</p>" if error else ""
        return self.page("Log in", err + """
<p>Log in with your registered name and its token. The C64 relay manager shows the token
(16 hex digits). Or pick your <code>VICX.ID</code> file from the SD card or USB stick:
this page reads it in your browser and fills in both fields. The file isn't uploaded.</p>
<fieldset><legend>From VICX.ID</legend><input type=file id=idfile> <span id=filenote class=hint></span></fieldset>
<form method=post action=/login><fieldset><legend>Name and token</legend>
<p><label>Name <input type=text id=name name=name maxlength=8 size=10 required autocomplete=username></label></p>
<p><label>Token <input type=text id=token name=token maxlength=16 size=20 required
  pattern="[0-9A-Fa-f]{16}" autocomplete=current-password></label></p>
<button>Log in</button></fieldset></form>
<script>""" + LOGIN_JS + "</script>", sess)

    def login(self, form, ip, **_):
        minute = int(time.time() // 60)
        m, n = self.failed.get(ip, (minute, 0))
        if m == minute and n >= LOGIN_TRIES:
            return self.login_page(None, "Too many tries. Wait a minute.")
        name = P.clean_name(form.get("name", ""))
        try:
            token = bytes.fromhex(form.get("token", "").strip())
        except ValueError:
            token = b""
        if not name or len(token) != P.TOKEN_LEN or self.relay.stats.check(name, token) != "ok":
            self.failed[ip] = (minute, (n if m == minute else 0) + 1)
            if len(self.failed) > MAX_SESSIONS:
                self.failed = {k: v for k, v in self.failed.items() if v[0] == minute}
            return self.login_page(None, "That name and token don't match a registered name.")
        self.expire()
        sid = secrets.token_urlsafe(24)
        self.sessions[sid] = {"name": name, "token": token, "check": secrets.token_urlsafe(16),
                              "until": time.time() + SESSION_SECONDS}
        self.relay.log("web_login", name=name, addr=ip)
        return self.redirect("/me", {"Set-Cookie": f"{COOKIE}={sid}; Path=/; HttpOnly; SameSite=Strict; "
                                                   f"Max-Age={SESSION_SECONDS}"})

    def expire(self):
        now = time.time()
        for k in [k for k, s in self.sessions.items() if s["until"] < now]:
            del self.sessions[k]
        while len(self.sessions) >= MAX_SESSIONS:
            del self.sessions[next(iter(self.sessions))]

    def logout(self, sid, **_):
        self.sessions.pop(sid, None)
        return self.redirect("/", {"Set-Cookie": f"{COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"})

    def me_page(self, sess, query, **_):
        if not sess:
            return self.redirect("/login")
        st = self.relay.stats
        if st.check(sess["name"], sess["token"]) != "ok":       # (renamed or reset elsewhere)
            self.sessions = {k: v for k, v in self.sessions.items() if v is not sess}
            return self.login_page(None, "Your name or token changed. Please log in again.")
        msg = {"renamed": "Renamed. Download your new VICX.ID below and put it on your SD card or USB stick, "
                          "in place of the old one.",
               "taken": "That name is taken.", "bad": "Names are 1-8 of A-Z, 0-9 and -.",
               "same": "That is already your name."}.get(query.get("m", ""), "")
        if query.get("m", "").startswith("reset"):
            msg = f"Removed {int(query.get('n', '0') or 0)} recorded results."
        cls = "err" if query.get("m") in ("taken", "bad", "same") else "msg"
        ck = esc(sess["check"])
        hidden = f"<input type=hidden name=check value='{ck}'>"
        out = f"<p class={cls}>{esc(msg)}</p>" if msg else ""
        hist = st.history(sess["name"])
        out += "<h2>Your history</h2>"
        if hist:
            out += ("<table><tr><th>Game</th><th class=n>Rank</th><th class=n>Matches</th><th class=n>Wins</th>"
                    "<th class=n>Score</th><th class=n>Other</th><th></th></tr>")
            for game, (rank, matches, wins, score, other) in hist.items():
                raw = self.relay.catalog.get(game, {}).get("title", game)
                title = esc(raw)
                out += (f"<tr><td><a href='/board?game={game}'>{title}</a></td><td class=n>{rank}</td>"
                        f"<td class=n>{matches}</td><td class=n>{wins}</td><td class=n>{score}</td>"
                        f"<td class=n>{other}</td><td><form class=inline method=post action=/reset "
                        f"onsubmit=\"return confirm({js(f'Remove your {raw} history? It cannot be undone.')})\">"
                        f"{hidden}<input type=hidden name=game value={game}>"
                        f"<button class=danger>Reset</button></form></td></tr>")
            out += (f"</table><form method=post action=/reset onsubmit=\"return confirm("
                    f"'Remove your history in every game? It cannot be undone.')\">{hidden}"
                    f"<input type=hidden name=game value=''><button class=danger>Reset every game</button></form>")
        else:
            out += "<p>No recorded matches yet.</p>"
        out += (f"<h2>Change name</h2><form method=post action=/rename>{hidden}"
                f"<p><input type=text name=name maxlength=8 size=10 required pattern='[A-Za-z0-9-]{{1,8}}'> "
                f"<button>Rename</button></p><p class=hint>Your results go with the name. Afterwards, replace "
                f"VICX.ID on the C64's SD card or USB stick with the one below.</p></form>"
                f"<h2>VICX.ID</h2><p><a href='/vicx.id'>Download VICX.ID for {esc(sess['name'])}</a> "
                f"<span class=hint>(16 bytes: your name and token; every VIC-X game reads it)</span></p>"
                f"<form method=post action=/logout>{hidden}<button>Log out</button></form>")
        return self.page(sess["name"], out, sess)

    def logged_out(self, sid):
        """The session's name or token no longer holds: end it, to /login."""
        self.sessions.pop(sid, None)
        return self.redirect("/login")

    def rename(self, sess, sid, form, **_):
        new = P.clean_name(form.get("name", ""))
        if not new or new != form.get("name", "").upper():
            return self.redirect("/me?m=bad")
        if new == sess["name"]:
            return self.redirect("/me?m=same")
        done = self.relay.stats.rename(sess["name"], sess["token"], new)
        if done is None:
            return self.logged_out(sid)
        if not done:
            return self.redirect("/me?m=taken")
        old, token = sess["name"], sess["token"]
        self.relay.log("web_rename", old=old, name=new)
        for s in self.sessions.values():           # (every session of the player, this one too)
            if s["name"] == old and s["token"] == token:
                s["name"] = new
        return self.redirect("/me?m=renamed")

    def reset(self, sess, sid, form, **_):
        game = form.get("game", "")
        if game and game not in self.relay.catalog:
            return self.redirect("/me")
        n = self.relay.stats.reset(sess["name"], sess["token"], game or None)
        if n is None:
            return self.logged_out(sid)
        self.relay.log("web_reset", name=sess["name"], game=game or "all", removed=n)
        return self.redirect(f"/me?m=reset&n={n}")

    def vicx_id(self, sess, sid, **_):
        if not sess:
            return self.redirect("/login")
        if self.relay.stats.check(sess["name"], bytes(sess["token"])) != "ok":
            return self.logged_out(sid)             # (renamed or deleted elsewhere, a new token)
        return 200, {"Content-Type": "application/octet-stream",
                     "Content-Disposition": 'attachment; filename="VICX.ID"', "Cache-Control": "no-store"}, \
            P.pad(sess["name"], P.NAME_LEN) + bytes(sess["token"])

    # --- the operator's pages (/admin: no link to them) -----------------------
    def admin_open(self, ip):
        """The admin pages exist only with a password file, and only for
        addresses in admin_from."""
        if not self.admin_file or not self.admin_file.is_file():
            return False                # (relay-admin-password not run yet)
        try:
            a = ipaddress.ip_address(ip.split("%")[0])
        except ValueError:
            return False
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
        return any(a in n for n in self.admin_from)

    def admin_session(self, aid):
        s = self.admins.get(aid) if aid else None
        if s and s["until"] < time.time():
            del self.admins[aid]
            return None
        return s

    def admin_page(self, title, content, adm, status=200, headers=None):
        bar = ""
        if adm:
            bar = (f"<div class=panel style='display:flex;justify-content:space-between;align-items:center'>"
                   f"<b>Administration · {esc(adm.get('user', ''))}</b><span><a href='/admin'>Games and players</a>"
                   f" &nbsp; <a href='/admin/password'>Change password</a> &nbsp; "
                   f"<form class=inline method=post action=/admin/logout>{self.admin_hidden(adm)}"
                   f"<button>Log out</button></form></span></div>")
        st, hd, body = self.page(title, bar + content, None, status, headers)
        hd.setdefault("Cache-Control", "no-store")
        return st, hd, body

    @staticmethod
    def admin_hidden(adm):
        return f"<input type=hidden name=check value='{esc(adm['check'])}'>"

    async def admin_login(self, form, ip, **_):
        now = time.time()
        minute, hour = int(now // 60), int(now // 3600)
        m, n = self.admin_failed.get(ip, (minute, 0))
        h, nh = self.admin_failed_hour
        if (m == minute and n >= ADMIN_TRIES) or (h == hour and nh >= ADMIN_TRIES_HOUR):
            return self.admin_login_page("Too many tries. Wait and try again later.")
        if not await asyncio.to_thread(verify_password, self.admin_file, form.get("password", ""),
                                       form.get("user", "").strip()):     # (scrypt: off the relay's loop)
            self.admin_failed[ip] = (minute, (n if m == minute else 0) + 1)
            self.admin_failed_hour = (hour, (nh if h == hour else 0) + 1)
            self.relay.log("admin_login", ok=False, addr=ip)
            return self.admin_login_page("Wrong user name or password.")
        for k in [k for k, s in self.admins.items() if s["until"] < now]:
            del self.admins[k]
        aid = secrets.token_urlsafe(24)
        cred = read_credentials(self.admin_file)
        if cred is None:
            return self.admin_login_page("The password file can't be read.")
        user = cred[0]
        self.admins[aid] = {"check": secrets.token_urlsafe(16), "until": now + ADMIN_SECONDS, "user": user}
        self.relay.log("admin_login", ok=True, user=user, addr=ip)
        return self.redirect("/admin", {"Set-Cookie": f"{ADMIN_COOKIE}={aid}; Path=/admin; HttpOnly; "
                                                      f"SameSite=Strict; Max-Age={ADMIN_SECONDS}"})

    def admin_login_page(self, error=""):
        err = f"<p class=err>{esc(error)}</p>" if error else ""
        return self.admin_page("Administration", err + """
<form method=post action=/admin/login><fieldset><legend>Operator</legend>
<label><span>User name</span> <input type=text name=user required autocomplete=username maxlength=32></label>
<label><span>Password</span> <input type=password name=password required autocomplete=current-password></label>
<button>Log in</button></fieldset></form>""", None)

    def admin_password_page(self, adm, error="", **_):
        err = f"<p class=err>{esc(error)}</p>" if error else ""
        return self.admin_page("Change password", err + f"""
<form method=post action=/admin/password>{self.admin_hidden(adm)}<fieldset><legend>{esc(adm.get('user', ''))}</legend>
<label><span>Current password</span> <input type=password name=current required autocomplete=current-password></label>
<label><span>New password</span> <input type=password name=new required minlength={PASSWORD_MIN}
  autocomplete=new-password> <small class=hint>at least {PASSWORD_MIN} characters</small></label>
<label><span>Again</span> <input type=password name=again required minlength={PASSWORD_MIN}
  autocomplete=new-password></label>
<button>Change password</button></fieldset></form>""", adm)

    async def admin_password(self, adm, aid, form, ip, **_):
        if not await asyncio.to_thread(verify_password, self.admin_file, form.get("current", "")):
            self.relay.log("admin_password", ok=False, user=adm.get("user"), addr=ip)
            return self.admin_password_page(adm, "The current password is wrong.")
        new = form.get("new", "")
        why = password_problem(new) or ("The new passwords differ." if new != form.get("again") else None) \
            or ("That is the current password." if await asyncio.to_thread(verify_password, self.admin_file, new)
                else None)
        if why:
            return self.admin_password_page(adm, why)
        cred = read_credentials(self.admin_file)
        if cred is None:
            return self.admin_password_page(adm, "The password file can't be read.")
        try:
            await asyncio.to_thread(write_credentials, self.admin_file, cred[0], new)
        except OSError as e:
            return self.admin_password_page(adm, f"The password file can't be written: {e}")
        for k in [k for k in self.admins if k != aid]:          # (every other admin session ends)
            del self.admins[k]
        self.relay.log("admin_password", ok=True, user=adm.get("user"), addr=ip)
        return self.redirect("/admin?m=" + urllib.parse.quote("Password changed."))

    def admin_logout(self, aid, **_):
        self.admins.pop(aid, None)
        return self.redirect("/", {"Set-Cookie": f"{ADMIN_COOKIE}=; Path=/admin; HttpOnly; SameSite=Strict; "
                                                 f"Max-Age=0"})

    def admin_home(self, adm, query, **_):
        if not adm:
            return self.admin_login_page()
        reg, hid = self.relay.registry, self.admin_hidden(adm)
        msg = query.get("m", "")
        out = f"<p class={'err' if query.get('e') else 'msg'}>{esc(msg)}</p>" if msg else ""
        try:
            rows = reg.db.execute("SELECT code, status, settings, requested, source FROM games "
                                  "ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, "
                                  "code").fetchall()
        except sqlite3.Error as e:
            rows, out = [], out + f"<p class=err>The registry can't be read: {esc(e)}</p>"
        out += "<h2>Game registrations</h2>"
        sel, own = query.get("game", ""), self.relay.own
        pending = sum(1 for r in rows if r[1] == "pending")
        opts = "".join(f"<option value={c}{' selected' if c == sel else ''}>{esc(c)} · "
                       f"{esc(json.loads(s).get('title', ''))} ({esc(st)})</option>" for c, st, s, _, _ in rows)
        if own:
            opts += ("<optgroup label='Built in (games.json)'>"
                     + "".join(f"<option value={c}{' selected' if c == sel else ''}>{esc(c)} · "
                               f"{esc(g.get('title', ''))}</option>" for c, g in sorted(own.items()))
                     + "</optgroup>")
        out += (f"<form method=get action=/admin><select name=game onchange='this.form.submit()'>"
                f"<option value=''{'' if sel else ' selected'}>Choose a game</option>{opts}</select> "
                f"<button>Show</button> <span class=hint>{len(rows)} registered or requested"
                f"{f', {pending} pending' if pending else ''}; {len(own)} built in</span></form>")
        if sel in own:
            g = own[sel]
            logo = (f"<img class=pix style='max-width:16rem;background:#000;display:block;margin:.5rem 0' "
                    f"src='/logo?game={sel}' alt=''>" if self.logo_bytes(sel) else "<p class=hint>No logo.</p>")
            facts = [("Players", f"{g['players'][0]} to {g['players'][1]}"), ("Rate, delay",
                     f"{g['rate']} Hz, {g['delay']} steps"), ("Input bytes", g.get("input", 1)),
                     ("Countdown", f"{g.get('countdown', '-')} s"), ("Longest", f"{g.get('max_minutes', '-')} min"),
                     ("Counts", f"{g.get('score', '')}, {g.get('other', '')}"),
                     ("Rank", ",".join(g.get("rank", [])))]
            out += (f"<div class=panel><h3 style='margin-top:0'><code>{esc(sel)}</code> {esc(g.get('title', ''))} "
                    f"<small class=hint>built in</small></h3>{logo}<table>"
                    + "".join(f"<tr><th>{k}</th><td>{esc(v)}</td></tr>" for k, v in facts)
                    + "</table><p class=hint>Set in games.json (the logo in logos/), not here: edit it, "
                      "push, and the relay restarts with it.</p></div>")
        for code, status, s, req, src in rows:
            if code != sel:
                continue
            s = json.loads(s)
            logo = (f"<img class=pix style='max-width:16rem;background:#000;display:block;margin:.5rem 0' "
                    f"src='/admin/logo?game={code}' alt=''>" if reg.logo(code) else "<p class=hint>No logo.</p>")
            contact = reg.contact(code)
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(req))
            out += (f"<div class=panel><h3 style='margin-top:0'><code>{esc(code)}</code> {esc(s['title'])} "
                    f"<small class=hint>{esc(status)} · requested {when} · {esc(src)}"
                    f"{' · contact: ' + esc(contact) if contact else ''}</small></h3>{logo}"
                    f"<form method=post action=/admin/game>{hid}<input type=hidden name=code value={code}>"
                    f"<div class=cols>"
                    f"<label><span>Title</span> <input type=text name=title value='{esc(s['title'])}' maxlength=16></label>"
                    f"<label><span>Players</span> <input type=number name=min value={s['players'][0]} min=2 max=4> to "
                    f"<input type=number name=max value={s['players'][1]} min=2 max=4></label>"
                    f"<label><span>Rate, delay</span> <input type=number name=rate value={s['rate']} min=1 max=50> "
                    f"<input type=number name=delay value={s['delay']} min=0 max=8></label>"
                    f"<label><span>Input bytes</span> <select name=input>"
                    + "".join(f"<option{' selected' if n == s.get('input', 1) else ''}>{n}</option>"
                              for n in INPUT_SIZES) + "</select></label>"
                    f"<label><span>Countdown s</span> <input type=number name=countdown value={s['countdown']} "
                    f"min=1 max=120></label>"
                    f"<label><span>Longest, min</span> <input type=number name=max_minutes "
                    f"value={s['max_minutes']} min=1 max=60></label>"
                    f"<label><span>Counts</span> <input class=up type=text name=score value='{esc(s['score'])}' "
                    f"maxlength=8 size=9> <input class=up type=text name=other value='{esc(s['other'])}' "
                    f"maxlength=8 size=9></label>"
                    f"<label><span>Rank</span> <input type=text name=rank value='{esc(','.join(s['rank']))}' "
                    f"size=22></label></div>"
                    f"<button name=action value=approve>{'Save' if status == 'approved' else 'Approve'}</button> "
                    + ("" if status == "denied" else "<button class=danger name=action value=deny>Deny</button> ")
                    + f"<button class=danger name=action value=remove "
                    f"onclick=\"return confirm('Remove {code}? The code becomes free again.')\">Remove</button> "
                    + ("<button class=danger name=action value=nologo>Remove logo</button>" if reg.logo(code) else "")
                    + f"</form><form method=post action=/admin/logo enctype=multipart/form-data "
                    f"style='margin-top:.6rem'>{hid}<input type=hidden name=code value={code}>"
                    f"<input type=file name=logo accept=image/png> <button>Set logo</button></form></div>")
        like = query.get("q", "")
        try:
            players = self.relay.stats.players(like)
        except sqlite3.Error:
            players = []
        out += (f"<h2>Players</h2><form method=get action=/admin><input type=text class=up name=q "
                f"value='{esc(like)}' placeholder='name contains'> <button>Search</button></form>"
                f"<table><tr><th>Name</th><th>Registered</th><th>Last seen</th><th class=n>Results</th>"
                f"<th>Actions</th></tr>")
        for name, created, seen, results in players[:500]:
            day = (lambda t: time.strftime("%Y-%m-%d", time.localtime(t)) if t else "-")
            out += (f"<tr><td>{esc(name)}</td><td>{day(created)}</td><td>{day(seen)}</td><td class=n>{results}</td>"
                    f"<td><form class=inline method=post action=/admin/player>{hid}"
                    f"<input type=hidden name=name value='{esc(name)}'>"
                    f"<input class=up type=text name=new size=9 maxlength=8 placeholder='new name'> "
                    f"<button name=action value=rename>Rename</button> "
                    f"<button name=action value=token onclick=\"return confirm('Give {esc(name)} a new token? "
                    f"The old VICX.ID stops working.')\">New token</button> "
                    f"<button class=danger name=action value=reset onclick=\"return confirm('Remove every "
                    f"result of {esc(name)}?')\">Reset</button> "
                    f"<button class=danger name=action value=delete onclick=\"return confirm('Delete {esc(name)} "
                    f"and its results? It cannot be undone.')\">Delete</button></form></td></tr>")
        out += "</table>" + ("<p class=hint>The first 500 shown; search to narrow.</p>" if len(players) > 500 else "")
        return self.admin_page("Administration", out, adm)

    def admin_game(self, form, ip, **_):
        reg, code, act = self.relay.registry, form.get("code", ""), form.get("action", "")
        try:
            if act == "approve":
                try:
                    changes = {"title": form.get("title", "").strip(),
                               "players": [int(form.get("min", 0)), int(form.get("max", 0))],
                               "rate": int(form.get("rate", 0)), "delay": int(form.get("delay", 0)),
                               "input": int(form.get("input", 1)),
                               "countdown": int(form.get("countdown", 0)),
                               "max_minutes": int(form.get("max_minutes", 0)),
                               "score": form.get("score", "").strip().upper(),
                               "other": form.get("other", "").strip().upper(),
                               "rank": [k.strip() for k in form.get("rank", "").split(",") if k.strip()]}
                except ValueError:
                    return self.redirect(f"/admin?game={urllib.parse.quote(code)}&e=1&m=" + urllib.parse.quote("Numbers only, please."))
                why = reg.decide(code, "approved", changes)
            elif act == "deny":
                why = reg.decide(code, "denied")
            elif act == "remove":
                why = None if reg.remove(code) else f"{code}: not in the registry"
            elif act == "nologo":
                why = reg.set_extras(code, clear_logo=True)
            else:
                why = "unknown action"
        except sqlite3.Error as e:
            why = f"the registry: {e}"
        if why:
            return self.redirect(f"/admin?game={urllib.parse.quote(code)}&e=1&m=" + urllib.parse.quote(why))
        self.relay.read_registry()
        self.relay.log("admin_game", game=code, action=act, addr=ip)
        done = {"approve": "approved", "deny": "denied", "remove": "removed", "nologo": "logo removed"}[act]
        return self.redirect(f"/admin?{'' if act == 'remove' else f'game={urllib.parse.quote(code)}&'}m=" + urllib.parse.quote(f"{code} {done}."))

    def admin_logo(self, form, files, ip, **_):
        code = form.get("code", "")
        try:
            why = self.relay.registry.set_extras(code, logo=files.get("logo") or b"")
        except sqlite3.Error as e:
            why = f"the registry: {e}"
        if why:
            return self.redirect(f"/admin?game={urllib.parse.quote(code)}&e=1&m=" + urllib.parse.quote(f"{code}: {why}"))
        self.relay.log("admin_logo", game=code, addr=ip)
        return self.redirect(f"/admin?game={urllib.parse.quote(code)}&m=" + urllib.parse.quote(f"{code}: logo set."))

    def admin_logo_get(self, adm, query, **_):
        game = P.clean_game(query.get("game", "").encode("ascii", "replace")) or ""
        try:
            data = self.relay.registry.logo(game) if game else None
        except sqlite3.Error:
            data = None
        if not data:
            return 404, {"Content-Type": "text/plain"}, b"no logo"
        return 200, {"Content-Type": "image/png", "Cache-Control": "no-store"}, data

    def admin_player(self, adm, form, ip, **_):
        st, name, act = self.relay.stats, form.get("name", ""), form.get("action", "")
        if act == "delete":
            ok = st.delete_player(name)
            msg = f"{name} deleted." if ok else f"{name}: not registered."
            for k in [k for k, s in self.sessions.items() if s["name"] == name]:
                del self.sessions[k]
        elif act == "reset":
            msg = f"{name}: {st.admin_reset(name)} results removed."
        elif act == "rename":
            new = P.clean_name(form.get("new", ""))
            if not new or new != form.get("new", "").upper():
                return self.redirect("/admin?e=1&m=" + urllib.parse.quote("Names are 1-8 of A-Z, 0-9 and -."))
            done = st.admin_rename(name, new)
            msg = {True: f"{name} is now {new}. Its owner needs a new VICX.ID (or renames on the C64).",
                   False: f"{new} is taken.", None: f"{name}: not registered."}[done]
            if done:
                for s in self.sessions.values():
                    if s["name"] == name:
                        s["name"] = new
        elif act == "token":
            token = st.new_token(name)
            if token is None:
                return self.redirect("/admin?e=1&m=" + urllib.parse.quote(f"{name}: not registered."))
            for k in [k for k, s in self.sessions.items() if s["name"] == name]:
                del self.sessions[k]
            self.relay.log("admin_player", name=name, action=act, addr=ip)
            return self.admin_page("New token", (
                f"<p class=msg>{esc(name)} has a new token. It is shown only this once.</p>"
                f"<p>Token: <code>{token.hex().upper()}</code></p><p>Give it to the player: they log in here with "
                f"it, and download a new VICX.ID for their C64.</p><p><a href='/admin'>Back</a></p>"), adm)
        else:
            return self.redirect("/admin")
        self.relay.log("admin_player", name=name, action=act, addr=ip)
        return self.redirect("/admin?m=" + urllib.parse.quote(msg))


def esc(s):
    return html.escape(str(s), quote=True)


def js(s):
    """s as a JavaScript string literal inside an HTML attribute."""
    return esc(json.dumps(str(s)))


def same(a, b):
    """compare_digest for form values (any text; a str one raises on non-ASCII)."""
    return secrets.compare_digest(str(a).encode("utf-8", "replace"), str(b).encode("utf-8", "replace"))


def cookies(header):
    out = {}
    for part in header.split(";"):
        k, _, v = part.strip().partition("=")
        out[k] = v
    return out


def multipart(ctype, body):
    """A multipart/form-data body -> (fields {name: str}, files {name: bytes});
    a file field left empty is left out."""
    msg = BytesParser(policy=policy.HTTP).parsebytes(
        b"Content-Type: " + ctype.encode("latin-1") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
    if not msg.is_multipart():
        raise ValueError("not multipart")
    fields, files = {}, {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        data = part.get_payload(decode=True) or b""
        if part.get_param("filename", header="content-disposition") is not None:
            if data:
                files[name] = data
        else:
            fields[name] = data.decode("utf-8", "replace")
    return fields, files


# --- the guide (docs/guide.md) as a page: the Markdown it uses ----------------
def slug(text):
    """A heading's anchor, as GitHub makes it."""
    t = re.sub(r"[`*]", "", text).strip().lower()
    return re.sub(r"\s", "-", re.sub(r"[^\w\s-]", "", t))


def inline(t):
    """A line's inline Markdown: code spans set aside first (bold and links
    may hold them), then bold, italics and links, then the code put back."""
    t = esc(t).replace("&#x27;", "'")
    codes = []

    def keep(m):
        codes.append(f"<code>{m.group(1)}</code>")
        return f"\x00{len(codes) - 1}\x00"
    t = re.sub(r"`([^`]+)`", keep, t)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", t)
    t = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", lambda m: f"<a href='{link(m.group(2))}'>{m.group(1)}</a>", t)
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], t)


def link(href):
    """Links of the guide as they are on this site."""
    href = html.unescape(href)
    if href.startswith("#"):
        return esc(href)
    if href.startswith(("http://", "https://")):
        return esc(href)
    return "/docs"                      # (another file of the repo)


def markdown(text):
    lines = text.replace("\r\n", "\n").split("\n")
    out, i = [], 0
    while i < len(lines):
        ln = lines[i]
        if not ln.strip():
            i += 1
            continue
        m = re.match(r"(#{1,4}) (.*)", ln)
        if m:
            n = len(m.group(1)) + (1 if len(m.group(1)) == 1 else 0)   # (the page has its own h1)
            out.append(f"<h{min(n, 4)} id='{esc(slug(m.group(2)))}'>{inline(m.group(2))}</h{min(n, 4)}>")
            i += 1
            continue
        if ln.startswith("    ") or ln.startswith("```"):
            code = []
            if ln.startswith("```"):
                i += 1
                while i < len(lines) and not lines[i].startswith("```"):
                    code.append(lines[i])
                    i += 1
                i += 1
            else:
                while i < len(lines) and (lines[i].startswith("    ") or not lines[i].strip()):
                    code.append(lines[i][4:])
                    i += 1
                while code and not code[-1].strip():
                    code.pop()
            out.append(f"<pre><code>{esc(chr(10).join(code))}</code></pre>")
            continue
        if ln.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            head, body = rows[0], [r for r in rows[1:] if not all(re.fullmatch(r":?-+:?", c) for c in r if c)]
            out.append("<table><tr>" + "".join(f"<th>{inline(c)}</th>" for c in head) + "</tr>"
                       + "".join("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in r) + "</tr>" for r in body)
                       + "</table>")
            continue
        m = re.match(r"(\s*)([-*]|\d+\.) ", ln)
        if m:
            items, kind = [], "ol" if m.group(2)[0].isdigit() else "ul"
            base = len(m.group(1))
            while i < len(lines) and lines[i].strip():
                mm = re.match(r"(\s*)([-*]|\d+\.) (.*)", lines[i])
                if mm and len(mm.group(1)) == base:
                    items.append([mm.group(3)])
                elif items:
                    items[-1].append(lines[i])
                i += 1
            html_items = []
            for it in items:
                first, rest = it[0], it[1:]
                nested = [r for r in rest if re.match(r"\s*([-*]|\d+\.) ", r) and
                          len(re.match(r"(\s*)", r).group(1)) > base]
                if nested:
                    k = rest.index(nested[0])
                    text_part = " ".join([first] + [r.strip() for r in rest[:k]])
                    sub = markdown("\n".join(r[base + 2:] if r[:base + 2].strip() == "" else r.strip()
                                             for r in rest[k:]))
                    html_items.append(f"<li>{inline(text_part)}{sub}</li>")
                else:
                    html_items.append(f"<li>{inline(' '.join([first] + [r.strip() for r in rest]))}</li>")
            out.append(f"<{kind}>{''.join(html_items)}</{kind}>")
            continue
        para = []
        while i < len(lines) and lines[i].strip() and not re.match(r"(#{1,4} |\||    |```|\s*([-*]|\d+\.) )",
                                                                    lines[i]):
            para.append(lines[i].strip())
            i += 1
        if not para:                    # (a line nothing above takes)
            para.append(lines[i].strip())
            i += 1
        out.append(f"<p>{inline(' '.join(para))}</p>")
    return "\n".join(out)


# --- the admin password ---------------------------------------------------------
def hash_password(password):
    salt = secrets.token_bytes(16)
    n, r, p = 2 ** 14, 8, 1
    h = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${h.hex()}"


PASSWORD_MIN = 12
USER_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")


def read_credentials(path):
    """(user, hash) from the admin file ("USER scrypt$..." on one line), or None."""
    try:
        user, _, h = Path(path).read_text(encoding="ascii").strip().partition(" ")
    except (OSError, ValueError):
        return None
    return (user, h) if USER_RE.fullmatch(user) and h.startswith("scrypt$") else None


def verify_password(path, password, user=None):
    """True when user (if given) and password are the ones in path."""
    cred = read_credentials(path)
    if not cred or not password:
        return False
    try:
        kind, n, r, p, salt, want = cred[1].split("$")
        got = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(want) // 2)
    except ValueError:
        return False
    ok = secrets.compare_digest(got.hex(), want)
    return ok and (user is None or secrets.compare_digest(user.encode(), cred[0].encode()))


def write_credentials(path, user, password):
    """The admin file: user and the password's scrypt hash, readable by its
    owner only, replaced in one step."""
    import os
    path = Path(path)
    tmp = path.with_name(path.name + ".new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(f"{user} {hash_password(password)}\n")
    os.replace(tmp, path)


def password_problem(password):
    if len(password) < PASSWORD_MIN:
        return f"At least {PASSWORD_MIN} characters, please."
    return None


def main(argv=None):
    """python web.py admin-password FILE: ask for the admin's user name and
    password (twice, not echoed) and write them, the password as its scrypt
    hash, to FILE, readable by its owner only."""
    import argparse
    import getpass
    ap = argparse.ArgumentParser(description="The relay's web pages: set the admin login.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("admin-password", help="set the admin user name and password").add_argument("file")
    a = ap.parse_args(argv)
    old = read_credentials(a.file)
    user = input(f"Admin user name [{old[0]}]: " if old else "Admin user name: ").strip() or (old and old[0])
    if not user or not USER_RE.fullmatch(user):
        print("A user name is 1-32 of A-Z a-z 0-9 . _ -")
        return 1
    pw = getpass.getpass("New admin password: ")
    why = password_problem(pw)
    if why:
        print(why)
        return 1
    if getpass.getpass("Again: ") != pw:
        print("They differ; nothing changed.")
        return 1
    write_credentials(a.file, user, pw)
    print(f"Admin login for {user} set in {a.file}. It applies at the next login; no restart needed.")
    return 0


STATUS_TEXT = {200: "OK", 303: "See Other", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
               413: "Payload Too Large"}
ROUTES = {
    ("GET", "/"): Web.games_page,
    ("GET", "/board"): Web.board_page,
    ("GET", "/login"): Web.login_page,
    ("POST", "/login"): Web.login,
    ("POST", "/logout"): Web.logout,
    ("GET", "/me"): Web.me_page,
    ("POST", "/rename"): Web.rename,
    ("POST", "/reset"): Web.reset,
    ("GET", "/vicx.id"): Web.vicx_id,
    ("GET", "/logo"): Web.logo,
    ("GET", "/relay.png"): Web.site_logo,
    ("GET", "/docs"): Web.docs_page,
    ("GET", "/docs/request.py"): Web.tool,
    ("GET", "/register"): Web.register_page,
    ("POST", "/register"): Web.register,
    ("GET", "/admin"): Web.admin_home,
    ("POST", "/admin/login"): Web.admin_login,
    ("POST", "/admin/logout"): Web.admin_logout,
    ("POST", "/admin/game"): Web.admin_game,
    ("POST", "/admin/logo"): Web.admin_logo,
    ("GET", "/admin/logo"): Web.admin_logo_get,
    ("POST", "/admin/player"): Web.admin_player,
    ("GET", "/admin/password"): Web.admin_password_page,
    ("POST", "/admin/password"): Web.admin_password,
}


if __name__ == "__main__":
    import sys
    sys.exit(main())

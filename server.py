# -*- coding: utf-8 -*-
"""
后勤工作台 · 局域网团队同步服务

用 Python 3 标准库即可运行，无需 pip 安装任何包。

启动（在本文件所在目录）：
  Windows:  双击 start.bat    或  py -3 server.py
  Linux/mac:  ./start.sh      或  python3 server.py

可选参数：
  --port 8787          端口，默认 8787
  --host 0.0.0.0       默认监听局域网所有网卡
  --token 口令         共享访问口令（优先于配置文件）
  --config config.json 配置文件路径

口令不要写进前端页面。请用启动参数或本地 config.json。
首次启动若未设置口令，会随机生成并写入 config.json，请在启动日志里查看。

【注意】这是局域网试用服务，只给同一办公室/园区网里的同事使用。
不要做端口映射、不要用内网穿透、不要暴露到公网。
"""

from __future__ import print_function

import argparse
import json
import os
import re
import secrets
import socket
import string
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PORT = 8787
DEFAULT_HOST = "0.0.0.0"
DEFAULT_DATA = os.path.join(HERE, "data", "workbench.json")
DEFAULT_CONFIG = os.path.join(HERE, "config.json")
MAX_BODY = 8 * 1024 * 1024

COLLECTIONS = [
    "tasks", "materials", "meetings", "rooms", "procurements",
    "assets", "propertyItems", "vehicles", "drivers", "trips",
    "reviews", "members", "templates",
]
NESTED = {
    "meetings": ["resolutions"],
    "assets": ["transfers", "inventories"],
}

# --------------- merge / tombstones ---------------

def _ts(val):
    if not val or not isinstance(val, str):
        return ""
    return val


def newer_record(a, b):
    """Return the record with the later updatedAt; ties keep a."""
    if a is None:
        return b
    if b is None:
        return a
    ta, tb = _ts(a.get("updatedAt")), _ts(b.get("updatedAt"))
    if tb > ta:
        return b
    return a


def tombstone_key(t):
    return (t.get("collection") or "", t.get("id") or "", t.get("parentId") or "")


def merge_tombstones(a, b):
    out = {}
    for t in (a or []) + (b or []):
        if not isinstance(t, dict) or not t.get("id"):
            continue
        k = tombstone_key(t)
        prev = out.get(k)
        if not prev or _ts(t.get("deletedAt")) > _ts(prev.get("deletedAt")):
            out[k] = dict(t)
    return list(out.values())


def is_tombstoned(rec, collection, tombstones, parent_id=""):
    if not rec or not rec.get("id"):
        return False
    rec_ts = _ts(rec.get("updatedAt"))
    for t in tombstones:
        if (t.get("collection") == collection and t.get("id") == rec.get("id")
                and (t.get("parentId") or "") == (parent_id or "")):
            if _ts(t.get("deletedAt")) >= rec_ts:
                return True
    return False


def merge_list(list_a, list_b, collection, tombstones, parent_id=""):
    by_id = {}
    for rec in list(list_a or []) + list(list_b or []):
        if not isinstance(rec, dict) or not rec.get("id"):
            continue
        rid = rec["id"]
        if rid in by_id:
            by_id[rid] = merge_record(by_id[rid], rec, collection)
        else:
            by_id[rid] = dict(rec)
    kept = []
    for rec in by_id.values():
        if is_tombstoned(rec, collection, tombstones, parent_id):
            continue
        kept.append(rec)
    return kept


def merge_record(a, b, collection):
    """Newer scalar fields win; nested lists are union-merged by id."""
    winner = dict(newer_record(a, b))
    nested_names = NESTED.get(collection, [])
    for name in nested_names:
        child_col = collection + "." + name
        # parent id from either side
        pid = winner.get("id") or ""
        merged = merge_list(a.get(name) if isinstance(a, dict) else None,
                            b.get(name) if isinstance(b, dict) else None,
                            child_col, [], parent_id=pid)
        # nested tombstones applied later at top-level merge with parent id
        winner[name] = merged
    return winner


def apply_nested_tombstones(rec, collection, tombstones):
    rec = dict(rec)
    for name in NESTED.get(collection, []):
        child_col = collection + "." + name
        children = rec.get(name) or []
        rec[name] = [
            c for c in children
            if isinstance(c, dict) and c.get("id")
            and not is_tombstoned(c, child_col, tombstones, rec.get("id") or "")
        ]
    return rec


def empty_db():
    data = {
        "version": 1,
        "rev": 0,
        "meta": {
            "orgSubtitle": "企业后勤",
            "initialized": True,
            "samplesCleared": True,
            "lastSaved": "",
        },
        "tombstones": [],
        "members": [],
        "templates": [],
    }
    for k in COLLECTIONS:
        data.setdefault(k, [])
    return data


def normalize_db(raw):
    d = empty_db()
    if not isinstance(raw, dict):
        return d
    if isinstance(raw.get("version"), int):
        d["version"] = raw["version"]
    if isinstance(raw.get("rev"), int):
        d["rev"] = raw["rev"]
    if isinstance(raw.get("meta"), dict):
        meta = dict(d["meta"])
        meta.update(raw["meta"])
        d["meta"] = meta
    d["tombstones"] = list(raw.get("tombstones") or [])
    for k in COLLECTIONS:
        d[k] = list(raw[k]) if isinstance(raw.get(k), list) else []
    return d


def merge_meta(a, b):
    a = a if isinstance(a, dict) else {}
    b = b if isinstance(b, dict) else {}
    # displayName is per-client, never take it as shared source of truth
    winner = dict(a)
    ta, tb = _ts(a.get("updatedAt")), _ts(b.get("updatedAt"))
    src = b if tb > ta else a
    other = a if tb > ta else b
    out = dict(other)
    out.update(src)
    # keep a lastSaved max
    ls = max(_ts(a.get("lastSaved")), _ts(b.get("lastSaved")))
    if ls:
        out["lastSaved"] = ls
    out.pop("displayName", None)
    return out


def merge_db(base, incoming):
    """Record-wise merge. Deletes use tombstones. Same id: later updatedAt wins."""
    base = normalize_db(base)
    incoming = normalize_db(incoming)
    tombs = merge_tombstones(base.get("tombstones"), incoming.get("tombstones"))
    out = empty_db()
    out["version"] = max(int(base.get("version") or 1), int(incoming.get("version") or 1))
    out["tombstones"] = tombs
    out["meta"] = merge_meta(base.get("meta"), incoming.get("meta"))
    for col in COLLECTIONS:
        merged = merge_list(base.get(col), incoming.get(col), col, tombs)
        out[col] = [apply_nested_tombstones(r, col, tombs) for r in merged]
    return out


def collect_conflicts(base, incoming, merged):
    """Records that existed on both sides with different updatedAt (loser dropped)."""
    notes = []
    for col in COLLECTIONS:
        a_map = {r.get("id"): r for r in (base.get(col) or []) if isinstance(r, dict) and r.get("id")}
        b_map = {r.get("id"): r for r in (incoming.get(col) or []) if isinstance(r, dict) and r.get("id")}
        for rid in set(a_map) & set(b_map):
            ta, tb = _ts(a_map[rid].get("updatedAt")), _ts(b_map[rid].get("updatedAt"))
            if ta and tb and ta != tb:
                winner = merged and None
                notes.append({
                    "collection": col,
                    "id": rid,
                    "keptUpdatedAt": max(ta, tb),
                    "droppedUpdatedAt": min(ta, tb),
                })
    return notes


# --------------- store ---------------

class Store(object):
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self._ensure()

    def _ensure(self):
        folder = os.path.dirname(self.path)
        if folder and not os.path.exists(folder):
            os.makedirs(folder, exist_ok=True)
        if not os.path.exists(self.path):
            data = empty_db()
            data["rev"] = 1
            self._write_unlocked(data)

    def _read_unlocked(self):
        with open(self.path, "r", encoding="utf-8") as f:
            return normalize_db(json.load(f))

    def _write_unlocked(self, data):
        data = normalize_db(data)
        folder = os.path.dirname(self.path) or "."
        fd, tmp = tempfile.mkstemp(prefix="wb-", suffix=".json", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get(self):
        with self.lock:
            return self._read_unlocked()

    def sync(self, incoming, base_rev=None, actor=""):
        with self.lock:
            current = self._read_unlocked()
            stale = (base_rev is not None and int(base_rev) != int(current.get("rev") or 0))
            merged = merge_db(current, incoming)
            conflicts = collect_conflicts(current, incoming, merged)
            merged["rev"] = int(current.get("rev") or 0) + 1
            meta = merged.get("meta") or {}
            meta["lastSaved"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            if actor:
                meta["lastActor"] = actor
            merged["meta"] = meta
            self._write_unlocked(merged)
            return merged, stale, conflicts


# --------------- http ---------------

def load_or_create_config(path, cli_token=None, cli_port=None, cli_host=None):
    cfg = {
        "host": DEFAULT_HOST,
        "port": DEFAULT_PORT,
        "token": "",
        "data_file": os.path.relpath(DEFAULT_DATA, HERE),
    }
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                cfg.update({k: raw[k] for k in raw if k in cfg or k in ("host", "port", "token", "data_file")})
        except Exception as e:
            print("读取配置文件失败，将使用默认值：", e, file=sys.stderr)

    generated = False
    if cli_token:
        cfg["token"] = cli_token
    if cli_port:
        cfg["port"] = int(cli_port)
    if cli_host:
        cfg["host"] = cli_host

    token = (cfg.get("token") or "").strip()
    if not token:
        alphabet = string.ascii_letters + string.digits
        token = "hq-" + "".join(secrets.choice(alphabet) for _ in range(14))
        cfg["token"] = token
        generated = True

    # persist (so the operator can look it up later); only write known keys
    out = {
        "host": cfg.get("host") or DEFAULT_HOST,
        "port": int(cfg.get("port") or DEFAULT_PORT),
        "token": cfg["token"],
        "data_file": cfg.get("data_file") or "data/workbench.json",
    }
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except Exception as e:
        print("写入配置文件失败：", e, file=sys.stderr)
    return out, generated


def lan_ips():
    found = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.3)
        s.connect(("223.5.5.5", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            found.append(ip)
    except Exception:
        pass
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in found:
                found.append(ip)
    except Exception:
        pass
    return found


def tokens_equal(a, b):
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    # constant-time compare; pad to same length
    import hmac
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8")) if len(a) == len(b) else False


def make_handler(store, token, root):
    static_names = {
        "/",
        "/index.html",
        "/使用说明.txt",
    }

    class Handler(BaseHTTPRequestHandler):
        server_version = "HqWorkbench/1"

        def log_message(self, fmt, *args):
            sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

        def _cors(self):
            origin = self.headers.get("Origin") or "*"
            # Allow file:// (Origin: null) and LAN browsers.
            self.send_header("Access-Control-Allow-Origin", origin if origin else "*")
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, X-Workbench-Token, Authorization, If-Match")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Expose-Headers", "ETag, X-Workbench-Rev")

        def _send(self, code, body, content_type="application/json; charset=utf-8", etag=None, rev=None):
            if isinstance(body, (dict, list)):
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            elif isinstance(body, str):
                raw = body.encode("utf-8")
            else:
                raw = body or b""
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            if etag:
                self.send_header("ETag", etag)
            if rev is not None:
                self.send_header("X-Workbench-Rev", str(rev))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)

        def _json_error(self, code, message):
            self._send(code, {"ok": False, "error": message})

        def _check_token(self):
            got = (self.headers.get("X-Workbench-Token") or "").strip()
            if not got:
                auth = self.headers.get("Authorization") or ""
                if auth.lower().startswith("bearer "):
                    got = auth[7:].strip()
            return tokens_equal(got, token)

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.end_headers()

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/api/health":
                data = store.get()
                self._send(200, {
                    "ok": True,
                    "service": "hq-workbench",
                    "lanOnly": True,
                    "rev": int(data.get("rev") or 0),
                    "notice": "局域网试用，请勿映射到公网。",
                }, etag='W/"rev-%s"' % data.get("rev"), rev=data.get("rev"))
                return
            if path in ("/api/data", "/api/sync"):
                if not self._check_token():
                    self._json_error(401, "口令不正确或未提供。")
                    return
                data = store.get()
                etag = 'W/"rev-%s"' % data.get("rev")
                inm = self.headers.get("If-None-Match")
                if inm and inm == etag:
                    self.send_response(304)
                    self._cors()
                    self.send_header("ETag", etag)
                    self.send_header("X-Workbench-Rev", str(data.get("rev")))
                    self.end_headers()
                    return
                self._send(200, {"ok": True, "rev": data.get("rev"), "etag": etag, "data": data},
                           etag=etag, rev=data.get("rev"))
                return
            self._serve_static(path)

        def _serve_static(self, path):
            if path == "/":
                path = "/index.html"
            # only allow two public files; never serve config, data, or scripts
            allowed = {
                "/index.html": ("index.html", "text/html; charset=utf-8"),
                "/使用说明.txt": ("使用说明.txt", "text/plain; charset=utf-8"),
            }
            if path not in allowed:
                self._json_error(404, "未找到该页面。")
                return
            name, ctype = allowed[path]
            full = os.path.join(root, name)
            if not os.path.isfile(full):
                self._json_error(404, "文件不存在：%s" % name)
                return
            # path traversal guard
            if os.path.commonpath([os.path.abspath(full), os.path.abspath(root)]) != os.path.abspath(root):
                self._json_error(403, "禁止访问。")
                return
            with open(full, "rb") as f:
                raw = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            parsed = urlparse(self.path)
            path = parsed.path
            if path != "/api/sync":
                self._json_error(404, "未知接口。")
                return
            if not self._check_token():
                self._json_error(401, "口令不正确或未提供。")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self._json_error(413, "数据过大。")
                return
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                self._json_error(400, "无法解析 JSON。")
                return
            if not isinstance(body, dict):
                self._json_error(400, "请求体必须是对象。")
                return
            incoming = body.get("data") if isinstance(body.get("data"), dict) else body
            if "tombstones" in body and isinstance(body.get("tombstones"), list):
                incoming = dict(incoming)
                incoming["tombstones"] = (incoming.get("tombstones") or []) + body["tombstones"]
            actor = (body.get("actor") or "").strip()
            base_rev = body.get("baseRev")
            if_match = self.headers.get("If-Match") or ""
            m = re.search(r"rev-(\d+)", if_match)
            if base_rev is None and m:
                base_rev = int(m.group(1))
            try:
                if base_rev is not None:
                    base_rev = int(base_rev)
            except (TypeError, ValueError):
                base_rev = None
            try:
                merged, stale, conflicts = store.sync(incoming, base_rev=base_rev, actor=actor)
            except Exception as e:
                self._json_error(500, "保存失败：%s" % e)
                return
            etag = 'W/"rev-%s"' % merged.get("rev")
            self._send(200, {
                "ok": True,
                "rev": merged.get("rev"),
                "etag": etag,
                "stale": bool(stale),
                "conflicts": conflicts,
                "data": merged,
            }, etag=etag, rev=merged.get("rev"))

        def do_PUT(self):
            self.do_POST()

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description="后勤工作台局域网同步服务（试用，勿映射公网）")
    parser.add_argument("--host", default=None, help="监听地址，默认 0.0.0.0（局域网）")
    parser.add_argument("--port", type=int, default=None, help="端口，默认 8787")
    parser.add_argument("--token", default=None, help="共享访问口令（不要写进网页源码）")
    parser.add_argument("--config", default=DEFAULT_CONFIG, help="配置文件路径")
    parser.add_argument("--data", default=None, help="数据 JSON 文件路径")
    args = parser.parse_args(argv)

    cfg, generated = load_or_create_config(args.config, cli_token=args.token,
                                           cli_port=args.port, cli_host=args.host)
    host = args.host or cfg.get("host") or DEFAULT_HOST
    port = int(args.port or cfg.get("port") or DEFAULT_PORT)
    token = (args.token or cfg.get("token") or "").strip()
    data_file = args.data or cfg.get("data_file") or "data/workbench.json"
    if not os.path.isabs(data_file):
        data_file = os.path.join(HERE, data_file)

    store = Store(data_file)
    httpd = ThreadingHTTPServer((host, port), make_handler(store, token, HERE))

    ips = lan_ips()
    print("")
    print("=" * 60)
    print("  后勤工作台 · 团队同步服务（局域网试用）")
    print("  请勿做端口映射，请勿暴露到公网或互联网。")
    print("=" * 60)
    print("  本机访问：    http://127.0.0.1:%s/" % port)
    if ips:
        for ip in ips:
            print("  同事访问：    http://%s:%s/" % (ip, port))
    else:
        print("  同事访问：    http://<本机局域网IP>:%s/" % port)
        print("               （在本机用 ipconfig 或 ip addr 查看 IPv4 地址）")
    print("  数据文件：    %s" % data_file)
    print("  配置文件：    %s" % args.config)
    if generated and not args.token:
        print("  访问口令：    %s" % token)
        print("               （已写入配置文件。请口头告知同事，不要发到公网。）")
    else:
        print("  访问口令：    已设置（见配置文件或启动参数，不会打印以免误传）")
    print("  停止服务：    在本窗口按 Ctrl+C")
    print("=" * 60)
    print("")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")
        httpd.server_close()
        return 0


if __name__ == "__main__":
    sys.exit(main() or 0)

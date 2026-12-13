# API cho app bán hàng (pos.html) - dùng SQLite có sẵn của Python
import base64, ipaddress, json, os, socket, sqlite3, threading, time

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "pos.db")
LK = threading.RLock()
ROLES = {"owner": ["sell", "refund", "disc", "prod", "stock", "cust", "report", "staff"],
         "manager": ["sell", "refund", "disc", "prod", "stock", "cust", "report"],
         "cashier": ["sell", "cust"]}
KPERM = {"product": "prod", "category": "prod", "customer": "cust", "staff": "staff"}

def h(p):
    x = 5381
    for ch in str(p):
        x = ((x * 33) ^ ord(ch)) & 0xffffffff
    return str(x)

def now():
    return int(time.time() * 1000)

def db():
    c = sqlite3.connect(DB, timeout=10)
    c.execute("create table if not exists docs(kind text,id text,data text,upd integer,primary key(kind,id))")
    c.execute("create index if not exists ix on docs(kind,upd)")
    return c

def get(c, k, i):
    r = c.execute("select data from docs where kind=? and id=?", (k, str(i))).fetchone()
    return json.loads(r[0]) if r else None

def put(c, k, d):
    c.execute("insert or replace into docs values(?,?,?,?)", (k, str(d["id"]), json.dumps(d, ensure_ascii=False), now()))

def allk(c, k, since=0):
    return [json.loads(r[0]) for r in c.execute("select data from docs where kind=? and upd>?", (k, since))]

def can(u, p):
    return p in (u.get("perms") or ROLES.get(u.get("role"), []))

def pub(s):
    d = {k: v for k, v in s.items() if k != "pin"}
    d["ph"] = h(s["pin"])
    return d

def auth(c, a):
    if not a:
        return None
    s = get(c, "staff", a.get("id"))
    return s if s and not s.get("del") and str(s["pin"]) == str(a.get("pin")) else None

def handle(path, d):
    with LK:
        c = db()
        try:
            if not allk(c, "staff"):
                put(c, "staff", {"id": "s1", "name": "Chủ quán", "pin": "1234", "role": "owner"})
                c.commit()
            return _h(c, path.rsplit("/", 1)[1], d)
        finally:
            c.close()

def _h(c, op, d):
    if op == "login":
        for s in allk(c, "staff"):
            if not s.get("del") and str(s["pin"]) == str(d.get("pin")):
                return 200, {"user": pub(s)}
        return 401, {"error": "Sai mã PIN"}
    u = auth(c, d.get("auth"))
    if not u:
        return 401, {"error": "Sai PIN hoặc tài khoản đã bị đổi, hãy đăng nhập lại"}
    if op == "pull":
        since = int(d.get("since", 0))
        out = {k: allk(c, k, since) for k in ("product", "category", "customer")}
        out["staff"] = [pub(s) for s in allk(c, "staff", since)]
        return 200, {"now": now(), "docs": out}
    if op == "push":
        res = {"orders": 0, "skipped": 0, "denied": 0}
        for o in d.get("orders", []):
            ref = o.get("type") == "refund"
            if not can(u, "refund" if ref else "sell"):
                res["denied"] += 1
                continue
            if get(c, "order", o["id"]):
                res["skipped"] += 1
                continue
            put(c, "order", o)
            for it in o["items"]:
                pr = get(c, "product", it["pid"]) if it.get("pid") else None
                if pr and pr.get("track"):
                    pr["stock"] = round(pr.get("stock", 0) + (1 if ref else -1) * it["qty"], 3)
                    put(c, "product", pr)
            res["orders"] += 1
        for x in d.get("docs", []):
            k, doc = x["kind"], x["doc"]
            if k not in KPERM or not can(u, KPERM[k]):
                res["denied"] += 1
                continue
            old = get(c, k, doc["id"])
            if k == "product" and old:
                doc["stock"] = old.get("stock", 0)
            if k == "staff":
                if not doc.get("pin"):
                    doc["pin"] = old["pin"] if old else None
                if not doc["pin"]:
                    return 400, {"error": "Cần nhập PIN cho nhân viên mới"}
                if any(s["id"] != doc["id"] and not s.get("del") and str(s["pin"]) == str(doc["pin"])
                       for s in allk(c, "staff")):
                    return 400, {"error": "PIN này đã có người dùng, hãy chọn PIN khác"}
            put(c, k, doc)
        for a in d.get("adjust", []):
            if can(u, "stock"):
                pr = get(c, "product", a["pid"])
                if pr:
                    pr["stock"] = round(pr.get("stock", 0) + float(a["delta"]), 3)
                    put(c, "product", pr)
        c.commit()
        return 200, res
    if op == "print":
        if not can(u, "sell"):
            return 403, {"error": "Không có quyền in"}
        try:
            ip = str(d.get("ip", ""))
            if not ipaddress.ip_address(ip).is_private:
                raise ValueError
        except ValueError:
            return 400, {"error": "IP máy in không hợp lệ (phải là IP trong mạng nội bộ)"}
        try:
            with socket.create_connection((ip, int(d.get("port", 9100))), timeout=4) as sk:
                sk.sendall(base64.b64decode(d["data"]))
        except OSError as e:
            return 502, {"error": "Không kết nối được máy in %s (%s)" % (ip, e)}
        return 200, {"ok": True}
    if op == "q":
        t = d.get("t")
        if t == "order":
            o = get(c, "order", d.get("no", ""))
            if not o:
                return 404, {"error": "Không tìm thấy hóa đơn"}
            done = {}
            for r in allk(c, "order"):
                if r.get("type") == "refund" and r.get("ref") == o["id"]:
                    for it in r["items"]:
                        k = it.get("pid") or it["name"]
                        done[k] = done.get(k, 0) + it["qty"]
            return 200, {"order": o, "done": done}
        if t == "history":
            os_ = [o for o in allk(c, "order") if o.get("cid") == d.get("cid")]
            os_.sort(key=lambda o: -o["ts"])
            return 200, {"orders": os_[:50]}
        if t == "report":
            if not can(u, "report"):
                return 403, {"error": "Bạn không có quyền xem báo cáo"}
            f, to = int(d["from"]), int(d["to"])
            rev = cost = n = 0
            items, staff, days = {}, {}, {}
            for o in allk(c, "order"):
                if not f <= o["ts"] < to:
                    continue
                sg = -1 if o.get("type") == "refund" else 1
                rev += sg * o["total"]
                cost += sg * sum(i.get("cost", 0) * i["qty"] for i in o["items"])
                n += 1 if sg > 0 else 0
                for i in o["items"]:
                    e = items.setdefault(i["name"], [0, 0])
                    e[0] += sg * i["qty"]
                    e[1] += sg * i["price"] * i["qty"]
                e = staff.setdefault(o.get("sname", "?"), [0, 0])
                e[0] += 1 if sg > 0 else 0
                e[1] += sg * o["total"]
                dk = time.strftime("%Y-%m-%d", time.localtime(o["ts"] / 1000))
                days[dk] = days.get(dk, 0) + sg * o["total"]
            top = sorted(([k, v[0], v[1]] for k, v in items.items()), key=lambda x: -x[1])[:10]
            low = [p["name"] + " (" + str(p.get("stock", 0)) + ")" for p in allk(c, "product")
                   if p.get("track") and not p.get("del") and p.get("stock", 0) <= p.get("min", 0)]
            return 200, {"rev": rev, "profit": rev - cost, "n": n, "top": top,
                         "staff": [[k, v[0], v[1]] for k, v in staff.items()],
                         "days": sorted(days.items()), "low": low}
    return 404, {"error": "Không hỗ trợ"}

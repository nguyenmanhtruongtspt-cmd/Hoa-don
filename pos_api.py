# API cho app bán hàng (pos.html) - dùng SQLite có sẵn của Python
import hashlib
import base64, ipaddress, json, os, socket, sqlite3, threading, time

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "pos.db")
LK = threading.RLock()
ROLES = {
    "owner": ["sell", "refund", "disc", "prod", "stock", "cust", "debt", "report", "staff", "cost", "inv", "price"],
    "manager": ["sell", "refund", "disc", "prod", "stock", "cust", "report", "debt", "inv", "price", "count", "invedit", "vat", "done", "overlimit", "warr", "cash"],
    "cashier": ["sell", "cust", "count", "warr"],
}
KPERM = {"product": "prod", "category": "prod", "customer": "cust", "staff": "staff", "supplier": "buy",
         "po": "buy", "cnth": "count", "ord": "sell",
         "cash": "cash", "warr": "warr", "wsup": "warr"}
SUP = ("suppay", "supret", "supwarr")
SKIP = ("debtpay", "purchase", "warrdebt") + SUP

def orders(c):
    return [o for o in allk(c, "order") if not o.get("rm")]

def h(p):
    x = 5381
    for ch in str(p):
        x = ((x * 33) ^ ord(ch)) & 0xffffffff
    return str(x)

def vn_time(sec):
    return time.gmtime(sec + 7 * 3600)   # giờ Việt Nam, không phụ thuộc múi giờ của box

def now():
    return int(time.time() * 1000)

def num(x, d=0):
    try:
        if x is None or x == "":
            return d
        return float(x) if isinstance(x, (int, float, str)) else d
    except (ValueError, TypeError):
        return d

def db():
    c = sqlite3.connect(DB, timeout=10)
    c.execute("create table if not exists docs(kind text,id text,data text,upd integer,primary key(kind,id))")
    c.execute("create index if not exists ix on docs(kind,upd)")
    c.execute("create index if not exists ix_upd on docs(upd)")
    return c

def get(c, k, i):
    r = c.execute("select data from docs where kind=? and id=?", (k, str(i))).fetchone()
    return json.loads(r[0]) if r else None

def last_upd(c):
    return c.execute("select max(upd) from docs").fetchone()[0] or 0

def put(c, k, d, ds=None):
    if k == "customer":   # ngày bắt đầu nợ: box giữ chung cho mọi máy
        if num(d.get("debt")) > 0:
            o = get(c, k, d["id"])
            d["ds"] = ds or (o or {}).get("ds") or d.get("ds") or now()
        else:
            d.pop("ds", None)
    # mốc đồng bộ (upd) luôn tăng, kể cả khi đồng hồ box bị lùi
    c.execute("insert or replace into docs values(?,?,?,?)", (k, str(d["id"]), json.dumps(d, ensure_ascii=False), max(now(), last_upd(c) + 1)))

def allk(c, k, since=0):
    return [json.loads(r[0]) for r in c.execute("select data from docs where kind=? and upd>?", (k, since))]

def can(u, p):
    if u.get("role") == "owner":
        return True
    pm = u.get("perms")   # danh sách rỗng = không có quyền nào
    return p in (pm if isinstance(pm, list) else ROLES.get(u.get("role"), []))

def pin_hash(x, salt=None):
    salt = salt or os.urandom(8).hex()
    return "s2$" + salt + "$" + hashlib.sha256((salt + str(x)).encode()).hexdigest()

def pin_ok(stored, x):
    s = str(stored)
    return pin_hash(x, s.split("$")[1]) == s if s.startswith("s2$") else s == str(x)

def token(s):
    return "tk$" + hashlib.sha256((str(s["id"]) + "|" + str(s["pin"])).encode()).hexdigest()

def rf_left(c, cid=None, ref=None):
    al = allk(c, "order")
    sales = {x["id"]: x for x in al if (x.get("type") or "sale") == "sale" and not x.get("rm")
             and (x["id"] == ref if ref else x.get("cid") == cid)}
    left = {}
    def add(it, q):
        k = it.get("pid") or it.get("name")
        left[k] = left.get(k, 0) + q
    for s in sales.values():
        for it in s.get("items") or []:
            add(it, num(it.get("qty")))
    for y in al:
        if y.get("type") == "refund" and (y.get("ref") == ref if ref else y.get("cid") == cid and not y.get("over")):
            for it in y.get("items") or []:
                add(it, -num(it.get("qty")))
    for w in allk(c, "warr"):
        if not w.get("del") and w.get("st") == "done" and w.get("res") in ("swap", "refund") and w.get("inv") in sales:
            items = sales[w["inv"]].get("items") or []
            k = int(num(w.get("k"), -1))
            if 0 <= k < len(items):
                add(items[k], -num(w.get("qty")))
    return left

def over_left(items, left):
    need = {}
    for it in items:
        k = it.get("pid") or it.get("name")
        need[k] = need.get(k, 0) + num(it.get("qty"))
    return any(v > left.get(k, 0) + 0.001 for k, v in need.items())

def free_used(c, o):
    # hàng của hóa đơn o đã được hoàn kiểu "không cần hóa đơn" (chỉ ghi theo khách) hay chưa
    cid = o.get("cid")
    if not cid:
        return False
    al = orders(c)
    rfs = [y for y in al if y.get("type") == "refund" and y.get("cid") == cid]
    if all(y.get("ref") for y in rfs):
        return False
    if over_left(o.get("items") or [], rf_left(c, cid=cid)):
        return True
    # xét theo thời gian: hàng mua sau không thể là hàng đã trả trước đó
    sl = {x["id"]: x for x in al if x.get("cid") == cid and (x.get("type") or "sale") == "sale"}
    ws = [w for w in allk(c, "warr") if not w.get("del") and w.get("st") == "done"
          and w.get("res") in ("swap", "refund") and w.get("inv") in sl]
    def missing(skip):
        ev = []
        def add(ts, out, it, q):
            ev.append((num(ts), out, str(it.get("pid") or it.get("name")), num(q)))
        for x in sl.values():
            if x["id"] != skip:
                for it in x.get("items") or []:
                    add(x.get("ts"), 0, it, it.get("qty"))
        for y in rfs:
            if not (skip and y.get("ref") == skip):
                for it in y.get("items") or []:
                    add(y.get("ts"), 1, it, it.get("qty"))
        for w in ws:
            its = sl[w["inv"]].get("items") or []
            k = int(num(w.get("k"), -1))
            if w["inv"] != skip and 0 <= k < len(its):
                add(w.get("doneTs"), 1, its[k], w.get("qty"))
        bal, miss = {}, {}
        for ts, out, k, q in sorted(ev):
            if out:
                n = max(0, min(bal.get(k, 0), q))
                bal[k] = bal.get(k, 0) - n
                miss[k] = miss.get(k, 0) + q - n
            else:
                bal[k] = bal.get(k, 0) + q
        return miss
    a = missing(None)
    return any(v > a.get(k, 0) + 0.001 for k, v in missing(o.get("id")).items())

def ord_off(x):
    # đơn đặt đã hủy (app ghi dl="cancel")
    return bool(x) and (x.get("st") == "cancel" or x.get("dl") == "cancel")

def free_left(c, cid):
    # khách có phiếu "hoàn không cần hóa đơn" thì tính số còn được hoàn theo cả khách
    if not cid or not any(y.get("type") == "refund" and y.get("cid") == cid and not y.get("ref")
                          and not y.get("over") for y in orders(c)):
        return None
    return rf_left(c, cid=cid)

def pub(s):
    # Không phát tán PIN, hash PIN hoặc verifier cũ cho bất kỳ máy khách nào.
    return {k: v for k, v in s.items() if k not in ("pin", "ph")}

def auth(c, a):
    if not a:
        return None
    s = get(c, "staff", a.get("id"))
    if not s or s.get("del"):
        return None
    if a.get("tk"):
        return s if a.get("tk") == token(s) else None
    return s if pin_ok(s["pin"], a.get("pin")) else None

def _fully_refunded(o, refunds_by_ref):
    items = o.get("items") or []
    if not items:
        return False
    ref = refunds_by_ref.get(o.get("id")) or {}
    if not ref:
        return False
    for it in items:
        key = it.get("pid") or it.get("name")
        if num(ref.get(key)) < num(it.get("qty")) - 1e-9:
            return False
    return True

def strip_cost_product(p):
    q = dict(p)
    q.pop("cost", None)
    return q

def vis(u, o):
    if can(u, "cost"):
        return o
    o = dict(o)
    if o.get("rev"):
        o["rev"] = vis(u, o["rev"])
    if o.get("hist"):
        o["hist"] = [dict(x, snap=vis(u, x.get("snap") or {})) for x in o["hist"]]
    o["items"] = [{k: v for k, v in i.items() if k != "cost"} for i in (o.get("items") or [])]
    return o

def cnth_view(u, k):
    # lịch sử phiếu kiểm: ẩn giá trị chênh lệch (theo giá vốn) với người không có quyền xem giá vốn
    if can(u, "cost") or k.get("del"):
        return k
    k = dict(k)
    k.pop("val", None)
    k["lines"] = [{a: b for a, b in x.items() if a != "val"} for x in (k.get("lines") or []) if isinstance(x, dict)]
    return k

def cat_ids(c, grp):
    # nhóm được chọn và mọi nhóm con cháu
    ids, cats = {grp}, [x for x in allk(c, "category") if not x.get("del")]
    while True:
        more = {x["id"] for x in cats if x.get("parent") in ids} - ids
        if not more:
            return ids
        ids |= more

def line_amt(i):
    # số tiền chốt của dòng; đơn cũ chưa có amt thì giá x số lượng
    return num(i.get("amt")) if i.get("amt") is not None else num(i.get("price")) * num(i.get("qty"))

def ex_amt(o):
    return sum(num(e.get("amt")) for e in o.get("ex") or [])   # phụ thu

def profit_adj(c, o):
    # phần chênh giữa tiền thật và tiền các dòng hàng (phụ thu, giảm giá), không tính VAT
    if o.get("type") != "refund":
        return ex_amt(o) - num(o.get("disc"))
    if o.get("wref"):
        return 0
    total, vat = num(o.get("total")), 0
    s = get(c, "order", o["ref"]) if o.get("ref") else None
    if s and s.get("vat"):
        ship = sum(num(e.get("amt")) for e in s.get("ex") or []
                   if any(k in str(e.get("n", "")).lower() for k in ("giao", "ship", "chở", "vận chuyển")))
        base = num(s.get("total")) - ship
        vat = total * num(s["vat"].get("amt")) / base if base > 0 else 0
    return total - vat - sum(line_amt(i) for i in o.get("items") or [])

def sales(c, grp):
    # (đơn bán/hoàn, dấu, dòng hàng thuộc nhóm), cùng bảng sản phẩm
    prods = {p["id"]: p for p in allk(c, "product")}
    ids = cat_ids(c, grp) if grp else None
    out = []
    for o in orders(c):
        typ = o.get("type") or "sale"
        if typ not in ("sale", "refund"):
            continue
        its = o.get("items") or []
        if ids is not None:
            its = [i for i in its if (prods.get(i.get("pid")) or {}).get("cat") in ids]
            if not its:
                continue
        out.append((o, -1 if typ == "refund" else 1, its))
    # hoàn tiền bảo hành: tính như một phiếu hoàn; hàng đã nhận lại từ NCC thì trả lại giá vốn
    back = {w.get("wid") for w in allk(c, "wsup")
            if not w.get("del") and w.get("st") == "done" and w.get("res") in ("fix", "swap")}
    for w in allk(c, "warr"):
        amt = num(w.get("amt"))
        if w.get("del") or w.get("st") != "done" or w.get("res") != "refund" or amt <= 0:
            continue
        its = (get(c, "order", w.get("inv")) or {}).get("items") or []
        k = int(num(w.get("k"), -1))
        src = its[k] if 0 <= k < len(its) else {}
        pid = src.get("pid") or w.get("pid")
        if ids is not None and (prods.get(pid) or {}).get("cat") not in ids:
            continue
        it = {"pid": pid, "name": src.get("name") or w.get("name"), "qty": num(w.get("qty")), "amt": amt,
              "cost": num(src.get("cost")) if w.get("id") in back else 0}
        out.append(({"type": "refund", "wref": True, "ref": w.get("inv"), "ts": num(w.get("doneTs")),
                     "total": amt, "sname": w.get("doneBy"), "items": [it]}, -1, [it]))
    return out, prods, ids

# ---------- sao lưu pos.db sang USB ----------
BK = {"usb": None, "last": 0}
BK_KEEP, BK_EVERY = 7, 3600     # giữ 7 ngày; bản hôm nay làm mới mỗi giờ

def backup_tick(usb):
    if not usb:
        BK["usb"] = False
        return
    try:
        folder = os.path.join(usb, "pos_backup")
        os.makedirs(folder, exist_ok=True)
        dst = os.path.join(folder, time.strftime("pos_%Y%m%d.db"))
        if os.path.exists(DB) and (not os.path.exists(dst) or time.time() - os.path.getmtime(dst) >= BK_EVERY):
            tmp = dst + ".tmp"
            src, out = sqlite3.connect(DB, timeout=10), sqlite3.connect(tmp)
            try:
                src.backup(out)
            finally:
                out.close()
                src.close()
            os.replace(tmp, dst)
        names = sorted(n for n in os.listdir(folder) if n.startswith("pos_") and n.endswith(".db"))
        for n in names[:-BK_KEEP]:
            os.remove(os.path.join(folder, n))
        left = names[-BK_KEEP:]
        BK["last"] = int(max(os.path.getmtime(os.path.join(folder, n)) for n in left) * 1000) if left else 0
        BK["usb"] = True
    except (OSError, sqlite3.Error) as e:
        print("Sao lưu pos.db lỗi:", e)
        BK["usb"] = False

PL = threading.Lock()   # máy in chỉ nhận 1 lệnh mỗi lúc

def send_print(d):
    ip = str(d["ip"])
    try:
        with PL, socket.create_connection((ip, int(d.get("port", 9100))), timeout=4) as sk:
            sk.sendall(base64.b64decode(d["data"]))
    except OSError as e:
        return 502, {"error": "Không kết nối được máy in %s (%s)" % (ip, e)}
    return 200, {"ok": True}

FAILS = {}   # máy khách -> {PIN sai: lúc thử}; chỉ đếm PIN khác nhau
PIN_MAX, PIN_WAIT = 10, 300

def handle(path, d, ip=""):
    op = path.rsplit("/", 1)[1]
    a = d.get("auth") or {}
    by_pin = op == "login" or (bool(a) and not a.get("tk"))
    with LK:
        bad = FAILS[ip] = {p: t for p, t in FAILS.get(ip, {}).items() if time.time() - t < PIN_WAIT}
        tried = str(d.get("pin") if op == "login" else a.get("pin"))
        if by_pin and len(bad) >= PIN_MAX:
            return 429, {"error": "Sai PIN quá nhiều lần, chờ 5 phút"}
        c = db()
        try:
            if not allk(c, "staff"):
                put(c, "staff", {"id": "s1", "name": "Chủ quán", "pin": "1234", "role": "owner"})
                c.commit()
            old = [x for x in allk(c, "customer") if num(x.get("debt")) > 0 and not x.get("ds")]
            if old:
                al = orders(c)
                for x in old:
                    ts = [num(o.get("ts")) for o in al if o.get("cid") == x["id"] and inv_rem(al, x["id"], num(x["debt"]), o.get("id")) > 0]
                    put(c, "customer", dict(x, ds=min(ts) if ts else now()))
                c.commit()
            code, res = _h(c, op, d)
            if code == 401 and by_pin:
                bad[tried] = time.time()
        finally:
            c.close()
    if op == "print" and code == 200:
        return send_print(d)   # gửi ngoài khóa để các máy khác không bị đứng
    return code, res

def stamp(o, old):
    # "at" = lúc Box nhận lần đầu (giờ box), để khoản đến sau khi chốt tiền được tính vào kỳ sau
    t = now()
    if not old:
        o["at"] = t
    elif old.get("at"):
        o["at"] = old["at"]
    for key in ("tm", "cbk"):
        seen = {x.get("ts"): x.get("at") for x in (old or {}).get(key) or []}
        for x in o.get(key) or []:
            a = seen[x.get("ts")] if x.get("ts") in seen else t
            if a:
                x["at"] = a
    if o.get("rm"):
        o["rm"]["at"] = ((old or {}).get("rm") or {}).get("at") or t

def inv_rem(al, cid, cur, oid):
    # còn nợ của từng hóa đơn (giống debtInvs trên máy bán)
    os_ = sorted((x for x in al if x.get("cid") == cid), key=lambda x: num(x.get("ts")))
    v = {x["id"]: [num(x.get("debt")), num(x.get("ts"))] for x in os_ if (x.get("type") or "sale") == "sale" and not x.get("rm") and num(x.get("debt")) > 0}
    def take(k, a):
        n = min(v[k][0], a); v[k][0] -= n; return a - n
    def fifo(a, t):
        for k in v:
            if a > 0 and v[k][1] <= t: a = take(k, a)
    for x in os_:
        if x.get("type") == "debtpay":
            if x.get("alloc"):
                for a in x["alloc"]:
                    if a.get("inv") in v: take(a["inv"], num(a.get("amt")))
            else: fifo(num(x.get("amount", x.get("total"))), num(x.get("ts")))
        elif x.get("type") in ("refund", "warrdebt") and num(x.get("debtReduce")) > 0:   # trừ đúng HĐ được hoàn trước
            a = num(x.get("debtReduce"))
            if x.get("ref") in v: a = take(x["ref"], a)
            fifo(a, num(x.get("ts")))
    ex = sum(r[0] for r in v.values()) - cur
    for k in v:
        if ex > 0: ex = take(k, ex)
    return v[oid][0] if oid in v else 0

def _h(c, op, d):
    if op == "login":
        for s in allk(c, "staff"):
            if not s.get("del") and pin_ok(s["pin"], d.get("pin")):
                if not str(s["pin"]).startswith("s2$"):
                    s["ph"] = h(s["pin"])
                    s["pin"] = pin_hash(s["pin"])
                    put(c, "staff", s)
                    c.commit()
                return 200, {"user": dict(pub(s), tk=token(s))}
        return 401, {"error": "Sai mã PIN"}
    u = auth(c, d.get("auth"))
    if not u:
        return 401, {"error": "Sai PIN hoặc tài khoản đã bị đổi, hãy đăng nhập lại"}

    if op == "push":
        # Serialize read/validate/write across threads and separate server processes.
        c.execute("BEGIN IMMEDIATE")

    if op == "pull":
        since = int(d.get("since", 0) or 0)
        mark = last_upd(c)
        if since > mark:   # mốc của máy lạ (bản cũ, hoặc dữ liệu box đã thay): tải lại hết
            since = 0
        out = {}
        out["product"] = [ (p if can(u, "cost") else strip_cost_product(p)) for p in allk(c, "product", since) ]
        out["category"] = allk(c, "category", since)
        out["customer"] = allk(c, "customer", since) if can(u, "cust") or can(u, "debt") else []
        out["staff"] = [pub(s) for s in allk(c, "staff", since)] if can(u, "staff") else []
        out["supplier"] = allk(c, "supplier", since) if can(u, "buy") else []
        out["log"] = allk(c, "log", since) if can(u, "log") else []
        out["po"] = allk(c, "po", since) if can(u, "buy") else []
        out["cnth"] = [cnth_view(u, k) for k in allk(c, "cnth", since)] if (can(u, "count") or can(u, "stock")) else []
        for k in ("cash", "warr", "wsup"):
            out[k] = allk(c, k, since) if can(u, KPERM[k]) else []
        out["ord"] = allk(c, "ord", since) if can(u, "sell") else []
        return 200, {"now": mark, "docs": out}

    if op == "logclear":
        if u.get("role") != "owner":
            return 403, {"error": "Chỉ chủ mới được xóa nhật ký"}
        n = 0
        for x in allk(c, "log"):
            if x.get("id") and not x.get("del"):
                put(c, "log", {"id": x["id"], "del": True})
                n += 1
        c.commit()
        return 200, {"ok": True, "n": n}

    if op == "push":
        res = {"orders": 0, "skipped": 0, "denied": 0, "revised": 0}
        incoming_cancel = {str(x.get("doc", {}).get("id")) for x in d.get("docs", [])
                           if x.get("kind") == "ord" and ord_off(x.get("doc"))}
        for o in d.get("orders", []):
            if not isinstance(o, dict) or not o.get("id"):
                continue
            typ = o.get("type") or "sale"
            need = "refund" if typ == "refund" else ("debt" if typ == "debtpay" else ("buy" if typ in ("purchase", "suppay", "supret") else ("warr" if typ == "supwarr" else "sell")))
            if not can(u, need):
                res.setdefault("rej", []).append(str(o["id"]))
                res["denied"] += 1
                continue
            old_o = get(c, "order", o["id"])
            if o.get("purge"):
                if not old_o:   # đã xóa vĩnh viễn ở lần gửi trước
                    res["skipped"] += 1
                    continue
                if u.get("role") == "owner" and old_o and old_o.get("rm"):
                    c.execute("delete from docs where kind='order' and id=?", (str(o["id"]),))
                else:
                    res.setdefault("rej", []).append(str(o["id"]))
                    res["denied"] += 1
                continue
            changed = bool(o.get("rev") or o.get("mt"))
            if typ == "sale" and changed and old_o and o.get("mt"):
                seen = [num(old_o.get("mt")), num((old_o.get("rev") or {}).get("mt"))] + \
                       [num((x.get("snap") or {}).get("mt")) for x in old_o.get("hist") or []]
                if num(o.get("mt")) in seen:   # bản này đã được ghi rồi
                    res["skipped"] += 1
                    continue
            if typ == "sale" and not o.get("rm") and (not old_o or changed):
                # Kiểm tra trước mọi thay đổi tồn kho/công nợ của bản hóa đơn cũ.
                # Khi sửa HĐ, cộng trả số lượng của HĐ cũ vào tồn khả dụng để tính đúng.
                need = {}
                for it in o.get("items") or []:
                    pid = str(it.get("pid") or "")
                    pr0 = get(c, "product", pid) if pid else None
                    if pr0 and pr0.get("track"):
                        need[pid] = need.get(pid, 0) + num(it.get("qty"))
                old_back = {}
                if old_o and not old_o.get("rm") and (old_o.get("type") or "sale") == "sale":
                    for it in old_o.get("items") or []:
                        pid = str(it.get("pid") or "")
                        old_back[pid] = old_back.get(pid, 0) + num(it.get("qty"))
                short = []
                for pid, qty in need.items():
                    pr0 = get(c, "product", pid) or {}
                    available = num(pr0.get("stock")) + old_back.get(pid, 0)
                    if available + 0.0001 < qty and qty > old_back.get(pid, 0) + 0.0001:
                        short.append(pid)
                if short and not (o.get("allowNegativeStock") is True and can(u, "stock")):
                    res.setdefault("stock_conflict", []).append(str(o["id"]))
                    res.setdefault("rej", []).append(str(o["id"]))
                    res["denied"] += 1
                    continue
            if not old_o:
                dup = typ == "sale" and o.get("from") and any(x.get("from") == o["from"] and x.get("type") == "sale" and not x.get("rm") for x in orders(c))
                if typ == "sale" and o.get("from"):
                    source_order = get(c, "ord", o.get("from"))
                    if str(o.get("from")) in incoming_cancel or (source_order and (ord_off(source_order) or
                                         (source_order.get("st") == "done" and
                                          (source_order.get("done") or {}).get("inv") not in (None, o.get("id"))))):
                        res.setdefault("stale", []).append(str(o["id"]))
                        res.setdefault("rej", []).append(str(o["id"]))
                        res["denied"] += 1
                        continue
                if typ == "debtpay":
                    # Idempotency is keyed by immutable receipt ID (old_o above), never by
                    # customer/amount/time: two genuine payments can have identical values.
                    cu = get(c, "customer", o.get("cid")) if o.get("cid") else None
                    amt = num(o.get("amount", o.get("total")))
                    dup = not cu or amt <= 0 or amt > num(cu.get("debt")) + 0.001
                    rid = str(o.get("receiptId") or o.get("id"))
                    dup = dup or any(x.get("type") == "debtpay" and
                                     str(x.get("receiptId") or x.get("id")) == rid for x in orders(c))
                if typ == "supwarr" and o.get("ref"):   # phiếu bảo hành NCC chỉ được đền 1 lần
                    w0 = get(c, "wsup", o["ref"])
                    dup = (w0 and w0.get("st") == "done") or any(
                        x.get("type") == "supwarr" and x.get("ref") == o["ref"] for x in orders(c))
                if dup:
                    res.setdefault("dup", []).append(str(o["id"]))
                    continue
            oldcost = {}
            prev = None
            if old_o:
                if typ == "sale" and changed and (old_o.get("type") or "sale") == "sale" and \
                        num(o.get("baseMt"), 0) != num(old_o.get("mt"), 0):
                    res.setdefault("stale", []).append(str(o["id"]))
                    res.setdefault("rej", []).append(str(o["id"]))
                    res["denied"] += 1
                    continue
                if typ != "sale" or not changed or (old_o.get("type") or "sale") != "sale" \
                        or (o.get("mt") and num(o.get("mt")) <= num(old_o.get("mt"))):
                    res["skipped"] += 1
                    if typ == "sale" and changed and (old_o.get("type") or "sale") == "sale" \
                            and o.get("mt") and num(o.get("mt")) < num(old_o.get("mt")):
                        seen = [num((old_o.get("rev") or {}).get("mt"))] + \
                               [num((x.get("snap") or {}).get("mt")) for x in old_o.get("hist") or []]
                        if num(o.get("mt")) not in seen:   # bản chưa từng được ghi: phải báo
                            res.setdefault("stale", []).append(str(o["id"]))
                    if typ == "refund" and num(old_o.get("payMore")) > 0:
                        res.setdefault("paymore", []).append({"id": str(o["id"]), "amt": old_o["payMore"],
                                                             "m": (old_o.get("pay") or {}).get("m") or "cash"})
                    continue
                delres = bool(o.get("rm")) != bool(old_o.get("rm"))
                if not (u.get("role") == "owner" if delres else can(u, "invedit")):
                    res.setdefault("rej", []).append(str(o["id"]))
                    res["denied"] += 1
                    continue
                # đã hoàn / đổi, hoàn bảo hành: không cho xóa, sửa. Đã thu nợ: không cho đổi khách
                lock = False
                if not old_o.get("rm") and (o.get("rm") or o.get("rev")):
                    lock = any(y.get("type") == "refund" and y.get("ref") == old_o.get("id") for y in orders(c)) \
                        or any(w.get("inv") == old_o.get("id") and not w.get("del")
                               and (w.get("st") != "done" or w.get("res") in ("swap", "refund")) for w in allk(c, "warr"))
                    lock = lock or free_used(c, old_o)
                    od0 = num(old_o.get("debt"))
                    if not lock and not o.get("rm") and od0 > 0 and old_o.get("cid") \
                            and (o.get("cid") or "") != old_o["cid"]:
                        oc0 = get(c, "customer", old_o["cid"])
                        if oc0 and not oc0.get("del"):
                            lock = od0 - inv_rem(allk(c, "order"), old_o["cid"], num(oc0.get("debt")), old_o.get("id")) >= 1
                if lock:
                    res.setdefault("rej", []).append(str(o["id"]))
                    res.setdefault("locked", []).append(str(o["id"]))
                    res["denied"] += 1
                    continue
                oldcost = {x.get("pid"): x.get("cost") for x in old_o.get("items") or [] if "cost" in x}
                back = not old_o.get("rm")
                for it in (old_o.get("items") or []) if back else []:
                    pr0 = get(c, "product", it["pid"]) if it.get("pid") else None
                    if pr0 and pr0.get("track"):
                        pr0["stock"] = round(num(pr0.get("stock")) + num(it.get("qty")), 3)
                        put(c, "product", pr0)
                oc = get(c, "customer", old_o.get("cid")) if old_o.get("cid") else None
                # tiền trả nợ tính cho hóa đơn cũ trước: rem = phần hóa đơn này còn nợ
                od = num(old_o.get("debt"))
                rem = 0
                if back and oc and od > 0:
                    rem = inv_rem(allk(c, "order"), old_o.get("cid"), num(oc.get("debt")), old_o.get("id"))
                same = back and not o.get("rm") and o.get("cid") == old_o.get("cid")
                if back and oc and not same and rem > 0:
                    oc["debt"] = max(0, round(num(oc.get("debt")) - rem, 2))
                    put(c, "customer", oc)
                prev = (od, rem, same, back, old_o.get("rmDebt"))
                if o.get("rm"):
                    o = dict(o, rmDebt=rem if back else num(old_o.get("rmDebt")))
                res["revised"] += 1
            elif typ == "sale" and changed:
                res["skipped"] += 1
                continue
            o2 = dict(o)
            o2["type"] = typ
            o2.setdefault("ts", now())
            items = o2.get("items") or []
            if typ == "refund":
                if u.get("role") != "owner":
                    o2.pop("over", None)
                bad = bool(o2.get("ref")) and over_left(items, rf_left(c, ref=o2["ref"]))
                if not bad and o2.get("cid") and not o2.get("over"):
                    bad = over_left(items, rf_left(c, cid=o2["cid"]))
                if bad:
                    res["denied"] += 1
                    res.setdefault("rej", []).append(str(o2["id"]))
                    res.setdefault("over", []).append(str(o2["id"]))
                    continue
            if typ == "sale" and not o2.get("rm"):
                pay0 = dict(o2.get("pay") or {})
                parts = pay0.get("parts")
                if parts is not None:
                    clean, seen, paid = [], set(), 0.0
                    for part in parts:
                        method = str(part.get("m") or "")
                        amount = round(num(part.get("amt")), 2)
                        if method not in ("cash", "bank", "card") or amount < 0:
                            res.setdefault("rej", []).append(str(o2["id"]))
                            res["denied"] += 1
                            clean = None
                            break
                        if amount:
                            clean.append({"m": method, "amt": amount})
                            paid += amount
                    if clean is None:
                        continue
                    debt0 = max(0.0, round(num(o2.get("total")) - paid, 2))
                    if paid > num(o2.get("total")) + 0.01 or abs(num(o2.get("debt"), debt0) - debt0) > 0.01:
                        res.setdefault("rej", []).append(str(o2["id"]))
                        res["denied"] += 1
                        continue
                    pay0["parts"] = clean
                    pay0["m"] = "split" if len({x["m"] for x in clean}) > 1 else (clean[0]["m"] if clean else "debt")
                    pay0["got"] = paid
                    o2["pay"] = pay0
                    o2["debt"] = debt0
            if typ in ("sale", "refund") and not o2.get("rm"):
                sg = 1 if typ == "refund" else -1
                hist = {}
                if typ == "refund" and o2.get("ref"):
                    for x in (get(c, "order", o2["ref"]) or {}).get("items") or []:
                        hist[x.get("pid") or x.get("name")] = num(x.get("cost"))
                for it in items:
                    pr = get(c, "product", it["pid"]) if it.get("pid") else None
                    if pr and pr.get("track"):
                        pr["stock"] = round(num(pr.get("stock")) + sg * num(it.get("qty")), 3)
                        put(c, "product", pr)
                    if typ == "sale" and pr:
                        it["cost"] = num(oldcost.get(it.get("pid"), pr.get("cost")))
                    elif typ == "refund":
                        k2 = it.get("pid") or it.get("name")
                        if k2 in hist:
                            it["cost"] = hist[k2]
                        elif pr:
                            it["cost"] = num(pr.get("cost"))
            if typ in SUP:
                sp = get(c, "supplier", o2.get("sup")) if o2.get("sup") else None
                m = (o2.get("pay") or {}).get("m")
                if not sp:
                    res.setdefault("rej", []).append(str(o["id"]))
                    res["denied"] += 1
                    continue
                if typ == "supret":
                    delta = num(o2.get("cash")) - num(o2.get("total"))
                    for it in items:
                        pr = get(c, "product", it["pid"]) if it.get("pid") else None
                        if pr and pr.get("track"):
                            pr["stock"] = round(num(pr.get("stock")) - num(it.get("qty")), 3)
                            put(c, "product", pr)
                else:
                    delta = -num(o2.get("amount")) if typ == "suppay" or m == "debt" else 0
                sp["debt"] = round(num(sp.get("debt")) + delta, 2)
                put(c, "supplier", sp)
            if typ == "purchase":
                sp = get(c, "supplier", o2.get("sup")) if o2.get("sup") else None
                if sp and sp.get("del"):
                    sp = None
                total = max(0, num(o2.get("total")))
                paid = max(0, min(num(o2.get("paid"), total), total))
                owe = round(total - paid, 2)
                if not items or (owe > 0 and not sp):
                    res.setdefault("rej", []).append(str(o["id"]))
                    res["denied"] += 1
                    continue
                o2["total"], o2["paid"], o2["owe"] = total, paid, owe
                for it in items:
                    pr = get(c, "product", it["pid"]) if it.get("pid") else None
                    if not pr or pr.get("del"):
                        continue
                    if pr.get("track"):
                        pr["stock"] = round(num(pr.get("stock")) + num(it.get("qty")), 3)
                    pr["cost"] = num(it.get("cost"))
                    put(c, "product", pr)
                if sp and owe > 0:
                    sp["debt"] = round(num(sp.get("debt")) + owe, 2)
                    put(c, "supplier", sp)
            cid = o2.get("cid") or ""
            cust = get(c, "customer", cid) if cid else None
            if cust and cust.get("del"):
                cust = None
            if typ == "sale" and not o2.get("rm"):
                pay = o2.get("pay") or {}
                total = num(o2.get("total"))
                got = num(pay.get("got"))
                da = o2.get("debt")
                if da is None:
                    da = max(0, total - got) if pay.get("m") == "debt" else 0
                da = max(0, num(da))
                o2["debt"] = da
                add = da
                if prev:
                    od, rem, same, back, rmd = prev
                    add = num(rmd, da) if not back else max(0, da - (od - rem)) - (rem if same else 0)
                if cust and add:
                    since = None
                    if add > 0 and not prev:   # "nợ từ" = ngày bán, không phải ngày đồng bộ
                        ts = int(min(num(o2.get("ts")) or now(), now()))
                        ds = int(num(cust.get("ds"))) if num(cust.get("debt")) > 0 else 0
                        since = min(ds, ts) if ds else ts
                    cust["debt"] = max(0, round(num(cust.get("debt")) + add, 2))
                    put(c, "customer", cust, since)
            elif typ == "refund":
                total = num(o2.get("total"))
                dr = o2.get("debtReduce")
                if dr is None:
                    dr = min(total, num(cust.get("debt")) if cust else 0)
                dr = max(0, min(num(dr), total))
                o2.pop("payMore", None)
                if cust and dr - num(cust.get("debt")) >= 1:   # nợ đã được máy khác thu
                    have = max(0, num(cust.get("debt")))
                    extra, dr = round(dr - have, 2), have
                    pay = dict(o2.get("pay") or {})
                    pay["got"] = total - dr
                    pay.setdefault("m", "cash")
                    o2["pay"], o2["payMore"] = pay, extra
                    res.setdefault("paymore", []).append({"id": str(o2["id"]), "amt": extra, "m": pay["m"]})
                o2["debtReduce"] = dr
                o2["cashBack"] = max(0, total - dr)
                if cust and dr > 0:
                    cust["debt"] = max(0, round(num(cust.get("debt")) - dr, 2))
                    put(c, "customer", cust)
            elif typ == "debtpay":
                amt = round(num(o2.get("amount") if o2.get("amount") is not None else o2.get("total")), 2)
                cur_debt = round(num(cust.get("debt")) if cust else 0, 2)
                if amt <= 0 or not cust or amt > cur_debt + 0.001:
                    res.setdefault("rej", []).append(str(o["id"]))
                    res["denied"] += 1
                    continue
                alloc = o2.get("alloc") or []
                if alloc:
                    invs = {}
                    al = allk(c, "order")
                    for sale in al:
                        if sale.get("cid") == o2.get("cid") and (sale.get("type") or "sale") == "sale" and not sale.get("rm") and num(sale.get("debt")) > 0:
                            invs[sale.get("id")] = round(inv_rem(al, o2.get("cid"), cur_debt, sale.get("id")), 2)
                    other_left = max(0, round(cur_debt - sum(invs.values()), 2))
                    alloc_sum, used = 0.0, set()
                    valid = True
                    for a in alloc:
                        inv = str(a.get("inv") or "")
                        part = round(num(a.get("amt")), 2)
                        if part <= 0 or inv in used:
                            valid = False; break
                        used.add(inv)
                        limit = other_left if not inv else invs.get(inv, -1)
                        if limit < 0 or part > limit + 0.001:
                            valid = False; break
                        alloc_sum += part
                    if not valid or abs(alloc_sum - amt) > 0.01:
                        # tiền đã thu thật: vẫn ghi, bỏ cách chia cũ để tự trừ hóa đơn cũ nhất
                        o2.pop("alloc", None)
                o2["amount"] = amt
                # Store immutable payment method and stable receipt ID; repeated upload of
                # this same ID is skipped by the primary-key lookup above.
                o2.setdefault("receiptId", str(o2["id"]))
                cust["debt"] = max(0, round(cur_debt - amt, 2))
                put(c, "customer", cust)
            stamp(o2, old_o)
            put(c, "order", o2)
            res["orders"] += 1
        # phiếu bảo hành đã "xong" TRƯỚC lần gửi này = máy khác đã xử lý kho
        done_before = set()
        for a in d.get("adjust", []):
            ref = a.get("ref") or {}
            kd = ref.get("kind")
            if kd in ("warr", "wsup") and (get(c, kd, ref.get("id")) or {}).get("st") == "done":
                done_before.add((ref["kind"], str(ref.get("id"))))
        for x in d.get("docs", []):
            k, doc = x.get("kind"), x.get("doc")
            if not isinstance(doc, dict) or not doc.get("id"):
                continue
            if k == "log":
                if isinstance(doc, dict) and doc.get("id") and not get(c, "log", doc["id"]):
                    put(c, "log", doc)
                continue
            if k not in KPERM or not can(u, KPERM[k]):
                res.setdefault("rej", []).append(k + ":" + str(doc["id"]))
                res["denied"] += 1
                continue
            old = get(c, k, doc["id"])
            if k == "ord" and (doc.get("done") or {}).get("inv") in res.get("stock_conflict", []):
                res.setdefault("rej", []).append("ord:" + str(doc["id"]))   # HĐ bị giữ thì đơn đặt chưa được đóng
                continue
            if k == "cash" and doc.get("type") != "close" and not doc.get("del"):
                latest_close = max((num(z.get("ts")) for z in allk(c, "cash")
                                    if z.get("type") == "close" and not z.get("del")), default=0)
                if latest_close and num(doc.get("ts")) <= latest_close:
                    res.setdefault("late_cash", []).append(str(doc["id"]))
                    res.setdefault("rej", []).append("cash:" + str(doc["id"]))
                    res["denied"] += 1
                    continue
            if k == "cash" and doc.get("type") == "close" and not doc.get("del"):
                period = str(doc.get("periodKey") or doc.get("from") or "")
                if not period:
                    res.setdefault("rej", []).append("cash:" + str(doc["id"]))
                    res.setdefault("close_conflict", []).append(str(doc["id"]))
                    res["denied"] += 1
                    continue
                conflict = next((z for z in allk(c, "cash") if z.get("type") == "close" and not z.get("del")
                                 and str(z.get("periodKey") or z.get("from") or "") == period and z.get("id") != doc.get("id")), None)
                if conflict:
                    res.setdefault("rej", []).append("cash:" + str(doc["id"]))
                    res.setdefault("close_conflict", []).append(str(doc["id"]))
                    res["denied"] += 1
                    continue
            if k == "cnth" and old:
                res["skipped"] += 1
                continue
            if k == "po" and old and old.get("st") in ("done", "cancel") and doc.get("st") == "open":
                res["skipped"] += 1
                continue
            if k == "ord" and ord_off(doc) and not doc.get("del"):
                linked = any(z.get("type", "sale") == "sale" and not z.get("rm") and
                             str(z.get("from") or "") == str(doc["id"]) for z in orders(c))
                if linked:
                    res.setdefault("stale", []).append(str(doc["id"]))
                    res.setdefault("rej", []).append("ord:" + str(doc["id"]))
                    res["denied"] += 1
                    continue
            if k == "ord" and old and old.get("st") in ("done", "cancel") and not doc.get("del") \
                    and (doc.get("st") != old["st"] or (doc.get("done") or {}).get("inv") != (old.get("done") or {}).get("inv")):
                res.setdefault("stale", []).append(str(doc["id"]))
                continue
            # đơn đã hủy / đã xóa: máy còn giữ bản cũ không được làm sống lại
            if k == "ord" and old and not doc.get("del") and (old.get("del") or (ord_off(old) and not (
                    ord_off(doc) and (doc.get("cancel") or {}).get("ts") == (old.get("cancel") or {}).get("ts")))):
                res.setdefault("stale", []).append(str(doc["id"]))
                continue
            if k in ("warr", "wsup") and old and not doc.get("del"):   # không cho bản cũ đè bản mới
                rank = {"recv": 0, "sent": 0, "doing": 1, "done": 2}
                if rank.get(doc.get("st"), 0) < rank.get(old.get("st"), 0) \
                        or (old.get("st") == "done" and doc.get("doneTs") != old.get("doneTs")):
                    res.setdefault("stale", []).append(str(doc["id"]))
                    continue
            if k == "product":
                if old:
                    if "img" not in doc and old.get("img"):
                        doc["img"] = old["img"]
                    if can(u, "cost"):
                        if "cost" not in doc:
                            doc["cost"] = old.get("cost", 0)
                    else:
                        doc["cost"] = old.get("cost", 0)
                    doc["stock"] = old.get("stock", 0)
                else:
                    if not can(u, "cost"):
                        doc["cost"] = 0
            if k in ("customer", "supplier"):
                doc["debt"] = old.get("debt", 0) if old else 0
            if k == "staff":
                if u.get("role") == "owner" and str(doc["id"]) == str(u["id"]) and (doc.get("role") != "owner" or doc.get("del")):
                    return 400, {"error": "Chủ không thể tự đổi vai trò hoặc xóa chính mình"}
                if not doc.get("pin"):
                    doc["pin"] = old["pin"] if old else None
                    doc["ph"] = old.get("ph") if old else None
                    plain = None
                else:
                    plain = str(doc["pin"])
                if not doc["pin"]:
                    return 400, {"error": "Cần nhập PIN cho nhân viên mới"}
                if any(s["id"] != doc["id"] and not s.get("del") and plain is not None and pin_ok(s["pin"], plain)
                       for s in allk(c, "staff")):
                    return 400, {"error": "PIN này đã có người dùng, hãy chọn PIN khác"}
                if plain is not None:
                    doc["pin"] = pin_hash(plain)
                doc.pop("ph", None)
            if k == "customer" and doc.get("del") and old and num(old.get("debt")) > 0:
                res["denied"] += 1
                res.setdefault("rej", []).append(k + ":" + str(doc["id"]))
                continue
            if k == "warr" and doc.get("st") == "done" and doc.get("res") in ("swap", "refund") and doc.get("inv") and not (old and old.get("st") == "done"):
                inv = get(c, "order", doc["inv"]) or {}
                its = inv.get("items") or []
                i = int(num(doc.get("k"), -1))
                fl = free_left(c, inv.get("cid"))
                one = [dict(its[i], qty=doc.get("qty"))] if 0 <= i < len(its) else []
                if not one or over_left(one, rf_left(c, ref=doc["inv"])) or (fl is not None and over_left(one, fl)):
                    res["denied"] += 1
                    res.setdefault("rej", []).append("warr:" + str(doc["id"]))
                    continue
            if k == "ord" and not doc.get("del"):
                doc["at"] = old.get("at") if old else now()
                if doc.get("cancel"):
                    doc["cancel"]["at"] = old["cancel"].get("at") if old and old.get("cancel") else now()
            if k == "cash" and doc.get("type") == "close":
                doc["at"] = old.get("at") if old else now()
            if k == "warr" and doc.get("st") == "done" and doc.get("res") == "refund" and not doc.get("del"):
                if old and old.get("st") == "done":
                    if "dr" in old:
                        doc["dr"] = old["dr"]
                else:   # hoàn tiền bảo hành: trừ nợ trước, còn dư mới đưa tiền
                    o0 = get(c, "order", doc.get("inv")) or {}
                    cu = get(c, "customer", o0.get("cid")) if o0.get("cid") else None
                    amt = max(0, num(doc.get("amt")))
                    cur = max(0, num(cu.get("debt"))) if cu and not cu.get("del") else 0
                    want = max(0, min(num(doc.get("dr"), amt), amt))
                    dr = min(want, cur)
                    if doc.get("dr") is not None and want - dr >= 1:   # nợ vừa được máy khác thu
                        res.setdefault("paymore", []).append({"id": str(doc["id"]), "amt": round(want - dr, 2), "m": doc.get("m") or "cash"})
                    doc["dr"] = dr
                    if dr > 0:
                        cu["debt"] = round(num(cu.get("debt")) - dr, 2)
                        put(c, "customer", cu)
                        put(c, "order", {"id": "CN-" + str(doc["id"]), "type": "warrdebt", "cid": o0["cid"], "ref": o0.get("id"),
                                         "debtReduce": dr, "total": dr, "ts": num(doc.get("doneTs")) or now(),
                                         "sid": u.get("id"), "sname": u.get("name"), "at": now()})
            put(c, k, doc)
        res.setdefault("adjust_ok", [])
        res.setdefault("adjust_dup", [])
        for a in d.get("adjust", []):
            if a.get("aid") and get(c, "adjid", a["aid"]):
                res["adjust_dup"].append(str(a["aid"]))
                continue
            ref = a.get("ref") or {}
            rk = (ref.get("kind"), str(ref.get("id")))
            if rk in done_before or str(ref.get("id")) in res.get("stale", []):
                if a.get("aid"):
                    res["adjust_dup"].append(str(a["aid"]))
                continue   # máy khác đã xử lý phiếu này
            if ref and "%s:%s" % rk in res.get("rej", []):   # phiếu bị từ chối thì chưa đụng kho
                res.setdefault("adjust_rej", []).append(str(a.get("aid")))
                res["rej"].append("adjust:" + str(a.get("aid")))
                continue
            if can(u, "stock") or can(u, "warr"):
                pr = get(c, "product", a["pid"])
                if pr:
                    pr["stock"] = round(num(pr.get("stock")) + num(a.get("delta")), 3)
                    put(c, "product", pr)
                    if a.get("aid"):
                        put(c, "adjid", {"id": a["aid"]})
                        res["adjust_ok"].append(str(a["aid"]))
                else:
                    bad_aid = str(a.get("aid") or a.get("pid") or "?")
                    res.setdefault("adjust_rej", []).append(bad_aid)
                    res.setdefault("rej", []).append("adjust:" + bad_aid)
                    res["denied"] += 1
            else:
                bad_aid = str(a.get("aid") or a.get("pid") or "?")
                res.setdefault("adjust_rej", []).append(bad_aid)
                res.setdefault("rej", []).append("adjust:" + bad_aid)
                res["denied"] += 1
        # chỉ sửa đúng trường được gửi, không đè cả sản phẩm bằng bản cũ trên máy
        for a in d.get("patch", []):
            pr = get(c, "product", a.get("pid"))
            if not can(u, "prod") or not pr or pr.get("del"):
                res.setdefault("rej", []).append(str(a.get("pid")))
                res["denied"] += 1
                continue
            for f in ("barcode", "cat"):
                if f in a:
                    pr[f] = str(a[f])
            put(c, "product", pr)
            res.setdefault("patched", []).append(pr["id"])
        for a in d.get("setPrice", []):
            pr = get(c, "product", a.get("pid"))
            if not can(u, "price") or not pr or num(a.get("price"), -1) < 0:
                res.setdefault("rej", []).append(str(a.get("pid")))
                res["denied"] += 1
                continue
            pr["price"] = num(a.get("price"))
            put(c, "product", pr)
        c.commit()
        return 200, res

    if op == "q" and d.get("t") == "rfleft":
        if not can(u, "refund"):
            return 403, {"error": "Không có quyền hoàn hàng"}
        return 200, {"left": rf_left(c, cid=d.get("cid") or "-")}

    if op == "print":
        if not can(u, "sell"):
            return 403, {"error": "Không có quyền in"}
        try:
            ip = str(d.get("ip", ""))
            if not ipaddress.ip_address(ip).is_private:
                raise ValueError
        except ValueError:
            return 400, {"error": "IP máy in không hợp lệ (phải là IP trong mạng nội bộ)"}
        return 200, {"ok": True}   # việc gửi thật làm ở handle()

    if op == "q":
        t = d.get("t")
        if t == "order":
            if not (can(u, "inv") or can(u, "refund") or can(u, "warr")):
                return 403, {"error": "Bạn không có quyền xem hóa đơn"}
            o = get(c, "order", d.get("no", ""))
            if not o or o.get("rm"):
                return 404, {"error": "Không tìm thấy hóa đơn"}
            done = {}
            for r in orders(c):
                if r.get("type") == "refund" and r.get("ref") == o["id"]:
                    for it in r.get("items") or []:
                        k = it.get("pid") or it.get("name")
                        done[k] = done.get(k, 0) + num(it.get("qty"))
            return 200, {"order": vis(u, o), "done": done, "left": free_left(c, o.get("cid"))}

        if t == "freeused":
            if not can(u, "invedit"):
                return 403, {"error": "Bạn không có quyền sửa hóa đơn"}
            o = get(c, "order", d.get("no", ""))
            return 200, {"used": bool(o) and free_used(c, o)}

        if t == "history":
            if not can(u, "cust"):
                return 403, {"error": "Bạn không có quyền xem khách hàng"}
            cid = d.get("cid")
            os_ = [o for o in orders(c)
                   if o.get("cid") == cid and (o.get("type") or "sale") in ("sale", "refund")]
            os_.sort(key=lambda o: -num(o.get("ts")))
            return 200, {"orders": [vis(u, x) for x in os_[:50]]}

        if t == "invoices":
            if not (can(u, "inv") or (d.get("onlySale") and (can(u, "refund") or (can(u, "warr") and str(d.get("q") or "").strip())))):
                return 403, {"error": "Bạn không có quyền xem hóa đơn"}
            all_o = [o for o in allk(c, "order") if (o.get("type") or "sale") not in SKIP
                     and bool(o.get("rm")) == bool(d.get("del"))]
            if d.get("from") is not None:
                f0 = int(d.get("from"))
                all_o = [o for o in all_o if num(o.get("ts")) >= f0]
            if d.get("to") is not None:
                t0 = int(d.get("to"))
                all_o = [o for o in all_o if num(o.get("ts")) < t0]
            if d.get("onlySale"):
                all_o = [o for o in all_o if (o.get("type") or "sale") == "sale"]
            qs = (d.get("q") or "").strip().lower()
            if qs:
                all_o = [o for o in all_o
                         if qs in str(o.get("id", "")).lower()
                         or qs in str(o.get("ref", "")).lower()
                         or qs in str(o.get("cname", "")).lower()
                         or qs in str(o.get("cphone", "")).lower()
                         or qs in str(o.get("sname", "")).lower()]
            all_o.sort(key=lambda o: -num(o.get("ts")))
            size = max(1, min(100, int(d.get("size") or 20)))
            total = len(all_o)
            pages = max(1, (total + size - 1) // size)
            page = max(1, min(pages, int(d.get("page") or 1)))
            s0 = (page - 1) * size
            return 200, {"items": [vis(u, x) for x in all_o[s0:s0 + size]], "total": total,
                         "page": page, "pages": pages, "size": size}

        if t == "custorders":
            if not (can(u, "debt") or can(u, "cust")):
                return 403, {"error": "Bạn không có quyền xem công nợ"}
            return 200, {"orders": [vis(u, o) for o in orders(c)
                                    if d.get("cid") and o.get("cid") == d.get("cid")]}

        if t == "ledger":
            if not can(u, "cash") and u.get("role") != "owner":
                return 403, {"error": "Bạn không có quyền Thu chi"}
            return 200, {"orders": [vis(u, {k: v for k, v in o.items() if k not in ("hist", "rev")})
                                    for o in allk(c, "order")
                                if (not o.get("rm") or (o.get("from") and num(o.get("deposit")) > 0)
                                    or o.get("cbk") or num(o["rm"].get("back")) > 0)
                                and (num(o.get("ts")) >= num(d.get("from"))
                                or any(num(x.get("ts")) >= num(d.get("from")) for x in (o.get("tm") or []) + (o.get("cbk") or []))
                                or num((o.get("rm") or {}).get("ts")) >= num(d.get("from")))]}

        if t == "purchases":
            if not can(u, "buy"):
                return 403, {"error": "Bạn không có quyền xem phiếu nhập"}
            rows = [o for o in allk(c, "order") if o.get("type") == "purchase"]
            if d.get("from") is not None:
                f0 = int(d.get("from"))
                rows = [o for o in rows if num(o.get("ts")) >= f0]
            if d.get("to") is not None:
                t0 = int(d.get("to"))
                rows = [o for o in rows if num(o.get("ts")) < t0]
            qs = (d.get("q") or "").strip().lower()
            if qs:
                rows = [o for o in rows
                        if qs in str(o.get("id", "")).lower()
                        or qs in str(o.get("supn", "")).lower()
                        or qs in str(o.get("sname", "")).lower()]
            rows.sort(key=lambda o: -num(o.get("ts")))
            size = max(1, min(100, int(d.get("size") or 20)))
            total = len(rows)
            pages = max(1, (total + size - 1) // size)
            page = max(1, min(pages, int(d.get("page") or 1)))
            s0 = (page - 1) * size
            return 200, {"items": [vis(u, x) for x in rows[s0:s0 + size]], "total": total,
                         "page": page, "pages": pages, "size": size}

        if t == "debtlist":
            if not can(u, "debt"):
                return 403, {"error": "Bạn không có quyền xem công nợ"}
            cs = [x for x in allk(c, "customer") if not x.get("del") and num(x.get("debt")) > 0]
            cs.sort(key=lambda x: -num(x.get("debt")))
            total = round(sum(num(x.get("debt")) for x in cs), 2)
            return 200, {"customers": cs, "total": total}

        if t == "debthistory":
            if not can(u, "debt"):
                return 403, {"error": "Bạn không có quyền xem công nợ"}
            cid = d.get("cid")
            cust = get(c, "customer", cid) if cid else None
            debt = num(cust.get("debt")) if cust else 0
            rows = []
            for o in allk(c, "order"):
                if o.get("cid") != cid:
                    continue
                typ = o.get("type") or "sale"
                rm = o.get("rm")
                # HĐ đã xóa: hiện cả dòng ghi nợ và dòng trừ lại phần còn nợ lúc xóa
                if rm and (typ != "sale" or "rmDebt" not in o):
                    continue
                gone = num(o.get("rmDebt")) if rm else 0
                if gone > 0:
                    rows.append({"ts": num(rm.get("ts")), "sid": rm.get("uid"), "sname": rm.get("by"),
                                 "type": "void", "delta": -gone, "amount": gone, "paym": "", "id": o.get("id")})
                if typ == "sale":
                    dd = num(o.get("debt"))
                    if dd == 0:
                        pay = o.get("pay") or {}
                        if pay.get("m") == "debt":
                            dd = max(0, num(o.get("total")) - num(pay.get("got")))
                    if dd > 0:
                        rows.append({"ts": num(o.get("ts")), "sid": o.get("sid"), "sname": o.get("sname"),
                                     "type": "sale", "delta": dd, "amount": dd,
                                     "paym": (o.get("pay") or {}).get("m") or "debt", "id": o.get("id")})
                elif typ == "refund":
                    dr = num(o.get("debtReduce"))
                    if dr > 0:
                        rows.append({"ts": num(o.get("ts")), "sid": o.get("sid"), "sname": o.get("sname"),
                                     "type": "refund", "delta": -dr, "amount": dr,
                                     "paym": (o.get("pay") or {}).get("m") or "", "id": o.get("id")})
                elif typ == "warrdebt":
                    dr = num(o.get("debtReduce"))
                    rows.append({"ts": num(o.get("ts")), "sid": o.get("sid"), "sname": o.get("sname"), "type": "refund",
                                 "delta": -dr, "amount": dr, "paym": "", "id": "BH " + str(o.get("ref"))})
                elif typ == "debtpay":
                    amt = num(o.get("amount") if o.get("amount") is not None else o.get("total"))
                    if amt > 0:
                        rows.append({"ts": num(o.get("ts")), "sid": o.get("sid"), "sname": o.get("sname"),
                                     "type": "debtpay", "delta": -amt, "amount": amt,
                                     "paym": (o.get("pay") or {}).get("m") or "cash", "id": o.get("id")})
            rows.sort(key=lambda r: -r["ts"])
            rem = debt
            for r in rows:
                r["after"] = round(rem, 2)
                rem = round(rem - r["delta"], 2)
            return 200, {"debt": debt, "rows": rows}

        if t == "minDate":
            if not (can(u, "inv") or can(u, "refund") or can(u, "report")):
                return 403, {"error": "Bạn không có quyền xem hóa đơn"}
            ts = None
            for o in orders(c):
                if (o.get("type") or "sale") in ("sale", "refund"):
                    x = num(o.get("ts"))
                    if x > 0 and (ts is None or x < ts):
                        ts = x
            return 200, {"min": ts}

        if t == "report":
            if not can(u, "report"):
                return 403, {"error": "Bạn không có quyền xem báo cáo"}
            show_cost = can(u, "cost")
            f, to = int(d["from"]), int(d["to"])
            grp = d.get("grp")
            sel, prods, ids = sales(c, grp)
            rby = {}
            for o in orders(c) + [x[0] for x in sel if x[0].get("wref")]:
                if o.get("type") == "refund" and o.get("ref"):
                    m = rby.setdefault(o["ref"], {})
                    for it in o.get("items") or []:
                        k = it.get("pid") or it.get("name")
                        m[k] = m.get(k, 0) + num(it.get("qty"))
            rev = profit = n = 0
            items, iprofit, staff, days = {}, {}, {}, {}
            for o, sg, its in sel:
                ts = num(o.get("ts"))
                if not (f <= ts < to):
                    continue
                typ = o.get("type") or "sale"
                amount = sg * (sum(line_amt(i) for i in its) if grp else num(o.get("total")))
                rev += amount
                profit += sg * (sum(line_amt(i) - num(i.get("cost")) * num(i.get("qty")) for i in its)
                                + (0 if grp else profit_adj(c, o)))
                if typ == "sale" and not _fully_refunded(o, rby):
                    n += 1
                for i in its:
                    nm = i.get("name") or ""
                    e = items.setdefault(nm, [0, 0])
                    e[0] += sg * num(i.get("qty"))
                    e[1] += sg * line_amt(i)
                    ep = iprofit.setdefault(nm, [0, 0])
                    ep[0] += sg * (line_amt(i) - num(i.get("cost")) * num(i.get("qty")))
                    ep[1] += sg * num(i.get("qty"))
                sn = o.get("sname") or "?"
                e = staff.setdefault(sn, [0, 0])
                if typ == "sale" and not _fully_refunded(o, rby):
                    e[0] += 1
                e[1] += amount
                dk = time.strftime("%Y-%m-%d", vn_time(ts / 1000))
                days[dk] = days.get(dk, 0) + amount
            top = sorted(([k, v[0], v[1]] for k, v in items.items()), key=lambda x: (-x[1], -x[2]))[:20]
            top_profit = sorted(([k, v[0], v[1]] for k, v in iprofit.items()), key=lambda x: -x[1])[:20] if show_cost else []
            low = [p["name"] + " (" + str(p.get("stock", 0)) + ")" for p in allk(c, "product")
                   if p.get("track") and not p.get("del") and num(p.get("stock")) <= num(p.get("min")) and (ids is None or p.get("cat") in ids)]
            out = {"rev": rev, "n": n, "top": top,
                   "staff": [[k, v[0], v[1]] for k, v in staff.items()],
                   "days": sorted(days.items()), "low": low}
            if show_cost:
                out["profit"] = profit
                out["topProfit"] = top_profit
            else:
                out["profit"] = None
                out["topProfit"] = []
            return 200, out

        if t in ("series", "season"):
            if not can(u, "report"):
                return 403, {"error": "Bạn không có quyền xem báo cáo"}
            show_cost = can(u, "cost")
            grp = d.get("grp")
            sel, prods, _ = sales(c, grp)
            unit_of = lambda i: (prods.get(i.get("pid")) or {}).get("unit") or "chưa ghi đơn vị"
            gain = lambda i: line_amt(i) - num(i.get("cost")) * num(i.get("qty")) if show_cost else 0

        if t == "series":
            f, to, by = int(d["from"]), int(d["to"]), d.get("by")
            ys, ms, unit = d.get("ys"), d.get("ms"), d.get("u")
            res, units = {}, set()
            for o, sg, its in sel:
                ts = num(o.get("ts"))
                if not (f <= ts < to):
                    continue
                lt = vn_time(ts / 1000)
                ym = time.strftime("%Y-%m", lt)
                key = str(lt.tm_hour) if by == "h" else ym if by == "m" else time.strftime("%Y-%m-%d", lt)
                v = res.setdefault(key, [0, 0, 0])
                v[0] += sg * (sum(line_amt(i) for i in its) if grp else num(o.get("total")))
                if show_cost:
                    v[1] += sg * (sum(gain(i) for i in its) + (0 if grp else profit_adj(c, o)))
                if (not ys or lt.tm_year in ys) and (not ms or ym in ms):
                    for i in its:
                        units.add(unit_of(i))
                        if unit_of(i) == unit:
                            v[2] += sg * num(i.get("qty"))
            return 200, {"b": {k: [round(x, 3) for x in v] for k, v in res.items()}, "units": sorted(units)}

        if t == "season":
            year, res = int(d["year"]), {}
            for o, sg, its in sel:
                lt = vn_time(num(o.get("ts")) / 1000)
                if lt.tm_year != year:
                    continue
                for i in its:
                    x = res.setdefault(i.get("pid") or i.get("name"), {
                        "name": i.get("name") or "", "unit": unit_of(i), "m": [[0, 0, 0] for _ in range(12)]})
                    v = x["m"][lt.tm_mon - 1]
                    v[0] += sg * line_amt(i)
                    v[1] += sg * gain(i)
                    v[2] = round(v[2] + sg * num(i.get("qty")), 3)
            return 200, {"rows": list(res.values())}

        if t == "backup":
            if u.get("role") != "owner":
                return 403, {"error": "Chỉ chủ xem được"}
            return 200, {} if BK["usb"] is None else dict(BK)
    return 404, {"error": "Không hỗ trợ"}

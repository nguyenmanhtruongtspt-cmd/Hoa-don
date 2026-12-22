# API cho app bán hàng (pos.html) - dùng SQLite có sẵn của Python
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
SKIP = ("debtpay", "purchase") + SUP

def orders(c):
    return [o for o in allk(c, "order") if not o.get("rm")]

def h(p):
    x = 5381
    for ch in str(p):
        x = ((x * 33) ^ ord(ch)) & 0xffffffff
    return str(x)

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
    return c

def get(c, k, i):
    r = c.execute("select data from docs where kind=? and id=?", (k, str(i))).fetchone()
    return json.loads(r[0]) if r else None

def put(c, k, d):
    c.execute("insert or replace into docs values(?,?,?,?)", (k, str(d["id"]), json.dumps(d, ensure_ascii=False), now()))

def allk(c, k, since=0):
    return [json.loads(r[0]) for r in c.execute("select data from docs where kind=? and upd>?", (k, since))]

def can(u, p):
    if u.get("role") == "owner":
        return True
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
        since = int(d.get("since", 0) or 0)
        out = {}
        out["product"] = [ (p if can(u, "cost") else strip_cost_product(p)) for p in allk(c, "product", since) ]
        out["category"] = allk(c, "category", since)
        out["customer"] = allk(c, "customer", since)
        out["staff"] = [pub(s) for s in allk(c, "staff", since)]
        out["supplier"] = allk(c, "supplier", since)
        out["log"] = allk(c, "log", since) if can(u, "log") else []
        out["po"] = allk(c, "po", since) if can(u, "buy") else []
        out["cnth"] = [cnth_view(u, k) for k in allk(c, "cnth", since)] if (can(u, "count") or can(u, "stock")) else []
        for k in ("cash", "warr", "wsup"):
            out[k] = allk(c, k, since) if can(u, KPERM[k]) else []
        out["ord"] = allk(c, "ord", since) if can(u, "sell") else []
        return 200, {"now": now(), "docs": out}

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
        for o in d.get("orders", []):
            if not isinstance(o, dict) or not o.get("id"):
                continue
            typ = o.get("type") or "sale"
            need = "refund" if typ == "refund" else ("debt" if typ == "debtpay" else ("buy" if typ in ("purchase", "suppay", "supret") else ("warr" if typ == "supwarr" else "sell")))
            if not can(u, need):
                res["denied"] += 1
                continue
            old_o = get(c, "order", o["id"])
            if o.get("purge"):
                if u.get("role") == "owner" and old_o and old_o.get("rm"):
                    c.execute("delete from docs where kind='order' and id=?", (str(o["id"]),))
                else:
                    res["denied"] += 1
                continue
            changed = bool(o.get("rev") or o.get("mt"))
            oldcost = {}
            if old_o:
                if typ != "sale" or not changed or (old_o.get("type") or "sale") != "sale" \
                        or (o.get("mt") and num(o.get("mt")) <= num(old_o.get("mt"))):
                    res["skipped"] += 1
                    continue
                delres = bool(o.get("rm")) != bool(old_o.get("rm"))
                if not (u.get("role") == "owner" if delres else can(u, "invedit")):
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
                if back and oc and num(old_o.get("debt")) > 0:
                    oc["debt"] = max(0, round(num(oc.get("debt")) - num(old_o.get("debt")), 2))
                    put(c, "customer", oc)
                res["revised"] += 1
            elif typ == "sale" and changed:
                res["skipped"] += 1
                continue
            o2 = dict(o)
            o2["type"] = typ
            o2.setdefault("ts", now())
            items = o2.get("items") or []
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
                if cust and da > 0:
                    cust["debt"] = round(num(cust.get("debt")) + da, 2)
                    put(c, "customer", cust)
            elif typ == "refund":
                total = num(o2.get("total"))
                dr = o2.get("debtReduce")
                if dr is None:
                    dr = min(total, num(cust.get("debt")) if cust else 0)
                dr = max(0, min(num(dr), total))
                o2["debtReduce"] = dr
                o2["cashBack"] = max(0, total - dr)
                if cust and dr > 0:
                    cust["debt"] = max(0, round(num(cust.get("debt")) - dr, 2))
                    put(c, "customer", cust)
            elif typ == "debtpay":
                amt = num(o2.get("amount") if o2.get("amount") is not None else o2.get("total"))
                if amt <= 0 or not cust:
                    res["denied"] += 1
                    continue
                o2["amount"] = amt
                cust["debt"] = max(0, round(num(cust.get("debt")) - amt, 2))
                put(c, "customer", cust)
            put(c, "order", o2)
            res["orders"] += 1
        for x in d.get("docs", []):
            k, doc = x.get("kind"), x.get("doc")
            if not isinstance(doc, dict) or not doc.get("id"):
                continue
            if k == "log":
                if isinstance(doc, dict) and doc.get("id") and not get(c, "log", doc["id"]):
                    put(c, "log", doc)
                continue
            if k not in KPERM or not can(u, KPERM[k]):
                res["denied"] += 1
                continue
            old = get(c, k, doc["id"])
            if k == "cnth" and old:
                res["skipped"] += 1
                continue
            if k == "po" and old and old.get("st") in ("done", "cancel") and doc.get("st") == "open":
                res["skipped"] += 1
                continue
            if k == "product":
                if old:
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
                if not doc.get("pin"):
                    doc["pin"] = old["pin"] if old else None
                if not doc["pin"]:
                    return 400, {"error": "Cần nhập PIN cho nhân viên mới"}
                if any(s["id"] != doc["id"] and not s.get("del") and str(s["pin"]) == str(doc["pin"])
                       for s in allk(c, "staff")):
                    return 400, {"error": "PIN này đã có người dùng, hãy chọn PIN khác"}
            put(c, k, doc)
        for a in d.get("adjust", []):
            if can(u, "stock") or can(u, "warr"):
                pr = get(c, "product", a["pid"])
                if pr:
                    pr["stock"] = round(num(pr.get("stock")) + num(a.get("delta")), 3)
                    put(c, "product", pr)
        for a in d.get("setPrice", []):
            pr = get(c, "product", a.get("pid"))
            if not can(u, "price") or not pr or num(a.get("price"), -1) < 0:
                res["denied"] += 1
                continue
            pr["price"] = num(a.get("price"))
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
            if not (can(u, "inv") or can(u, "refund")):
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
            return 200, {"order": vis(u, o), "done": done}

        if t == "history":
            if not can(u, "cust"):
                return 403, {"error": "Bạn không có quyền xem khách hàng"}
            cid = d.get("cid")
            os_ = [o for o in orders(c)
                   if o.get("cid") == cid and (o.get("type") or "sale") in ("sale", "refund")]
            os_.sort(key=lambda o: -num(o.get("ts")))
            return 200, {"orders": [vis(u, x) for x in os_[:50]]}

        if t == "invoices":
            if not (can(u, "inv") or (d.get("onlySale") and can(u, "refund"))):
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
                                    for o in orders(c)]}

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
            for o in orders(c):
                if o.get("cid") != cid:
                    continue
                typ = o.get("type") or "sale"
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
            for o in orders(c):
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
                                - (0 if grp else num(o.get("disc"))))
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
                dk = time.strftime("%Y-%m-%d", time.localtime(ts / 1000))
                days[dk] = days.get(dk, 0) + amount
            top = sorted(([k, v[0], v[1]] for k, v in items.items()), key=lambda x: (-x[1], -x[2]))[:20]
            top_profit = sorted(([k, v[0], v[1]] for k, v in iprofit.items()), key=lambda x: -x[1])[:20] if show_cost else []
            low = [p["name"] + " (" + str(p.get("stock", 0)) + ")" for p in allk(c, "product")
                   if p.get("track") and not p.get("del") and p.get("stock", 0) <= p.get("min", 0) and (ids is None or p.get("cat") in ids)]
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
                lt = time.localtime(ts / 1000)
                ym = time.strftime("%Y-%m", lt)
                key = str(lt.tm_hour) if by == "h" else ym if by == "m" else time.strftime("%Y-%m-%d", lt)
                v = res.setdefault(key, [0, 0, 0])
                v[0] += sg * (sum(line_amt(i) for i in its) if grp else num(o.get("total")))
                if show_cost:
                    v[1] += sg * (sum(gain(i) for i in its) - (0 if grp else num(o.get("disc"))))
                if (not ys or lt.tm_year in ys) and (not ms or ym in ms):
                    for i in its:
                        units.add(unit_of(i))
                        if unit_of(i) == unit:
                            v[2] += sg * num(i.get("qty"))
            return 200, {"b": {k: [round(x, 3) for x in v] for k, v in res.items()}, "units": sorted(units)}

        if t == "season":
            year, res = int(d["year"]), {}
            for o, sg, its in sel:
                lt = time.localtime(num(o.get("ts")) / 1000)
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

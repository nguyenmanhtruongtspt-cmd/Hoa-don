# API cho app bán hàng (pos.html) - dùng SQLite có sẵn của Python
import hashlib
import base64, ipaddress, json, os, re, socket, sqlite3, subprocess, threading, time

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "pos.db")
os.makedirs(os.path.dirname(DB), exist_ok=True)
import pos_ab
AB = pos_ab.ABManager(os.path.dirname(DB))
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

def open_db(path):
    c = sqlite3.connect(path, timeout=10)
    try:
        c.execute("create table if not exists docs(kind text,id text,data text,upd integer,primary key(kind,id))")
        c.execute("create index if not exists ix on docs(kind,upd)")
        c.execute("create index if not exists ix_upd on docs(upd)")
        # id: nhận diện bộ dữ liệu; rev: tăng sau mỗi lần ghi, không phụ thuộc đồng hồ box
        c.execute("create table if not exists sync_meta(k text primary key,v)")
        c.execute("insert or ignore into sync_meta values('id',?)", (os.urandom(8).hex(),))
        c.execute("insert or ignore into sync_meta values('rev',0)")
        for ev in ("insert", "update", "delete"):
            c.execute("create trigger if not exists tr_%s after %s on docs begin "
                      "update sync_meta set v=v+1 where k='rev'; end" % (ev, ev))
        c.commit()
    except sqlite3.Error:
        c.close()
        raise
    return c

def db():
    global ACTIVE
    if AB.state.get("active") == "B":
        pb = AB.db_b_path()
        if not pb or not os.path.exists(pb):
            raise sqlite3.OperationalError("Đang dùng nguồn B trên USB: hãy cắm lại USB, không ghi tạm vào nguồn A")
        ACTIVE = pb
        return open_db(pb)
    if ACTIVE != DB and not os.path.exists(ACTIVE):
        ACTIVE = DB
    try:
        return open_db(ACTIVE)
    except sqlite3.Error:
        if ACTIVE == DB:
            raise
        ACTIVE = DB
        return open_db(DB)

# ---------- đồng bộ pos.db giữa USB (chính) và box (dự phòng) ----------
ACTIVE = DB            # file đang dùng để đọc ghi
SYNC = os.path.join(os.path.dirname(DB), "pos_sync.json")   # rev lúc hai bản giống nhau lần cuối

def info(path):
    """(id, rev, có dữ liệu) của một file; None nếu không có hoặc hỏng."""
    if not os.path.exists(path):
        return None
    try:
        c = open_db(path)
        try:
            if c.execute("pragma quick_check").fetchone()[0] != "ok":
                return None
            m = dict(c.execute("select k,v from sync_meta"))
            has = c.execute("select 1 from docs where kind<>'staff' limit 1").fetchone() is not None
            return m["id"], int(m["rev"]), has
        finally:
            c.close()
    except sqlite3.Error:
        return None

def copy_db(a, b):
    """Chép a sang b: chép ra file tạm, kiểm tra đọc được rồi mới thay b."""
    tmp = b + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    src, out = sqlite3.connect(a, timeout=10), sqlite3.connect(tmp)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    if info(tmp) is None:
        os.remove(tmp)
        raise OSError("bản chép bị lỗi")
    os.replace(tmp, b)

def base_rev(i):
    try:
        with open(SYNC) as f:
            return json.load(f).get(i)
    except (OSError, ValueError, AttributeError):
        return None

def mark(i, rev):
    with open(SYNC + ".tmp", "w") as f:
        json.dump({i: rev}, f)
    os.replace(SYNC + ".tmp", SYNC)

def attach(path):
    """Vừa cắm USB: quyết định chép chiều nào, luôn cất bản bị đè."""
    box, usb = info(DB), info(path)
    keep = os.path.join(os.path.dirname(path), "pos_truoc_khi_chep.db")
    if usb is None and os.path.exists(path):      # file trên USB hỏng: cất riêng, không xóa
        bad = path + time.strftime(".hong_%Y%m%d_%H%M%S")
        os.replace(path, bad)
        if os.path.exists(path + "-journal"):
            os.replace(path + "-journal", bad + "-journal")
        print("pos.db trên USB bị hỏng, đã cất thành", bad)
    if box is None and os.path.exists(DB):
        os.replace(DB, DB + time.strftime(".hong_%Y%m%d_%H%M%S"))
        if os.path.exists(DB + "-journal"):
            os.remove(DB + "-journal")
    if usb is None:
        if box is None:
            open_db(DB).close()
        pull = False
    elif box is None:
        pull = True
    elif box[0] != usb[0]:                        # hai bộ dữ liệu khác nhau: ưu tiên bên có dữ liệu, rồi USB
        pull = usb[2] or not box[2]
    else:
        base = base_rev(box[0])
        if base is None:
            pull = usb[1] > box[1]
        else:                                     # chỉ lấy từ USB khi riêng USB có thay đổi mới
            pull = usb[1] > base and box[1] == base
    if pull:
        if box is not None and box[:2] != usb[:2]:
            copy_db(DB, os.path.join(os.path.dirname(DB), "pos_box_cu.db"))
        copy_db(path, DB)
        print("Đã lấy dữ liệu bán hàng từ USB về box")
    elif usb is None or usb[:2] != info(DB)[:2] or base_rev(usb[0]) != usb[1]:
        if usb is not None:
            copy_db(path, keep)
        copy_db(DB, path)
        print("Đã chép dữ liệu bán hàng từ box sang USB")
    i = info(DB)
    mark(i[0], i[1])

def sync_tick(usb):
    global ACTIVE
    AB.set_usb(usb)
    if AB.state.get("active") == "B":
        pb = AB.db_b_path()
        ACTIVE = pb if pb and os.path.exists(pb) else DB
        return
    path = os.path.join(usb, "pos.db") if usb else None
    with LK:
        if not path:
            ACTIVE = DB
            return
        try:
            if ACTIVE != path or not os.path.exists(path):
                ACTIVE = DB
                attach(path)
                ACTIVE = path
            else:                                 # đang dùng USB: có thay đổi thì chép ngay về box
                u = info(path)
                if u is None:
                    ACTIVE = DB
                elif base_rev(u[0]) != u[1]:
                    copy_db(path, DB)
                    mark(u[0], u[1])
        except (OSError, sqlite3.Error) as e:
            print("Đồng bộ pos.db lỗi, tạm dùng bản trên box:", e)
            ACTIVE = DB
        AB.tick()   # tạo B tự động sau 01:00, tối đa 1 lần/ngày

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

def free_miss(c, cid, skip):
    # (phiếu hoàn, món) -> số lượng trả mà không còn lượt mua nào tương ứng, khi bỏ hóa đơn skip
    al = orders(c)
    rfs = [y for y in al if y.get("type") == "refund" and y.get("cid") == cid]
    sl = {x["id"]: x for x in al if x.get("cid") == cid and (x.get("type") or "sale") == "sale"}
    ws = [w for w in allk(c, "warr") if not w.get("del") and w.get("st") == "done"
          and w.get("res") in ("swap", "refund") and w.get("inv") in sl]
    ev, bal, miss = [], {}, {}
    def add(ts, out, it, q, rid=None):
        ev.append((num(ts), out, str(it.get("pid") or it.get("name")), num(q), str(rid or "")))
    for x in sl.values():
        if x["id"] != skip:
            for it in x.get("items") or []:
                add(x.get("ts"), 0, it, it.get("qty"))
    for y in rfs:
        if not (skip and y.get("ref") == skip):
            for it in y.get("items") or []:
                add(y.get("ts"), 1, it, it.get("qty"), None if y.get("ref") else y["id"])
    for w in ws:
        its = sl[w["inv"]].get("items") or []
        k = int(num(w.get("k"), -1))
        if w["inv"] != skip and 0 <= k < len(its):
            add(w.get("doneTs"), 1, its[k], w.get("qty"))
    for ts, out, k, q, rid in sorted(ev):
        if out:
            n = max(0, min(bal.get(k, 0), q))
            bal[k] = bal.get(k, 0) - n
            miss[(rid, k)] = miss.get((rid, k), 0) + q - n
        else:
            bal[k] = bal.get(k, 0) + q
    return miss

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
    a, b = free_miss(c, cid, None), free_miss(c, cid, o.get("id"))
    return sum(b.values()) > sum(a.values()) + 0.001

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
    sync_tick(usb)
    if AB.state.get("active") == "B":
        BK["usb"] = bool(usb)
        return
    if not usb:
        BK["usb"] = False
        return
    try:
        folder = os.path.join(usb, "pos_backup")
        os.makedirs(folder, exist_ok=True)
        dst = os.path.join(folder, time.strftime("pos_%Y%m%d.db"))
        if os.path.exists(ACTIVE) and (not os.path.exists(dst) or time.time() - os.path.getmtime(dst) >= BK_EVERY):
            tmp = dst + ".tmp"
            src, out = sqlite3.connect(ACTIVE, timeout=10), sqlite3.connect(tmp)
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
        try:
            db = sqlite3.connect(ACTIVE, timeout=10)
            try:
                undo_new(db)
            finally:
                db.close()
        except (sqlite3.Error, ValueError):
            pass
    except (OSError, sqlite3.Error) as e:
        print("Sao lưu pos.db lỗi:", e)
        BK["usb"] = False

# ---------- sao lưu lên Google Drive (rclone) ----------
CLOUD_KEEP, CLOUD_EVERY = 7, 3600
CLOUD_STATE = os.path.join(os.path.dirname(DB), "cloud.json")
CLOUD_TMP = os.path.join(os.path.dirname(DB), "cloud_tmp")

def cloud_state():
    try:
        with open(CLOUD_STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}

def rclone(*args):
    r = subprocess.run(("rclone",) + args, capture_output=True, text=True, timeout=600)
    if r.returncode:
        raise OSError((r.stderr or "rclone lỗi").strip()[-300:])
    return r.stdout

def cloud_put(remote, folder, prefix, ext, path, count, latest=None):
    """Tải 1 bản của hôm nay rồi mới xóa bản cũ, chỉ giữ CLOUD_KEEP ngày."""
    st = cloud_state()
    day = vn_time(time.time())
    if day.tm_year < 2026:
        raise OSError("đồng hồ box sai, chưa tải lên")
    # dữ liệu tụt quá nửa so với lần trước: nghi mất dữ liệu, không đè và không xóa bản cũ
    if count < st.get(prefix, 0) / 2:
        raise OSError("%s: dữ liệu ít đi bất thường (%d, lần trước %d), giữ nguyên bản trên Drive" % (prefix, count, st[prefix]))
    name = prefix + time.strftime("_%Y%m%d", day) + ext
    where = remote + ":" + folder
    rclone("copyto", path, where + "/" + name)
    if latest:
        rclone("copyto", path, where + "/" + latest)
    pat = re.compile(re.escape(prefix) + r"_\d{8}" + re.escape(ext))
    names = sorted(n for n in rclone("lsf", where, "--files-only").splitlines() if pat.fullmatch(n))
    for n in names[:-CLOUD_KEEP]:
        rclone("deletefile", where + "/" + n, "--drive-use-trash=false")
    st[prefix] = count
    with open(CLOUD_STATE, "w") as f:
        json.dump(st, f)

def cloud_pos():
    if AB.state.get("active") == "B":
        p = AB.export_changelog()
        if p:
            cloud_put("gpos", "SaoLuuPOS_B", "changelog", ".db", p, max(1, AB.changelog_count()), latest="changelog.db")
        return
    os.makedirs(CLOUD_TMP, exist_ok=True)
    tmp = os.path.join(CLOUD_TMP, "pos.db")
    with LK:
        if not os.path.exists(ACTIVE):
            return
        copy_db(ACTIVE, tmp)
    c = sqlite3.connect(tmp)
    try:
        count = c.execute("select count(*) from docs where kind<>'staff'").fetchone()[0]
    finally:
        c.close()
    if count:                     # box mới còn trống thì không tải lên
        cloud_put("gpos", "SaoLuuPOS", "pos", ".db", tmp, count, latest="pos.db")
    os.remove(tmp)

# ---------- cách trả của từng hóa đơn ----------
def pay_ways(c):
    """None = còn nợ; còn lại là danh sách cash/bank/card đã dùng."""
    al = sorted(allk(c, "order"), key=lambda x: num(x.get("ts")))
    cur = {x.get("id"): num(x.get("debt")) for x in allk(c, "customer")}
    by, owe, res = {}, {}, {}
    for x in al:
        if x.get("cid"):
            by.setdefault(x["cid"], []).append(x)
    for cid, os_ in by.items():
        v = {x["id"]: [num(x.get("debt")), num(x.get("ts")), set()] for x in os_
             if (x.get("type") or "sale") == "sale" and not x.get("rm") and num(x.get("debt")) > 0}
        def take(k, a, m):
            n = min(v[k][0], a)
            if n > 0:
                v[k][0] -= n
                if m:
                    v[k][2].add(m)
            return a - n
        def fifo(a, t, m):
            for k in v:
                if a > 0 and v[k][1] <= t:
                    a = take(k, a, m)
        for x in os_:
            if x.get("type") == "debtpay":
                m = (x.get("pay") or {}).get("m") or "cash"
                if x.get("alloc"):
                    for a in x["alloc"]:
                        if a.get("inv") in v:
                            take(a["inv"], num(a.get("amt")), m)
                else:
                    fifo(num(x.get("amount", x.get("total"))), num(x.get("ts")), m)
            elif x.get("type") in ("refund", "warrdebt") and num(x.get("debtReduce")) > 0:
                a = num(x.get("debtReduce"))
                if x.get("ref") in v:
                    a = take(x["ref"], a, None)
                fifo(a, num(x.get("ts")), None)
        ex = sum(r[0] for r in v.values()) - cur.get(cid, 0)
        for k in v:
            if ex > 0:
                ex = take(k, ex, None)
        owe.update(v)
    for o in al:
        typ = o.get("type") or "sale"
        if typ not in ("sale", "refund"):
            continue
        p, w = o.get("pay") or {}, set()
        if typ == "refund":
            if num(o.get("cashBack")) > 0:
                w.add(p.get("m"))
        else:
            parts = p.get("parts") if isinstance(p.get("parts"), list) else o.get("parts0")
            tm = o.get("tm") or []
            m = o.get("m0") or p.get("m")
            if parts:
                w.update(x.get("m") for x in parts if num(x.get("amt")) > 0)
            elif num(o.get("total")) - num(o.get("debt")) - num(o.get("deposit")) - sum(num(x.get("amt")) for x in tm) > 0:
                w.add(p.get("gm") if m == "debt" else m)
            if num(o.get("deposit")) > 0:
                w.add(o.get("depm") or "cash")
            w.update(x.get("m") for x in tm if num(x.get("amt")) > 0)
            if num(o.get("debt")) > 0:
                r = owe.get(o.get("id"))
                if r is None or r[0] >= 1:
                    res[o.get("id")] = None
                    continue
                w |= r[2]
        res[o.get("id")] = [x for x in ("cash", "bank", "card") if x in w]
    return res

def pay_cls(w):
    return "" if not w else ("cash" if w == ["cash"] else "bank")

# ---------- hoàn tác khôi phục ----------
def undo_new(c):
    """Số hóa đơn mới sau khôi phục; None = không còn hoàn tác được."""
    r = c.execute("select v from sync_meta where k='undo'").fetchone()
    f = bk_folder()
    if not r or not f or not os.path.exists(os.path.join(f, "truoc_khoi_phuc.db")):
        return None
    old = set(json.loads(r[0]))
    n = sum(1 for o in allk(c, "order") if (o.get("type") or "sale") == "sale" and o.get("id") not in old)
    if n >= 3:                                   # đủ 3 đơn: bỏ hẳn
        with c:
            c.execute("delete from sync_meta where k='undo'")
        return None
    return n

# ---------- khôi phục từ bản theo ngày ----------
DAY_RE = re.compile(r"pos_\d{8}\.db")

def epoch(c):
    r = c.execute("select v from sync_meta where k='epoch'").fetchone()
    return r[0] if r else ""
def restore_epoch(c):
    try:
        r = c.execute("select v from sync_meta where k='restore_epoch'").fetchone()
        return r[0] if r else ""
    except Exception:
        return ""
def epoch_kind(c):
    try:
        r = c.execute("select v from sync_meta where k='epoch_kind'").fetchone()
        return r[0] if r else ""
    except Exception:
        return ""

def bk_folder():
    return os.path.join(os.path.dirname(ACTIVE), "pos_backup") if ACTIVE != DB else None

def bk_list():
    f = bk_folder()
    out = []
    for n in sorted(os.listdir(f), reverse=True) if f and os.path.isdir(f) else []:
        if not DAY_RE.fullmatch(n):
            continue
        try:
            c = sqlite3.connect(os.path.join(f, n))
            try:
                k = c.execute("select count(*) from docs where kind='order'").fetchone()[0]
            finally:
                c.close()
            out.append({"name": n, "orders": k, "at": int(os.path.getmtime(os.path.join(f, n)) * 1000)})
        except sqlite3.Error:
            pass
    return out

def restore(c, name, undo=False):
    f = bk_folder()
    if not f:
        raise OSError("Cần cắm USB để khôi phục")
    left = undo_new(c)
    if undo and left is None:
        raise OSError("Không còn hoàn tác được")
    src = os.path.join(f, "truoc_khoi_phuc.db" if undo else name)
    if (not undo and not DAY_RE.fullmatch(name)) or info_ok(src) is False:
        raise OSError("Bản sao lưu không có hoặc bị hỏng")
    if undo:
        copy_db(ACTIVE, os.path.join(f, "truoc_hoan_tac.db"))
    elif left is None:                           # khôi phục nhiều lần: giữ bản gốc đầu tiên
        copy_db(ACTIVE, os.path.join(f, "truoc_khoi_phuc.db"))
    c.execute("attach database ? as bk", (src,))
    try:
        with c:                                                  # lỗi giữa chừng thì giữ nguyên
            mark_upd = max(now(), last_upd(c) + 1)
            c.execute("delete from docs")
            c.execute("insert into docs select kind,id,data,? from bk.docs", (mark_upd,))
            c.execute("insert or replace into sync_meta values('epoch',?)", (os.urandom(8).hex(),))
            c.execute("insert or replace into sync_meta values('epoch_kind','restore')")
            c.execute("insert or replace into sync_meta values('restore_epoch',(select v from sync_meta where k='epoch'))")
            if undo:
                c.execute("delete from sync_meta where k='undo'")
            else:
                ids = [x[0] for x in c.execute("select id from docs where kind='order'")]
                c.execute("insert or replace into sync_meta values('undo',?)", (json.dumps(ids),))
    finally:
        c.execute("detach database bk")

def info_ok(path):
    """Chỉ đọc, không sửa file sao lưu."""
    if not os.path.exists(path):
        return False
    try:
        c = sqlite3.connect(path)
        try:
            return (c.execute("pragma quick_check").fetchone()[0] == "ok"
                    and c.execute("select 1 from docs limit 1").fetchone() is not None)
        finally:
            c.close()
    except sqlite3.Error:
        return False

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

PUSH_TYPES = ("sale", "refund", "debtpay", "purchase", "suppay", "supret", "supwarr")

def check_order(c, u, o, typ, old_o, docs):
    # kiểm tra trước khi ghi: trả về lý do từ chối, None nếu hợp lệ
    if typ not in PUSH_TYPES:
        return "Loại phiếu không hợp lệ"
    items = o.get("items") or []
    pay = o.get("pay") or {}
    for it in items:
        if num(it.get("qty")) <= 0:
            return "Số lượng phải lớn hơn 0"
        if any(num(it.get(k)) < 0 for k in ("price", "amt", "cost")):
            return "Giá và tiền không được âm"
    if any(num(o.get(k)) < 0 for k in ("total", "disc", "debt", "deposit", "debtReduce", "cashBack", "amount", "paid", "cash")) \
            or num(pay.get("got")) < 0 or any(num(e.get("amt")) < 0 for e in o.get("ex") or []):
        return "Số tiền không được âm"
    tol = max(2, len(items))
    total = num(o.get("total"))
    if typ == "sale":
        want = sum(line_amt(i) for i in items) - num(o.get("disc")) + ex_amt(o) + num((o.get("vat") or {}).get("amt"))
        if items and abs(total - want) > tol:
            return "Tổng tiền không khớp các dòng hàng"
        da = o.get("debt")
        if da is None:
            da = max(0, total - num(pay.get("got"))) if pay.get("m") == "debt" else 0
        da = num(da)
        if da > total + 0.5:
            return "Tiền nợ lớn hơn tổng hóa đơn"
        cu = get(c, "customer", o.get("cid")) if o.get("cid") else None
        if cu and num(cu.get("lim")) > 0 and not can(u, "overlimit"):
            had = num(old_o.get("debt")) if old_o and not old_o.get("rm") and old_o.get("cid") == o.get("cid") else 0
            if da - had > 0.5 and num(cu.get("debt")) + da - had > num(cu.get("lim")) + 0.5:
                return "Vượt hạn mức nợ của khách, cần người có quyền"
    elif typ == "refund":
        ref = o.get("ref")
        if not ref:
            return None if u.get("role") == "owner" else "Hoàn không có hóa đơn gốc: chỉ chủ được làm"
        s = get(c, "order", ref)
        if not s or s.get("rm") or (s.get("type") or "sale") != "sale":
            return "Không thấy hóa đơn gốc"
        lines = s.get("items") or []
        base = sum(line_amt(i) for i in lines)
        ship = sum(num(e.get("amt")) for e in s.get("ex") or []
                   if any(k in str(e.get("n", "")).lower() for k in ("giao", "ship", "chở", "vận chuyển")))
        rate = max(0, num(s.get("total")) - ship) / base if base else 0
        unit = {}
        for i in lines:
            if num(i.get("qty")) > 0:
                k = i.get("pid") or i.get("name")
                unit[k] = max(unit.get(k, 0), line_amt(i) / num(i.get("qty")))
        cap = sum(num(i.get("qty")) * unit.get(i.get("pid") or i.get("name"), 0) for i in items) * rate
        used = sum(num(y.get("total")) for y in orders(c) if y.get("type") == "refund" and y.get("ref") == ref) \
            + sum(num(w.get("amt")) for w in allk(c, "warr") if not w.get("del") and w.get("st") == "done"
                  and w.get("res") == "refund" and w.get("inv") == ref)
        if total > cap + tol or total + used > base * rate + tol:
            return "Tiền hoàn lớn hơn giá trị hàng trên hóa đơn gốc"
    elif typ == "supwarr":
        ref = o.get("ref")
        w = (get(c, "wsup", ref) or docs.get(("wsup", str(ref)))) if ref else None
        if not w or w.get("del"):
            return "Không thấy phiếu gửi bảo hành NCC"
        if w.get("sup") != o.get("sup"):
            return "Sai nhà cung cấp so với phiếu gửi bảo hành"
    return None

def check_adjust(c, u, a):
    # người không có quyền điều chỉnh kho: lệnh cộng trừ tồn phải đi theo đúng phiếu bảo hành
    if can(u, "stock"):
        return None
    ref = a.get("ref") or {}
    k, i = ref.get("kind"), str(ref.get("id"))
    w = get(c, k, i) if k in ("warr", "wsup") else None
    if not w or w.get("del"):
        return "Chỉnh tồn phải gắn phiếu bảo hành có thật"
    ok = ("warr:%s:done" % i,) if k == "warr" else ("ws:%s:send" % i, "ws:%s:done" % i)
    if a.get("aid") not in ok or abs(num(a.get("delta"))) > num(w.get("qty")) + 0.001 or a.get("pid") != w.get("pid"):
        return "Chỉnh tồn không khớp phiếu bảo hành"
    return None

def debt_cust(c, doc):
    # phiếu nợ kho: tên khách lấy theo đơn nợ cũ, không tin máy gửi
    o = get(c, "order", doc.get("debtOrder")) if doc.get("debtOrder") else None
    cu = get(c, "customer", o.get("cid")) if o and o.get("cid") else None
    if cu:
        doc["cust"] = cu.get("name", "")
        doc["phone"] = cu.get("phone", "")

def cut_check(c, doc, bills, segdoc):
    # lần cắt chỉ gắn 1 phiếu, và số mét trên phiếu phải đủ số mét đã lấy đi
    taken = {s.get("id") for b in bills if b.get("id") != doc.get("id") and b.get("status") in ("wait", "ok")
             for it in b.get("items") or [] for s in it.get("segOps") or []}
    st = get(c, "khoset", "cut") or {}
    big, mine = st.get("xaBig"), set()
    for it in doc.get("items") or []:
        sops = it.get("segOps") or []
        if not sops:
            continue
        pid = it.get("src") or it.get("pid")
        pr = get(c, "product", pid) or {}
        used = 0.0
        for sop in sops:
            i, p = sop.get("id"), sop.get("pid")
            if i in taken or i in mine:
                return "Lần cắt này đã gắn phiếu khác"
            mine.add(i)
            rec = ((segdoc(p) or {}).get("ops") or {}).get(i)
            if not rec or rec.get("undone"):
                return "Không thấy lần cắt ở Box hoặc đã hoàn đoạn"
            def total(segs):
                return sum(2 * num(s.get("len")) - num(s.get("khuyet")) if p == big else num(s.get("len")) for s in segs or [])
            used += total(rec.get("remove")) - total(rec.get("add"))
        unit = str(pr.get("unit") or "").strip().lower()
        qty = num(it.get("qty"))
        if unit in ("m2", "m²"):
            m = qty / num(pr.get("w")) if num(pr.get("w")) else 0
        elif unit in ("", "m", "mét", "met", "md", "m dài", "mét dài"):
            m = qty
        else:
            m = qty * num((st.get("barLen") or {}).get(pid))
        kerf = num(((st.get("prodDef") or {}).get(pid) or {}).get("kerf"))
        f = 2 if pid == big else 1
        if used > f * (m + 0.05 + kerf * max(1, min(50, len(it.get("needs") or [])))) + 0.001:
            return "Số lượng trên phiếu ít hơn số đã cắt: " + str(it.get("name"))
    return None

def loose_cuts(c):
    # lần cắt chưa nằm trong phiếu chờ / đã duyệt nào
    used = {s.get("id") for b in allk(c, "khobill") if b.get("status") in ("wait", "ok")
            for it in b.get("items") or [] for s in it.get("segOps") or []}
    out = []
    for sd in allk(c, "khoseg"):
        pr = get(c, "product", sd.get("id")) or {}
        for i, r in (sd.get("ops") or {}).items():
            if i in used or r.get("undone"):
                continue
            m = sum(num(s.get("len")) for s in r.get("remove") or []) - sum(num(s.get("len")) for s in r.get("add") or [])
            if m > 0.001:
                out.append({"name": pr.get("name", sd.get("id")), "m": round(m, 2), "by": r.get("by"), "ts": r.get("ts")})
    return sorted(out, key=lambda x: num(x["ts"]))

def handle(path, d, ip=""):
    op = path.rsplit("/", 1)[1]
    a = d.get("auth") or {}
    by_pin = op == "login" or (bool(a) and not a.get("tk"))
    with LK:
        bad = FAILS[ip] = {p: t for p, t in FAILS.get(ip, {}).items() if time.time() - t < PIN_WAIT}
        tried = str(d.get("pin") if op == "login" else a.get("pin"))
        if by_pin and len(bad) >= PIN_MAX:
            return 429, {"error": "Sai PIN quá nhiều lần, chờ 5 phút"}
        try:
            c = db()
        except sqlite3.Error:
            if not op.startswith("ab_"):
                raise
            c = open_db(DB)   # mất USB lúc ở B: vẫn cho vào A/B để bấm thoát hiểm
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
            if code == 200 and c.total_changes and AB.state.get("active") == "B":
                try:
                    AB.export_changelog()
                except Exception as e:
                    print("Chép sổ B lỗi:", e)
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

def cash_rows(o):
    # các dòng TIỀN MẶT của một hóa đơn bán trong sổ quỹ (giống cashRows trên máy bán)
    r, rm, oid = [], o.get("rm"), str(o.get("id"))
    def add(ts, v, m, at):
        v = round(num(v))
        if v and (not m or m in ("cash", "debt")):
            r.append((num(ts), v, num(at), oid))
    for x in o.get("cbk") or []:
        add(x.get("ts"), -num(x.get("amt")), x.get("m"), x.get("at"))
    if rm and num(rm.get("back")) > 0:
        add(rm.get("ts"), -num(rm.get("back")), rm.get("bm") or "cash", rm.get("at"))
    if not rm and o.get("st") != "order":
        pay, tm = o.get("pay") or {}, o.get("tm") or []
        parts = pay.get("parts") if isinstance(pay.get("parts"), list) else o.get("parts0")
        if parts:
            dep = num(o.get("deposit"))
            for x in parts:
                gross = num(x.get("amt"))
                off = min(dep, gross)
                dep -= off
                add(o.get("ts"), gross - off, x.get("m"), o.get("at"))
        else:
            m = o.get("m0") or pay.get("m")
            add(o.get("ts"), num(o.get("total")) - num(o.get("debt")) - num(o.get("deposit"))
                - sum(num(x.get("amt")) for x in tm), pay.get("gm") if m == "debt" else m, o.get("at"))
        for x in tm:
            add(x.get("ts"), x.get("amt"), x.get("m"), x.get("at"))
    elif rm and o.get("from") and num(o.get("deposit")) > 0:
        add(rm.get("ts"), -num(o.get("deposit")), o.get("depm") or "cash", rm.get("at"))
    return r

def shift_closes(c, before, after):
    # chỉnh các kỳ đã chốt: thu/chi đổi theo, tiền đếm đổi theo nên chênh lệch giữ nguyên
    cl = sorted((z for z in allk(c, "cash") if z.get("type") == "close" and not z.get("del")),
                key=lambda z: num(z.get("ts")))
    if not cl:
        return
    di, do = [0] * len(cl), [0] * len(cl)
    for sign, rows in ((-1, before), (1, after)):
        for ts, v, at, oid in rows:
            if ts <= num(cl[0].get("from")):
                continue
            for k, z in enumerate(cl):
                late = num(z.get("at")) and at > num(z.get("at")) and oid not in (z.get("inc") or [])
                if ts <= num(z.get("ts")) and not late:
                    if v > 0:
                        di[k] += sign * v
                    else:
                        do[k] -= sign * v
                    break
    cum = 0
    for k, z in enumerate(cl):
        net = di[k] - do[k]
        if not (cum or di[k] or do[k]):
            continue
        z["open"] = num(z.get("open")) + cum
        z["i"] = num(z.get("i")) + di[k]
        z["o"] = num(z.get("o")) + do[k]
        cum += net
        z["sys"] = num(z.get("sys")) + cum
        z["real"] = num(z.get("real")) + cum
        put(c, "cash", z)

def money_row(ts, v, m, at, oid):
    v = round(num(v))
    return [(num(ts), v, num(at), str(oid))] if v and (not m or m in ("cash", "debt")) else []

def drop_order(c, i):
    c.execute("delete from docs where kind='order' and id=?", (str(i),))
    put(c, "purged", {"id": str(i)})

def sk(it):
    # mã hàng thật sự bị trừ tồn: phụ kiện dập từ tôn phẳng thì trừ tôn nguồn
    return it.get("src") or it.get("pid")

def link_map(c):
    # bỏ qua liên kết có tôn nguồn đã bị xóa (đơn đã ghi vẫn giữ nguồn cũ trên dòng hàng)
    m = (get(c, "khoset", "link") or {}).get("map") or {}
    live = {}
    for acc, src in m.items():
        p = get(c, "product", src)
        if p and not p.get("del"):
            live[acc] = src
    return live

def stamp_src(c, items, old=None):
    # old = dòng hàng đã ghi trước đó: giữ nguyên nguồn cũ dù liên kết đã đổi. Không tin src máy khách gửi.
    had = {x.get("pid"): x.get("src") for x in old or []}
    m = link_map(c)
    for it in items or []:
        pid = it.get("pid")
        src = had[pid] if pid in had else m.get(pid)
        it.pop("src", None)
        if src:
            it["src"] = src

def cut_pending(c):
    # đơn bán thẳng trên POS có phụ kiện, chưa ghi vào sổ đoạn
    out = []
    for o in orders(c):
        if (o.get("type") or "sale") != "sale" or o.get("rm") or str(o.get("id")).startswith("K"):
            continue
        seen = {}   # hai dòng giống nhau vẫn là hai tấm, mỗi tấm một khóa
        for it in o.get("items") or []:
            if it.get("src"):
                key = "done:%s:%s:%g" % (o["id"], it.get("pid"), num(it.get("qty")))
                seen[key] = seen.get(key, 0) + 1
                if seen[key] > 1:
                    key += ":%d" % seen[key]
                if not get(c, "khoset", key):
                    out.append({"key": key, "oid": o["id"], "src": it["src"], "name": it.get("name", ""),
                                "qty": num(it.get("qty")), "ts": o.get("ts")})
    return out[-100:]

def add_stock(c, pid, q):
    p = get(c, "product", pid) if pid and q else None
    if p and p.get("track"):
        p["stock"] = round(num(p.get("stock")) + q, 3)
        put(c, "product", p)

def unlink_sale(c, o, before, after):
    # gỡ hóa đơn cùng phiếu hoàn, phiếu bảo hành của nó; trả về số tiền đã thu nợ cần gỡ khỏi phiếu thu
    oid, cid, live = str(o["id"]), o.get("cid"), not o.get("rm")
    cu = get(c, "customer", cid) if cid else None
    if cu and cu.get("del"):
        cu = None
    debt = num(cu.get("debt")) if cu else 0
    short = {}
    if live and cid:
        a = free_miss(c, cid, None)
        for k, v in free_miss(c, cid, o["id"]).items():
            if k[0] and v - a.get(k, 0) > 0.001:
                short[k] = v - a.get(k, 0)
    if live:
        for it in o.get("items") or []:
            add_stock(c, sk(it), num(it.get("qty")))
        for pid, q in order_move(c, o).items():
            add_stock(c, pid, -q)
        kho_seg_flip(c, o)
    al = allk(c, "order")
    for y in al:   # phiếu hoàn theo hóa đơn này
        if y.get("type") == "refund" and y.get("ref") == o["id"]:
            for it in y.get("items") or []:
                add_stock(c, sk(it), -num(it.get("qty")))
            if cu and y.get("cid") == cid:
                debt += num(y.get("debtReduce"))
            before += money_row(y.get("ts"), -num(y.get("cashBack")), (y.get("pay") or {}).get("m"), y.get("at"), y["id"])
            drop_order(c, y["id"])
    for y in al:   # phiếu hoàn không cần hóa đơn: cắt phần hàng thuộc hóa đơn này
        need = {k[1]: v for k, v in short.items() if k[0] == str(y.get("id"))}
        if not need:
            continue
        items, value = [], 0
        for it in y.get("items") or []:
            key, q = str(it.get("pid") or it.get("name")), num(it.get("qty"))
            t = min(q, need.get(key, 0))
            if t > 0:
                need[key] -= t
                value += num(it.get("price")) * t
                add_stock(c, sk(it), -t)
                if q - t <= 0.001:
                    continue
                f = (q - t) / q
                it = dict(it, qty=round(q - t, 3))
                for n in ("uq", "amt"):
                    if it.get(n) is not None:
                        it[n] = round(num(it[n]) * f, 3)
            items.append(it)
        total = num(y.get("total"))
        value = total if not items else min(total, round(value))
        dr = num(y.get("debtReduce"))
        dcut = min(dr, value)
        cb = num(y.get("cashBack"))
        ncb = max(0, cb - (value - dcut))
        if cu:
            debt += dcut
        m = (y.get("pay") or {}).get("m")
        before += money_row(y.get("ts"), -cb, m, y.get("at"), y["id"])
        if not items:
            drop_order(c, y["id"])
            continue
        after += money_row(y.get("ts"), -ncb, m, y.get("at"), y["id"])
        y.update(items=items, total=total - value, debtReduce=dr - dcut, cashBack=ncb, pay=dict(y.get("pay") or {}, got=ncb))
        y.pop("payMore", None)
        put(c, "order", y)
    sent = allk(c, "wsup")
    for w in allk(c, "warr"):
        if w.get("del") or w.get("inv") != o["id"]:
            continue
        res = w.get("res") if w.get("st") == "done" else None
        if res in ("swap", "refund"):
            back = any(not x.get("del") and x.get("wid") == w["id"] and x.get("st") == "done"
                       and x.get("res") in ("fix", "swap") for x in sent)
            q = num(w.get("qty"))
            add_stock(c, w.get("pid"), (q if res == "swap" else 0) - (q if back else 0))
        if res == "refund":
            before += money_row(w.get("doneTs"), -(num(w.get("amt")) - num(w.get("dr"))), w.get("m"), 0, "")
        put(c, "warr", {"id": w["id"], "del": True})
    for y in allk(c, "order"):
        if y.get("type") == "warrdebt" and y.get("ref") == o["id"]:
            if cu:
                debt += num(y.get("debtReduce"))
            drop_order(c, y["id"])
    paid = 0
    if cu:
        if live and num(o.get("debt")) > 0:
            got = {}
            rem = inv_rem(allk(c, "order"), cid, debt, o["id"], got)
            paid = got.get(oid, 0)
            debt -= max(0, num(o.get("debt")) - paid)   # phần còn nợ + phần phiếu hoàn khác đã trừ vào đơn này
        cu["debt"] = max(0, round(debt, 2))
        put(c, "customer", cu)
    return paid

def purge_order(c, o):
    # xóa hẳn hóa đơn như chưa từng tồn tại: kho, nợ, sổ quỹ, phiếu liên quan
    oid = str(o["id"])
    before, after = cash_rows(o), []
    src = str(o.get("from") or "")
    od = get(c, "ord", src) if src else None
    if od and not od.get("del") and not any(str(x.get("from") or "") == src and str(x.get("id")) != oid
                                            for x in allk(c, "order")):
        m = od.get("depm")
        if num(od.get("deposit")) and (not m or m in ("cash", "debt")):
            before.append((num(od.get("ts")), round(num(od.get("deposit"))), num(od.get("at")), src))
        put(c, "ord", {"id": src, "del": True})
    rm = o.get("rm") or {}
    paid = unlink_sale(c, o, before, after)
    left = paid + num(rm.get("back")) + sum(num(x.get("amt")) for x in o.get("cbk") or [])
    if left > 0 and o.get("cid"):
        pays = [x for x in allk(c, "order") if x.get("type") == "debtpay" and x.get("cid") == o["cid"]]
        pays.sort(key=lambda x: (any(a.get("inv") == oid for a in x.get("alloc") or []),
                                 ((x.get("pay") or {}).get("m") or "cash") == (rm.get("bm") or "cash"),
                                 num(x.get("ts"))), reverse=True)
        for x in pays:
            if left <= 0:
                break
            amt = num(x.get("amount", x.get("total")))
            cut = min(amt, left)
            left -= cut
            m = (x.get("pay") or {}).get("m")
            if not m or m in ("cash", "debt"):
                row = (num(x.get("ts")), num(x.get("at")), str(x["id"]))
                before.append((row[0], round(amt), row[1], row[2]))
                if amt - cut > 0:
                    after.append((row[0], round(amt - cut), row[1], row[2]))
            if amt - cut <= 0:
                c.execute("delete from docs where kind='order' and id=?", (str(x["id"]),))
                put(c, "purged", {"id": str(x["id"])})
                continue
            x["amount"] = amt - cut
            if "total" in x:
                x["total"] = amt - cut
            take = cut
            for a in sorted(x.get("alloc") or [], key=lambda a: a.get("inv") != oid):
                n = min(num(a.get("amt")), take)
                a["amt"] = num(a.get("amt")) - n
                take -= n
            if x.get("alloc"):
                x["alloc"] = [a for a in x["alloc"] if num(a.get("amt")) > 0]
            put(c, "order", x)
    c.execute("delete from docs where kind='order' and id=?", (oid,))
    put(c, "purged", {"id": oid})
    shift_closes(c, before, after)
    return before, after

# ---------- chủ xóa hẳn một phiếu bất kỳ (xem trước rồi mới xóa) ----------
ER_ORDER = {"sale": "Hóa đơn bán", "refund": "Phiếu hoàn hàng", "debtpay": "Phiếu thu nợ khách", "purchase": "Phiếu nhập",
            "suppay": "Trả nợ NCC", "supret": "Trả hàng NCC", "supwarr": "NCC đền bảo hành"}
ER_DOC = {"warr": "Bảo hành khách", "wsup": "Gửi bảo hành NCC", "cash": "Thu chi / chốt tiền", "cnth": "Phiếu kiểm kho",
          "po": "Phiếu đặt NCC", "log": "Nhật ký"}

def er_label(x):
    who = x.get("cname") or x.get("supn") or x.get("name") or x.get("txt") or x.get("note") or x.get("cat") or ""
    if x.get("type") == "close":
        who = "Chốt tiền"
    v = x.get("total", x.get("amt", x.get("real")))
    return {"id": x["id"], "ts": num(x.get("ts")), "who": str(who)[:80], "v": num(v) if v is not None else None}

def er_list(c, t, q):
    if t in ER_ORDER:
        a = [x for x in allk(c, "order") if (x.get("type") or "sale") == t]
    else:
        a = [x for x in allk(c, t) if not x.get("del")]
    a = sorted((er_label(x) for x in a), key=lambda x: -x["ts"])
    if q:
        a = [x for x in a if q in (str(x["id"]) + " " + x["who"]).lower()]
    return a[:50]

def er_del(c, kind, i):
    put(c, kind, {"id": i, "del": True})

def sup_debt(c, o, d):
    sp = get(c, "supplier", o.get("sup")) if o.get("sup") else None
    if sp and d:
        sp["debt"] = round(num(sp.get("debt")) + d, 2)
        put(c, "supplier", sp)

def er_order(c, o, before, after):
    typ, i = o.get("type") or "sale", str(o["id"])
    if typ == "sale":
        b, a = purge_order(c, o)
        before += b
        after += a
        return
    cu = get(c, "customer", o.get("cid")) if o.get("cid") else None
    if cu and cu.get("del"):
        cu = None
    pm = (o.get("pay") or {}).get("m")
    amt = num(o.get("amount", o.get("total")))
    items = o.get("items") or []
    if typ == "refund":
        for it in items:
            add_stock(c, sk(it), -num(it.get("qty")))
        if cu and num(o.get("debtReduce")):
            cu["debt"] = round(num(cu.get("debt")) + num(o.get("debtReduce")), 2)
            put(c, "customer", cu)
        before += money_row(o.get("ts"), -num(o.get("cashBack")), pm, o.get("at"), i)
    elif typ == "debtpay":
        if cu:
            cu["debt"] = round(num(cu.get("debt")) + amt, 2)
            put(c, "customer", cu)
        before += money_row(o.get("ts"), amt, pm, o.get("at"), i)
    elif typ == "suppay":
        sup_debt(c, o, amt)
        before += money_row(o.get("ts"), -amt, pm, o.get("at"), i)
    elif typ == "supret":
        for it in items:
            add_stock(c, it.get("pid"), num(it.get("qty")))
        sup_debt(c, o, num(o.get("total")) - num(o.get("cash")))
        before += money_row(o.get("ts"), num(o.get("cash")), "cash", o.get("at"), i)
    elif typ == "supwarr":
        if pm == "debt":
            sup_debt(c, o, amt)
        else:
            before += money_row(o.get("ts"), num(o.get("amount")), pm, o.get("at"), i)
        w = get(c, "wsup", o.get("ref")) if o.get("ref") else None
        if w and not w.get("del"):   # phiếu gửi quay về trạng thái đang chờ
            for k in ("res", "amt", "how", "doneTs", "doneBy"):
                w.pop(k, None)
            put(c, "wsup", dict(w, st="sent"))
    elif typ == "purchase":
        sup_debt(c, o, -num(o.get("owe")))
        before += money_row(o.get("ts"), -num(o.get("paid")), o.get("pm"), o.get("at"), i)
        rest = sorted((x for x in allk(c, "order") if x.get("type") == "purchase" and x["id"] != o["id"]),
                      key=lambda x: -num(x.get("ts")))
        for it in items:
            p = get(c, "product", it.get("pid")) if it.get("pid") else None
            if not p:
                continue
            if p.get("track"):
                p["stock"] = round(num(p.get("stock")) - num(it.get("qty")), 3)
            prev = next((y for x in rest for y in x.get("items") or [] if y.get("pid") == it.get("pid")), None)
            if prev:
                p["cost"] = num(prev.get("cost"))
            put(c, "product", p)
    drop_order(c, i)

def er_wsup(c, x, before, after):
    w = get(c, "warr", x.get("wid")) if x.get("wid") else None
    mine = x.get("own") or bool(w and not w.get("del") and w.get("res") in ("swap", "refund"))
    q = num(x.get("qty"))
    back = x.get("st") == "done" and x.get("res") in ("fix", "swap") and mine
    add_stock(c, x.get("pid"), (q if x.get("own") else 0) - (q if back else 0))
    for o in allk(c, "order"):
        if o.get("type") == "supwarr" and o.get("ref") == x["id"]:
            er_order(c, o, before, after)
    er_del(c, "wsup", x["id"])

def er_warr(c, w, before, after):
    for x in allk(c, "wsup"):
        if not x.get("del") and x.get("wid") == w["id"]:
            er_wsup(c, x, before, after)
    res = w.get("res") if w.get("st") == "done" else None
    if res == "swap":
        add_stock(c, w.get("pid"), num(w.get("qty")))
    if res == "refund":
        before += money_row(w.get("doneTs"), -(num(w.get("amt")) - num(w.get("dr"))), w.get("m"), 0, "")
    cn = get(c, "order", "CN-" + str(w["id"]))
    if cn:
        cu = get(c, "customer", cn.get("cid")) if cn.get("cid") else None
        if cu and not cu.get("del"):
            cu["debt"] = round(num(cu.get("debt")) + num(cn.get("debtReduce")), 2)
            put(c, "customer", cu)
        drop_order(c, cn["id"])
    er_del(c, "warr", w["id"])

def er_close(c, z):
    nxt = sorted((y for y in allk(c, "cash") if y.get("type") == "close" and not y.get("del")
                  and num(y.get("ts")) > num(z.get("ts"))), key=lambda y: num(y.get("ts")))
    if nxt:   # gộp kỳ bị xóa vào kỳ chốt sau
        n = nxt[0]
        n["i"], n["o"] = num(n.get("i")) + num(z.get("i")), num(n.get("o")) + num(z.get("o"))
        n["open"], n["from"] = num(z.get("open")), z.get("from")
        n["periodKey"] = z.get("periodKey")
        n["sys"] = n["open"] + n["i"] - n["o"]
        n["diff"] = num(n.get("real")) - n["sys"]
        put(c, "cash", n)

def er_run(c, t, i):
    before, after = [], []
    if t in ER_ORDER:
        o = get(c, "order", i)
        if not o or (o.get("type") or "sale") != t:
            return None
        er_order(c, o, before, after)
        if t != "sale":
            shift_closes(c, before, after)
        return before, after
    x = get(c, t, i)
    if not x or x.get("del"):
        return None
    if t in ("warr", "wsup"):
        (er_warr if t == "warr" else er_wsup)(c, x, before, after)
        shift_closes(c, before, after)
        return before, after
    if t == "cash":
        if x.get("type") == "close":
            er_close(c, x)
        else:
            before += money_row(x.get("ts"), num(x.get("dir")) * num(x.get("amt")), x.get("m"), x.get("at"), i)
            shift_closes(c, before, after)
    if t == "cnth":
        for ln in x.get("lines") or []:
            add_stock(c, ln.get("pid"), -num(ln.get("delta")))
    er_del(c, t, i)
    return before, after

def er_snap(c):
    return {(k, x["id"]): (x.get("name"), num(x.get("stock" if k == "product" else "debt")), x.get("track"))
            for k in ("product", "customer", "supplier") for x in allk(c, k)}

def erase(c, u, d):
    if u.get("role") != "owner":
        return 403, {"error": "Chỉ chủ mới được xóa"}
    t = str(d.get("type") or "")
    if t not in ER_ORDER and t not in ER_DOC:
        return 400, {"error": "Loại phiếu không hợp lệ"}
    if not d.get("id"):
        return 200, {"rows": er_list(c, t, str(d.get("q") or "").strip().lower())}
    i, dry = str(d["id"]), bool(d.get("dry"))
    c.commit()
    old = er_snap(c)
    n_order = len(allk(c, "order"))
    x = get(c, "order" if t in ER_ORDER else t, i)
    try:
        r = er_run(c, t, i)
        if r is None:
            c.rollback()
            return 404, {"error": "Phiếu không còn, hãy tải lại danh sách"}
        lines, neg = [], False
        for k, v in er_snap(c).items():
            a = old.get(k)
            if not a or abs(v[1] - a[1]) < 0.001:
                continue
            what = {"product": "Kho", "customer": "Nợ khách", "supplier": "Nợ NCC"}[k[0]]
            lines.append({"t": "%s: %s" % (what, a[0]), "a": a[1], "b": v[1], "money": k[0] != "product"})
            neg = neg or (k[0] == "product" and v[1] < 0)
        cash = round(sum(y[1] for y in r[1]) - sum(y[1] for y in r[0]))
        closes = [num(z.get("ts")) for z in allk(c, "cash") if z.get("type") == "close" and not z.get("del")]
        res = {"info": er_label(x), "lines": lines, "cash": cash, "neg": neg,
               "closed": bool(closes) and num(x.get("ts")) <= max(closes),
               "more": max(0, n_order - len(allk(c, "order")) - (1 if t in ER_ORDER else 0))}
        if dry:
            c.rollback()
        else:
            c.commit()
        return 200, res
    except Exception:
        c.rollback()
        raise

def inv_rem(al, cid, cur, oid, got=None):
    # còn nợ của từng hóa đơn (giống debtInvs trên máy bán)
    os_ = sorted((x for x in al if x.get("cid") == cid), key=lambda x: num(x.get("ts")))
    v = {x["id"]: [num(x.get("debt")), num(x.get("ts"))] for x in os_ if (x.get("type") or "sale") == "sale" and not x.get("rm") and num(x.get("debt")) > 0}
    def take(k, a):
        n = min(v[k][0], a); v[k][0] -= n; return a - n
    def pay(k, a):
        r = take(k, a)
        if got is not None and k == oid: got[oid] = got.get(oid, 0) + a - r
        return r
    def fifo(a, t):
        for k in v:
            if a > 0 and v[k][1] <= t: a = take(k, a)
    for x in os_:
        if x.get("type") == "debtpay":
            if x.get("alloc"):
                for a in x["alloc"]:
                    if a.get("inv") in v: pay(a["inv"], num(a.get("amt")))
            else:
                a = num(x.get("amount", x.get("total")))
                for k in v:
                    if a > 0 and v[k][1] <= num(x.get("ts")): a = pay(k, a)
        elif x.get("type") in ("refund", "warrdebt") and num(x.get("debtReduce")) > 0:   # trừ đúng HĐ được hoàn trước
            a = num(x.get("debtReduce"))
            if x.get("ref") in v: a = take(x["ref"], a)
            fifo(a, num(x.get("ts")))
    ex = sum(r[0] for r in v.values()) - cur
    for k in v:
        if ex > 0: ex = take(k, ex)
    return v[oid][0] if oid in v else 0



# ---------- APP KHO ----------
def kho_perm(c, u):
    if u.get("role") == "owner":
        return {"price": 1, "debt": 1, "cut": 1, "cancel": 1, "owner": 1}
    p = get(c, "khoperm", u["id"]) or {}
    return {k: (1 if p.get(k) else 0) for k in ("price", "debt", "cut", "cancel")}

def kho_debt_orders(c):
    al = orders(c); out = []
    cust = {x["id"]: x for x in allk(c, "customer") if not x.get("del")}
    for o in al:
        if (o.get("type") or "sale") != "sale" or num(o.get("debt")) <= 0 or not o.get("cid"):
            continue
        cu = cust.get(o["cid"])
        if not cu:
            continue
        rem = inv_rem(al, o["cid"], num(cu.get("debt")), o["id"])
        if rem <= 0.5:
            continue
        out.append({"id": o["id"], "cid": o["cid"], "cust": cu.get("name", ""),
                    "phone": cu.get("phone", ""), "total": num(o.get("total")),
                    "debt": num(o.get("debt")), "rem": round(rem),
                    "custDebt": num(cu.get("debt")), "ts": num(o.get("ts")),
                    "items": [{"name": i.get("name"), "qty": num(i.get("qty")),
                               "price": num(i.get("price"))} for i in o.get("items") or []]})
    return sorted(out, key=lambda x: -x["ts"])

def kho_bill_check(c, u, kp, doc, cache):
    # trả (doc đã chuẩn hóa, lỗi). cache: hàm lấy doc cũ theo (kind,id)
    import copy as _cp
    doc = _cp.deepcopy(doc)
    old = cache("khobill", doc["id"])
    if old and old.get("status") != "wait":
        # lối riêng: chủ tắt dấu cần kiểm kho trên phiếu đã hủy/không duyệt
        if (u.get("role") == "owner" and old.get("needCheck")
                and doc.get("needCheck") is False
                and doc.get("status") == old.get("status")):
            keep = _cp.deepcopy(old)
            keep["needCheck"] = False; keep["checkedBy"] = u.get("name")
            return keep, None
        return None, "Phiếu đã xử lí rồi"
    if doc.get("status") == "ok":
        return None, "Không tự duyệt được"
    if doc.get("status") not in ("wait", "cancel", "reject"):
        return None, "Trạng thái phiếu sai"
    if doc.get("status") in ("cancel", "reject") and not (kp.get("cancel") or kp.get("owner")):
        return None, "Không có quyền hủy / không duyệt"
    if old and doc.get("status") in ("cancel", "reject"):
        keep = _cp.deepcopy(old); keep["status"] = doc["status"]
        keep["cancelledBy" if doc["status"] == "cancel" else "rejectedBy"] = u.get("name")
        if doc.get("needCheck"):
            keep["needCheck"] = True
            keep["needCheckNote"] = str(doc.get("needCheckNote") or "")
        return keep, None
    if old:
        for k in ("by", "byId", "ts", "type"):
            doc[k] = old.get(k)
        # người giữ tiền: chỉ được chuyển thành chính mình
        if doc.get("moneyHolder") != old.get("moneyHolder"):
            if doc.get("type") == "cash" and doc.get("moneyHolder") == u.get("name"):
                doc["handLog"] = (old.get("handLog") or []) + [
                    u.get("name") + " đã nhận tiền từ " + str(old.get("moneyHolder") or old.get("by"))]
            else:
                doc["moneyHolder"] = old.get("moneyHolder")
                doc["handLog"] = old.get("handLog") or []
        else:
            doc["handLog"] = old.get("handLog") or []
        # không phải người tạo / chủ / người có quyền hủy: không đổi được nội dung phiếu
        mine = old.get("byId") == u["id"] if old.get("byId") else old.get("by") == u.get("name")
        if not (mine or kp.get("cancel") or kp.get("owner")):
            keys = ["items", "taker", "note"] + ([] if kp.get("debt") else ["cust", "phone", "debtOrder", "debtPickedBy"])
            for k in keys:
                doc[k] = _cp.deepcopy(old.get(k))
    else:
        if doc.get("type") not in ("cash", "debt"):
            return None, "Loại phiếu sai"
        doc["by"] = u.get("name"); doc["byId"] = u["id"]
        doc["moneyHolder"] = u.get("name") if doc["type"] == "cash" else ""
        doc["handLog"] = []
    if not str(doc.get("taker") or "").strip():
        return None, "Thiếu người lấy hàng"
    if doc.get("type") == "debt":
        if not str(doc.get("cust") or "").strip() or not str(doc.get("phone") or "").strip():
            return None, "Thiếu tên khách hoặc số điện thoại"
        if not (kp.get("debt") or kp.get("owner")):
            if old:
                doc["debtOrder"] = old.get("debtOrder") or ""
                doc["debtPickedBy"] = old.get("debtPickedBy") or ""
            else:
                doc["debtOrder"] = ""; doc["debtPickedBy"] = ""
        elif doc.get("debtOrder") and doc.get("debtOrder") != (old or {}).get("debtOrder"):
            o = get(c, "order", doc["debtOrder"])
            if not o or o.get("rm") or (o.get("type") or "sale") != "sale" or not o.get("cid"):
                return None, "Đơn nợ cũ không hợp lệ"
            doc["debtPickedBy"] = u.get("name")
    items = doc.get("items") or []
    if not old:
        for i in items:
            for sop in i.get("segOps") or []:
                sd = cache("khoseg", sop.get("pid")) or {}
                if sop.get("id") not in (sd.get("applied") or []):
                    return None, "Đoạn cắt chưa được Box nhận, phiếu chưa lưu được"
    if not items:
        return None, "Phiếu không có hàng"
    old_items = (old or {}).get("items") or []
    if doc.get("type") == "debt":
        debt_cust(c, doc)
    pool = list(old_items)
    for i in items:
        pr = get(c, "product", i.get("pid"))
        if not pr or pr.get("del"):
            return None, "Hàng không tồn tại: " + str(i.get("name") or i.get("pid"))
        if num(i.get("qty")) <= 0:
            return None, "Số lượng phải lớn hơn 0: " + str(i.get("name"))
        # ghép với dòng cũ theo mặt hàng + số lượng, không theo thứ tự
        ids = [s.get("id") for s in i.get("segOps") or []]
        oi = next((x for x in pool if x.get("pid") == i.get("pid") and num(x.get("qty")) == num(i.get("qty"))
                   and [s.get("id") for s in x.get("segOps") or []] == ids), None) \
            or next((x for x in pool if x.get("pid") == i.get("pid")), None)
        if oi:
            pool.remove(oi)
        i["orig"] = num(oi.get("orig")) if oi and oi.get("orig") else num(pr.get("price"))
        if not (kp.get("price") or kp.get("owner")):
            i["price"] = num(oi.get("price")) if oi else i["orig"]
        if num(i.get("price")) <= 0:
            return None, "Giá phải lớn hơn 0: " + str(i.get("name"))
    stamp_src(c, items, old_items)
    doc["needCheck"] = bool((old or {}).get("needCheck"))
    doc["total"] = round(sum(num(i.get("qty")) * num(i.get("price")) for i in items))
    return doc, None

def kho_segop_apply(c, u, kp, doc, segdoc, cache_bills, src=None):
    # Bán: mỗi đoạn thêm vào phải cắt ra được từ một tấm lấy đi riêng.
    # Hoàn: chỉ gửi mã lần cắt, máy chủ tự tra và trả đúng đoạn.
    import copy as _cp
    sd = _cp.deepcopy(segdoc) if segdoc else {"id": doc.get("pid"), "segs": [], "log": [], "applied": []}
    if doc["id"] in (sd.get("applied") or []):
        return sd, None
    segs = sd.get("segs") or []
    by_id = {s.get("id"): s for s in segs}
    ops = sd.get("ops") or {}
    if doc.get("src") == "undo":
        rec = ops.get(doc.get("undoOf"))
        if not rec:
            return None, "Không thấy lần cắt này ở Box, cần chủ kiểm kho"
        if rec.get("undone"):
            if rec.get("undone") == doc["id"]:
                return sd, None
            return None, "Lần cắt này đã hoàn rồi"
        if not (rec.get("byId") == u["id"] or kp.get("cancel") or kp.get("owner")):
            return None, "Chỉ người cắt hoặc người có quyền hủy mới hoàn được"
        bills = {b["id"]: b for b in allk(c, "khobill")}
        for b in cache_bills:
            bills[b["id"]] = b
        for b in bills.values():
            if b.get("status") != "ok":
                continue
            for it in b.get("items") or []:
                if any(s.get("id") == doc.get("undoOf") for s in it.get("segOps") or []):
                    return None, "Phiếu đã duyệt rồi, không hoàn đoạn được"
        for a in rec.get("add") or []:
            cur = by_id.get(a.get("id"))
            if not cur or abs(num(cur.get("len")) - num(a.get("len"))) > 0.001 or \
               abs(num(cur.get("khuyet")) - num(a.get("khuyet"))) > 0.001:
                return None, "Đoạn dư đã bị cắt tiếp, cần chủ kiểm kho"
        rm = {a.get("id") for a in rec.get("add") or []}
        sd["segs"] = [s for s in segs if s.get("id") not in rm] + _cp.deepcopy(rec.get("remove") or [])
        rec["undone"] = doc["id"]; ops[doc["undoOf"]] = rec; sd["ops"] = ops
        log = doc.get("log") or ""
    else:
        remove = doc.get("remove") or []
        if len({r.get("id") for r in remove}) != len(remove):
            return None, "Một tấm bị khai hai lần"
        for r in remove:
            cur = by_id.get(r.get("id"))
            if not cur:
                return None, "Tấm/đoạn đã bị người khác cắt hoặc sửa, tải lại sổ rồi cắt lại"
            if abs(num(cur.get("len")) - num(r.get("len"))) > 0.001 or \
               abs(num(cur.get("khuyet")) - num(r.get("khuyet"))) > 0.001 or \
               (cur.get("status") or "ok") != (r.get("status") or "ok"):
                return None, "Tấm/đoạn đã thay đổi, tải lại sổ rồi cắt lại"
        add = doc.get("add") or []
        if len({a.get("id") for a in add}) != len(add):
            return None, "Đoạn thêm vào bị trùng mã"
        for a in add:
            if num(a.get("len")) <= 0:
                return None, "Độ dài đoạn phải lớn hơn 0"
            if num(a.get("khuyet")) < 0 or num(a.get("khuyet")) >= num(a.get("len")):
                return None, "Đầu khuyết phải ngắn hơn cả cuộn"
            if a.get("id") in by_id and a.get("id") not in [r.get("id") for r in remove]:
                return None, "Đoạn đã có trong sổ"
        if doc.get("src") != "manual" and doc.get("pid") != (get(c, "khoset", "cut") or {}).get("xaBig"):
            top = max([num(r.get("khuyet")) for r in remove] or [0])
            if any(num(a.get("khuyet")) > top + 0.001 for a in add):
                return None, "Hàng này cắt bán không tạo đầu khuyết"
        if doc.get("src") != "manual":
            for r in remove:
                if (by_id[r.get("id")].get("status") or "ok") != "ok":
                    return None, "Tấm đã đánh hỏng, không bán được"
            # bán hàng: ghép cặp từng đoạn thêm vào với một tấm lấy đi riêng
            pool = [(num(r.get("len")), num(r.get("khuyet"))) for r in remove]
            if doc.get("from"):   # đoạn khuyết cắt từ sổ cuộn chuyển sang
                rec0 = ((src or {}).get("ops") or {}).get(doc["from"])
                if not rec0 or rec0.get("byId") != u["id"] or rec0.get("undone") \
                        or rec0.get("xfer") not in (None, doc["id"]):
                    return None, "Không thấy lần cắt đoạn khuyết, tải lại sổ rồi cắt lại"
                pool += [(num(r.get("khuyet")), 0) for r in rec0.get("remove") or [] if num(r.get("khuyet")) > 0]
                if doc.get("half") and len(rec0.get("add") or []) < len(rec0.get("remove") or []):
                    # bán 60cm lấy hết chiều dài cuộn: nửa còn lại chuyển sang sổ 60cm
                    pool += [(num(r.get("len")) - num(r.get("khuyet")), 0) for r in rec0.get("remove") or []]
                rec0["xfer"] = doc["id"]
            for a in sorted(add, key=lambda x: -num(x.get("len"))):
                if (a.get("status") or "ok") != "ok":
                    return None, "Đoạn bán thêm vào sổ phải là đoạn dùng được"
                cand = [r for r in pool
                        if num(a.get("len")) <= r[0] + 0.001
                        and num(a.get("len")) - num(a.get("khuyet")) <= r[0] - r[1] + 0.001]
                if not cand:
                    return None, "Đoạn thêm vào không cắt ra được từ tấm đã lấy đi"
                pool.remove(min(cand))
        rm = {r.get("id") for r in remove}
        sd["segs"] = [s for s in segs if s.get("id") not in rm] + _cp.deepcopy(add)
        if doc.get("src") != "manual":
            ops[doc["id"]] = {"remove": _cp.deepcopy(remove), "add": _cp.deepcopy(add),
                              "by": u.get("name"), "byId": u["id"], "ts": now(), "undone": ""}
            if len(ops) > 300:   # giữ lại lần cắt chưa gắn phiếu
                done = {s.get("id") for b in allk(c, "khobill") if b.get("status") == "ok"
                        for it in b.get("items") or [] for s in it.get("segOps") or []}
                for k in [k for k, v in ops.items() if k in done or v.get("undone")][:len(ops) - 300]:
                    ops.pop(k)
                while len(ops) > 1000:
                    ops.pop(next(iter(ops)))
            sd["ops"] = ops
        log = doc.get("log") or ""
    if log:
        sd["log"] = ([log] + (sd.get("log") or []))[:50]
    sd["applied"] = ((sd.get("applied") or []) + [doc["id"]])[-200:]
    return sd, None


def kho_move(c, items):
    # xả đôi: phần tồn 1m2 / 60cm đổi thêm ngoài dòng hàng (đầu khuyết còn dính cuộn chỉ ghi ở sổ đoạn)
    xa, move = get(c, "khoset", "cut") or {}, {}
    big, small = xa.get("xaBig"), xa.get("xaSmall")
    if not (big and small):
        return move
    def total(segs, cut):
        return sum(num(s.get("len")) - (num(s.get("khuyet")) if cut else 0) for s in segs or [])
    def change(sop):
        pid = sop.get("pid")
        rec = ((get(c, "khoseg", pid) or {}).get("ops") or {}).get(sop.get("id")) or sop
        return total(rec.get("add"), pid == big) - total(rec.get("remove"), pid == big)
    for i in items or []:
        pid, sops = sk(i), i.get("segOps") or []
        if pid not in (big, small) or not any(x.get("pid") == big for x in sops):
            continue
        for sop in sops:
            p = sop.get("pid")
            if p == small or (p == big and pid == small):
                move[p] = round(move.get(p, 0) + change(sop), 3)
        if pid == small:   # không trừ 60cm theo dòng hàng, chỉ theo đoạn rời đã lấy
            move[small] = round(move.get(small, 0) + num(i.get("qty")), 3)
    return move

def kho_bill_of(c, o):
    b = get(c, "khobill", str(o.get("id"))[1:]) if str(o.get("id")).startswith("K") else None
    return b if b and b.get("orderId") == o.get("id") else None

def order_move(c, o):
    if "khoMove" in o:
        return o["khoMove"]
    b = kho_bill_of(c, o)   # hóa đơn duyệt trước bản sửa: tính lại từ phiếu kho
    return kho_move(c, b.get("items")) if b else {}

def same_segs(have, want):
    for a in want:
        x = have.get(a.get("id"))
        if not x or abs(num(x.get("len")) - num(a.get("len"))) > 0.001 \
                or abs(num(x.get("khuyet")) - num(a.get("khuyet"))) > 0.001 \
                or (x.get("status") or "ok") != (a.get("status") or "ok"):
            return False
    return True

def kho_seg_flip(c, o, redo=False):
    # xóa hóa đơn kho: hoàn sổ đoạn; khôi phục hóa đơn: trừ lại. Đoạn đã cắt tiếp thì giữ nguyên, báo kiểm kho
    b = kho_bill_of(c, o)
    if not b:
        return
    mark, bad = "order:" + str(o["id"]), []
    items = b.get("items") or []
    for it in items if redo else list(reversed(items)):
        sops = it.get("segOps") or []
        if not sops:
            continue
        docs, ok = {}, True
        for sop in sops if redo else list(reversed(sops)):
            pid = sop.get("pid")
            sd = docs.get(pid) or get(c, "khoseg", pid) or {}
            rec = (sd.get("ops") or {}).get(sop.get("id"))
            if not rec or rec.get("undone") != (mark if redo else ""):
                ok = False
                break
            out, back = (rec["remove"], rec["add"]) if redo else (rec["add"], rec["remove"])
            if not same_segs({s.get("id"): s for s in sd.get("segs") or []}, out):
                ok = False
                break
            gone = {s.get("id") for s in out}
            sd["segs"] = [s for s in sd.get("segs") or [] if s.get("id") not in gone] + [dict(s) for s in back]
            rec["undone"] = "" if redo else mark
            docs[pid] = sd
        if ok:
            for sd in docs.values():
                sd["log"] = ([("Trừ lại" if redo else "Hoàn") + " đoạn theo hóa đơn " + str(o["id"])] + (sd.get("log") or []))[:50]
                put(c, "khoseg", sd)
        else:
            bad.append(str(it.get("name")))
    if bad:
        b["needCheck"] = True
        b["needCheckNote"] = ("Khôi phục" if redo else "Xóa") + " hóa đơn, sổ đoạn giữ nguyên, cần kiểm: " + ", ".join(bad)
        b["ver"] = int(num(b.get("ver"))) + 1
        put(c, "khobill", b)

def kho_h(c, u, op, d):
    kp = kho_perm(c, u)
    if op == "kho_pull":
        bills = sorted(allk(c, "khobill"), key=lambda x: -num(x.get("ts")))[:300]
        held = {}   # hàng đang giữ trong phiếu bị ẩn: chỉ gửi số lượng, không lộ khách hay nợ
        if not (kp.get("debt") or kp.get("owner")):
            def mine(b):
                return b.get("type") != "debt" or b.get("byId") == u["id"] \
                    or (not b.get("byId") and b.get("by") == u.get("name"))
            for b in allk(c, "khobill"):
                if b.get("status") == "wait" and not mine(b):
                    for it in b.get("items") or []:
                        held[sk(it)] = round(held.get(sk(it), 0) + num(it.get("qty")), 3)
                    for pid, q in kho_move(c, b.get("items")).items():
                        held[pid] = round(held.get(pid, 0) - q, 3)
            bills = [b for b in bills if mine(b)]
        return 200, {"me": pub(u), "perm": kp, "loose": loose_cuts(c) if kp.get("owner") else [],
            "product": [(p if can(u, "cost") else strip_cost_product(p))
                        for p in allk(c, "product") if not p.get("del")],
            "category": allk(c, "category"),
            "debtOrders": kho_debt_orders(c) if (kp.get("debt") or kp.get("owner")) else [],
            "bills": bills, "held": held, "segs": allk(c, "khoseg"),
            "set": get(c, "khoset", "cut") or {},
            "groups": get(c, "khoset", "groups"), "link": link_map(c),
            "pend": cut_pending(c),
            "staff": [pub(s) for s in allk(c, "staff") if not s.get("del")]
                     if u.get("role") == "owner" else [],
            "perms": allk(c, "khoperm") if u.get("role") == "owner" else []}
    if op == "kho_push":
        import copy as _cp
        docs = d.get("docs") or []
        groups = {}
        for x in docs:
            groups.setdefault(x.get("pkg") or x.get("qid") or str(id(x)), []).append(x)
        cache = {}
        def cache_get(kind, _id):
            if (kind, _id) in cache:
                return _cp.deepcopy(cache[(kind, _id)])
            return get(c, kind, _id)
        results = {}
        for pkg, xs in groups.items():
            snap = _cp.deepcopy(cache)
            err = culprit = None
            for x in sorted(xs, key=lambda z: 0 if z.get("kind") == "khosegop" else 1):
                k, doc = x.get("kind"), x.get("doc") or {}
                culprit = x
                if k not in ("khobill", "khosegop", "khoperm", "khoset") or not doc.get("id"):
                    err = "Mục gửi lên không hợp lệ"; break
                if k == "khoperm" and u.get("role") != "owner":
                    err = "Chỉ chủ mới sửa quyền kho"; break
                if k == "khoset" and not (kp.get("cut") or kp.get("owner")):
                    err = "Không có quyền cài đặt cắt"; break
                if k == "khoset" and doc["id"] in ("groups", "link") and u.get("role") != "owner":
                    err = "Chỉ chủ mới sửa nhóm hàng và liên kết phụ kiện"; break
                if k == "khobill":
                    old, qid = cache_get("khobill", doc["id"]), x.get("qid")
                    seen = (old or {}).get("qids") or []
                    if qid and qid in seen:   # gói gửi lại do mất phản hồi: đã ghi rồi
                        continue
                    ver = int(num((old or {}).get("ver")))
                    stale = old and old.get("status") == "wait" and int(num(doc.get("ver"))) != ver
                    doc, err = kho_bill_check(c, u, kp, doc, cache_get)
                    if not err and stale:
                        err = "Phiếu đã được máy khác sửa, xem lại rồi làm lại"
                    if not err and doc.get("status") == "wait":
                        bs = {b["id"]: b for b in allk(c, "khobill")}
                        bs.update({i: v for (kk, i), v in cache.items() if kk == "khobill"})
                        err = cut_check(c, doc, bs.values(), lambda p: cache_get("khoseg", p))
                    if err:
                        break
                    doc["ver"] = ver + 1
                    doc["qids"] = (seen + [qid])[-20:]
                    cache[("khobill", doc["id"])] = doc
                elif k == "khosegop":
                    if doc.get("src") == "manual" and not (kp.get("cut") or kp.get("owner")):
                        err = "Không có quyền sửa sổ đoạn"; break
                    if not get(c, "product", doc.get("pid")):
                        err = "Hàng của sổ đoạn không tồn tại"; break
                    big = None
                    if doc.get("from"):
                        xa = cache_get("khoset", "cut") or {}
                        if not xa.get("xaBig") or doc.get("pid") != xa.get("xaSmall"):
                            err = "Cặp xả đôi không đúng"; break
                        big = cache_get("khoseg", xa["xaBig"])
                    sd, err = kho_segop_apply(c, u, kp, doc, cache_get("khoseg", doc.get("pid")),
                        [v for (kk, _), v in cache.items() if kk == "khobill"], big)
                    if err:
                        break
                    if big:
                        cache[("khoseg", big["id"])] = big
                    cache[("khoseg", doc["pid"])] = sd
                else:
                    cache[(k, doc["id"])] = doc
            if err:
                cache = snap
                for x in xs:
                    results[x.get("qid")] = {"ok": False, "reason": err, "bad": x is culprit}
            else:
                for x in xs:
                    results[x.get("qid")] = {"ok": True}
        for (k, _id), doc in cache.items():
            put(c, k, doc)
        c.commit()
        rej = [q for q, r in results.items() if not r["ok"]]
        return 200, {"ok": True, "results": results, "rej": rej}
    if op == "kho_approve":
        if u.get("role") != "owner":
            return 403, {"error": "Chỉ chủ mới duyệt phiếu kho"}
        b = get(c, "khobill", d.get("id"))
        if not b:
            return 404, {"error": "Không thấy phiếu"}
        if b.get("status") == "ok":
            return 200, {"ok": True, "dup": True, "orderId": b.get("orderId")}
        if b.get("status") != "wait":
            return 400, {"error": "Phiếu không còn chờ duyệt"}
        if not (b.get("items") or []):
            return 400, {"error": "Phiếu không có hàng"}
        if int(num(d.get("ver"), -1)) != int(num(b.get("ver"))):
            return 409, {"error": "Phiếu vừa được sửa, xem lại số tiền rồi duyệt lại"}
        for i in b["items"]:
            unit = str((get(c, "product", i.get("pid")) or {}).get("unit") or "").strip().lower()
            if i.get("segOps") and i.get("unit") == "m" and unit not in ("", "m", "mét", "met", "md", "m dài", "mét dài"):
                return 400, {"error": "Phiếu cũ tính sai đơn vị (%s): hủy rồi tạo lại" % i.get("name")}
        err = cut_check(c, b, allk(c, "khobill"), lambda p: get(c, "khoseg", p))
        if err and not get(c, "order", "K" + str(b["id"])):
            return 400, {"error": err}
        if b.get("type") == "debt":
            debt_cust(c, b)
        items = []
        for i in b.get("items") or []:
            pr = get(c, "product", i.get("pid"))
            if not pr or pr.get("del"):
                return 400, {"error": "Hàng không còn tồn tại: " + str(i.get("name"))}
            if num(i.get("qty")) <= 0 or num(i.get("price")) <= 0:
                return 400, {"error": "Số lượng và giá phải lớn hơn 0: " + str(i.get("name"))}
            line = ({"pid": i.get("pid"), "name": i.get("name") or pr.get("name", ""),
                          "qty": num(i.get("qty")), "price": num(i.get("price")),
                          "amt": round(num(i.get("qty")) * num(i.get("price"))),
                          "cost": num(pr.get("cost"))})
            if i.get("src"):
                line["src"] = i["src"]
                line["cost"] = num((get(c, "product", i["src"]) or {}).get("cost"))
            p0 = num(i.get("orig"))
            if p0 > 0 and abs(line["price"] - p0) >= 1:   # giá đã sửa: hóa đơn gạch giá cũ / ẩn giá tăng
                line.update(em="p", p0=p0, p0u="")
            items.append(line)
        # chặn duyệt quá tồn: chỉ cho âm kho khi chủ xác nhận (allowNeg)
        need = {}
        for i in items:
            need[sk(i)] = need.get(sk(i), 0) + i["qty"]
        move = kho_move(c, b.get("items"))
        short = []
        for pid in {**need, **move}:
            pr = get(c, "product", pid)
            if not pr:
                continue
            q = round(need.get(pid, 0) - move.get(pid, 0), 3)
            if pr.get("track") and q > 0 and q > num(pr.get("stock")) + 0.0001:
                short.append("%s: còn %g, phiếu lấy %g" % (pr.get("name", pid), num(pr.get("stock")), q))
        if short and d.get("allowNeg") is not True and not get(c, "order", "K" + str(b["id"])):
            return 409, {"error": "Thiếu tồn. " + "; ".join(short)}
        total = round(sum(i["amt"] for i in items)); ts = now()
        why = "Bổ sung từ phiếu kho #" + str(b["id"])[-6:].upper() + \
              ((" · người lấy: " + b["taker"]) if b.get("taker") else "")
        if b.get("type") == "debt":
            old = get(c, "order", b.get("debtOrder"))
            if not old or old.get("rm"):
                return 400, {"error": "Đơn nợ cũ không còn, sửa phiếu chọn đơn khác"}
            cu = get(c, "customer", old.get("cid"))
            if not cu or cu.get("del"):
                return 400, {"error": "Khách của đơn nợ không còn"}
            oid = "K" + str(b["id"])
            if get(c, "order", oid):
                return 200, {"ok": True, "dup": True, "orderId": oid}
            for it in items:   # ghi trên dòng hàng để in ra còn thấy
                it["note"] = "Bổ sung cho đơn " + str(old["id"])
            owed = num(cu.get("debt"))
            cu["debt"] = round(owed + total, 2)
            o = {"id": oid, "type": "sale", "ts": ts, "mt": ts, "items": items,
                 "disc": 0, "total": total, "debt": total, "oldDebt": owed, "totalDebt": cu["debt"],
                 "pay": {"m": "debt", "got": 0},
                 "sid": b.get("byId", ""), "sname": b.get("by", ""), "cid": cu["id"],
                 "cname": cu.get("name", ""), "cphone": cu.get("phone", ""), "caddr": cu.get("addr", ""),
                 "note": why}
            stamp(o, None); put(c, "order", o); put(c, "customer", cu)
        else:
            oid = "K" + str(b["id"])
            if get(c, "order", oid):
                return 200, {"ok": True, "dup": True, "orderId": oid}
            o = {"id": oid, "type": "sale", "ts": ts, "mt": ts, "items": items,
                 "disc": 0, "total": total, "debt": 0,
                 "pay": {"m": "cash", "got": total}, "m0": "cash",
                 "sname": b.get("by", ""), "cname": b.get("cust", ""),
                 "cphone": b.get("phone", ""),
                 "note": "Phiếu kho #" + str(b["id"])[-6:].upper() +
                         ((" · người lấy: " + b["taker"]) if b.get("taker") else "")}
            stamp(o, None); put(c, "order", o)
        if move:
            o["khoMove"] = move
            put(c, "order", o)
        for pid, q in move.items():
            add_stock(c, pid, q)
        for i in items:
            add_stock(c, sk(i), -i["qty"])
        b["status"] = "ok"; b["approvedBy"] = u.get("name")
        b["orderId"] = oid; b["total"] = total
        put(c, "khobill", b); c.commit()
        return 200, {"ok": True, "orderId": oid, "total": total}
    return 404, {"error": "Không hỗ trợ"}

def pay_fix(o):
    # chỉ đọc, không ghi gì: trả về các trường thanh toán đã chuẩn hóa, None nếu sai
    pay0 = dict(o.get("pay") or {})
    parts = pay0.get("parts")
    if parts is None:
        return {}
    clean, paid = [], 0.0
    for part in parts:
        method = str(part.get("m") or "")
        amount = round(num(part.get("amt")), 2)
        if method not in ("cash", "bank", "card") or amount < 0:
            return None
        if amount:
            clean.append({"m": method, "amt": amount})
            paid += amount
    debt0 = max(0.0, round(num(o.get("total")) - paid, 2))
    if paid > num(o.get("total")) + 0.01 or abs(num(o.get("debt"), debt0) - debt0) > 0.01:
        return None
    pay0["parts"] = clean
    pay0["m"] = "split" if len({x["m"] for x in clean}) > 1 else (clean[0]["m"] if clean else "debt")
    pay0["got"] = paid
    return {"pay": pay0, "debt": debt0}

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

    if op.startswith("ab_"):
        if u.get("role") not in ("owner", "manager"):
            return 403, {"error": "Chỉ chủ và quản lý được dùng nguồn dữ liệu A/B"}
        global ACTIVE
        if op == "ab_status":
            return 200, AB.status()
        if op == "ab_preview":
            r = AB.preview_merge()
            return (200 if r.get("ok") else 400), r
        if op in ("ab_build", "ab_to_b"):
            if AB.state.get("active") == "A":
                sync_tick(AB.usb_dir)   # chép bản USB mới nhất về A trước khi tạo/chuyển B
            ok, msg = AB.build_b(reason="manual") if op == "ab_build" else AB.switch_to_b()
            out = {"ok": ok, "msg": msg, "status": AB.status()}
            if ok and op == "ab_to_b":
                ACTIVE = AB.db_b_path()
                out["restored"] = AB.epoch_of(ACTIVE)
            return (200 if ok else 400), out
        if op == "ab_escape":
            if u.get("role") != "owner":
                return 403, {"error": "Chỉ chủ mới được bấm thoát hiểm bỏ B"}
            ok, msg = AB.escape_b()
            out = {"ok": ok, "msg": msg, "status": AB.status()}
            if ok:
                ACTIVE = DB; sync_tick(AB.usb_dir); out["restored"] = AB.epoch_of(DB)
            return (200 if ok else 400), out
        if op == "ab_to_a":
            ok, msg = AB.switch_to_a_and_merge()
            out = {"ok": ok, "msg": msg, "status": AB.status()}
            if ok:
                ACTIVE = DB
                sync_tick(AB.usb_dir)   # chép A đã gộp sang USB/pos.db
                out["restored"] = AB.epoch_of(DB)
            return (200 if ok else 400), out
        return 404, {"error": "Không hỗ trợ"}
    if op.startswith("kho_"):
        return kho_h(c, u, op, d)
    if AB.state.get("active") == "B" and op in ("erase",):
        return 400, {"error": "Đang dùng nguồn B: quay về A trước khi xóa phiếu/khôi phục"}

    if op == "push":
        # Serialize read/validate/write across threads and separate server processes.
        c.execute("BEGIN IMMEDIATE")
        ep = epoch(c)
        rep = restore_epoch(c)
        if rep and str(d.get("restoreEpoch", "")) != rep:
            return 409, {"error": "Dữ liệu trên Box vừa được khôi phục", "restored": ep}
        if ep and str(d.get("epoch", "")) != ep and epoch_kind(c) != "ab":
            return 409, {"error": "Dữ liệu trên Box vừa được khôi phục", "restored": ep}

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
        # người có quyền bảo hành / sản phẩm cần tên NCC, nhưng không được thấy công nợ
        out["supplier"] = allk(c, "supplier", since) if can(u, "buy") else \
            [{k: v for k, v in s.items() if k != "debt"} for s in allk(c, "supplier", since)] if (can(u, "warr") or can(u, "prod")) else []
        out["log"] = allk(c, "log", since) if can(u, "log") else []
        out["po"] = allk(c, "po", since) if can(u, "buy") else []
        out["cnth"] = [cnth_view(u, k) for k in allk(c, "cnth", since)] if (can(u, "count") or can(u, "stock")) else []
        for k in ("cash", "warr", "wsup"):
            out[k] = allk(c, k, since) if can(u, KPERM[k]) else []
        out["ord"] = allk(c, "ord", since) if can(u, "sell") else []
        out_ep = epoch(c)
        return 200, {"now": mark, "docs": out, "epoch": out_ep, "epochKind": epoch_kind(c), "restoreEpoch": restore_epoch(c),
                     "link": link_map(c)}

    if op == "erase":
        return erase(c, u, d)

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
        in_docs = {(x.get("kind"), str(x["doc"].get("id"))): x["doc"] for x in d.get("docs", [])
                   if isinstance(x.get("doc"), dict)}
        for o in d.get("orders", []):
            if not isinstance(o, dict) or not o.get("id"):
                continue
            typ = o.get("type") or "sale"
            need = "invedit" if o.get("purge") else "refund" if typ == "refund" else ("debt" if typ == "debtpay" else ("buy" if typ in ("purchase", "suppay", "supret") else ("warr" if typ == "supwarr" else "sell")))
            if not can(u, need):
                res.setdefault("rej", []).append(str(o["id"]))
                res["denied"] += 1
                continue
            old_o = get(c, "order", o["id"])
            if typ in ("sale", "refund") and not o.get("purge"):
                base = old_o
                if typ == "refund" and not base and o.get("ref"):
                    base = get(c, "order", o["ref"])
                stamp_src(c, o.get("items"), base.get("items") if base and base.get("st") != "order" else None)
            if AB.state.get("active") == "B" and not old_o and (o.get("rev") or o.get("rm") or o.get("purge")):
                res.setdefault("held", []).append(str(o["id"])); continue
            if get(c, "purged", o["id"]):   # đã xóa hẳn: máy khác gửi lại cũng bỏ qua
                res["skipped"] += 1
                continue
            if o.get("purge"):
                if not old_o:   # đã xóa vĩnh viễn ở lần gửi trước
                    res["skipped"] += 1
                    continue
                if "baseMt" in o and num(o.get("baseMt")) != num(old_o.get("mt")):
                    res.setdefault("stale", []).append(str(o["id"]))
                    res.setdefault("rej", []).append(str(o["id"]))
                    res["denied"] += 1
                elif (old_o.get("type") or "sale") == "sale" and old_o.get("st") != "order":
                    purge_order(c, old_o)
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
            if not o.get("rm") and (not old_o or (typ == "sale" and changed)):
                why = check_order(c, u, o, typ, old_o, in_docs)
                if why:
                    res.setdefault("why", {})[str(o["id"])] = why
                    res.setdefault("rej", []).append(str(o["id"]))
                    res["denied"] += 1
                    continue
            if typ == "sale" and not o.get("rm") and (not old_o or changed):
                # Kiểm tra trước mọi thay đổi tồn kho/công nợ của bản hóa đơn cũ.
                # Khi sửa HĐ, cộng trả số lượng của HĐ cũ vào tồn khả dụng để tính đúng.
                need = {}
                for it in o.get("items") or []:
                    pid = str(sk(it) or "")
                    pr0 = get(c, "product", pid) if pid else None
                    if pr0 and pr0.get("track"):
                        need[pid] = need.get(pid, 0) + num(it.get("qty"))
                old_back = {}
                if old_o and not old_o.get("rm") and (old_o.get("type") or "sale") == "sale":
                    for it in old_o.get("items") or []:
                        pid = str(sk(it) or "")
                        old_back[pid] = old_back.get(pid, 0) + num(it.get("qty"))
                short = []
                for pid, qty in need.items():
                    pr0 = get(c, "product", pid) or {}
                    available = num(pr0.get("stock")) + old_back.get(pid, 0)
                    if old_o and old_o.get("rm"):   # khôi phục hóa đơn xả đôi
                        available += num(order_move(c, old_o).get(pid))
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
                # Kiểm tra thanh toán TRƯỚC khi cộng trả tồn / trừ nợ của hóa đơn cũ.
                if not o.get("rm") and pay_fix(o) is None:
                    res.setdefault("rej", []).append(str(o["id"]))
                    res["denied"] += 1
                    continue
                oldcost = {x.get("pid"): x.get("cost") for x in old_o.get("items") or [] if "cost" in x}
                back = not old_o.get("rm")
                for it in (old_o.get("items") or []) if back else []:
                    pr0 = get(c, "product", sk(it)) if sk(it) else None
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
                mv = order_move(c, old_o)
                if mv:
                    o = dict(o, khoMove=mv)
                if bool(o.get("rm")) != bool(old_o.get("rm")):
                    for pid, q in mv.items():
                        add_stock(c, pid, -q if o.get("rm") else q)
                    kho_seg_flip(c, old_o, redo=not o.get("rm"))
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
                fix = pay_fix(o2)
                if fix is None:
                    res.setdefault("rej", []).append(str(o2["id"]))
                    res["denied"] += 1
                    continue
                o2.update(fix)
            if typ in ("sale", "refund") and not o2.get("rm"):
                sg = 1 if typ == "refund" else -1
                hist = {}
                if typ == "refund" and o2.get("ref"):
                    for x in (get(c, "order", o2["ref"]) or {}).get("items") or []:
                        hist[x.get("pid") or x.get("name")] = num(x.get("cost"))
                for it in items:
                    pr = get(c, "product", sk(it)) if sk(it) else None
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
                if typ == "supwarr":   # máy không thấy công nợ NCC: Box tự ghi nợ trước/sau
                    o2["dbf"] = num(sp.get("debt"))
                    o2["daf"] = round(o2["dbf"] + delta, 2)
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
            gone = None
            if cust and cust.get("del"):
                gone, cust = cust, None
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
                if gone and add > 0:   # máy khác đã xóa khách lúc hết nợ: khôi phục để không mất nợ
                    cust = gone
                    cust.pop("del", None)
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
            if typ == "sale" and old_o and bool(o2.get("rm")) != bool(old_o.get("rm")):
                if o2.get("rm"):
                    o2["rm"] = dict(o2["rm"], adj=1)
                    shift_closes(c, cash_rows(old_o), cash_rows(o2))
                elif old_o["rm"].get("adj"):   # hóa đơn xóa từ bản cũ chưa chỉnh kỳ chốt thì giữ nguyên
                    shift_closes(c, cash_rows(old_o), cash_rows(o2))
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
                    # người thực hiện là tài khoản gửi, không cho ghi thay tên người khác
                    if doc.get("uid") != u["id"]:
                        doc["un"] = "%s (ghi tên: %s)" % (u.get("name"), doc.get("un") or "?")
                        doc["uid"] = u["id"]
                    doc["ts"] = min(num(doc.get("ts")) or now(), now())
                    put(c, "log", doc)
                continue
            if k not in KPERM or not can(u, KPERM[k]):
                res.setdefault("rej", []).append(k + ":" + str(doc["id"]))
                res["denied"] += 1
                continue
            old = get(c, k, doc["id"])
            if k == "ord" and (doc.get("done") or {}).get("inv") in res.get("stock_conflict", []) + list(res.get("why", {})):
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
            why = check_adjust(c, u, a)
            if why:
                bad_aid = str(a.get("aid") or a.get("pid") or "?")
                res.setdefault("why", {})["adjust:" + bad_aid] = why
                res.setdefault("adjust_rej", []).append(bad_aid)
                res.setdefault("rej", []).append("adjust:" + bad_aid)
                res["denied"] += 1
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
            ways = pay_ways(c)
            if d.get("pm"):
                all_o = [o for o in all_o if pay_cls(ways.get(o.get("id"))) == d.get("pm")]
            all_o.sort(key=lambda o: -num(o.get("ts")))
            size = max(1, min(100, int(d.get("size") or 20)))
            total = len(all_o)
            pages = max(1, (total + size - 1) // size)
            page = max(1, min(pages, int(d.get("page") or 1)))
            s0 = (page - 1) * size
            return 200, {"items": [dict(vis(u, x), pw=ways.get(x.get("id"))) for x in all_o[s0:s0 + size]], "total": total,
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

        if t == "tonsat":
            # Trang phân tích tôn/sắt thép: CHỈ ĐỌC. Cần cả quyền báo cáo và xem giá vốn.
            if not (can(u, "report") and can(u, "cost")):
                return 403, {"error": "Bạn không có quyền xem phân tích tôn, sắt thép"}
            cats_all = {x["id"]: x for x in allk(c, "category") if x.get("id")}
            def eff_cat(cid):
                # Nhóm hiệu lực: leo lên cha gần nhất chưa bị xóa; không có thì None.
                seen = set()
                while cid and cid in cats_all and cid not in seen:
                    seen.add(cid)
                    if not cats_all[cid].get("del"):
                        return cid
                    cid = cats_all[cid].get("parent")
                return None
            cats_out, seen_other = [], [False]
            for x in allk(c, "category"):
                if x.get("del") or not x.get("id"):
                    continue
                par = eff_cat(x.get("parent"))
                if par == x["id"]:
                    par = None
                cats_out.append({"id": x["id"], "name": x.get("name") or x["id"],
                                 "parent": par})
            def other_cat():
                if not seen_other[0]:
                    seen_other[0] = True
                    cats_out.append({"id": "__other",
                                     "name": "Nhóm khác / chưa phân nhóm",
                                     "parent": None})
                return "__other"
            prods_out, prod_ids = [], set()
            for p in allk(c, "product"):
                if not p.get("id"):
                    continue
                prod_ids.add(p["id"])
                prods_out.append({
                    "pid": p["id"], "name": p.get("name") or p["id"],
                    "cat": eff_cat(p.get("cat")) or other_cat(),
                    "unit": p.get("unit") or "chưa ghi đơn vị",
                    "stock": 0 if p.get("del") or p.get("track") is False
                             else num(p.get("stock")),
                    "cost": num(p.get("cost"))})
            rec = {}
            def add(ts, it, in_qty=0, in_amt=0, out_qty=0, out_amt=0, out_cost=0):
                ts = num(ts)
                if ts <= 0:
                    return
                pid = it.get("pid") or ("name:" + str(it.get("name") or "?"))
                if pid not in prod_ids:
                    prod_ids.add(pid)
                    prods_out.append({
                        "pid": pid, "name": it.get("name") or pid,
                        "cat": other_cat(),
                        "unit": it.get("u") or "chưa ghi đơn vị",
                        "stock": 0, "cost": num(it.get("cost"))})
                day = int((ts + 7 * 3600000) // 86400000) * 86400000 - 7 * 3600000
                a = rec.setdefault((day, pid), [0, 0, 0, 0, 0])
                a[0] += in_qty; a[1] += in_amt; a[2] += out_qty
                a[3] += out_amt; a[4] += out_cost
            # Bán / hoàn / hoàn bảo hành: dùng lại sales() như báo cáo POS
            # (đơn rm đã bị orders() loại; hoàn bảo hành tính như phiếu hoàn).
            sel, _prods, _ids = sales(c, None)
            for o, sg, its in sel:
                for i in its:
                    q = num(i.get("qty"))
                    add(o.get("ts"), i, out_qty=sg * q,
                        out_amt=sg * line_amt(i),
                        out_cost=sg * num(i.get("cost")) * q)
            # Nhập ròng: cộng phiếu purchase, trừ phiếu trả NCC supret
            # theo ngày trả. orders(c) đã loại phiếu rm.
            for o in orders(c):
                typ = o.get("type")
                if typ not in ("purchase", "supret"):
                    continue
                sg = -1 if typ == "supret" else 1
                for i in o.get("items") or []:
                    add(o.get("ts"), i, in_qty=sg * num(i.get("qty")),
                        in_amt=sg * line_amt(i))
            recs = [[day, pid] + [round(v, 3) for v in vals]
                    for (day, pid), vals in sorted(rec.items())]
            return 200, {"cats": cats_out, "products": prods_out, "recs": recs}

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
                   if p.get("track") and not p.get("del") and num(p.get("min")) > 0 and num(p.get("stock")) <= num(p.get("min")) and (ids is None or p.get("cat") in ids)]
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

        if t in ("backups", "restore", "rsundo") and AB.state.get("active") == "B":
            return 400, {"error": "Đang dùng nguồn B: quay về A trước khi khôi phục"}
        if t in ("backups", "restore", "rsundo"):
            if u.get("role") != "owner":
                return 403, {"error": "Chỉ chủ được khôi phục"}
            if t == "backups":
                n = undo_new(c)
                return 200, {"rows": bk_list(), "usb": bk_folder() is not None, "undo": None if n is None else {"n": n}}
            try:
                restore(c, str(d.get("name", "")), t == "rsundo")
            except (OSError, sqlite3.Error) as e:
                return 400, {"error": "Không khôi phục được: %s" % e}
            return 200, {"ok": True}
        if t == "backup":
            if u.get("role") != "owner":
                return 403, {"error": "Chỉ chủ xem được"}
            return 200, {} if BK["usb"] is None else dict(BK)
    return 404, {"error": "Không hỗ trợ"}

#!/usr/bin/env python3
# Máy chủ đồng bộ Quản Lý Hóa Đơn Pro - chỉ dùng thư viện có sẵn của Python 3
import json, os, re, shutil, socket, threading, time, zipfile
from urllib.parse import unquote
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

PORT = int(os.environ.get("PORT", 8080))
POLL = float(os.environ.get("POLL", 5))
BASE = os.path.dirname(os.path.abspath(__file__))
LOCAL = os.path.join(BASE, "data")          # bộ nhớ Box: lưu tạm + meta.json
META = os.path.join(LOCAL, "meta.json")
USB = None                                   # thư mục trên USB khi đang cắm
LOCK = threading.RLock()
FAILS = {}                                   # ip -> (số lần sai PIN, lúc sai cuối)
FILE_RE = re.compile(r"(\d+)_(orig|stamped)\.txt")
os.makedirs(LOCAL, exist_ok=True)

class Offline(Exception):
    pass

def read_meta(p):
    with open(p, encoding="utf-8") as f:
        m = json.load(f)
    if not isinstance(m, dict) or not all(k in m for k in ("pin", "delTs", "items")):
        raise ValueError("meta sai cấu trúc")
    return m

def load():
    if os.path.exists(META):
        try:
            return read_meta(META)
        except (ValueError, OSError):
            # hỏng: lấy bản dự phòng trên USB, tuyệt đối không coi là rỗng rồi ghi đè
            if USB:
                try:
                    bak = os.path.join(USB, "meta.json")
                    m = read_meta(bak)
                    shutil.copyfile(META, META + ".bad")
                    shutil.copyfile(bak, META)
                    return m
                except (ValueError, OSError):
                    pass
            raise RuntimeError("meta.json bị hỏng, hãy cắm USB có bản dự phòng")
    return {"pin": "0000", "delTs": [], "items": {}}

def save(m):
    tmp = META + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, META)
    if USB:                                  # bản sao meta trên USB để dự phòng
        try:
            shutil.copyfile(META, os.path.join(USB, "meta.json"))
        except OSError:
            pass

def fname(ts, kind):
    return "%d_%s.txt" % (int(ts), kind)

def find_file(ts, kind):
    for d in (USB, LOCAL):
        if d:
            p = os.path.join(d, fname(ts, kind))
            if os.path.exists(p):
                return p
    return None

def rm(p):
    try:
        os.remove(p)
    except OSError:
        pass

def write_file(ts, kind, text):
    """Ghi lên USB nếu đang cắm, lỗi thì lưu tạm trên Box."""
    global USB
    n = fname(ts, kind)
    if USB:
        try:
            tmp = os.path.join(USB, n + ".tmp")
            with open(tmp, "w") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())   # ép ghi xuống ổ trước khi báo đã nhận
            os.replace(tmp, os.path.join(USB, n))
            rm(os.path.join(LOCAL, n))
            return
        except OSError as e:
            print("USB ghi lỗi, chuyển sang lưu tạm trên Box:", e)
            USB = None
    tmp = os.path.join(LOCAL, n + ".tmp")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())   # ép ghi xuống ổ trước khi báo đã nhận
    os.replace(tmp, os.path.join(LOCAL, n))

def drop_files(ts):
    for k in ("orig", "stamped"):
        for d in (USB, LOCAL):
            if d:
                rm(os.path.join(d, fname(ts, k)))

# ---------- USB ----------
def find_usb():
    # Android mới chặn liệt kê /storage: dùng đường dẫn do termux-setup-storage tạo sẵn
    # (~/storage/external-N trỏ thẳng vào thư mục của Termux trên USB; rút USB thì không còn mở được)
    if not os.environ.get("USB_PATH"):
        home = os.path.expanduser("~/storage")
        for i in range(1, 5):
            r = os.path.join(home, "external-%d" % i)
            if not os.path.isdir(r):
                continue
            c = os.path.join(r, "HoaDonData")
            try:
                os.makedirs(c, exist_ok=True)
                t = os.path.join(c, ".w")
                with open(t, "w") as f:
                    f.write("1")
                os.remove(t)
                return c
            except OSError:
                continue
    roots = []
    env = os.environ.get("USB_PATH")
    if env:
        roots.append((env, False))
    try:
        for n in sorted(os.listdir("/storage")):
            if n not in ("emulated", "self"):
                roots.append((os.path.join("/storage", n), True))
    except OSError:
        pass
    for r, need_mount in roots:
        if not os.path.isdir(r) or (need_mount and not os.path.ismount(r)):
            continue
        for sub in (("Android", "data", "com.termux", "files", "HoaDonData"), ("HoaDonData",)):
            c = os.path.join(r, *sub)
            try:
                os.makedirs(c, exist_ok=True)
                t = os.path.join(c, ".w")
                with open(t, "w") as f:
                    f.write("1")
                os.remove(t)
                return c
            except OSError:
                continue
    return None

def purge_usb():
    if not USB:
        return
    dels = set(load()["delTs"])
    try:
        names = os.listdir(USB)
    except OSError:
        return
    for fn in names:
        m = FILE_RE.fullmatch(fn)
        if m and int(m.group(1)) in dels:
            rm(os.path.join(USB, fn))

def migrate():
    """Chép dữ liệu tạm từ Box sang USB, đủ dung lượng mới xóa bản trên Box."""
    moved = 0
    try:
        names = sorted(os.listdir(LOCAL))
    except OSError:
        return 0
    for fn in names:
        mt = FILE_RE.fullmatch(fn)
        if not mt:
            continue
        with LOCK:
            if not USB:
                return moved
            src, dst = os.path.join(LOCAL, fn), os.path.join(USB, fn)
            if int(mt.group(1)) in load()["delTs"]:
                rm(src)
                continue
            try:
                shutil.copyfile(src, dst + ".tmp")
                if os.path.getsize(dst + ".tmp") != os.path.getsize(src):
                    raise OSError("sai kích thước")
                os.replace(dst + ".tmp", dst)
                os.remove(src)
                moved += 1
            except OSError as e:
                print("Chép sang USB lỗi, giữ lại trên Box:", e)
                rm(dst + ".tmp")
                return moved
    return moved

def on_usb_attached():
    with LOCK:
        purge_usb()
        try:
            shutil.copyfile(META, os.path.join(USB, "meta.json"))
        except OSError:
            pass
    n = migrate()
    print("USB đã cắm: %s | đã chuyển %d tệp từ Box sang USB" % (USB, n))

def watcher():
    global USB
    while True:
        try:
            time.sleep(POLL)
            u = find_usb()
            with LOCK:
                changed = u != USB
                USB = u
            if changed:
                if u:
                    try:
                        on_usb_attached()
                    except Exception as e:
                        print("Lỗi xử lý USB:", e)
                else:
                    print("USB đã rút: dữ liệu mới sẽ lưu tạm trên Box")
            import pos_api
            if hasattr(pos_api, "sync_tick"):
                pos_api.sync_tick(u)        # cập nhật USB & chạy lịch tạo nguồn B lúc 01:00
            pos_api.backup_tick(u)          # sao lưu dữ liệu bán hàng sang USB
        except Exception as e:
            print("Watcher lỗi:", e)
            time.sleep(POLL)

# ---------- sao lưu lên Google Drive ----------
def cloud_invoices():
    """Nén meta.json + mọi hóa đơn (USB và phần tạm trên Box) rồi tải lên."""
    import pos_api
    usb = USB
    if not usb:                      # hóa đơn nằm trên USB: thiếu USB thì không tạo bản thiếu
        return
    files = {}
    for d in (usb, LOCAL):
        for fn in os.listdir(d):
            if FILE_RE.fullmatch(fn):
                files[fn] = os.path.join(d, fn)
    with LOCK:
        m = load()
        if not m["items"] and not files:
            return
        meta = json.dumps(m, ensure_ascii=False)
    os.makedirs(pos_api.CLOUD_TMP, exist_ok=True)
    z = os.path.join(pos_api.CLOUD_TMP, "hoadon.zip")
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr("meta.json", meta)
        dels = set(m["delTs"])
        for fn, p in files.items():
            if int(FILE_RE.fullmatch(fn).group(1)) not in dels:
                out.write(p, fn)
    pos_api.cloud_put("ghoadon", "SaoLuuHoaDon", "hoadon", ".zip", z, len(m["items"]) + len(files))
    os.remove(z)

def cloud_loop():
    import pos_api
    done = {}
    while True:
        time.sleep(60)
        try:
            remotes = pos_api.rclone("listremotes").split()
        except Exception:
            continue                  # chưa cài rclone
        for name, job in (("gpos", pos_api.cloud_pos), ("ghoadon", cloud_invoices)):
            if name + ":" not in remotes or time.time() - done.get(name, 0) < pos_api.CLOUD_EVERY:
                continue
            try:
                if name == "ghoadon" and not USB:
                    continue
                job()
                done[name] = time.time()
                print("Drive: đã xử lý sao lưu", name)
            except Exception as e:
                print("Sao lưu Drive lỗi (%s), sẽ thử lại:" % name, e)
                done[name] = time.time() - pos_api.CLOUD_EVERY + 600   # thử lại sau 10 phút

def status():
    with LOCK:
        m = load()
        try:
            pend = len([f for f in os.listdir(LOCAL) if FILE_RE.fullmatch(f)])
        except OSError:
            pend = 0
        out = {"usb": bool(USB), "usbPath": USB, "items": len(m["items"]), "pendingFiles": pend,
               "freeBoxMB": shutil.disk_usage(LOCAL).free // 1048576}
        if USB:
            try:
                out["freeUsbMB"] = shutil.disk_usage(USB).free // 1048576
            except OSError:
                pass
        return out

# ---------- gộp lịch sử (phải khớp với index.html) ----------
def fnv(t):
    h, b = 2166136261, t.encode("utf-16-le", "surrogatepass")
    for i in range(0, len(b), 2):
        h = ((h ^ (b[i] | b[i + 1] << 8)) * 16777619) & 0xffffffff
    return h

def log_key(l):
    r = re.match(r"\[(\d\d):(\d\d) (\d\d)/(\d\d)/(\d{4})\]", l)
    return (r[5], r[4], r[3], r[1], r[2]) if r else ("",) * 5

def merge_logs(a, b):
    """Gộp hai lịch sử: giữ đủ mọi dòng, dòng trùng chỉ giữ một, xếp theo giờ."""
    left, out = list(a), list(a)
    for l in b:
        if l in left:
            left.remove(l)
        else:
            out.append(l)
    return sorted(out, key=log_key)

def pay_state(logs, fallback=False):
    act, seen = [], False   # các lần trả còn hiệu lực: (mã, mã máy)
    for l in logs:
        dev = re.search(r"\(ID: (\w+)\)", l)
        dev = dev[1] if dev else ""
        tag = re.search(r" #(\w+)(?: \^([\w,]*))?$", l)
        if "] Đã thanh toán" in l:
            seen = True
            act.append((tag[1] if tag else "c%08x" % fnv(l), dev))
        elif "] Hoàn tác" in l:
            seen = True
            if tag:                      # chỉ hủy đúng những lần máy đó đã thấy
                gone = (tag[2] or "").split(",")
                act = [x for x in act if x[0] not in gone]
            elif act:                    # dòng cũ: hủy lần trả gần nhất, ưu tiên cùng máy
                same = [i for i, x in enumerate(act) if x[1] == dev]
                act.pop(same[-1] if same else -1)
    return bool(act) if seen else bool(fallback)

def log_hash(it):
    logs = it.get("logs") or []
    return "%d-%08x-%d" % (len(logs), sum(map(fnv, logs)) & 0xffffffff, bool(it.get("paid")))

# ---------- đồng bộ ----------
def do_sync(d):
    with LOCK:
        m = load()
        dels = set(m["delTs"])
        for x in d.get("delTs", []):
            try:
                dels.add(int(x))
            except (ValueError, TypeError):
                pass
        for ts in dels:
            if m["items"].pop(str(ts), None) is not None:
                drop_files(ts)
        m["delTs"] = sorted(dels)
        cl = {}
        for x in d.get("items", []):
            try:
                ts = int(x["ts"])
                if ts not in dels:
                    cl[ts] = (x.get("h"), int(x.get("n", 0)))
            except (KeyError, ValueError, TypeError):
                pass
        up = [t for t in cl if str(t) not in m["items"]]
        down, offline = [], 0
        for t, it in m["items"].items():
            try:
                ti = int(t)
            except ValueError:
                continue
            if ti in cl:
                h, n = cl[ti]
                same = h == log_hash(it) if h else n == len(it.get("logs") or [])
                if not same:            # khác nội dung: gửi lên để gộp, rồi tải bản gộp về
                    up.append(ti)
                    down.append(ti)
            elif find_file(ti, "orig"):
                down.append(ti)
            else:
                offline += 1
        save(m)
        return {"delTs": m["delTs"], "up": up, "down": down, "offline": offline}

def put_item(ts, d):
    meta = d["meta"]
    if int(meta["ts"]) != ts:
        raise ValueError("ts không khớp")
    with LOCK:
        m = load()
        if ts in m["delTs"]:
            return {"ok": True, "skipped": "đã xóa"}
        old = m["items"].get(str(ts))
        meta["logs"] = meta.get("logs") or []
        if old:
            meta["logs"] = merge_logs(old.get("logs") or [], meta["logs"])
        meta["paid"] = pay_state(meta["logs"], meta.get("paid") or (old or {}).get("paid"))
        write_file(ts, "orig", d["orig"])
        if not meta["paid"]:
            drop_files_kind(ts, "stamped")
        elif d.get("stamped"):
            write_file(ts, "stamped", d["stamped"])
        m["items"][str(ts)] = {k: meta.get(k) for k in ("b", "k", "s", "dt", "ts", "paid", "logs")}
        save(m)
        return {"ok": True, "where": "usb" if USB else "box"}

def drop_files_kind(ts, kind):
    for d in (USB, LOCAL):
        if d:
            rm(os.path.join(d, fname(ts, kind)))

def get_item(ts):
    with LOCK:
        it = load()["items"].get(str(ts))
        if not it:
            return None
        po = find_file(ts, "orig")
        if not po:
            raise Offline("Tờ này đang nằm trên USB, hãy cắm USB vào Box")
        out = {"meta": it, "stamped": None}
        with open(po) as f:
            out["orig"] = f.read()
        ps = find_file(ts, "stamped")
        if ps:
            with open(ps) as f:
                out["stamped"] = f.read()
        return out

def pin_check(ip, pin):
    """Sai 10 lần thì khóa máy đó 60 giây."""
    with LOCK:
        n, t = FAILS.get(ip, (0, 0))
        if time.time() - t > 60:
            n = 0
        if n >= 10:
            return 429, {"error": "Sai PIN quá nhiều lần, chờ 1 phút"}
        if pin != load()["pin"]:
            FAILS[ip] = (n + 1, time.time())
            return 403, {"error": "Sai mã PIN"}
        FAILS.pop(ip, None)
        return None

def set_pin(d):
    with LOCK:
        m = load()
        if str(d.get("old", "")) != m["pin"]:
            return 403, {"error": "PIN cũ không đúng"}
        new = str(d.get("new", "")).strip()
        if len(new) < 4:
            return 400, {"error": "PIN mới phải từ 4 ký tự"}
        m["pin"] = new
        save(m)
        return 200, {"pin": new}

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a):
        pass
    def send_(self, code, obj=None, raw=None, ctype="application/json; charset=utf-8"):
        body = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Pin")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
    def body(self):
        n = int(self.headers.get("Content-Length", 0))
        if n > 200 * 1024 * 1024:
            raise ValueError("Dữ liệu quá lớn")
        if n == 0:
            return {}
        return json.loads(self.rfile.read(n) or b"{}")
    def denied(self):
        bad = pin_check(self.client_address[0], unquote(self.headers.get("X-Pin", "")))
        if bad:
            self.send_(*bad)
        return bool(bad)
    def do_OPTIONS(self):
        self.send_(204, raw=b"")
    def do_HEAD(self):
        self.do_GET()
    def do_GET(self):
        p = self.path.split("?")[0]
        try:
            if p in ("/pos", "/pos.html"):
                with open(os.path.join(BASE, "pos.html"), "rb") as f:
                    return self.send_(200, raw=f.read(), ctype="text/html; charset=utf-8")
            if p in ("/kho", "/kho.html"):
                with open(os.path.join(BASE, "kho.html"), "rb") as f:
                    return self.send_(200, raw=f.read(), ctype="text/html; charset=utf-8")
            if p in ("/tonsat", "/tonsat.html"):
                with open(os.path.join(BASE, "tonsat.html"), "rb") as f:
                    return self.send_(200, raw=f.read(), ctype="text/html; charset=utf-8")
            if p in ("/", "/index.html"):
                with open(os.path.join(BASE, "index.html"), "rb") as f:
                    return self.send_(200, raw=f.read(), ctype="text/html; charset=utf-8")
            if p == "/api/ping":
                return self.send_(200, {"ok": True})
            if p == "/api/status":
                return self.send_(200, status())
            if p.startswith("/api/item/"):
                if self.denied():
                    return
                try:
                    ts = int(p.rsplit("/", 1)[1])
                except ValueError:
                    return self.send_(400, {"error": "Mã tờ không hợp lệ"})
                r = get_item(ts)
                return self.send_(200, r) if r else self.send_(404, {"error": "Không có tờ này"})
            self.send_(404, {"error": "Không tìm thấy"})
        except Offline as e:
            self.send_(503, {"error": str(e)})
        except Exception as e:
            self.send_(500, {"error": str(e)})
    def do_POST(self):
        p = self.path.split("?")[0]
        try:
            d = self.body()
            if p.startswith("/api/pos/"):
                import pos_api
                c, r = pos_api.handle(p, d, self.client_address[0])
                return self.send_(c, r)
            if (p == "/api/sync" or p.startswith("/api/item/")) and self.denied():
                return
            if p == "/api/sync":
                return self.send_(200, do_sync(d))
            if p == "/api/pin":
                bad = pin_check(self.client_address[0], str(d.get("old", "")))
                if bad:
                    return self.send_(*bad)
                c, r = set_pin(d)
                return self.send_(c, r)
            if p.startswith("/api/item/"):
                try:
                    ts = int(p.rsplit("/", 1)[1])
                except ValueError:
                    return self.send_(400, {"error": "Mã tờ không hợp lệ"})
                return self.send_(200, put_item(ts, d))
            self.send_(404, {"error": "Không tìm thấy"})
        except Exception as e:
            self.send_(500, {"error": str(e)})

def my_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "IP-của-Box"

if __name__ == "__main__":
    USB = find_usb()
    if not os.path.exists(META) and USB and os.path.exists(os.path.join(USB, "meta.json")):
        try:
            shutil.copyfile(os.path.join(USB, "meta.json"), META)
            print("Đã khôi phục dữ liệu danh sách từ USB")
        except OSError as e:
            print("Không khôi phục được meta từ USB:", e)
    if USB:
        try:
            on_usb_attached()
        except Exception as e:
            print("Lỗi khởi tạo USB:", e)
    else:
        print("Chưa thấy USB: dữ liệu mới sẽ lưu tạm trên Box")
    import pos_api
    pos_api.sync_tick(USB)          # chọn đúng pos.db trước khi nhận yêu cầu
    threading.Thread(target=watcher, daemon=True).start()
    threading.Thread(target=cloud_loop, daemon=True).start()
    print("Máy chủ hóa đơn đang chạy: http://%s:%d" % (my_ip(), PORT))
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()

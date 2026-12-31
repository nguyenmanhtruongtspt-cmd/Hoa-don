#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pos_ab.py - Quản lý kiến trúc 2 nguồn dữ liệu A (Gốc) và B (Tinh gọn trên USB).

Nguyên tắc bất biến:
1. Nguồn A (data/pos.db) là nguồn gốc, KHÔNG BAO GIỜ bị xóa hay ghi đè khi tạo B.
2. Nguồn B (USB/pos_b.db) được tạo bằng cách snapshot nhất quán từ A, lọc bỏ ~9/10
   hóa đơn bán tiền mặt đã hoàn thành, đã thanh toán đủ, không nợ, không có bảo hành/
   hoàn trả/ràng buộc nghiệp vụ. Giữ lại ~1/10 mới nhất + 100% hóa đơn có ràng buộc.
3. Mọi thay đổi phát sinh trong lúc đang dùng B được ghi vào ab_changelog trong B.
4. Khi quay về A, hệ thống backup A trước, sau đó merge từng bản ghi trong ab_changelog
   vào A (idempotent, chống trùng lặp), kiểm tra toàn vẹn rồi mới chuyển về A.
5. Tự động tạo B lúc 01:00 sáng (giờ Việt Nam, UTC+7) nếu đang ở nguồn A và có USB.
   Có cơ chế chạy bù nếu Box mất điện lúc 01:00 sáng.
"""

import hashlib
import random
import json
import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

# Múi giờ Việt Nam (UTC+7)
VN_TZ = timezone(timedelta(hours=7))

# Ngưỡng dung lượng trống tối thiểu trên USB (MB)
MIN_USB_FREE_MB = 500

LOCK = threading.RLock()


def now_vn():
    return datetime.now(VN_TZ)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def check_integrity(db_path):
    """Chạy PRAGMA integrity_check trên file SQLite."""
    con = sqlite3.connect(db_path, timeout=30)
    try:
        res = con.execute("PRAGMA integrity_check").fetchone()
        return res and res[0] == "ok"
    finally:
        con.close()


def sqlite_backup(src_path, dst_path):
    """Sao lưu nhất quán SQLite bằng Backup API (an toàn ngay cả khi đang có kết nối)."""
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    tmp = dst_path + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    src = sqlite3.connect(src_path, timeout=30)
    dst = sqlite3.connect(tmp, timeout=30)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    if not check_integrity(tmp):
        os.remove(tmp)
        raise RuntimeError("Bản backup không vượt qua kiểm tra toàn vẹn (integrity_check)")
    os.replace(tmp, dst_path)
    return sha256_file(dst_path)


class ABManager:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.db_a = os.path.join(data_dir, "pos.db")
        self.state_file = os.path.join(data_dir, "ab_state.json")
        self.backup_dir = os.path.join(data_dir, "ab_backups")
        os.makedirs(self.backup_dir, exist_ok=True)
        self.usb_dir = None
        self._load_state()

    def _default_state(self):
        return {
            "active": "A",              # "A" hoặc "B"
            "last_build_ts": 0,         # timestamp tạo B gần nhất
            "last_build_day": "",       # YYYY-MM-DD (giờ VN)
            "last_build_ok": False,
            "last_build_msg": "Chưa từng tạo B",
            "last_build_sha": "",
            "last_stats": {},           # thống kê lọc của B gần nhất
            "last_backup_path": "",
            "last_backup_ts": 0,
            "last_switch_ts": 0,
            "b_session_start": 0,       # thời điểm bắt đầu dùng B
            "history": [],              # 50 sự kiện gần nhất
        }

    def _load_state(self):
        with LOCK:
            if os.path.exists(self.state_file):
                try:
                    with open(self.state_file, encoding="utf-8") as f:
                        s = json.load(f)
                    d = self._default_state()
                    d.update(s)
                    self.state = d
                    return
                except Exception:
                    pass
            self.state = self._default_state()

    def _save_state(self):
        with LOCK:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_file)

    def _log(self, event, detail=""):
        with LOCK:
            self.state["history"].insert(0, {
                "ts": int(time.time() * 1000),
                "time": now_vn().strftime("%d/%m/%Y %H:%M:%S"),
                "event": event,
                "detail": detail,
            })
            self.state["history"] = self.state["history"][:50]
            self._save_state()

    def set_usb(self, usb_dir):
        with LOCK:
            self.usb_dir = usb_dir

    def a_main_path(self):
        """Bản A chính nằm trên USB (pos.db); Box chỉ là bản dự phòng."""
        if self.usb_dir:
            p=os.path.join(self.usb_dir,"pos.db")
            if os.path.exists(p): return p
        return self.db_a
    def _meta(self,path,k):
        try:
            c=sqlite3.connect(path,timeout=10)
            try:
                r=c.execute("SELECT v FROM sync_meta WHERE k=?",(k,)).fetchone(); return r[0] if r else ""
            finally: c.close()
        except sqlite3.Error: return ""
    def changelog_count(self):
        pb=self.db_b_path()
        if not pb or not os.path.exists(pb): return 0
        try:
            c=sqlite3.connect(pb,timeout=10)
            try: return c.execute("SELECT COUNT(*) FROM ab_changelog").fetchone()[0]
            except sqlite3.Error: return 0
            finally: c.close()
        except sqlite3.Error: return 0
    def export_changelog(self):
        """Chép sổ ghi chép B sang Box ngay sau mỗi giao dịch."""
        pb=self.db_b_path()
        if self.state.get("active")!="B" or not pb or not os.path.exists(pb): return None
        dst=os.path.join(self.data_dir,"ab_changelog_backup.db"); tmp=dst+".tmp"
        if os.path.exists(tmp): os.remove(tmp)
        src=sqlite3.connect(pb,timeout=30); out=sqlite3.connect(tmp,timeout=30)
        try:
            out.execute("CREATE TABLE ab_changelog(seq INTEGER PRIMARY KEY,ts INTEGER,tbl TEXT,rec_id TEXT,op TEXT,payload TEXT)")
            out.execute("CREATE TABLE sync_meta(k TEXT PRIMARY KEY,v)")
            try: rows=src.execute("SELECT seq,ts,tbl,rec_id,op,payload FROM ab_changelog ORDER BY seq").fetchall()
            except sqlite3.Error: rows=[]
            out.executemany("INSERT INTO ab_changelog VALUES(?,?,?,?,?,?)",rows)
            out.execute("INSERT OR REPLACE INTO sync_meta VALUES('ab_session',?)",(self._meta(pb,"ab_session"),))
            out.commit()
        finally: out.close(); src.close()
        os.replace(tmp,dst); return dst
    def db_b_path(self):
        if not self.usb_dir:
            return None
        return os.path.join(self.usb_dir, "pos_b.db")

    def active_db(self):
        """Trả về đường dẫn DB đang hoạt động (A hoặc B)."""
        with LOCK:
            if self.state["active"] == "B":
                pb = self.db_b_path()
                if pb and os.path.exists(pb):
                    return pb
            return self.db_a

    def usb_free_mb(self):
        if not self.usb_dir or not os.path.exists(self.usb_dir):
            return 0
        try:
            return shutil.disk_usage(self.usb_dir).free // 1048576
        except OSError:
            return 0

    def ensure_changelog_table(self, db_path):
        """Đảm bảo bảng ab_changelog tồn tại trong DB B."""
        con = sqlite3.connect(db_path, timeout=30)
        try:
            con.execute("""
                CREATE TABLE IF NOT EXISTS ab_changelog (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    tbl TEXT NOT NULL,
                    rec_id TEXT NOT NULL,
                    op TEXT NOT NULL,
                    payload TEXT
                )
            """)
            # Ghi mọi thay đổi của bảng docs ngay trong cùng giao dịch ghi dữ liệu.
            # tbl = docs.kind, payload = docs.data (JSON của bản ghi).
            for name in ("ab_log_ins", "ab_log_upd", "ab_log_del"):
                con.execute("DROP TRIGGER IF EXISTS " + name)
            con.execute("""CREATE TRIGGER ab_log_ins AFTER INSERT ON docs BEGIN
                INSERT INTO ab_changelog(ts,tbl,rec_id,op,payload)
                VALUES(CAST(strftime('%s','now') AS INTEGER)*1000, NEW.kind, NEW.id, 'upsert', NEW.data);
            END""")
            con.execute("""CREATE TRIGGER ab_log_upd AFTER UPDATE ON docs BEGIN
                INSERT INTO ab_changelog(ts,tbl,rec_id,op,payload)
                VALUES(CAST(strftime('%s','now') AS INTEGER)*1000, NEW.kind, NEW.id, 'upsert', NEW.data);
            END""")
            con.execute("""CREATE TRIGGER ab_log_del AFTER DELETE ON docs BEGIN
                INSERT INTO ab_changelog(ts,tbl,rec_id,op,payload)
                VALUES(CAST(strftime('%s','now') AS INTEGER)*1000, OLD.kind, OLD.id, 'delete', NULL);
            END""")
            con.commit()
        finally:
            con.close()

    def log_change(self, tbl, rec_id, op, payload=None):
        """Ghi lại 1 thay đổi phát sinh trong phiên dùng nguồn B."""
        with LOCK:
            if self.state["active"] != "B":
                return
            pb = self.db_b_path()
            if not pb or not os.path.exists(pb):
                return
            self.ensure_changelog_table(pb)
            con = sqlite3.connect(pb, timeout=30)
            try:
                con.execute(
                    "INSERT INTO ab_changelog (ts, tbl, rec_id, op, payload) VALUES (?,?,?,?,?)",
                    (
                        int(time.time() * 1000),
                        str(tbl),
                        str(rec_id),
                        str(op),
                        json.dumps(payload, ensure_ascii=False) if payload is not None else None,
                    ),
                )
                con.commit()
            finally:
                con.close()

    # ---------- TẠO & LỌC NGUỒN B ----------
    def build_b(self, reason="manual"):
        """
        Tạo bản snapshot nhất quán từ A sang USB/pos_b.db, sau đó lọc:
        - Giữ lại 100% hóa đơn có nợ, chưa thanh toán đủ, chưa hoàn thành,
          hoặc có liên quan tới bảo hành / hoàn trả / thu nợ / ràng buộc.
        - Trong nhóm hóa đơn bán tiền mặt đã hoàn thành & thanh toán đủ còn lại,
          loại bỏ ~9/10 và giữ lại ~1/10 mới nhất.
        """
        with LOCK:
            if self.state["active"] == "B":
                return False, "Đang dùng nguồn B, không được ghi đè B. Hãy chuyển về A trước."
            if not self.usb_dir:
                return False, "Chưa cắm USB. Vui lòng cắm USB vào Box để tạo nguồn B."
            free_mb = self.usb_free_mb()
            if free_mb < MIN_USB_FREE_MB:
                return False, f"USB còn {free_mb} MB trống (cần tối thiểu {MIN_USB_FREE_MB} MB)."
            if not os.path.exists(self.db_a):
                return False, "Không tìm thấy dữ liệu gốc A (data/pos.db)."

            dst_b = self.db_b_path()
            tmp_b = dst_b + ".building"
            if os.path.exists(tmp_b):
                os.remove(tmp_b)

            try:
                # 1. Snapshot nhất quán từ A sang file tạm trên USB
                sqlite_backup(self.a_main_path(), tmp_b)

                # 2. Lọc dữ liệu trực tiếp trên file tạm B (tuyệt đối không chạm A)
                stats = self._filter_db_b(tmp_b)

                # 3. Tạo bảng changelog rỗng cho phiên dùng B sắp tới
                self.ensure_changelog_table(tmp_b)
                _c = sqlite3.connect(tmp_b, timeout=30)
                try:
                    _c.execute("DELETE FROM ab_changelog")
                    _c.execute("CREATE TABLE IF NOT EXISTS sync_meta(k TEXT PRIMARY KEY, v)")
                    _c.execute("INSERT OR REPLACE INTO sync_meta VALUES('ab_session',?)",(os.urandom(8).hex(),))
                    _c.commit()
                finally:
                    _c.close()

                # 4. Kiểm tra toàn vẹn lần cuối trước khi thay thế B cũ
                if not check_integrity(tmp_b):
                    raise RuntimeError("Kiểm tra toàn vẹn pos_b.db thất bại sau khi lọc")
                sha = sha256_file(tmp_b)

                # 5. Thay thế nguyên tử (atomic replace)
                os.replace(tmp_b, dst_b)

                today = now_vn().strftime("%Y-%m-%d")
                self.state.update({
                    "last_build_ts": int(time.time() * 1000),
                    "last_build_day": today,
                    "last_build_ok": True,
                    "last_build_msg": (
                        f"Tạo B thành công ({reason}): giữ {stats['kept_orders']}/{stats['total_orders']} đơn "
                        f"(loại {stats['dropped_cash']} đơn tiền mặt cũ)."
                    ),
                    "last_build_sha": sha,
                    "last_stats": stats,
                })
                self._log("BUILD_B_OK", self.state["last_build_msg"])
                return True, self.state["last_build_msg"]
            except Exception as e:
                if os.path.exists(tmp_b):
                    try:
                        os.remove(tmp_b)
                    except OSError:
                        pass
                msg = f"Lỗi tạo B ({reason}): {e}"
                self.state["last_build_ok"] = False
                self.state["last_build_msg"] = msg
                self._log("BUILD_B_ERR", msg)
                return False, msg

    def _filter_db_b(self, db_path):
        """Lọc trên bản B: hóa đơn là docs(kind='order'), không có bảng orders riêng."""
        con = sqlite3.connect(db_path, timeout=30)
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "docs" not in tables:
                return {"total_orders": 0, "kept_orders": 0, "dropped_cash": 0, "protected": 0}
            # Bỏ trigger/changelog thừa nếu bản sao mang theo, tránh ghi log lúc lọc
            for name in ("ab_log_ins", "ab_log_upd", "ab_log_del"):
                con.execute("DROP TRIGGER IF EXISTS " + name)
            con.commit()
            protected_ids = set()
            for kind, data_str in con.execute("SELECT kind, data FROM docs WHERE kind IN ('warr','wsup')"):
                try:
                    d = json.loads(data_str)
                    if d.get("inv"):
                        protected_ids.add(str(d["inv"]))
                except Exception:
                    pass
            rows = con.execute("SELECT id, data FROM docs WHERE kind='order'").fetchall()
            parsed = []
            for oid, data_str in rows:
                try:
                    o = json.loads(data_str)
                except Exception:
                    protected_ids.add(str(oid)); continue
                parsed.append((oid, o))
                if (o.get("type") or "sale") in ("refund", "debtpay", "warrdebt", "suppay", "supret", "supwarr", "purchase"):
                    for k in ("ref", "inv", "orig"):
                        if o.get(k):
                            protected_ids.add(str(o[k]))
                    for r in o.get("rows") or []:
                        if isinstance(r, dict) and r.get("inv"):
                            protected_ids.add(str(r["inv"]))
            eligible, protected = [], 0
            for oid, o in parsed:
                if str(oid) in protected_ids:
                    protected += 1; continue
                if (o.get("type") or "sale") != "sale" or o.get("rm") or o.get("st") == "order":
                    protected += 1; continue
                try:
                    debt = float(o.get("debt") or 0); total = float(o.get("total") or 0)
                except (TypeError, ValueError):
                    protected += 1; continue
                pay = o.get("pay") or {}
                if debt > 0 or pay.get("m") != "cash":
                    protected += 1; continue
                try:
                    got = float(pay.get("got") or 0) + float(o.get("deposit") or 0)
                except (TypeError, ValueError):
                    protected += 1; continue
                if total > 0 and got + 1 < total:
                    protected += 1; continue
                eligible.append((oid, total))
            # Lọc ngẫu nhiên lộn xộn theo GIÁ TRỊ: xáo trộn rồi bỏ dần
            # cho tới khi tổng giá trị bị bỏ đạt khoảng 9/10 tổng giá trị
            # của nhóm hóa đơn tiền mặt đủ điều kiện.
            eligible_value = sum(v for _, v in eligible)
            target_drop = eligible_value * 0.9
            shuffled = eligible[:]
            random.shuffle(shuffled)
            drop, dropped_value = [], 0.0
            for oid, v in shuffled:
                if dropped_value >= target_drop:
                    break
                drop.append(oid)
                dropped_value += v
            keep = len(eligible) - len(drop)
            if drop:
                con.execute("BEGIN")
                for i in range(0, len(drop), 400):
                    chunk = drop[i:i+400]
                    con.execute("DELETE FROM docs WHERE kind='order' AND id IN (%s)" % ",".join("?"*len(chunk)), chunk)
                con.commit()
                con.execute("VACUUM")
            return {"total_orders": len(rows), "kept_orders": len(rows)-len(drop),
                    "dropped_cash": len(drop), "protected": protected,
                    "eligible_cash": len(eligible), "kept_cash": keep,
                    "eligible_value": round(eligible_value), "dropped_value": round(dropped_value),
                    "kept_value": round(eligible_value - dropped_value)}
        finally:
            con.close()

    # ---------- BACKUP A ----------
    def backup_a(self, tag="manual"):
        ts_str = now_vn().strftime("%Y%m%d_%H%M%S")
        bak_path = os.path.join(self.backup_dir, f"pos_A_{tag}_{ts_str}.db")
        sha = sqlite_backup(self.a_main_path(), bak_path)
        try:  # giữ 5 bản sao lưu A mới nhất, tránh đầy Box
            _bks=sorted((os.path.join(self.backup_dir,n) for n in os.listdir(self.backup_dir)
                         if n.startswith("pos_A_") and n.endswith(".db")),key=os.path.getmtime,reverse=True)
            for _old in _bks[5:]:
                if _old!=bak_path: os.remove(_old)
        except OSError: pass
        self.state["last_backup_path"] = bak_path
        self.state["last_backup_ts"] = int(time.time() * 1000)
        self._save_state()
        return bak_path, sha

    def _new_epoch(self, db_path):
        """Đổi epoch để mọi máy bán tải lại toàn bộ, không giữ hóa đơn đã lọc khỏi B."""
        ep = os.urandom(8).hex()
        con = sqlite3.connect(db_path, timeout=30)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS sync_meta(k TEXT PRIMARY KEY, v)")
            con.execute("INSERT OR REPLACE INTO sync_meta VALUES('epoch', ?)", (ep,))
            con.execute("INSERT OR REPLACE INTO sync_meta VALUES('epoch_kind', 'ab')")
            con.commit()
        finally:
            con.close()
        return ep

    def epoch_of(self, db_path):
        try:
            con = sqlite3.connect(db_path, timeout=30)
            try:
                r = con.execute("SELECT v FROM sync_meta WHERE k='epoch'").fetchone()
                return r[0] if r else ""
            finally:
                con.close()
        except sqlite3.Error:
            return ""

    # ---------- CHUYỂN A -> B ----------
    def switch_to_b(self):
        with LOCK:
            if self.state["active"] == "B":
                return True, "Hệ thống đang ở nguồn B."
            try:
                bak_path, _ = self.backup_a("pre_to_B")
                ok,msg=self.build_b(reason="switch")   # tạo B mới ngay lúc chuyển
                if not ok:
                    return False, "Tạo B lỗi, vẫn ở nguồn A: "+msg
                pb=self.db_b_path(); self._new_epoch(pb)
                _old=os.path.join(self.data_dir,"ab_changelog_backup.db")
                if os.path.exists(_old): os.remove(_old)   # xóa sổ phiên trước, chỉ khi chuyển thành công
                self.state["active"]="B"; self.state["last_switch_ts"]=int(time.time()*1000)
                self.state["b_session_start"]=int(time.time()*1000)
                self._log("SWITCH_TO_B", f"Đã backup A ({os.path.basename(bak_path)}), tạo B mới và chuyển sang B.")
                return True, "Đã tạo B mới và chuyển sang nguồn dữ liệu B (USB)."
            except Exception as e:
                self._log("SWITCH_TO_B_ERR", str(e)); return False, f"Lỗi khi chuyển sang B, vẫn ở A: {e}"
    def merge_changelog_file(self, src):
        """Gộp sổ ghi chép từ 1 file (pos_b.db hoặc ab_changelog_backup.db) vào A."""
        target=self.a_main_path()
        sess=self._meta(src,"ab_session")
        _done_seq=0
        if sess and sess==self._meta(target,"ab_merged_session"):
            try: _done_seq=int(self._meta(target,"ab_merged_seq") or 0)
            except ValueError: _done_seq=0
        con_s=sqlite3.connect(src,timeout=30)
        try:
            logs=[x for x in con_s.execute("SELECT seq,tbl,rec_id,op,payload FROM ab_changelog ORDER BY seq").fetchall() if x[0]>_done_seq]
        finally: con_s.close()
        if not logs:
            return True,"Sổ này đã gộp rồi."
        bak,_=self.backup_a("pre_merge_so")
        con_a=sqlite3.connect(target,timeout=30); merged=0
        try:
            con_a.execute("BEGIN")
            row=con_a.execute("SELECT MAX(upd) FROM docs").fetchone()
            upd=max(int(time.time()*1000),(row[0] or 0)+1)
            for seq,tbl,rec_id,op,payload in logs:
                kind="order" if tbl in ("orders","order") else tbl
                if not kind: continue
                if op=="delete": con_a.execute("DELETE FROM docs WHERE kind=? AND id=?",(kind,rec_id))
                elif payload:
                    json.loads(payload)
                    con_a.execute("INSERT OR REPLACE INTO docs(kind,id,data,upd) VALUES(?,?,?,?)",(kind,rec_id,payload,upd)); upd+=1
                merged+=1
            con_a.execute("CREATE TABLE IF NOT EXISTS sync_meta(k TEXT PRIMARY KEY, v)")
            con_a.execute("INSERT OR REPLACE INTO sync_meta VALUES('ab_merged_session',?)",(sess,))
            con_a.execute("INSERT OR REPLACE INTO sync_meta VALUES('ab_merged_seq',?)",(str(logs[-1][0]) if logs else "0",))
            con_a.commit()
        except Exception:
            con_a.rollback(); raise
        finally: con_a.close()
        if target!=self.db_a: sqlite_backup(target,self.db_a)
        return True,f"Đã gộp {merged} thay đổi từ sổ ghi chép vào A."
    def escape_b(self):
        """Thoát hiểm: bỏ B quay về A, đổi tên file B để cất (giữ 3 bản)."""
        with LOCK:
            if self.state["active"]!="B": return False,"Hiện không ở nguồn B."
            pb=self.db_b_path(); kept=""; note=""
            bk=os.path.join(self.data_dir,"ab_changelog_backup.db")
            done=False
            if pb and os.path.exists(pb):      # file B trước: sổ trong B là mới nhất
                try:
                    ok2,note=self.merge_changelog_file(pb); done=True
                except Exception as e:
                    note="Không gộp được sổ trong B: "+str(e)
            if not done and os.path.exists(bk):  # B mất/hỏng mới lấy sổ chép trên Box
                try:
                    ok2,note=self.merge_changelog_file(bk)
                except Exception as e:
                    note=(note+" " if note else "")+"Không gộp được sổ trên Box: "+str(e)
            if pb and os.path.exists(pb):
                kept=os.path.join(self.usb_dir,"pos_b_bo_"+now_vn().strftime("%Y%m%d_%H%M%S")+".db")
                os.replace(pb,kept)
                olds=sorted(n for n in os.listdir(self.usb_dir) if n.startswith("pos_b_bo_") and n.endswith(".db"))
                for n in olds[:-3]:
                    try: os.remove(os.path.join(self.usb_dir,n))
                    except OSError: pass
            self._new_epoch(self.a_main_path())
            self.state["active"]="A"; self.state["last_switch_ts"]=int(time.time()*1000)
            self._log("ESCAPE_B","Bỏ B quay về A, file B cất thành "+os.path.basename(kept))
            return True,"Đã quay về A. "+note+(" File B cũ đã cất: "+os.path.basename(kept) if kept else "")
    # ---------- XEM TRƯỚC & GỘP B -> A ----------
    def preview_merge(self):
        """Dry-run: đọc ab_changelog trong B để xem trước số bản ghi sẽ gộp về A."""
        with LOCK:
            if self.state["active"] != "B":
                return {"ok": False, "error": "Hiện không ở nguồn B."}
            pb = self.db_b_path()
            if not pb or not os.path.exists(pb):
                return {"ok": False, "error": "Không tìm thấy file pos_b.db trên USB."}
            self.ensure_changelog_table(pb)
            con = sqlite3.connect(pb, timeout=30)
            try:
                rows = con.execute("SELECT tbl, op, COUNT(*) FROM ab_changelog GROUP BY tbl, op").fetchall()
                total = sum(r[2] for r in rows)
                summary = [{"tbl": r[0], "op": r[1], "count": r[2]} for r in rows]
                return {"ok": True, "total": total, "summary": summary}
            finally:
                con.close()

    def switch_to_a_and_merge(self):
        """
        Quay về A an toàn:
        1. Backup A hiện tại.
        2. Đọc toàn bộ ab_changelog từ B.
        3. Gộp (upsert) từng bản ghi vào A theo khóa chính (chống trùng lặp).
        4. Kiểm tra toàn vẹn A sau khi gộp.
        5. Chuyển active về A.
        """
        with LOCK:
            if self.state["active"] == "A":
                return True, "Hệ thống đang ở nguồn A."
            pb = self.db_b_path()
            if not pb or not os.path.exists(pb):
                return False, "Không tìm thấy pos_b.db trên USB để gộp về A."

            try:
                bak_path, _ = self.backup_a("pre_merge_A")
                self.ensure_changelog_table(pb)
                con_b = sqlite3.connect(pb, timeout=30)
                target=self.a_main_path(); con_a = sqlite3.connect(target, timeout=30)
                merged = 0
                try:
                    logs = con_b.execute(
                        "SELECT seq, tbl, rec_id, op, payload FROM ab_changelog ORDER BY seq ASC"
                    ).fetchall()
                    done=0
                    sess=self._meta(pb,"ab_session")
                    if sess and sess==self._meta(target,"ab_merged_session"):
                        try: done=int(self._meta(target,"ab_merged_seq") or 0)
                        except ValueError: done=0
                        logs=[x for x in logs if x[0]>done]
                    con_a.execute("BEGIN")
                    row = con_a.execute("SELECT MAX(upd) FROM docs").fetchone()
                    upd = max(int(time.time() * 1000), (row[0] or 0) + 1)
                    for seq, tbl, rec_id, op, payload_str in logs:
                        kind = "order" if tbl in ("orders", "order") else tbl
                        if kind == "docs":  # định dạng cũ
                            data = json.loads(payload_str) if payload_str else {}
                            kind = data.get("kind", "")
                            payload_str = json.dumps(data.get("doc", data), ensure_ascii=False)
                        if not kind:
                            continue
                        if op == "delete":
                            con_a.execute("DELETE FROM docs WHERE kind=? AND id=?", (kind, rec_id))
                        elif payload_str:
                            json.loads(payload_str)  # kiểm tra JSON hợp lệ trước khi ghi
                            con_a.execute(
                                "INSERT OR REPLACE INTO docs(kind,id,data,upd) VALUES(?,?,?,?)",
                                (kind, rec_id, payload_str, upd))
                            upd += 1
                        merged += 1
                    con_a.execute("CREATE TABLE IF NOT EXISTS sync_meta(k TEXT PRIMARY KEY, v)")
                    con_a.execute("INSERT OR REPLACE INTO sync_meta VALUES('ab_merged_session',?)",(self._meta(pb,"ab_session"),))
                    con_a.execute("INSERT OR REPLACE INTO sync_meta VALUES('ab_merged_seq',?)",(str(max(done,logs[-1][0] if logs else 0)),))
                    con_a.commit()
                except Exception:
                    con_a.rollback()
                    raise
                finally:
                    con_b.close()
                    con_a.close()

                if not check_integrity(target):
                    raise RuntimeError("Dữ liệu A lỗi integrity_check sau khi gộp. Đã giữ nguyên backup tại: " + bak_path)

                _cb=sqlite3.connect(pb,timeout=30)
                try: _cb.execute("DELETE FROM ab_changelog"); _cb.commit()
                finally: _cb.close()
                self._new_epoch(target)
                if target!=self.db_a: sqlite_backup(target,self.db_a)
                self.state["active"] = "A"
                self.state["last_switch_ts"] = int(time.time() * 1000)
                self._log("MERGE_TO_A_OK", f"Đã gộp {merged} thay đổi từ B về A (backup: {os.path.basename(bak_path)}).")
                return True, f"Đã quay về nguồn A và gộp an toàn {merged} thay đổi."
            except Exception as e:
                self._log("MERGE_TO_A_ERR", str(e))
                return False, f"Lỗi khi gộp về A: {e}"

    # ---------- TRẠNG THÁI CHO GIAO DIỆN ----------
    def status(self):
        with LOCK:
            pb = self.db_b_path()
            b_exists = bool(pb and os.path.exists(pb))
            b_size_mb = round(os.path.getsize(pb) / 1048576, 2) if b_exists else 0
            a_size_mb = round(os.path.getsize(self.db_a) / 1048576, 2) if os.path.exists(self.db_a) else 0
            return {
                "active": self.state["active"],
                "usb": bool(self.usb_dir),
                "usbPath": self.usb_dir or "",
                "usbFreeMB": self.usb_free_mb(),
                "minUsbFreeMB": MIN_USB_FREE_MB,
                "aSizeMB": a_size_mb,
                "bExists": b_exists,
                "bSizeMB": b_size_mb,
                "lastBuildTs": self.state["last_build_ts"],
                "lastBuildDay": self.state["last_build_day"],
                "lastBuildOk": self.state["last_build_ok"],
                "lastBuildMsg": self.state["last_build_msg"],
                "lastStats": self.state["last_stats"],
                "lastBackupTs": self.state["last_backup_ts"],
                "lastSwitchTs": self.state["last_switch_ts"],
                "history": self.state["history"][:20],
            }

    def tick(self):
        """Không còn lịch 01:00. Chỉ tự gộp sổ B mồ côi (Box cũ hỏng giữa phiên B)."""
        with LOCK:
            if self.state["active"]!="A" or not self.usb_dir: return
            pb=self.db_b_path()
            if not pb or not os.path.exists(pb) or not self.changelog_count(): return
            sess=self._meta(pb,"ab_session"); target=self.a_main_path()
            if sess and sess==self._meta(target,"ab_merged_session"):
                try: _done_seq=int(self._meta(target,"ab_merged_seq") or 0)
                except ValueError: _done_seq=0
                c=sqlite3.connect(pb,timeout=30)
                try: _max_seq=c.execute("SELECT COALESCE(MAX(seq),0) FROM ab_changelog").fetchone()[0]
                finally: c.close()
                if _max_seq<=_done_seq:  # mọi dòng đã gộp mới xóa sổ
                    c=sqlite3.connect(pb,timeout=30)
                    try: c.execute("DELETE FROM ab_changelog"); c.commit()
                    finally: c.close()
                    return
                # còn dòng chưa gộp: rơi xuống đường gộp sổ mồ côi bên dưới
            # Phải có A trước (USB pos.db đã được attach chép về Box, hoặc bản Drive khôi phục)
            try:
                c=sqlite3.connect(target,timeout=10); n=c.execute("SELECT COUNT(*) FROM docs").fetchone()[0]; c.close()
            except sqlite3.Error: n=0
            if not n:
                self.state["last_build_msg"]="Có sổ B chưa gộp nhưng chưa có dữ liệu A, chưa gộp."
                return
            self.state["active"]="B"  # mượn đường gộp chuẩn
            ok,msg=self.switch_to_a_and_merge()
            if not ok: self.state["active"]="A"; self._log("ORPHAN_MERGE_ERR",msg)
            else: self._log("ORPHAN_MERGE_OK",msg)

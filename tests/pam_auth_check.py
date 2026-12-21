#!/usr/bin/env python3
"""可配置 PAM 认证白名单单元测试（使用临时 Unix Socket 桩与 TestClient）。"""
from __future__ import annotations

import json
import os
import pathlib
import socketserver
import sys
import tempfile
import threading

TMP = pathlib.Path(tempfile.mkdtemp(prefix="bgpam-"))
os.environ["BG_DB"] = str(TMP / "x.db")
os.environ["BG_DATA"] = str(TMP / "data")
os.environ["BG_KB_DIR"] = str(TMP / "kb")
(TMP / "data").mkdir(parents=True, exist_ok=True)
(TMP / "kb").mkdir(parents=True, exist_ok=True)

APP_DIR = pathlib.Path(__file__).resolve().parent.parent / "app"
sys.path.insert(0, str(APP_DIR))

from fastapi.testclient import TestClient  # noqa: E402
import auth as authm  # noqa: E402
import db as dbm  # noqa: E402
import main as mainm  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, extra: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  << {extra}"))


class _StubServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _start_stub(sock_path: pathlib.Path, creds: dict[str, str]):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            raw = self.rfile.readline(4096)
            data = json.loads(raw.decode("utf-8"))
            u, p = data.get("username"), data.get("password")
            ok = isinstance(u, str) and u in creds and creds[u] == p
            self.wfile.write((json.dumps({"ok": ok}) + "\n").encode("ascii"))

    srv = _StubServer(str(sock_path), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv


def main() -> int:
    # 1. 默认未配置环境变量时 PAM 完全关闭
    os.environ.pop("BG_PAM_SOCK", None)
    os.environ.pop("BG_PAM_USERS", None)
    check("默认关闭 PAM 白名单", authm.pam_users() == set() and not authm.is_pam_user("alice"))

    # 2. 初始化测试账号：alice / bob 走 PAM，carol 仍走本地库口令
    dbm.init_db()
    with dbm.db() as conn:
        for u, role, pw, mc in [
            ("alice", "admin", "local-old-alice-pw", 1),
            ("bob", "member", "local-old-bob-pw", 1),
            ("carol", "member", "local-carol-pw", 0),
        ]:
            conn.execute(
                "INSERT INTO users(username, display_name, password_hash, role, must_change_password, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (u, u, authm.hash_password(pw), role, mc, dbm.now()),
            )

    sock_path = TMP / "pam.sock"
    srv = _start_stub(sock_path, {"alice": "sys-alice-pass", "bob": "sys-bob-pass", "carol": "sys-carol-should-ignore"})
    try:
        os.environ["BG_PAM_SOCK"] = str(sock_path)
        os.environ["BG_PAM_USERS"] = "alice, bob"

        check("白名单仅包含 alice/bob", authm.pam_users() == {"alice", "bob"})
        check("alice/bob 命中白名单、carol 未命中",
              authm.is_pam_user("alice") and authm.is_pam_user("bob") and not authm.is_pam_user("carol"))

        client = TestClient(mainm.app)

        # 3. 白名单账号用系统密码可登录，用旧库密码不可登录
        r_bad = client.post("/login", data={"username": "alice", "password": "local-old-alice-pw"}, follow_redirects=False)
        check("alice 用旧库密码被拒绝", r_bad.status_code == 200 and "不正确" in r_bad.text)

        r_ok = client.post("/login", data={"username": "alice", "password": "sys-alice-pass"}, follow_redirects=False)
        check("alice 用系统密码登录成功", r_ok.status_code == 303 and authm.SESSION_COOKIE in r_ok.cookies)

        # 4. /account 与 /admin 隐藏/拦截改密与重置
        acc = client.get("/account")
        check("/account 对 PAM 用户隐藏改密表单与待改密提示",
              acc.status_code == 200 and "站内密码表单已停用" in acc.text and "当前使用的是初始密码" not in acc.text)

        with dbm.db() as conn:
            csrf = conn.execute("SELECT csrf FROM sessions ORDER BY rowid DESC LIMIT 1").fetchone()["csrf"]
            bob_id = conn.execute("SELECT id FROM users WHERE username='bob'").fetchone()["id"]
            carol_id = conn.execute("SELECT id FROM users WHERE username='carol'").fetchone()["id"]

        r_chg = client.post("/account/password", data={
            "csrf": csrf, "old_password": "sys-alice-pass",
            "new_password": "new-password-123", "confirm": "new-password-123",
        }, follow_redirects=False)
        check("PAM 用户提交 /account/password 被拦截",
              r_chg.status_code == 303 and "err=" in r_chg.headers.get("location", ""))

        adm = client.get("/admin")
        check("/admin 标注系统密码", adm.status_code == 200 and "系统密码" in adm.text)

        r_rst_pam = client.post(f"/admin/users/{bob_id}/password", data={"csrf": csrf}, follow_redirects=False)
        check("管理员不能在站内重置 PAM 用户密码",
              r_rst_pam.status_code == 303 and "err=" in r_rst_pam.headers.get("location", ""))

        # 5. 非白名单用户 carol 仍走本地库口令（在管理员重置前用初始口令，重置后用新口令）
        client_c = TestClient(mainm.app)
        r_carol_sys = client_c.post("/login", data={"username": "carol", "password": "sys-carol-should-ignore"}, follow_redirects=False)
        check("carol 用系统密码被拒（不走 PAM）", r_carol_sys.status_code == 200)
        r_carol_db = client_c.post("/login", data={"username": "carol", "password": "local-carol-pw"}, follow_redirects=False)
        check("carol 用本地库密码登录成功", r_carol_db.status_code == 303)

        r_rst_local = client.post(f"/admin/users/{carol_id}/password", data={"csrf": csrf}, follow_redirects=False)
        check("管理员仍可重置非 PAM 用户密码",
              r_rst_local.status_code == 303 and "new_password=" in r_rst_local.headers.get("location", ""))

        # 6. 临时回退开关：仅 bob 允许回退本地库口令，alice 仍严格走 PAM
        os.environ["BG_PAM_FALLBACK_USERS"] = "bob"
        check("alice 仍不能用旧库密码登录",
              client.post("/login", data={"username": "alice", "password": "local-old-alice-pw"}, follow_redirects=False).status_code == 200)
        client_b = TestClient(mainm.app)
        check("bob 可用系统密码登录",
              client_b.post("/login", data={"username": "bob", "password": "sys-bob-pass"}, follow_redirects=False).status_code == 303)
        client_b2 = TestClient(mainm.app)
        check("bob 也可回退本地库密码登录",
              client_b2.post("/login", data={"username": "bob", "password": "local-old-bob-pw"}, follow_redirects=False).status_code == 303)
        os.environ.pop("BG_PAM_FALLBACK_USERS", None)

        # 7. Socket 异常时 fail-closed
        os.environ["BG_PAM_SOCK"] = str(TMP / "missing.sock")
        check("Socket 缺失时 fail-closed", authm.verify_pam_password("alice", "sys-alice-pass") is False)
    finally:
        srv.shutdown()
        srv.server_close()

    print(f"\n通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())

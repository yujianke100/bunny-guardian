# -*- coding: utf-8 -*-
"""窄屏实测：把页面抓成离线壳，用无头 Chrome 在**真窄屏**下量横向溢出。

为什么单独有这个脚本：smoke_test 里的 `_tables_fit_narrow` 只能判断「表格有没有关得住」
（在滚动容器里 / 声明了换行），判断不了「换行之后是不是还挤爆」。真正说了算的是
浏览器量出来的那个数字 —— 2026-09-18 /admin「备份范围」就是这么抓出来的：
三列长中文，最窄 638px，390 视口的手机上整页横向溢 279px。

用法：
    # 需要能连到实例；默认对 9812（一次性实例），也可以指到线上
    BG_USER=shinshi BG_PW=xxx python3 tests/narrow_viewport_check.py
    BASE=http://127.0.0.1:9810 BG_USER=... BG_PW=... python3 tests/narrow_viewport_check.py

需要本机有 docker（会拉 zenika/alpine-chrome），或把 CHROME 指到一个 chromium 可执行文件。
⚠️ 全程只发 GET，不写任何数据；页面只登录一次。

⚠️ 无头 Chrome 的坑：`--headless=new` 会把窗口宽度**夹到最小 500px**，
   390 的视口量出来是 500，越界数字会小一大截（这次就差点被骗）。
   量窄屏必须用 `--headless=old`。
"""
from __future__ import annotations

import http.cookiejar
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

BASE = os.environ.get("BASE", "http://127.0.0.1:9812")
USER = os.environ.get("BG_USER", "")
PW = os.environ.get("BG_PW", "")
VIEWPORTS = [(390, 844), (360, 640), (320, 568)]
PAGES = [("admin", "/admin"), ("dashboard", "/dashboard"), ("cycle", "/cycle"),
         ("records", "/records"), ("knowledge", "/knowledge"), ("account", "/account"),
         ("admin_agent", "/admin/agent"), ("admin_llm", "/admin/llm"),
         ("admin_search", "/admin/search")]

MEASURE = u"""
<script>
(function(){
  var de = document.documentElement, vw = de.clientWidth, out = [];
  out.push("溢出=" + (de.scrollWidth - vw));
  var bad = [];
  var all = document.querySelectorAll("body *");
  for (var i = 0; i < all.length; i++) {
    var el = all[i];
    if (el.scrollWidth > el.clientWidth + 1
        && getComputedStyle(el).overflowX !== "visible") continue;
    var r = el.getBoundingClientRect();
    if (r.width <= 0 || r.right <= vw + 0.5) continue;
    var par = el.parentElement, pr = par ? par.getBoundingClientRect() : null;
    if (pr && pr.right > vw + 0.5) continue;          // 只留最外层那个
    var s = el.tagName.toLowerCase();
    if (el.className && typeof el.className === "string" && el.className.trim())
      s += "." + el.className.trim().split(/\\s+/)[0];
    bad.push(s + " right=" + r.right.toFixed(0) + " w=" + r.width.toFixed(0)
             + " 「" + (el.textContent || "").replace(/\\s+/g, " ").trim().slice(0, 16) + "」");
  }
  out.push("最外层越界 " + bad.length + " 个");
  out = out.concat(bad.slice(0, 4));
  document.title = "RESULT " + out.join(" | ");
})();
</script>
"""


def browser_cmd(workdir: pathlib.Path, w: int, h: int) -> list[str]:
    chrome = os.environ.get("CHROME")
    if chrome:
        return [chrome, "--no-sandbox", "--headless=old", "--disable-gpu",
                "--hide-scrollbars", "--virtual-time-budget=3000",
                "--window-size=%d,%d" % (w, h), "--dump-dom",
                "file://%s/index.html" % workdir]
    if shutil.which("docker"):
        return ["docker", "run", "--rm", "-v", "%s:/w" % workdir,
                "zenika/alpine-chrome:latest", "--no-sandbox", "--headless=old",
                "--disable-gpu", "--hide-scrollbars", "--virtual-time-budget=3000",
                "--window-size=%d,%d" % (w, h), "--dump-dom", "file:///w/index.html"]
    return []


def measure(workdir: pathlib.Path, w: int, h: int) -> str:
    cmd = browser_cmd(workdir, w, h)
    if not cmd:
        sys.exit("既没有 $CHROME，也没有 docker —— 这个脚本量不了，"
                 "请装一个 chromium 或者用 docker。")
    if cmd[0] == "docker" and os.geteuid() != 0:
        cmd.insert(0, "sudo")          # 常见情况：docker 只给 sudo 用
    r = subprocess.run(cmd, capture_output=True, text=True)
    m = re.search(r"<title>[^<]*</title>", r.stdout)
    if not m:
        return "（没读到 title：%s）" % (r.stderr or r.stdout)[-200:]
    return m.group(0)[7:-8].replace("|", "  ")


def main() -> int:
    if not USER or not PW:
        sys.exit("要 BG_USER / BG_PW（只用来登录一次，脚本不发任何写请求）")
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def get(p, data=None):
        body = urllib.parse.urlencode(data).encode() if data else None
        with op.open(urllib.request.Request(BASE + p, data=body), timeout=30) as r:
            return r.status, r.read().decode("utf-8", "replace")

    _, login = get("/login")
    m = re.search(r'name="csrf" value="([^"]+)"', login)
    d = {"username": USER, "password": PW, "next": "/dashboard"}
    if m:
        d["csrf"] = m.group(1)
    get("/login", d)

    assets = {}
    for a in ("app.css", "app.js", "calendar.js"):
        try:
            assets[a] = get("/static/" + a)[1]
        except Exception:
            pass

    root = pathlib.Path(tempfile.mkdtemp(prefix="bg-narrow-"))
    shells = {}
    for name, path in PAGES:
        st, html = get(path)
        sub = root / name
        sub.mkdir(parents=True, exist_ok=True)
        for a, txt in assets.items():
            (sub / a).write_text(txt, encoding="utf-8")
            html = re.sub(r'["\']/static/' + re.escape(a) + r'(\?[^"\']*)?["\']',
                          '"%s"' % a, html)
        (sub / "index.html").write_text(html + MEASURE, encoding="utf-8")
        shells[name] = sub

    print("离线壳在 %s\n" % root)
    bad = []
    for name, _ in PAGES:
        cells = []
        for w, h in VIEWPORTS:
            out = measure(shells[name], w, h)
            over = re.search(r"溢出=(-?\d+)", out)
            n = int(over.group(1)) if over else -1
            cells.append("%s%d" % ("+" if n > 0 else "", n))
            if n > 0:
                bad.append((name, w, n, out))
        print("  %-14s 溢出(390/360/320)= %s" % (name, " / ".join(cells)))

    print()
    if bad:
        for name, w, n, out in bad:
            print("  FAIL %s 在 %d 宽下溢 %dpx\n       %s" % (name, w, n, out))
        print("\n窄屏实测：%d 处溢出" % len(bad))
        return 1
    print("窄屏实测：%d 个页面 × %d 个宽度，全部不溢出 ✓"
          % (len(PAGES), len(VIEWPORTS)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

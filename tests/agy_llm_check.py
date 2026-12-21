#!/usr/bin/env python3
"""Antigravity CLI（agy）接入单元测试（使用临时桩脚本，不发真实外网请求）。"""
from __future__ import annotations

import json
import os
import pathlib
import stat
import sys
import tempfile

TMP = pathlib.Path(tempfile.mkdtemp(prefix="bgagy-"))
os.environ["BG_DB"] = str(TMP / "x.db")
os.environ["BG_DATA"] = str(TMP / "data")
os.environ["BG_KB_DIR"] = str(TMP / "kb")
(TMP / "data").mkdir(parents=True, exist_ok=True)
(TMP / "kb").mkdir(parents=True, exist_ok=True)

APP_DIR = pathlib.Path(__file__).resolve().parent.parent / "app"
sys.path.insert(0, str(APP_DIR))

import db as dbm  # noqa: E402
import llm as llmm  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, extra: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  << {extra}"))


def _write_stub_agy(path: pathlib.Path) -> None:
    script = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if args == ["models"]:
    print("Fetching available models...")
    print("gemini-4-neon-high\\tGemini Neon (High)")
    print("gemini-4-neon-xhigh\\tGemini Neon (XHigh)")
    print("gemini-4-neon-medium\\tGemini Neon (Medium)")
    print("gemini-4-neon-low\\tGemini Neon (Low)")
    print("gemini-4-carbon-high\\tGemini Carbon (High)")
    print("gemini-4-carbon-medium\\tGemini Carbon (Medium)")
    print("gemini-4-carbon-low\\tGemini Carbon (Low)")
    print("gemini-pro-orchestrator-neon\\tOrchestrator (Neon)")
    sys.exit(0)

prompt = sys.stdin.read()
mdl = args[args.index("--model") + 1] if "--model" in args else ""
eff = args[args.index("--effort") + 1] if "--effort" in args else ""
if mdl == "bad-model":
    print(json.dumps({"event": "result", "result": {"status": "ERROR", "error": "unknown model"}}))
    sys.exit(1)
if mdl == "loud-model":
    sys.stderr.write("W" * 131072 + "\\n")
    sys.stderr.flush()
if mdl == "slow-model":
    import time
    time.sleep(15)
    sys.exit(0)
print(json.dumps({"event": "init", "init": {"model": mdl}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "ACTIVE", "text_delta": f"[{mdl}:{eff}] "}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE", "text_delta": "ok"}}), flush=True)
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "finished_reason": "stop", "usage": {"total_tokens": 42}}}), flush=True)
"""
    path.write_text(script, encoding="utf-8")
    os.chmod(path, stat.S_IRWXU)


def main() -> int:
    dbm.init_db()
    stub = TMP / "agy"
    _write_stub_agy(stub)
    os.environ["BG_AGY_BIN"] = str(stub)
    os.environ["BG_AGY_HOME"] = str(TMP / "agy-home")

    # 1. 模型目录拉取与家族聚合
    ok, cat, err = llmm.agy_models()
    check("agy_models 拉取并解析成功", ok and len(cat) == 3 and not err, f"{ok} {cat} {err}")
    neon = next((c for c in cat if c["id"] == "gemini-4-neon"), {})
    carbon = next((c for c in cat if c["id"] == "gemini-4-carbon"), {})
    orch = next((c for c in cat if c["id"] == "gemini-pro-orchestrator-neon"), {})
    check("Neon 支持 low/medium/high/xhigh", neon.get("efforts") == ["low", "medium", "high", "xhigh"], neon)
    check("Carbon 最高支持 high", carbon.get("efforts") == ["low", "medium", "high"], carbon)
    check("Orchestrator 无单独 effort", orch.get("efforts") == [], orch)

    # 2. 模型与强度规整
    check("none 自动降为 low", llmm.resolve_agy_model_and_effort("gemini-4-neon-high", "none", cat) == ("gemini-4-neon", "low"))
    check("Neon 保留 xhigh", llmm.resolve_agy_model_and_effort("gemini-4-neon", "xhigh", cat) == ("gemini-4-neon", "xhigh"))
    check("Carbon 的 xhigh 夹到 high", llmm.resolve_agy_model_and_effort("gemini-4-carbon", "xhigh", cat) == ("gemini-4-carbon", "high"))
    check("Orchestrator 剥离 effort", llmm.resolve_agy_model_and_effort("gemini-pro-orchestrator-neon", "high", cat) == ("gemini-pro-orchestrator-neon", ""))

    # 3. 环境变量隔离
    os.environ["ANTIGRAVITY_LS_ADDRESS"] = "localhost:99999"
    env = llmm.agy_env()
    check("子进程剥离父级 ANTIGRAVITY_LS_ADDRESS 并设置 HOME",
          "ANTIGRAVITY_LS_ADDRESS" not in env and env.get("HOME") == str(TMP / "agy-home"))

    # 4. 流式与一次性调用路由
    with dbm.db() as conn:
        dbm.set_setting(conn, "trpg_llm_kind", "antigravity")
        dbm.set_setting(conn, "trpg_llm_model", "gemini-4-neon")
        dbm.set_setting(conn, "trpg_llm_thinking_effort", "xhigh")
        dbm.set_setting(conn, "trpg_llm_agy_catalog", json.dumps(cat))
        conn.commit()

    cfg = llmm.config("trpg")
    check("config(trpg) 识别 kind=antigravity 且 configured=True",
          cfg["kind"] == "antigravity" and cfg["configured"] and cfg["thinking_effort"] == "xhigh")

    evs = list(llmm.stream_chat_events([{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}], ns="trpg"))
    txt = "".join(e["t"] for e in evs if e.get("t"))
    end = [e for e in evs if e.get("end")]
    check("stream_chat_events 流式输出文本与结束标记",
          txt == "[gemini-4-neon:xhigh] ok" and len(end) == 1 and end[0]["usage"]["total_tokens"] == 42, evs)

    txt_low = llmm.chat([{"role": "user", "content": "sum"}], ns="trpg", thinking=False)
    check("chat(thinking=False) 自动切到 low 思考", txt_low == "[gemini-4-neon:low] ok", txt_low)

    # 5. 错误传递
    with dbm.db() as conn:
        dbm.set_setting(conn, "trpg_llm_model", "bad-model")
        conn.commit()
    got_err = ""
    try:
        llmm.chat([{"role": "user", "content": "hi"}], ns="trpg")
    except llmm.LLMError as e:
        got_err = str(e)
    check("agy 返回 ERROR 时抛出 LLMError", "unknown model" in got_err, got_err)

    # 6. 大量 stderr 不会阻塞死锁
    with dbm.db() as conn:
        dbm.set_setting(conn, "trpg_llm_model", "loud-model")
        conn.commit()
    loud_txt = llmm.chat([{"role": "user", "content": "loud"}], ns="trpg", timeout=5)
    check("agy 输出 128KB stderr 不会管道死锁", loud_txt == "[loud-model:xhigh] ok", loud_txt)

    # 7. 超时返回明确中文提示而非 code=-9
    with dbm.db() as conn:
        dbm.set_setting(conn, "trpg_llm_model", "slow-model")
        conn.commit()
    to_err = ""
    try:
        llmm.chat([{"role": "user", "content": "slow"}], ns="trpg", timeout=5)
    except llmm.LLMError as e:
        to_err = str(e)
    check("agy 超时返回超时提示", "超时" in to_err, to_err)

    print(f"\n通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())

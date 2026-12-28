"""大模型调用：配置可来自网页（推荐）或环境变量，密钥单独落盘不入库。

配置优先级：网页设置（settings 表） > 环境变量 > 内置默认（本机）

安全约定
- **API Key 只存在于独立文件**（默认 <数据目录>/llm_api_key，权限 600，属主为服务账号），
  不写入数据库、不写日志、不回显到页面；页面只显示后 4 位用于辨认。
- 端点默认必须是内网地址。要连公网 API 必须在网页上显式勾选「我了解风险」，
  否则拒绝保存——避免健康数据在不知情的情况下发往第三方。
- 只用标准库 urllib，保持零额外依赖与低内存占用。
- 具名端点（ns）：ns="foo" 用 foo_ 前缀的键名与独立密钥文件，**不会**悄悄回落到默认端点。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_BASE = "http://127.0.0.1:8080/v1"   # 中性默认；真实端点由 deploy/config.sh 或网页配置提供
DEFAULT_MODEL = "local-model"
# 发请求时带的 UA：缺省 urllib 的 "Python-urllib/3.x" 会被部分中转站前的 Cloudflare
# 直接 403「error code: 1010」——连 /v1/models 都探不到（实测 ar26710.space）。
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# Gemini 的安全阈值：随 OpenAI 兼容请求带 safetySettings 全设为 BLOCK_NONE
# （中转站把它透传给 Google 时能减少被安全过滤直接拦下的次数；不认这个字段的中转站
#  也会忽略未知字段 —— 实测 slb.api.tm 照收）。
GEMINI_SAFETY_OFF = [
    {"category": c, "threshold": "BLOCK_NONE"} for c in (
        "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_HARASSMENT",
        "HARM_CATEGORY_HATE_SPEECH", "HARM_CATEGORY_DANGEROUS_CONTENT",
        "HARM_CATEGORY_CIVIC_INTEGRITY",
    )
]
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

# 网页可写的配置项 → settings 表键名（健康问答，无前缀）
SETTING_KEYS = {
    "base_url": "llm_base_url",
    "model": "llm_model",
    "allow_public": "llm_allow_public",
    "kind": "llm_kind",                 # openai（默认）| antigravity（本机 agy CLI）
    "updated_at": "llm_updated_at",
    "last_check": "llm_last_check",     # 最近一次连通性测试结果
    "model_list": "llm_model_list",     # 上次拉取到的可用模型列表（JSON 数组）
    "model_list_at": "llm_model_list_at",
    "agy_catalog": "llm_agy_catalog",   # Antigravity 模型族与支持的思考强度（JSON）
    "thinking": "llm_thinking",
    "thinking_effort": "llm_thinking_effort",
    # 上下文规模（跑团页可配）：留多少条历史、单条多少字、总量多少字
    "ctx_recent": "llm_ctx_recent",
    "ctx_msg": "llm_ctx_msg",
    "ctx_budget": "llm_ctx_budget",
    "ctx_compact": "llm_ctx_compact",
    "stream": "llm_stream",             # 是否走流式（SSE）；关掉后整段一次性返回
}


class LLMError(RuntimeError):
    pass


def setting_key(field: str, ns: str = "") -> str:
    """settings 表键名。ns='foo' → foo_llm_base_url，与默认端点互不覆盖。"""
    base = SETTING_KEYS[field]
    return f"{ns}_{base}" if ns else base


def key_file(ns: str = "") -> Path:
    """密钥文件路径（与数据库同目录，避免与代码仓库混在一起）。"""
    import db as dbm
    fname = f"{ns}_llm_api_key" if ns else "llm_api_key"
    envk = f"BG_{ns.upper()}_LLM_KEY_FILE" if ns else "BG_LLM_KEY_FILE"
    default = Path(dbm.DB_PATH).parent / fname
    return Path(os.environ.get(envk, default))


# ------------------------------------------------------------------ 密钥读写

def normalize_key(raw: str) -> str:
    """容忍整行粘贴：剥掉 `NAME=`、`export `、引号和 `Bearer ` 前缀。

    很多人会把 `.env` 里那行 `HYPERBROWSER_API_KEY=hb_xxx` 整行粘进来，
    结果 401 却看不出原因（实测踩过）。这里只做机械剥离，不校验长度。
    """
    s = (raw or "").strip()
    if not s:
        return ""
    m = re.match(r"^\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*\s*=\s*(.+)$", s)
    if m:
        s = m.group(1).strip()
    s = s.strip().strip('"').strip("'").strip()
    if s.lower().startswith("bearer "):
        s = s[7:].strip()
    return s


def save_key(secret: str, ns: str = "") -> None:
    """原子写入密钥，权限 600。空字符串表示清除。"""
    secret = normalize_key(secret)
    p = key_file(ns)
    p.parent.mkdir(parents=True, exist_ok=True)
    if not secret:
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        return
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, secret.strip().encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, p)
    os.chmod(p, 0o600)


def load_key(ns: str = "") -> str:
    p = key_file(ns)
    envk = f"BG_{ns.upper()}_LLM_API_KEY" if ns else "BG_LLM_API_KEY"
    try:
        if p.is_file() and (p.stat().st_mode & 0o077) == 0:
            return p.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return os.environ.get(envk, "").strip()


def key_last4(ns: str = "") -> str:
    k = load_key(ns)
    return ("…" + k[-4:]) if len(k) >= 8 else ("已设置" if k else "")


def clear_key(ns: str = "") -> None:
    save_key("", ns)


# ------------------------------------------------------------------ 配置读取

_DB_OK = True          # 最近一次读配置是否成功（读不到时不能猜端点，见 check-agent-allowed）


def db_readable() -> bool:
    """配置数据库是否可读。读不到时一律按「无法确认」处理，不做静默降级。"""
    return _DB_OK


def _from_db(key: str) -> str:
    global _DB_OK
    try:
        import db as dbm
        with dbm.db() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        _DB_OK = True
        return row["value"] if row else ""
    except Exception:   # 数据库不可用：只退回环境变量，并标记为「配置不可确认」
        _DB_OK = False
        return ""


def _env(ns: str, name: str, default: str = "") -> str:
    if ns:
        return os.environ.get(f"BG_{ns.upper()}_{name}", default)
    return os.environ.get(f"BG_{name}", default)


def config(ns: str = "") -> dict:
    """返回当前生效的模型配置（不含密钥本体）。

    ns='' 默认端点（缺省回落到内置本机端点）。
    ns='foo' 具名端点：未配置时 base_url/model 为空，**不**借用默认端点。
    """
    raw_kind = (_from_db(setting_key("kind", ns)) or _env(ns, "LLM_KIND", "") or "openai").strip().lower()
    kind = raw_kind if raw_kind in ("openai", "antigravity") else "openai"
    db_base = (_from_db(setting_key("base_url", ns)) or _env(ns, "LLM_BASE_URL", "")).rstrip("/")
    db_model = _from_db(setting_key("model", ns)) or _env(ns, "LLM_MODEL", "")
    allow_public = (_from_db(setting_key("allow_public", ns)) == "1"
                    or _env(ns, "LLM_ALLOW_PUBLIC", "0") == "1")
    if ns:
        base = db_base
        model = db_model
        source = ("web" if (_from_db(setting_key("base_url", ns)) or _from_db(setting_key("kind", ns)))
                  else ("env" if (_env(ns, "LLM_BASE_URL") or _env(ns, "LLM_KIND")) else "unset"))
    else:
        base = db_base or DEFAULT_BASE
        model = db_model or DEFAULT_MODEL
        source = ("web" if (_from_db(setting_key("base_url", ns)) or _from_db(setting_key("kind", ns)))
                  else ("env" if (os.environ.get("BG_LLM_BASE_URL") or os.environ.get("BG_LLM_KIND")) else "default"))
    eff = (_from_db(setting_key("thinking_effort", ns))
           or ("medium" if _from_db(setting_key("thinking", ns)) == "1" else "none")).strip().lower()
    if eff not in ("none", "low", "medium", "high", "xhigh"):
        eff = "medium" if _from_db(setting_key("thinking", ns)) == "1" else "none"
    return {
        "kind": kind,
        "base_url": base,
        "model": model,
        "allow_public": allow_public,
        "db_ok": db_readable(),
        "source": source,
        "configured": bool(model) if kind == "antigravity" else bool(base and model),
        "agy_ready": bool(agy_bin()),
        "ns": ns or "qa",
        "key_set": bool(load_key(ns)),
        "key_hint": key_last4(ns),
        "updated_at": _from_db(setting_key("updated_at", ns)),
        "last_check": _from_db(setting_key("last_check", ns)),
        # 思考强度：none / low / medium / high / xhigh。旧开关 thinking=1 且没写强度时当 medium。
        "thinking_effort": eff,
        "thinking": eff in ("low", "medium", "high", "xhigh"),
        # 上下文：历史条数 / 单条上限（字）/ 总量上限（字）。都是「字」，不是 token ——
        # 中文一个字 ≈ 半个 token，页面上按 chars/2 估。
        "ctx_recent": int(_from_db(setting_key("ctx_recent", ns)) or 0) or 60,
        "ctx_msg": int(_from_db(setting_key("ctx_msg", ns)) or 0) or 6000,
        "ctx_budget": int(_from_db(setting_key("ctx_budget", ns)) or 0) or 200000,
        # 上下文压缩：用量到一半就把前面的历史折成一段「前情提要」。
        # 默认**开**（用户 2026-09-20 要的就是这个行为）；要关就显式勾掉，存成 "0"。
        "ctx_compact": _from_db(setting_key("ctx_compact", ns)) != "0",
        # 流式开关：默认开；显式存了 "0" 才关（关掉＝普通 /chat/completions，非 stream）。
        "stream": _from_db(setting_key("stream", ns)) != "0",
    }


def base_url() -> str:
    return config()["base_url"]


def model_name() -> str:
    return config()["model"]


def enabled(ns: str = "") -> bool:
    flag = _env(ns, "LLM_DISABLED", "0")
    return flag not in ("1", "true", "yes")


def is_private_host(host: str) -> bool:
    if host in LOCAL_HOSTS:
        return True
    return bool(re.match(
        r"^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)", host))


def check_endpoint(url: str, allow_public: bool = False) -> tuple[bool, str]:
    """保存/调用前校验端点。返回 (是否允许, 说明)。"""
    try:
        u = urllib.parse.urlparse(url)
    except Exception:
        return False, "URL 无法解析"
    if u.scheme not in ("http", "https"):
        return False, "只支持 http/https"
    host = u.hostname or ""
    if not host:
        return False, "缺少主机名"
    if not is_private_host(host) and not allow_public:
        return False, (f"{host} 是公网地址。请求内容会发往该服务，"
                       "如确实要用，请在下方勾选「我了解数据外发风险」后再保存。")
    return True, ""


def _assert_private(url: str, ns: str = "") -> None:
    ok, why = check_endpoint(url, allow_public=config(ns)["allow_public"])
    if not ok:
        raise LLMError(why)


# ------------------------------------------------------------------ 调用

def _norm_effort(raw, thinking: bool) -> str:
    s = str(raw or "").strip().lower()
    if s in ("low", "medium", "high", "xhigh", "none"):
        return s
    return "medium" if thinking else "none"


# ------------------------------------------------------------------ Antigravity CLI

_AGY_EFFORT_ORDER = ("low", "medium", "high", "xhigh")
_AGY_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh)$")
_AGY_LABEL_SUFFIX_RE = re.compile(r"\s*\((Low|Medium|High|XHigh|Extra)\)\s*$", re.IGNORECASE)
_AGY_STRIP_ENV = (
    "ANTIGRAVITY_LS_ADDRESS",
    "ANTIGRAVITY_CSRF_TOKEN",
    "ANTIGRAVITY_APP_DATA_DIR",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_TRAJECTORY_ID",
    "ANTIGRAVITY_AGENT",
)


def agy_bin() -> str:
    """返回本机可用的 Antigravity CLI（agy）可执行路径；不可用返回空串。"""
    cand = (os.environ.get("BG_AGY_BIN") or "").strip() or (shutil.which("agy") or "")
    if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    return ""


def agy_env() -> dict[str, str]:
    """构造干净的 agy 子进程环境（剥离父会话 LS 变量，按需指定 BG_AGY_HOME）。"""
    env = dict(os.environ)
    for k in _AGY_STRIP_ENV:
        env.pop(k, None)
    home = (os.environ.get("BG_AGY_HOME") or "").strip()
    if home:
        env["HOME"] = home
    return env


def agy_cwd() -> Path:
    """独立的空工作目录：避免 agy 把项目目录当上下文扫进去。"""
    import db as dbm
    raw = (os.environ.get("BG_AGY_CWD") or "").strip()
    p = Path(raw) if raw else (Path(dbm.DB_PATH).parent / "agy-ws")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _parse_agy_models_output(text: str) -> list[dict]:
    """把 `agy models` 输出聚合成模型族目录，保留可用思考强度列表。"""
    families: dict[str, dict] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("Fetching "):
            continue
        if "\t" in line:
            slug, label = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            slug, label = parts[0], parts[1]
        slug = slug.strip()
        label = label.strip()
        if not slug or not re.match(r"^[a-z0-9][a-z0-9._-]+$", slug):
            continue
        m = _AGY_SUFFIX_RE.search(slug)
        if m and "orchestrator" not in slug:
            eff = m.group(1)
            fam = slug[:m.start()]
            base_label = _AGY_LABEL_SUFFIX_RE.sub("", label).strip() or fam
        else:
            eff = ""
            fam = slug
            base_label = label or fam
        entry = families.setdefault(fam, {"id": fam, "name": base_label, "efforts": [], "variants": []})
        entry["variants"].append(slug)
        if eff and eff not in entry["efforts"]:
            entry["efforts"].append(eff)
    for entry in families.values():
        entry["efforts"] = [e for e in _AGY_EFFORT_ORDER if e in entry["efforts"]]
    return list(families.values())


def agy_models(timeout: int = 15) -> tuple[bool, list[dict], str]:
    """调用 `agy models` 获取账号当前可用的 Antigravity 模型与思考强度。"""
    bin_path = agy_bin()
    if not bin_path:
        return False, [], "本机未检测到可用的 Antigravity CLI（agy）"
    try:
        res = subprocess.run(
            [bin_path, "models"],
            cwd=str(agy_cwd()),
            env=agy_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception as e:  # noqa: BLE001
        return False, [], f"调用 agy models 失败：{str(e)[:160]}"
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()[:200]
        return False, [], err or f"agy models 退出码 {res.returncode}"
    catalog = _parse_agy_models_output(res.stdout)
    if not catalog:
        return False, [], "agy models 未返回可用模型"
    return True, catalog, ""


def cached_agy_catalog(ns: str = "") -> list[dict]:
    raw = _from_db(setting_key("agy_catalog", ns))
    try:
        data = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        data = []
    return [d for d in data if isinstance(d, dict) and d.get("id")]


def resolve_agy_model_and_effort(model: str, effort: str,
                                 catalog: list[dict] | None = None) -> tuple[str, str]:
    """规整 Antigravity 模型名与思考强度。

    - 支持用户直接填 `gemini-4-neon` 或带后缀 `gemini-4-neon-high`；
    - Orchestrator 系列不支持 `--effort`，返回空串；
    - 不支持 `none` 的模型在关闭思考时落到 `low`；不支持 `xhigh` 的模型落到 `high`。
    """
    mdl = (model or "").strip()
    if not mdl:
        return "", ""
    m = _AGY_SUFFIX_RE.search(mdl)
    if m and "orchestrator" not in mdl:
        fam = mdl[:m.start()]
        fallback_eff = m.group(1)
    else:
        fam = mdl
        fallback_eff = "medium"

    supported: list[str] | None = None
    if catalog:
        for item in catalog:
            if item.get("id") == fam or mdl in (item.get("variants") or []):
                fam = str(item.get("id") or fam)
                supported = list(item.get("efforts") or [])
                break

    if "orchestrator" in fam or supported == []:
        return fam, ""

    if supported is None:
        if fam.startswith(("gemini-4-carbon", "claude-")):
            supported = ["low", "medium", "high"]
        else:
            supported = ["low", "medium", "high", "xhigh"]

    e = str(effort or fallback_eff or "medium").strip().lower()
    if e == "none":
        e = "low"
    if e not in supported:
        if e == "xhigh" and "high" in supported:
            e = "high"
        elif "medium" in supported:
            e = "medium"
        else:
            e = supported[0]
    return fam, e


def _messages_to_agy_prompt(messages: list[dict]) -> str:
    """把 OpenAI chat messages 拼成纯文本模式的单轮输入（显式禁用工具）。"""
    sys_parts = []
    hist_parts = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        content = str(msg.get("content") or "").strip()
        if not content:
            continue
        if role == "system":
            sys_parts.append(content)
        elif role == "assistant":
            hist_parts.append(f"[Assistant]\n{content}")
        else:
            hist_parts.append(f"[User]\n{content}")

    blocks = [
        "[运行模式约束]\n当前处于纯文本对话/创作生成模式，严禁调用任何工具、命令、文件读写或外部检索，直接输出最终文本内容。"
    ]
    if sys_parts:
        blocks.append("[System]\n" + "\n\n".join(sys_parts))
    if len(hist_parts) > 1:
        blocks.append("[Conversation History]\n" + "\n\n".join(hist_parts[:-1]))
    if hist_parts:
        blocks.append(hist_parts[-1])
    return "\n\n".join(blocks)


def agy_stream_events(messages: list[dict], timeout: int = 300,
                      ns: str = "", thinking: bool | None = None,
                      cfg: dict | None = None):
    """通过本机 `agy --output-format stream-json` 流式输出增量事件。"""
    if not enabled(ns):
        raise LLMError("问答功能已在服务器配置中关闭。")
    cfg = cfg or config(ns)
    bin_path = agy_bin()
    if not bin_path:
        raise LLMError("本机未检测到可用的 Antigravity CLI（agy）。")
    if thinking is False:
        raw_eff = "low"
    else:
        raw_eff = str(cfg.get("thinking_effort") or "medium")
    catalog = cached_agy_catalog(ns)
    mdl, eff = resolve_agy_model_and_effort(cfg.get("model") or "", raw_eff, catalog=catalog)
    if not mdl:
        raise LLMError("还没选择 Antigravity 模型。")

    cmd = [
        bin_path,
        "--input-format", "text",
        "--output-format", "stream-json",
        "--disable-slash-commands",
        "--settings", '{"toolPermission":"strict"}',
        "--model", mdl,
    ]
    if eff:
        cmd += ["--effort", eff]

    prompt_bytes = _messages_to_agy_prompt(messages).encode("utf-8")
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(agy_cwd()),
        env=agy_env(),
    )

    def _feed() -> None:
        try:
            if proc.stdin is not None:
                proc.stdin.write(prompt_bytes)
                proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass

    err_chunks: list[bytes] = []
    err_bytes = 0

    def _drain_err() -> None:
        nonlocal err_bytes
        try:
            if proc.stderr is None:
                return
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                if err_bytes < 8192:
                    take = chunk[:8192 - err_bytes]
                    err_chunks.append(take)
                    err_bytes += len(take)
        except Exception:  # noqa: BLE001
            pass

    timed_out = threading.Event()
    wait_sec = max(5, int(timeout))

    def _on_timeout() -> None:
        timed_out.set()
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_feed, daemon=True).start()
    err_thread = threading.Thread(target=_drain_err, daemon=True)
    err_thread.start()
    timer = threading.Timer(wait_sec, _on_timeout)
    timer.daemon = True
    timer.start()
    saw_result = False
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", "ignore").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            ev_name = obj.get("event")
            if ev_name == "step_update":
                su = obj.get("step_update") or {}
                if su.get("step_type") == "agent_response":
                    td = su.get("text_delta") or ""
                    if td:
                        yield {"t": td}
            elif ev_name == "result":
                saw_result = True
                res = obj.get("result") or {}
                status = str(res.get("status") or "")
                if status != "SUCCESS":
                    err_msg = str(res.get("error") or f"Antigravity 执行失败（{status}）")
                    raise LLMError(err_msg[:300])
                yield {"end": str(res.get("finished_reason") or "stop"),
                       "usage": res.get("usage") or {}}
        rc = proc.wait(timeout=5)
        err_thread.join(timeout=1)
        if not saw_result:
            if timed_out.is_set():
                raise LLMError(f"Antigravity 生成超时（已超过 {wait_sec} 秒）")
            err_txt = b"".join(err_chunks).decode("utf-8", "ignore").strip()[:300]
            raise LLMError(err_txt or f"Antigravity 进程异常退出（code={rc}）")
    finally:
        timer.cancel()
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass


def _payload(messages: list[dict], stream: bool, temperature: float, max_tokens: int,
             thinking: bool = False, cfg: dict | None = None, no_think: bool = True,
             effort: str = "", skip_effort: bool = False) -> bytes:
    cfg = cfg or config()
    body = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": stream,
        "chat_template_kwargs": {"enable_thinking": bool(thinking)},
    }
    # 关掉「思考」通道要**两个**参数一起给：这个 relay 上的 DeepSeek 只认
    # `reasoning_effort: none`（实测 2026-09-16），而 `chat_template_kwargs`
    # 那一个它照收不误、照样思考 —— 结果思考把 max_tokens 吃光，正文一个字不剩，
    # 表面症状是「模型没返回内容」。别删这一个。
    # 见 references/llm-endpoint-thinking.md。
    # 打开时要把强度一并带上（用户 2026-09-20：不能设置强度、打开也看不到过程）：
    # 只勾开关、不发 reasoning_effort 时，有的端点（Grok）默认不走思考通道。
    if skip_effort:
        pass
    elif thinking:
        body["reasoning_effort"] = _norm_effort(effort or (cfg or {}).get("thinking_effort"), True)
    elif no_think:
        body["reasoning_effort"] = "none"
    if "gemini" in str((cfg or {}).get("model") or "").lower():
        body["safetySettings"] = GEMINI_SAFETY_OFF
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _request(messages, stream, temperature, max_tokens, timeout, ns: str = "",
             thinking: bool | None = None, model_override: str = ""):
    cfg = config(ns)
    if model_override:
        # 临时换一个模型（拒答兜底 / 换模型重试用）：不动库里的默认设置
        cfg = dict(cfg)
        cfg["model"] = model_override
    if not cfg.get("base_url") or not cfg.get("model"):
        raise LLMError("还没配置模型端点。" if not ns else f"还没配置模型端点（{ns}）。")
    url = f"{cfg['base_url']}/chat/completions"
    _assert_private(url, ns)
    if thinking is None:
        thinking = bool(cfg.get("thinking"))
    effort = _norm_effort(cfg.get("thinking_effort"), bool(thinking))

    def _send(no_think: bool, skip_effort: bool = False):
        req = urllib.request.Request(
            url, data=_payload(messages, stream, temperature, max_tokens,
                               thinking=bool(thinking), cfg=cfg, no_think=no_think,
                               effort=effort, skip_effort=skip_effort),
            method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept", "application/json, text/event-stream")
        key = load_key(ns)
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        return urllib.request.urlopen(req, timeout=timeout)

    try:
        return _send(not thinking)
    except urllib.error.HTTPError as e:
        # 有的端点不认 reasoning_effort（400/422，个别网关给 404）——
        # 去掉这个字段再来一次，别把「端点不认识这个开关」变成「模型用不了」。
        if e.code not in (400, 404, 422):
            raise
        _ = e.read()
        return _send(not thinking, skip_effort=True)


def chat(messages: list[dict], temperature: float = 0.3, max_tokens: int = 1600,
         timeout: int = 180, ns: str = "", thinking: bool | None = None) -> str:
    """一次性返回完整回答。

    `thinking` 显式给 False 时**不走思考通道** —— 摘要/压缩这类活不能被思考吃掉预算
    （与 stream_chat_events 同一个坑，见 references/llm-endpoint-thinking.md）。
    """
    if not enabled(ns):
        raise LLMError("问答功能已在服务器配置中关闭。")
    cfg = config(ns)
    if cfg.get("kind") == "antigravity":
        parts = []
        for ev in agy_stream_events(messages, timeout=timeout, ns=ns, thinking=thinking, cfg=cfg):
            if ev.get("t"):
                parts.append(ev["t"])
        return "".join(parts).strip()
    try:
        with _request(messages, False, temperature, max_tokens, timeout, ns=ns,
                      thinking=thinking) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return (data["choices"][0]["message"].get("content") or "").strip()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise LLMError(f"模型服务返回 {e.code}：{detail}") from e
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        raise LLMError(f"无法连接模型服务（{config(ns)['base_url']}）：{e}") from e
    except (KeyError, IndexError, json.JSONDecodeError) as e:
        raise LLMError(f"模型返回格式异常：{e}") from e


def _delta_think(delta) -> str:
    """从流式 delta 里抠思考通道。各家字段名不一样，空就空，别把正文误当成思考。"""
    if not isinstance(delta, dict):
        return ""
    for k in ("reasoning_content", "reasoning", "thinking", "thought"):
        v = delta.get(k)
        if isinstance(v, str) and v:
            return v
        if isinstance(v, dict):
            s = v.get("content") or v.get("text") or ""
            if s:
                return str(s)
        if isinstance(v, list):
            bits = []
            for p in v:
                if isinstance(p, str):
                    bits.append(p)
                elif isinstance(p, dict):
                    bits.append(str(p.get("text") or p.get("content") or ""))
            if any(bits):
                return "".join(bits)
    return ""


def stream_chat_events(messages: list[dict], temperature: float = 0.3, max_tokens: int = 1600,
                       timeout: int = 300, ns: str = "", thinking: bool | None = None,
                       assistant_prefill: str = "", model_override: str = ""):
    """流式返回增量事件：{"t": 正文} 或 {"r": 思考过程}。

    思考过程单独成通道：模型（DeepSeek/GLM/Grok 等）在正文前会先吐 `reasoning_content`，
    界面把它显示成一行滚动过程（可点开看全文），正文开始时收起。
    没有思考通道的模型只会看到 {"t": ...}，行为与以前一致。

    `assistant_prefill`：**起笔预填**。把这段文字作为一条 assistant 消息放在最末，
    让模型直接续写（而不是从头开口）—— 有些模型一开篇就拒，先给它「已经开了头」的
    那一截，它多半就顺着写下去了。返回的正文流里会先补发这段 prefill
    （模型只写后续，不重复 prefill），这样调用方拼出来的全文是完整的。
    """
    if not enabled(ns):
        raise LLMError("问答功能已在服务器配置中关闭。")
    cfg = config(ns)
    if cfg.get("kind") == "antigravity":
        yield from agy_stream_events(messages, timeout=timeout, ns=ns, thinking=thinking, cfg=cfg)
        return
    if assistant_prefill:
        messages = list(messages) + [{"role": "assistant", "content": assistant_prefill}]
    if not cfg.get("stream", True):
        # 关掉流式：普通 /chat/completions 一次性拿完整结果，再当成「一次吐完」的事件发出去。
        # 调用方（跑团那套 SSE 前端）不用改：没有中途增量，只有最后那一大段。
        # 有的中转站不带 stream 时上游审查/改写的触发率低一些（用户 2026-12-27 的猜想，待实测）。
        try:
            with _request(messages, False, temperature, max_tokens, timeout, ns=ns,
                          thinking=thinking, model_override=model_override) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:300]
            raise LLMError(f"模型服务返回 {e.code}：{detail}") from e
        except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
            raise LLMError(f"无法连接模型服务（{config(ns)['base_url']}）：{e}") from e
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            raise LLMError(f"模型返回格式异常：{e}") from e
        try:
            choice = data["choices"][0]
            msg = choice.get("message") or {}
        except (KeyError, IndexError, TypeError):
            raise LLMError("模型返回里没有 choices")
        think = _delta_think(msg)
        if think:
            yield {"r": think}
        text = msg.get("content") or ""
        if assistant_prefill and text and not text.lstrip().startswith(assistant_prefill.strip()[:24]):
            text = assistant_prefill + text
        if text:
            yield {"t": text}
        yield {"end": choice.get("finish_reason") or "stop", "usage": data.get("usage") or {}}
        return
    try:
        resp = _request(messages, True, temperature, max_tokens, timeout, ns=ns,
                        thinking=thinking, model_override=model_override)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise LLMError(f"模型服务返回 {e.code}：{detail}") from e
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        raise LLMError(f"无法连接模型服务（{config(ns)['base_url']}）：{e}") from e
    _pf_pending = bool(assistant_prefill)
    try:
        for raw in resp:
            line = raw.decode("utf-8", "ignore").strip()
            if not line or not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if chunk == "[DONE]":
                break
            try:
                obj = json.loads(chunk)
                choice = obj["choices"][0]
                delta = choice.get("delta") or {}
            except (KeyError, IndexError, json.JSONDecodeError):
                continue
            # 结束原因也要带出来：正文为空时调用方要能分清「模型一句话没说」
            # 和「预算被思考吃光了（length）」—— 后者靠猜是猜不出来的。
            if choice.get("finish_reason"):
                yield {"end": choice["finish_reason"], "usage": obj.get("usage") or {}}
            think = _delta_think(delta)
            if think:
                yield {"r": think}
            text = delta.get("content") or ""
            if text:
                if _pf_pending:
                    _pf_pending = False
                    if not text.lstrip().startswith(assistant_prefill.strip()[:24]):
                        text = assistant_prefill + text
                yield {"t": text}
    finally:
        resp.close()


def stream_chat(messages: list[dict], temperature: float = 0.3, max_tokens: int = 1600,
                timeout: int = 300, ns: str = ""):
    """流式返回文本增量（生成器）。思考通道被丢弃，保持老调用方行为不变。"""
    for ev in stream_chat_events(messages, temperature, max_tokens, timeout, ns=ns):
        if ev.get("t"):
            yield ev["t"]


def cached_models(ns: str = "") -> tuple[list[str], str]:
    """上次从端点拉取到的模型列表（离线缓存，避免每次打开页面都发网络请求）。"""
    raw = _from_db(setting_key("model_list", ns))
    try:
        models = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        models = []
    return ([str(m) for m in models if m][:200], _from_db(setting_key("model_list_at", ns)))


def fetch_models(timeout: int = 8, ns: str = "") -> tuple[bool, list[str], str]:
    """向端点拉取模型列表（OpenAI 兼容的 GET /models）。返回 (成功, 列表, 错误)。"""
    cfg = config(ns)
    if not cfg.get("base_url"):
        return False, [], "还没填接口地址"
    url = f"{cfg['base_url']}/models"
    ok, why = check_endpoint(url, allow_public=cfg["allow_public"])
    if not ok:
        return False, [], why
    try:
        req = urllib.request.Request(url)
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept", "application/json")
        key = load_key(ns)
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        ids = [str(m.get("id")) for m in data.get("data", []) if m.get("id")]
        return True, ids[:200], ""
    except urllib.error.HTTPError as e:
        return False, [], f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return False, [], str(e)[:200]


def health(timeout: int = 8, ns: str = "") -> dict:
    """检查模型端点可用性（管理页显示用；不会回显密钥）。"""
    cfg = config(ns)
    host = urllib.parse.urlparse(cfg["base_url"]).hostname or ""
    info = {"url": cfg["base_url"], "model": cfg["model"], "enabled": enabled(ns),
            "ok": False, "error": "", "key_set": cfg["key_set"], "key_hint": cfg["key_hint"],
            "public": bool(host) and not is_private_host(host),
            "source": cfg["source"]}
    if not enabled(ns):
        info["error"] = "已在配置中关闭"
        return info
    if not cfg.get("base_url"):
        info["error"] = "还没配置端点"
        return info
    ok, models, err = fetch_models(timeout=timeout, ns=ns)
    info["ok"] = ok
    info["models"] = models[:5]
    info["all_models"] = models          # 完整列表，供管理页缓存进下拉候选
    info["model_count"] = len(models)
    info["error"] = err
    return info

"""Muse (Meta's AI app at muse.ai) as a model provider, through Muse Gateway.

Owner 26/11/2026: "connect Muse like ChatGPT and Claude, paste it into the Models page, use it as a fallback, and let
it run background work". Muse has no public API. Muse Gateway (a separate program, `muse serve`, by default on
127.0.0.1:8080) logs in with each Muse account's session cookie and serves an OpenAI-style API on /v1; it already
pools its accounts (every request goes to the least busy enabled account). Javis talks to it over HTTP:

- the admin routes add an account from a pasted cookie, switch one off or on, replace its cookie, remove it;
- /v1/chat/completions runs a chat turn or a background job.

Tools through text. The gateway flattens a chat into one prompt for Muse and has no `tools` field, so on its own Muse
could only answer in words and background work that needs a tool (write a file, read a connection) could not run. The
owner chose to teach it (26/11/2026). `ToolTextTransport` sits under the shared OpenAI tool loop
(`engine._cc_tool_loop`): it writes the request's tools into a short protocol in the system prompt, turns earlier tool
calls and results into plain messages, and reads a <tool_calls> block in Muse's reply back into OpenAI `tool_calls`.
Everything else (permission levels, the round cap, the loop guard) stays the loop's own.

The admin key comes from the Models page (encrypted in settings, `model.muse_key`), else MUSE_ADMIN_KEY, else the
gateway's own config.json on this machine. It is only ever sent to the gateway's address. Cookies are not stored by
Javis at all: they go straight to the gateway, which keeps them.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import httpx

PROVIDER = "muse"
# The gateway's default model. An agent or the Models page may name another one the gateway serves (#1945: an agent on
# `muse-wonder-1.0` was silently sent as `muse-1`), so every request carries the model it was asked for.
MODEL = "muse-1"
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")
DEFAULT_BASE = "http://127.0.0.1:8080"
# A Muse turn that browses the web runs long; the gateway's own cap is 1200 seconds.
TURN_TIMEOUT_S = 600
MEDIA_SUBDIR = "muse"
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_VIDEO_BYTES = 150 * 1024 * 1024
MEDIA_FETCH_TIMEOUT_S = 120.0
_BASE_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+$")
_COOKIE_RE = re.compile(r"hatch_sess=[^;\s]+")
_ATTACHMENTS_DIR_RE = re.compile(r"^(\d+\s*[-_.]\s*)?attachments$", re.I)


class GatewayError(Exception):
    """A sentence the owner can read: what went wrong and what to do."""


def _say(vi: str, en: str) -> str:
    """Words for the screen, in the language of whoever is looking (localefmt.chu)."""
    try:
        import localefmt
        return localefmt.chu(vi, en)
    except Exception:  # noqa: BLE001 - a test without the app around still gets a sentence
        return vi


def model_name(model) -> str:
    """The model to ask the gateway for: the one requested, else the default. A value that is not a plain model id
    falls back too, so a stray string never reaches the gateway as a model name."""
    name = str(model or "").strip()
    return name if _MODEL_RE.match(name) else MODEL


# ---------------------------------------------------------------- settings
def gateway_config_path() -> Path:
    """The gateway's own config.json (admin_key, host, port). The same folder the gateway picks (Go's os.UserConfigDir):
    %APPDATA% on Windows, ~/Library/Application Support on macOS, $XDG_CONFIG_HOME or ~/.config elsewhere. Before
    2026-12-02 a Mac was looked up under ~/.config, where the gateway never writes (issue 1960). MUSE_GATEWAY_CONFIG
    names the file, MUSE_DATA_DIR the gateway's data folder (the gateway reads the same variable)."""
    if os.getenv("MUSE_GATEWAY_CONFIG"):
        return Path(os.getenv("MUSE_GATEWAY_CONFIG"))
    if os.getenv("MUSE_DATA_DIR"):
        return Path(os.getenv("MUSE_DATA_DIR")) / "config.json"
    if sys.platform == "win32":
        root = os.getenv("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        root = str(Path.home() / "Library" / "Application Support")
    else:
        root = os.getenv("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(root) / "MuseGateway" / "config.json"


_HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")


def _config_base() -> str:
    """The address the gateway on this machine listens on, from its config.json: `muse serve --port 8090` saves the new
    port there, so a gateway moved off a busy 8080 is found without typing its address (issue 1960). "" when unknown."""
    try:
        c = json.loads(gateway_config_path().read_text(encoding="utf-8"))
        port = int(c.get("port") or 0)
        host = str(c.get("host") or "").strip()
    except (OSError, ValueError, TypeError, AttributeError):
        return ""
    if not 0 < port < 65536:
        return ""
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"   # listening everywhere: this machine reaches it on loopback (the gateway's own LocalURL)
    if not _HOST_RE.match(host):
        return ""
    return f"http://{host}:{port}"


def clean_base(url: str) -> str:
    """An address the owner typed: scheme and host[:port] only. No path, no user:password@ (a key there would sit in
    plain text in settings and in every log line that prints the address)."""
    u = str(url or "").strip().rstrip("/")
    if u.endswith("/v1"):
        u = u[:-3].rstrip("/")
    if not _BASE_RE.match(u):
        raise GatewayError(_say("Địa chỉ Muse Gateway phải có dạng http://máy:cổng, ví dụ http://127.0.0.1:8080.",
                                "The Muse Gateway address must look like http://host:port, for example "
                                "http://127.0.0.1:8080."))
    return u


def base(mcfg: dict) -> str:
    """Gateway address: saved on the Models page, else MUSE_GATEWAY_URL, else the address in the gateway's config.json
    on this machine, else 127.0.0.1:8080."""
    return (str((mcfg or {}).get("muse_base") or "").strip() or os.getenv("MUSE_GATEWAY_URL", "").strip()
            or _config_base() or DEFAULT_BASE).rstrip("/")


def chat_url(mcfg: dict) -> str:
    return base(mcfg) + "/v1/chat/completions"


def _origin_key(url: str) -> tuple:
    try:
        parts = urllib.parse.urlsplit(str(url or "").strip())
        port = parts.port
    except ValueError:
        return ()
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname or parts.username is not None or parts.password is not None:
        return ()
    return (scheme, parts.hostname.lower(), port or (443 if scheme == "https" else 80))


def is_gateway_url(url: str, mcfg: dict | None = None) -> bool:
    """True when `url` points at the configured Muse Gateway (even via the OpenAI-Compatible card)."""
    target = _origin_key(url)
    if not target:
        return False
    if mcfg is None:
        try:
            import config as cfgmod
            mcfg = (cfgmod.read_settings().get("model") or {})
        except Exception:  # noqa: BLE001
            mcfg = {}
    return target == _origin_key(base(mcfg))


def _same_gateway_file(file_url: str, request_url: str) -> bool:
    """Only fetch signed `/files/...` attachments served from the exact same origin as `request_url`."""
    file_origin = _origin_key(file_url)
    if not file_origin or file_origin != _origin_key(request_url):
        return False
    path = urllib.parse.urlsplit(str(file_url).strip()).path or ""
    return path.startswith("/files/") and ".." not in path.split("/")


def sniff_media(raw: bytes) -> tuple:
    """Inspect magic bytes and return `(kind, ext)` for safe image/video formats, else `("", "")`."""
    if not raw:
        return "", ""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image", "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image", "jpg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image", "gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image", "webp"
    if len(raw) >= 12 and raw[4:8] == b"ftyp":
        return "video", "mp4"
    if raw.startswith(b"\x1a\x45\xdf\xa3"):
        return "video", "webm"
    return "", ""


def _attachments_dir(vault: Path) -> Path:
    try:
        for name in sorted(os.listdir(vault)):
            if _ATTACHMENTS_DIR_RE.match(name.strip()) and (vault / name).is_dir():
                return vault / name
    except OSError:
        pass
    return vault / "attachments"


def _attachment_vault(vault_root=None) -> Path | None:
    """Resolve the brain folder to store downloaded Muse media in, respecting non-owner read-only brains."""
    if vault_root:
        root = Path(str(vault_root))
        return root if root.is_dir() else None
    turn = None
    try:
        import turn_context
        turn = turn_context.current()
    except Exception:  # noqa: BLE001
        turn = None
    if turn:
        try:
            import access
            import identity
            who = identity.turn_account(turn)
        except Exception:  # noqa: BLE001
            who = ""
        if who:
            brain_name = str(turn.get("brain_name") or "").strip()
            stamped = str(turn.get("brain") or "").strip()
            if not (brain_name and stamped and access.brain_writable(who, brain_name)):
                return None
            root = Path(stamped)
            return root if root.is_dir() else None
        stamped = str(turn.get("brain") or "").strip()
        if stamped and Path(stamped).is_dir():
            return Path(stamped)
    try:
        import default_brain
        fallback = Path(default_brain.path(default_brain.brains_dir_from_env()))
        return fallback if fallback.is_dir() else None
    except Exception:  # noqa: BLE001
        return None


def format_attachment_markdown(kind: str, rel_path: str) -> str:
    rel = str(rel_path or "").replace("\\", "/").lstrip("/")
    if kind == "video":
        return f"[{Path(rel).name}]({rel})"
    return f"![Muse]({rel})"


def append_markdown(text: str, blocks) -> str:
    out = str(text or "")
    for block in blocks or []:
        b = str(block or "").strip()
        if not b or b in out:
            continue
        out = (out.rstrip() + "\n\n" + b) if out.strip() else b
    return out


async def save_attachments(attachments, request_url: str, auth_header: str = "",
                           vault_root=None, client: httpx.AsyncClient | None = None) -> list:
    """Download Muse Gateway media attachments into `<vault>/attachments/muse/` and return Markdown embeds."""
    items = [a for a in (attachments or []) if isinstance(a, dict) and str(a.get("url") or "").strip()]
    if not items:
        return []
    vault = _attachment_vault(vault_root)
    if vault is None:
        return []
    urls = []
    for a in items:
        u = str(a["url"]).strip()
        if u not in urls and _same_gateway_file(u, request_url):
            urls.append(u)
    if not urls:
        return []

    headers = {"Authorization": auth_header} if str(auth_header or "").strip() else {}
    own_client = client is None
    http = client if client is not None else httpx.AsyncClient(
        timeout=httpx.Timeout(MEDIA_FETCH_TIMEOUT_S, connect=15), follow_redirects=False)
    markdowns = []
    try:
        for url in urls:
            try:
                async with http.stream("GET", url, headers=headers) as resp:
                    if resp.status_code != 200:
                        continue
                    buf = bytearray()
                    too_big = False
                    async for chunk in resp.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_VIDEO_BYTES:
                            too_big = True
                            break
                    if too_big or not buf:
                        continue
                raw = bytes(buf)
                kind, ext = sniff_media(raw)
                if not kind or (kind == "image" and len(raw) > MAX_IMAGE_BYTES):
                    continue
                folder = _attachments_dir(vault) / MEDIA_SUBDIR
                folder.mkdir(parents=True, exist_ok=True)
                fname = f"muse-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.{ext}"
                fpath = folder / fname
                fpath.write_bytes(raw)
                rel = os.path.relpath(fpath, vault).replace(os.sep, "/")
                markdowns.append(format_attachment_markdown(kind, rel))
            except Exception:  # noqa: BLE001 - one failed attachment never crashes the whole reply
                continue
    finally:
        if own_client:
            await http.aclose()
    return markdowns


IMAGE_RATIOS = ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3")
VIDEO_RATIOS = ("16:9", "9:16", "1:1")
_RATIO_ALIASES = {"square": "1:1", "landscape": "16:9", "portrait": "9:16"}
MAX_REF_BYTES = 15 * 1024 * 1024
_REF_IMAGE_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                   ".webp": "image/webp", ".gif": "image/gif"}


def gateway_bearer(mcfg: dict | None = None) -> str:
    """Bearer token for `/v1/*` media calls: admin key (page, env, local config.json), or OpenAI-Compat key on same host."""
    if mcfg is None:
        try:
            import config as cfgmod
            mcfg = (cfgmod.read_settings().get("model") or {})
        except Exception:  # noqa: BLE001
            mcfg = {}
    key = admin_key(mcfg)
    if key:
        return key
    compat_base = str((mcfg or {}).get("openai_compat_base") or "").strip()
    compat_key = str((mcfg or {}).get("openai_compat_key") or "").strip()
    if compat_base and compat_key and _origin_key(compat_base) == _origin_key(base(mcfg)):
        return compat_key
    return ""


def normalize_ratio(raw: str, kind: str = "image") -> str:
    allowed = VIDEO_RATIOS if kind == "video" else IMAGE_RATIOS
    default = "16:9" if kind == "video" else "1:1"
    val = str(raw or "").strip().lower()
    val = _RATIO_ALIASES.get(val, val)
    return val if val in allowed else default


def _read_brain_reference(raw_path: str, vault: Path) -> tuple:
    """Read a reference image inside `vault` as `(data_url, error)`; refuses paths outside `vault`."""
    import base64
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return "", ""
    vault_res = vault.resolve()
    candidate = Path(cleaned).expanduser()
    resolved = (candidate if candidate.is_absolute() else (vault_res / candidate)).resolve()
    try:
        resolved.relative_to(vault_res)
    except ValueError:
        return "", _say(f"Ảnh tham chiếu '{cleaned}' nằm ngoài brain.",
                        f"Reference image '{cleaned}' is outside the brain.")
    if not resolved.is_file():
        return "", _say(f"Không tìm thấy ảnh tham chiếu '{cleaned}' trong brain.",
                        f"Reference image '{cleaned}' was not found in the brain.")
    mime = _REF_IMAGE_MIME.get(resolved.suffix.lower())
    if not mime:
        return "", _say(f"'{resolved.name}' không phải ảnh hỗ trợ (png/jpg/webp/gif).",
                        f"'{resolved.name}' is not a supported image (png/jpg/webp/gif).")
    data = resolved.read_bytes()
    if not data:
        return "", _say(f"Ảnh '{resolved.name}' bị rỗng (0 byte).",
                        f"Image '{resolved.name}' is empty (0 bytes).")
    if len(data) > MAX_REF_BYTES:
        return "", _say(f"Ảnh '{resolved.name}' vượt quá {MAX_REF_BYTES // (1024 * 1024)} MB.",
                        f"Image '{resolved.name}' exceeds {MAX_REF_BYTES // (1024 * 1024)} MB.")
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii"), ""


async def generate_media(kind: str, prompt: str, *, aspect_ratio: str = "", duration: int = 5,
                         reference_image: str = "", vault_root=None, mcfg: dict | None = None,
                         timeout_s: float = TURN_TIMEOUT_S, poll_interval_s: float = 3.0,
                         transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """Generate an image or video via Muse Gateway (`/v1/images/generations` or `/v1/videos/generations`), poll the
    job until completion, and save the media file into `<vault>/attachments/muse/`."""
    import asyncio
    media_kind = "video" if str(kind or "").lower() == "video" else "image"
    clean_prompt = str(prompt or "").strip()
    if not clean_prompt:
        return {"ok": False, "error": _say("Thiếu mô tả nội dung cần tạo.", "Missing media prompt.")}
    if mcfg is None:
        try:
            import config as cfgmod
            mcfg = (cfgmod.read_settings().get("model") or {})
        except Exception:  # noqa: BLE001
            mcfg = {}
    key = gateway_bearer(mcfg)
    if not key:
        return {"ok": False, "error": _say(
            "Chưa có khoá kết nối Muse Gateway. Bật Muse Gateway trên máy hoặc điền khoá ở trang Models.",
            "No Muse Gateway key found. Start Muse Gateway on this machine or enter the key on the Models page.")}
    vault = _attachment_vault(vault_root)
    if vault is None:
        return {"ok": False, "error": _say("Không xác định được thư mục brain để lưu file.",
                                           "Could not resolve a writable brain folder to save media.")}

    ratio = normalize_ratio(aspect_ratio, media_kind)
    payload: dict = {"prompt": clean_prompt, "aspect_ratio": ratio, "async": True}
    if media_kind == "video":
        try:
            dur = int(duration or 5)
        except (TypeError, ValueError):
            dur = 5
        payload["duration"] = max(3, min(10, dur))
    if str(reference_image or "").strip():
        data_url, ref_err = _read_brain_reference(reference_image, vault)
        if ref_err:
            return {"ok": False, "error": ref_err}
        if data_url:
            payload["reference_image"] = data_url

    gw_base = base(mcfg)
    endpoint = f"{gw_base}/v1/{'videos' if media_kind == 'video' else 'images'}/generations"
    auth = "Bearer " + key
    headers = {"Authorization": auth, "Content-Type": "application/json", "Accept": "application/json"}
    deadline = time.monotonic() + float(timeout_s)

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(min(float(timeout_s), 120.0), connect=15.0),
                                     transport=transport) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
            if resp.status_code not in (200, 201, 202):
                try:
                    msg = ((resp.json().get("error") or {}).get("message")) or resp.text
                except ValueError:
                    msg = resp.text
                return {"ok": False, "error": _say(f"Muse Gateway trả lỗi {resp.status_code}: {str(msg)[:240]}",
                                                   f"Muse Gateway returned {resp.status_code}: {str(msg)[:240]}")}
            job = resp.json()
            file_url = str(((job.get("output") or {}).get("url"))
                           or (((job.get("data") or [{}])[0] or {}).get("url") if isinstance(job.get("data"), list) else "")
                           or "").strip()
            job_id = str(job.get("id") or "").strip()
            status = str(job.get("status") or "").strip().lower()

            while not file_url and job_id and status not in ("succeeded", "failed"):
                if time.monotonic() >= deadline:
                    return {"ok": False, "error": _say(
                        f"Tạo {media_kind} trên Muse quá hạn {int(timeout_s)} giây (job {job_id}).",
                        f"Muse {media_kind} generation timed out after {int(timeout_s)}s (job {job_id}).")}
                await asyncio.sleep(poll_interval_s)
                poll_resp = await client.get(f"{gw_base}/v1/jobs/{_q(job_id)}",
                                             headers={"Authorization": auth, "Accept": "application/json"})
                if poll_resp.status_code != 200:
                    return {"ok": False, "error": _say(
                        f"Không đọc được trạng thái job {job_id} ({poll_resp.status_code}).",
                        f"Could not read Muse job {job_id} ({poll_resp.status_code}).")}
                job = poll_resp.json()
                status = str(job.get("status") or "").strip().lower()
                if status == "failed":
                    err_msg = str(((job.get("error") or {}).get("message")) or "generation failed")
                    return {"ok": False, "error": _say(f"Muse báo lỗi tạo {media_kind}: {err_msg[:240]}",
                                                       f"Muse {media_kind} generation failed: {err_msg[:240]}")}
                file_url = str(((job.get("output") or {}).get("url")) or "").strip()

            if not file_url:
                err_msg = str(((job.get("error") or {}).get("message")) or "no media URL returned")
                return {"ok": False, "error": _say(f"Muse không trả về file {media_kind}: {err_msg[:240]}",
                                                   f"Muse returned no {media_kind} file: {err_msg[:240]}")}

            embeds = await save_attachments([{"type": media_kind, "url": file_url}], endpoint, auth,
                                            vault_root=vault, client=client)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _say(f"Không gọi được Muse Gateway ({type(exc).__name__}): {exc}",
                                           f"Could not reach Muse Gateway ({type(exc).__name__}): {exc}")}

    if not embeds:
        return {"ok": False, "error": _say(f"Không tải hoặc lưu được file {media_kind} từ Muse Gateway.",
                                           f"Could not download or save the {media_kind} file from Muse Gateway.")}
    embed = embeds[0]
    rel = embed.rsplit("(", 1)[-1].rstrip(")")
    return {"ok": True, "kind": media_kind, "rel_path": rel, "abs_path": str(vault / rel),
            "markdown": embed, "aspect_ratio": ratio, "job_id": job_id}


_ANNOUNCE_MEDIA_RE = re.compile(
    r"\b(?:tạo ngay|vẽ ngay|làm ngay|bắt đầu tạo|bắt đầu vẽ|đang tạo|đang vẽ|mình tạo|em tạo|mình vẽ|em vẽ|"
    r"generating|creating your|drawing your|making your|i(?:'ll| will) (?:generate|create|draw|make)|"
    r"let me (?:generate|create|draw|make))\b",
    re.I,
)
_VIDEO_NOUN_RE = re.compile(r"\b(?:video|clip)\b", re.I)
_IMAGE_NOUN_RE = re.compile(
    r"\b(?:hình|ảnh|tranh|minh ho[ạa]|logo|poster|banner|avatar|image|picture|photo|illustration)\b", re.I
)
_CREATE_VERB_RE = re.compile(
    r"\b(?:tạo|làm|vẽ|dựng|sinh|render|create|make|generate|draw|paint)\b", re.I
)
_DRAW_ALONE_RE = re.compile(r"\b(?:vẽ|draw|paint)\b", re.I)
_RATIO_IN_TEXT_RE = re.compile(r"\b(16:9|9:16|1:1|4:3|3:4|3:2|2:3)\b")
_DURATION_IN_TEXT_RE = re.compile(r"\b([3-9]|10)\s*(?:s|sec|secs|second|seconds|giây)\b", re.I)


def strip_host_headers(user_text: str) -> str:
    """Strip leading `[...]` context blocks Javis prepends to the user's message so media generation gets clean words."""
    s = str(user_text or "").strip()
    while s.startswith("["):
        end = s.find("]\n")
        if end != -1:
            s = s[end + 2:].lstrip()
            continue
        close = s.find("]")
        if close != -1 and close < 4000 and "\n\n" in s[:close + 4]:
            s = s[close + 1:].lstrip()
            continue
        if close != -1 and close + 1 < len(s) and s[close + 1] in ("\n", " "):
            s = s[close + 1:].lstrip()
            continue
        break
    return s.strip()


def promised_media_request(messages, reply_text: str) -> dict | None:
    """When the user asked to generate an image/video and Muse replied with only a short 'creating it now' promise
    (because flattened system prompts keep Meta AI in text chat mode with `attachments: []`), return the generation
    parameters `{kind, prompt, aspect_ratio, duration}` to run on `/v1/{images|videos}/generations`; else None."""
    reply = str(reply_text or "").strip()
    if not reply or len(reply) > 450 or "![" in reply or ".mp4)" in reply or "<tool_calls" in reply.lower():
        return None
    if not _ANNOUNCE_MEDIA_RE.search(reply):
        return None
    last_user = ""
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            txt = _text(m.get("content")).strip()
            if txt and not txt.startswith(("[tool result:", "[Javis]")):
                last_user = strip_host_headers(txt)
                break
    if not last_user:
        return None
    has_video = bool(_VIDEO_NOUN_RE.search(last_user) and _CREATE_VERB_RE.search(last_user))
    has_image = bool((_IMAGE_NOUN_RE.search(last_user) and _CREATE_VERB_RE.search(last_user))
                     or (_DRAW_ALONE_RE.search(last_user) and not _VIDEO_NOUN_RE.search(last_user)))
    if not has_video and not has_image:
        return None
    kind = "video" if has_video else "image"
    ratio_match = _RATIO_IN_TEXT_RE.search(last_user)
    dur_match = _DURATION_IN_TEXT_RE.search(last_user)
    ratio = ratio_match.group(1) if ratio_match else ("16:9" if kind == "video" else "1:1")
    duration = int(dur_match.group(1)) if dur_match else 5
    return {"kind": kind, "prompt": last_user[:1500], "aspect_ratio": ratio, "duration": duration}


async def rescue_promised_media(messages, reply_text: str, request_url: str, auth_header: str = "",
                                vault_root=None, poll_interval_s: float = 3.0,
                                transport: httpx.AsyncBaseTransport | None = None) -> list:
    """Run `/v1/{images|videos}/generations` when `promised_media_request` matches, returning `[markdown]` or `[]`."""
    req = promised_media_request(messages, reply_text)
    if not req:
        return []
    origin = _origin_key(request_url)
    if not origin:
        return []
    scheme, host, port = origin
    gw_base = f"{scheme}://{host}:{port}"
    token = str(auth_header or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token or token == "none":
        token = gateway_bearer()
    if not token:
        return []
    res = await generate_media(
        req["kind"],
        req["prompt"],
        aspect_ratio=req["aspect_ratio"],
        duration=req["duration"],
        vault_root=vault_root,
        mcfg={"muse_base": gw_base, "muse_key": token},
        poll_interval_s=poll_interval_s,
        transport=transport,
    )
    return [res["markdown"]] if res.get("ok") and res.get("markdown") else []


def _config_key() -> str:
    try:
        return str(json.loads(gateway_config_path().read_text(encoding="utf-8")).get("admin_key") or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""


def admin_key(mcfg: dict) -> str:
    """The gateway's admin key, "" when none is known."""
    return (str((mcfg or {}).get("muse_key") or "").strip() or os.getenv("MUSE_ADMIN_KEY", "").strip()
            or _config_key())


def key_source(mcfg: dict) -> str:
    """Where the key comes from, for the card: "page", "env", "machine", or "" (none)."""
    if str((mcfg or {}).get("muse_key") or "").strip():
        return "page"
    if os.getenv("MUSE_ADMIN_KEY", "").strip():
        return "env"
    return "machine" if _config_key() else ""


def connected(mcfg: dict) -> bool:
    """The card is signed in: the owner connected an account here and did not press Disconnect since. Read from
    settings only, never from the network: `_providers_view` runs inside the request that draws the page."""
    return bool((mcfg or {}).get("muse_on"))


def valid_cookie(text: str) -> bool:
    s = str(text or "").strip()
    return bool(_COOKIE_RE.search(s)) or s.startswith("wss://")


# ---------------------------------------------------------------- admin calls (sync; callers use a thread)
def _request(mcfg: dict, method: str, path: str, body=None, timeout: float = 90) -> dict:
    if not path.startswith("/") or path.startswith("//"):
        raise GatewayError(_say("Đường dẫn Muse Gateway không hợp lệ.", "Invalid Muse Gateway path."))
    key = admin_key(mcfg)
    if not key:
        raise GatewayError(_say("Chưa có khoá quản trị của Muse Gateway. Điền khoá ở mục Muse Gateway của thẻ Muse "
                                "(lấy bằng lệnh muse info trên máy chạy gateway).",
                                "No Muse Gateway admin key yet. Enter it under Muse Gateway on the Muse card (run "
                                "muse info on the machine that runs the gateway)."))
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base(mcfg) + path, data=data, method=method, headers={
        "Authorization": "Bearer " + key, "Accept": "application/json",
        **({"Content-Type": "application/json"} if data else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as ex:
        text = ex.read().decode("utf-8", "replace")
        try:
            msg = (json.loads(text).get("error") or {}).get("message") or text
        except (ValueError, AttributeError):
            msg = text
        if ex.code in (401, 403):
            raise GatewayError(_say("Muse Gateway từ chối khoá quản trị. Kiểm lại khoá ở mục Muse Gateway của thẻ Muse.",
                                    "Muse Gateway refused the admin key. Check it under Muse Gateway on the Muse card."))
        raise GatewayError(_say(f"Muse Gateway trả lỗi {ex.code}: {str(msg)[:200]}",
                                f"Muse Gateway returned {ex.code}: {str(msg)[:200]}"))
    except Exception as ex:  # noqa: BLE001 - every network failure reads the same to the owner
        raise GatewayError(_say(f"Không nối được Muse Gateway ở {base(mcfg)} ({type(ex).__name__}). Bật gateway "
                                "lên, hoặc sửa địa chỉ ở mục Muse Gateway của thẻ Muse.",
                                f"Could not reach Muse Gateway at {base(mcfg)} ({type(ex).__name__}). Start the "
                                "gateway, or fix the address under Muse Gateway on the Muse card."))
    try:
        return json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        raise GatewayError(_say(f"Địa chỉ {base(mcfg)} không phải Muse Gateway.",
                                f"{base(mcfg)} is not a Muse Gateway."))


MAX_TYPED_MODELS = 10


def parse_models(raw) -> tuple:
    """Model names the owner typed on the Muse card (comma or line separated, or a list): (clean list, rejected).
    The gateway may serve models it does not list on /v1/models (muse-wonder-1.0, #1945), so the card takes them."""
    items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,\n]", str(raw or ""))
    out, bad = [], []
    for x in items:
        name = str(x or "").strip()
        if not name:
            continue
        if not _MODEL_RE.match(name):
            bad.append(name[:60])
        elif name not in out:
            if len(out) >= MAX_TYPED_MODELS:
                bad.append(name[:60])   # over the cap: refused out loud, never dropped silently
            else:
                out.append(name)
    return out, bad


def valid_model_name(name: str) -> bool:
    return bool(_MODEL_RE.match(str(name or "")))


def typed_models(mcfg: dict) -> list:
    return parse_models((mcfg or {}).get("muse_models") or [])[0]


def models(mcfg: dict) -> list:
    """Model ids the gateway lists on /v1/models, default first, then the names the owner typed on the card. Only the
    default and the typed names when the list cannot be read."""
    try:
        data = (_request(mcfg, "GET", "/v1/models", timeout=20) or {}).get("data") or []
    except GatewayError:
        data = []
    ids = [str(x.get("id")) for x in data if isinstance(x, dict) and _MODEL_RE.match(str(x.get("id") or ""))]
    listed = [MODEL] + sorted(set(ids) - {MODEL})
    return listed + [x for x in typed_models(mcfg) if x not in listed]


def _q(aid: str) -> str:
    return urllib.parse.quote(str(aid or ""), safe="")


def accounts(mcfg: dict) -> list:
    """The gateway's accounts, oldest first, with nothing secret: id, label, on/off, online, last error."""
    out = []
    for a in (_request(mcfg, "GET", "/api/admin/accounts").get("data") or []):
        live = a.get("live") or {}
        out.append({"id": str(a.get("id") or ""), "label": str(a.get("name") or ""), "enabled": bool(a.get("enabled")),
                    "online": bool(live.get("connected")), "error": str(a.get("last_error") or "")[:200],
                    "created_at": str(a.get("created_at") or "")})
    out.sort(key=lambda a: (a["created_at"], a["id"]))
    return out


def test_account(mcfg: dict, aid: str) -> tuple:
    r = _request(mcfg, "POST", f"/api/admin/accounts/{_q(aid)}/test", {}, timeout=100)
    return bool(r.get("ok")), str(r.get("error") or "")[:200]


def add_account(mcfg: dict, label: str, cookie: str) -> dict:
    """Add one Muse account from a pasted cookie. {"id", "ok", "error"}: `ok` is the gateway's live test."""
    if not valid_cookie(cookie):
        raise GatewayError(_say("Cookie phải có hatch_sess=... (hoặc là link wss://). Chép cả dòng Cookie của muse.ai.",
                                "The cookie must hold hatch_sess=... (or be a wss:// link). Copy the whole "
                                "Cookie line of muse.ai."))
    r = _request(mcfg, "POST", "/api/admin/accounts",
                 {"name": str(label or "").strip()[:60], "credential": str(cookie).strip(), "proxy": ""}, timeout=120)
    acc = r.get("account") or r.get("data") or r
    aid = str((acc or {}).get("id") or "") if isinstance(acc, dict) else ""
    test = r.get("test") or {}
    if aid and not test:
        ok, err = test_account(mcfg, aid)
        test = {"ok": ok, "error": err}
    _forget_view()
    return {"id": aid, "ok": bool(test.get("ok")), "error": str(test.get("error") or "")[:200]}


def set_enabled(mcfg: dict, aid: str, on: bool) -> None:
    _request(mcfg, "PATCH", f"/api/admin/accounts/{_q(aid)}", {"enabled": bool(on)})
    _forget_view()


def replace_cookie(mcfg: dict, aid: str, cookie: str) -> dict:
    """A fresh cookie for an account whose session ran out. Same answer shape as `add_account`."""
    if not valid_cookie(cookie):
        raise GatewayError(_say("Cookie phải có hatch_sess=... (hoặc là link wss://). Chép cả dòng Cookie của muse.ai.",
                                "The cookie must hold hatch_sess=... (or be a wss:// link). Copy the whole "
                                "Cookie line of muse.ai."))
    _request(mcfg, "PATCH", f"/api/admin/accounts/{_q(aid)}", {"credential": str(cookie).strip(), "enabled": True})
    ok, err = test_account(mcfg, aid)
    _forget_view()
    return {"id": aid, "ok": ok, "error": err}


def remove_account(mcfg: dict, aid: str) -> None:
    _request(mcfg, "DELETE", f"/api/admin/accounts/{_q(aid)}")
    _forget_view()


# ---------------------------------------------------------------- what the card shows
# The page draws from settings without waiting on the network, so the accounts come from this short-lived copy. A
# stale or missing copy is refreshed in a thread and the page asks /provider/muse/status for the fresh one.
_VIEW_TTL_S = 20
_view_lock = threading.Lock()
_view = {"at": 0.0, "data": None, "busy": False}


def _forget_view() -> None:
    with _view_lock:
        _view["at"] = 0.0


def view(mcfg: dict) -> dict:
    """Fresh state of the gateway for the card: {"ok", "error", "base", "key_from", "accounts"}."""
    out = {"ok": True, "error": "", "base": base(mcfg), "key_from": key_source(mcfg), "accounts": []}
    try:
        out["accounts"] = accounts(mcfg)
    except GatewayError as ex:
        out.update(ok=False, error=str(ex))
    with _view_lock:
        _view.update(at=time.time(), data=out, busy=False)
    return out


def cached_view(mcfg: dict) -> dict:
    """Last known state, never blocking. `checking` is True when no state is known yet; a stale state is refreshed
    in a background thread for the next draw. A card that is not connected asks nothing of the network: its form
    needs no accounts, and /settings stays the same from one read to the next (tests/python/test_read_batch.py)."""
    if not connected(mcfg):
        return {"ok": True, "error": "", "base": base(mcfg), "key_from": key_source(mcfg), "accounts": [],
                "checking": False}
    with _view_lock:
        data, fresh = _view["data"], time.time() - _view["at"] < _VIEW_TTL_S
        start = not fresh and not _view["busy"]
        if start:
            _view["busy"] = True
    if start:
        snapshot = dict(mcfg or {})
        threading.Thread(target=view, args=(snapshot,), daemon=True, name="muse-view").start()
    if data is None:
        return {"ok": True, "error": "", "base": base(mcfg), "key_from": key_source(mcfg), "accounts": [],
                "checking": True}
    return {**data, "base": base(mcfg), "key_from": key_source(mcfg)}


# ---------------------------------------------------------------- tools through text
_BLOCK_RE = re.compile(r"<tool_calls?>\s*(.*?)\s*</tool_calls?>", re.S | re.I)
_FENCE_RE = re.compile(r"```(?:json|tool_calls?)?\s*([\[{].*?[\]}])\s*```", re.S | re.I)
_MAX_SCHEMA_CHARS = 1500


def _text(content) -> str:
    """Plain text of a message content (a string, or OpenAI content parts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return "" if content is None else str(content)


def _schema(params) -> str:
    s = json.dumps(params or {"type": "object", "properties": {}}, ensure_ascii=False, separators=(",", ":"))
    return s if len(s) <= _MAX_SCHEMA_CHARS else s[:_MAX_SCHEMA_CHARS] + "...(cut)"


def tool_names(tools) -> set:
    out = set()
    for t in tools or []:
        fn = (t or {}).get("function") or {}
        if fn.get("name"):
            out.add(str(fn["name"]))
    return out


def tools_prompt(tools, choice=None) -> str:
    """The protocol and the tool list, as one system message (English, like every prompt Javis sends a model)."""
    lines = [
        "# === TOOLS ===",
        "You work inside Javis and can use the tools listed below. Javis runs them on the owner's machine and "
        "sends back the result. Use them instead of saying you cannot do something, and instead of running the same "
        "work in your own sandbox: only these tools reach the owner's files and connections. "
        "Never guess the contents of any local file, schedule, or connection data without calling the tool first. "
        "For image or video generation, call muse_generate_image or muse_generate_video when listed; "
        "otherwise use your built-in media generation directly so the gateway attaches the file.",
        "To call tools, reply with ONLY this block, nothing before or after it:",
        "<tool_calls>",
        '[{"name": "tool_name", "arguments": {"param": "value"}}]',
        "</tool_calls>",
        "The list may hold several calls. Javis then sends each result in a message that starts with "
        "[tool result: tool_name]. Read it, then call more tools or write the final answer as plain text without "
        "the block. Never write a tool result yourself, and never use the block for anything but a real call.",
    ]
    if choice == "required":
        lines.append("In this reply you MUST call at least one tool.")
    elif isinstance(choice, dict) and ((choice.get("function") or {}).get("name")):
        lines.append(f"In this reply you MUST call the tool {choice['function']['name']}.")
    lines.append("Tools:")
    for t in tools or []:
        fn = (t or {}).get("function") or {}
        if not fn.get("name"):
            continue
        desc = " ".join(str(fn.get("description") or "").split())
        lines.append(f"- {fn['name']}: {desc}\n  parameters: {_schema(fn.get('parameters'))}")
    return "\n".join(lines)


def _args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except (TypeError, ValueError):
        return {}


def gateway_messages(messages, tools=None, choice=None) -> list:
    """OpenAI messages (with tool calls and results) as plain messages the gateway takes. The gateway also needs the
    last message to come from the user: trailing notes Javis adds as system messages are folded into one."""
    out = []
    if tools:
        out.append({"role": "system", "content": tools_prompt(tools, choice)})
    call_names = {}
    for m in messages or []:
        role = (m or {}).get("role") or "user"
        if role == "assistant":
            text = _text(m.get("content")).strip()
            calls = m.get("tool_calls") or []
            if calls:
                block = []
                for c in calls:
                    fn = (c or {}).get("function") or {}
                    call_names[c.get("id")] = fn.get("name") or "tool"
                    block.append({"name": fn.get("name"), "arguments": _args(fn.get("arguments"))})
                text = (text + "\n" if text else "") + "<tool_calls>\n" + json.dumps(block, ensure_ascii=False) \
                    + "\n</tool_calls>"
            out.append({"role": "assistant", "content": text})
        elif role == "tool":
            name = call_names.get(m.get("tool_call_id")) or m.get("name") or "tool"
            out.append({"role": "user", "content": f"[tool result: {name}]\n{_text(m.get('content'))}"})
        elif role in ("system", "developer"):
            out.append({"role": "system", "content": _text(m.get("content"))})
        else:
            out.append({"role": "user", "content": m.get("content")})
    tail = []
    while out and out[-1]["role"] == "system" and len(out) > 1 and any(x["role"] != "system" for x in out):
        tail.insert(0, out.pop()["content"])
    if tail:
        out.append({"role": "user", "content": "[Javis]\n" + "\n\n".join(tail)})
    if not out or out[-1]["role"] != "user":
        out.append({"role": "user", "content": "Continue."})
    return out


def _trailing_json(text: str):
    """(raw JSON, text before it) when the reply ENDS with a bare JSON object or list (Muse sometimes drops the
    <tool_calls> block). Only a value that closes the reply counts, and parse_tool_calls still keeps only offered
    tools, so JSON quoted in the middle of an answer is never read as a call."""
    stripped = text.rstrip()
    if not stripped.endswith(("}", "]")):
        return None
    decoder = json.JSONDecoder()
    for i, ch in enumerate(stripped):
        if ch not in "[{":
            continue
        try:
            _, end = decoder.raw_decode(stripped, i)
        except ValueError:
            continue
        if end == len(stripped):
            return stripped[i:], stripped[:i]
    return None


def parse_tool_calls(text: str, names) -> tuple:
    """(text before the calls, [{"name", "arguments"}]) from a Muse reply. Only calls to tools in `names` count, so a
    JSON sample in an ordinary answer is never taken for a call."""
    text = str(text or "")
    m = _BLOCK_RE.search(text)
    if m:
        raw, before = m.group(1), text[:m.start()]
        inner = _FENCE_RE.search(raw)
        if inner:
            raw = inner.group(1)
    else:
        m = _FENCE_RE.search(text)
        if m:
            raw, before = m.group(1), text[:m.start()]
        else:
            bare = _trailing_json(text)
            if bare is None:
                return text, []
            raw, before = bare
    try:
        data = json.loads(raw)
    except ValueError:
        return text, []
    if isinstance(data, dict):
        data = data.get("tool_calls") or data.get("calls") or [data]
    calls = []
    for c in data if isinstance(data, list) else []:
        if not isinstance(c, dict):
            continue
        fn = c.get("function") if isinstance(c.get("function"), dict) else {}
        name = str(c.get("name") or fn.get("name") or "")
        if not name or name not in names:
            continue
        args = c.get("arguments", c.get("args", c.get("parameters", fn.get("arguments", fn.get("parameters")))))
        calls.append({"name": name, "arguments": _args(args)})
    if not calls:
        return text, []
    return before.strip(), calls


def openai_reply(data: dict, names, model: str = "", media_markdown=None) -> dict:
    """The gateway's chat answer as an OpenAI chat completion, with `tool_calls` when Muse asked for tools. `model` is
    the model the request asked for; the gateway's own answer wins when it names one."""
    choice = ((data or {}).get("choices") or [{}])[0] or {}
    msg = choice.get("message") or {}
    text = _text(msg.get("content"))
    before, calls = parse_tool_calls(text, names) if names else (text, [])
    body = append_markdown(before if calls else text, media_markdown)
    out = {"role": "assistant", "content": body}
    if calls:
        out["content"] = body or None
        out["tool_calls"] = [{"id": "call_" + uuid.uuid4().hex[:16], "type": "function",
                              "function": {"name": c["name"], "arguments": json.dumps(c["arguments"], ensure_ascii=False)}}
                             for c in calls]
    used = str((data or {}).get("model") or "") or model_name(model)
    return {"id": (data or {}).get("id") or "chatcmpl-muse", "object": "chat.completion", "model": used,
            "choices": [{"index": 0, "message": out,
                         "finish_reason": "tool_calls" if calls else (choice.get("finish_reason") or "stop")}],
            "usage": (data or {}).get("usage") or {}}


class ToolTextTransport(httpx.AsyncBaseTransport):
    """httpx transport for `engine._cc_tool_loop`: the loop posts an OpenAI request with tools, this sends the
    gateway a request without them (see the module docstring) and hands the loop an OpenAI answer back."""

    def __init__(self, timeout: float = TURN_TIMEOUT_S):
        self.timeout = float(timeout)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            body = json.loads((await request.aread()) or b"{}")
        except ValueError:
            body = {}
        tools = body.get("tools") or []
        model = model_name(body.get("model"))
        payload = {"model": model, "stream": False, "store": False, "timeout": int(self.timeout),
                   "messages": gateway_messages(body.get("messages") or [], tools, body.get("tool_choice"))}
        headers = {"Authorization": request.headers.get("Authorization", ""), "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout + 30, connect=15)) as client:
            r = await client.post(str(request.url), headers=headers, json=payload)
            if r.status_code != 200:
                return httpx.Response(r.status_code, content=r.content,
                                      headers={"content-type": r.headers.get("content-type", "application/json")},
                                      request=request)
            try:
                data = r.json()
            except ValueError:
                return httpx.Response(502, json={"error": {"message": _say("Muse Gateway trả về thứ không phải JSON.",
                                                                           "Muse Gateway did not answer in JSON.")}},
                                      request=request)
            attachments = (((data.get("choices") or [{}])[0] or {}).get("message") or {}).get("attachments") or []
            media = await save_attachments(attachments, str(request.url), headers.get("Authorization", ""),
                                           client=client)
        names = tool_names(tools)
        if not media:
            msg_text = _text((((data.get("choices") or [{}])[0] or {}).get("message") or {}).get("content"))
            _, parsed_calls = parse_tool_calls(msg_text, names) if names else (msg_text, [])
            if not parsed_calls:
                media = await rescue_promised_media(body.get("messages") or [], msg_text, str(request.url),
                                                    headers.get("Authorization", ""))
        return httpx.Response(200, json=openai_reply(data, names, model, media), request=request)

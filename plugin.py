"""癫影 DIAN115 站点适配插件（ttd-dian115 v0.1.0）。

把癫影（MADREEL / dian115）门户里的分享接入 TgtoDrive「影视探索 → 资源发现」：

* ``search_resources``  只读查价（list-shares），绝不解锁、绝不扣分
* ``resolve_resource``  用户在界面确认积分后才解锁单个 share_id
* ``handle_message``    机器人 / 频道转发癫影 ``/r/{key}`` 链接时只识别查价
* ``run``               测试连接 / 立即签到 / 定时签到 / 签到通知测试

癫影 OpenAPI v2 只接受加密 envelope（AES-GCM payload + HMAC proof + 密封 SDK 身份），
必须通过官方 SDK ``dian115_openapi`` 调用，本插件不自行实现加解密，也不分发 SDK。

v0.1.0 是未实测版本：所有字段映射来自癫影公开文档与文档示例，真实响应字段以
仓库 ``docs/字段待核对.md`` 为准，接入前必须用脱敏样例核对。代码里对未确认的字段
统一用「多候选键名 + 取不到就留空」的写法，取不到关键字段时拒绝付费操作。
"""

import base64
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "0.1.0"
DEFAULT_BASE_URL = "https://m.dian115.com"
DEFAULT_TTD_BASE = "http://127.0.0.1:12366"
SDK_PACKAGE = "dian115_openapi"
SDK_CLASS = "Dian115OpenAPI"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
CST = timezone(timedelta(hours=8))

# 癫影文档公开的 /r/{resource_key} 掩码：version|source|media_type|tmdb_id|season
KEY_MASK = (0x37, 0xA1, 0x5C, 0xE9)

# 癫影文档列出的业务错误码，只用于给 SDK 异常归类，不改动原始信息
KNOWN_CODES = (
    "openapi_codec_required", "openapi_codec_invalid", "openapi_key_invalid",
    "rate_limited", "forbidden", "already_signed", "share_code_duplicate",
    "share_code_blacklisted", "bad_request", "conflict", "not_found",
)

# 解锁结果里的凭证字段名文档没有写，这里按常见命名多候选，取不到就报错
URL_KEYS = ("share_url", "url", "link", "share_link", "115_url", "offline_url",
            "magnet", "ed2k")
PWD_KEYS = ("access_code", "receive_code", "password", "pass_code",
            "extract_code", "share_password")

SHARE_ID_PATTERNS = (
    re.compile(r"share[_ ]?id\s*[:：=]?\s*(\d{1,12})", re.I),
    re.compile(r"分享\s*ID\s*[:：=]?\s*(\d{1,12})", re.I),
    re.compile(r"分享编号\s*[:：=]?\s*(\d{1,12})"),
)


class DianError(RuntimeError):
    """癫影接口或 SDK 相关错误，code 用于分支判断。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- 小工具


def _data_dir(context):
    path = Path((context or {}).get("data_dir") or ".")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path, obj, mode=0o600):
    path = Path(path)
    tmp = path.parent / ("%s.tmp.%s" % (path.name, secrets.token_hex(4)))
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def _ctx_params(params, context):
    """扩展回调（检索 / 解锁 / 消息）的已保存设置在 context['params']。"""
    if params:
        return params
    return (context or {}).get("params") or {}


def _pick(obj, *keys):
    """按候选键名取第一个有值的字段（None 和空串视为没有）。"""
    if not isinstance(obj, dict):
        return None
    for key in keys:
        if key in obj and obj[key] not in (None, ""):
            return obj[key]
    return None


def _get(result, *keys):
    """先在顶层找，再看 payload / data 里有没有（解锁等接口把凭证放在 payload）。"""
    for scope in (result, _pick(result, "payload"), _pick(result, "data")):
        if isinstance(scope, dict):
            value = _pick(scope, *keys)
            if value is not None:
                return value
    return None


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _base_url(params):
    return str((params or {}).get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")


def _rows(result):
    """从 list-shares 返回里取出分享数组。"""
    if isinstance(result, list):
        return [row for row in result if isinstance(row, dict)]
    for key in ("items", "list", "rows", "shares", "data"):
        value = _get(result, key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]
    return []


# ---------------------------------------------------------------- SDK 封装


def _sdk_paths(context):
    plugin_dir = (context or {}).get("plugin_dir")
    bases = [Path(plugin_dir)] if plugin_dir else []
    bases.append(Path(__file__).resolve().parent)
    paths = []
    for base in bases:
        for candidate in (base, base / "vendor", base / "sdk"):
            if candidate not in paths:
                paths.append(candidate)
    return paths


def _load_sdk(context):
    try:
        import dian115_openapi  # noqa: F401
        return sys.modules[SDK_PACKAGE]
    except ImportError:
        pass
    for base in _sdk_paths(context):
        if not (base / (SDK_PACKAGE + ".py")).is_file() \
                and not (base / SDK_PACKAGE).is_dir():
            continue
        if str(base) not in sys.path:
            sys.path.insert(0, str(base))
        try:
            import dian115_openapi  # noqa: F811
            return sys.modules[SDK_PACKAGE]
        except ImportError as exc:
            raise DianError(
                "SDK_IMPORT",
                "找到癫影 SDK 目录但导入失败：%s" % exc)
    raise DianError(
        "SDK_MISSING",
        "未找到癫影官方 SDK（%s）。癫影 OpenAPI v2 只接受加密 envelope，"
        "必须使用已审批开发者应用的 SDK：请把 SDK 放到插件包的 vendor/ 目录，"
        "或由管理员预装进 TgtoDrive 容器环境后重试。" % SDK_PACKAGE)


class DianClient:
    """官方 SDK 的薄封装：只做构造、调用与错误归类，不实现加解密。

    调用签名按癫影文档示例：
    ``Dian115OpenAPI(base_url=..., api_key=...)``、``client.signin("normal")``、
    ``client.list_shares({...})``、``client.unlock({...})``。
    写操作（签到、解锁）只按文档这一种签名调用一次，不做签名猜测重试，
    避免同一请求被提交两次。
    """

    def __init__(self, params, context):
        self.params = params or {}
        self.context = context or {}
        self.base_url = _base_url(self.params)
        self.api_key = str(self.params.get("api_key") or "").strip()
        if not self.api_key:
            raise DianError(
                "NO_KEY",
                "未填写癫影 OpenAPI Key：请在插件设置里填入自己的 Key"
                "（门户生成，明文只显示一次）。")
        if not self.base_url.startswith("https://"):
            raise DianError("BAD_BASE", "癫影门户地址必须是 https:// 开头的完整地址。")
        sdk = _load_sdk(self.context)
        cls = getattr(sdk, SDK_CLASS, None)
        if cls is None:
            raise DianError(
                "SDK_INVALID",
                "SDK 里没有 %s 类，请确认用的是 Python 版 SDK。" % SDK_CLASS)
        try:
            self._client = cls(base_url=self.base_url, api_key=self.api_key)
        except TypeError:
            self._client = cls(self.base_url, self.api_key)

    def _wrap(self, exc, name):
        text = str(exc)
        code = "UNKNOWN"
        for known in KNOWN_CODES:
            if known in text:
                code = known
                break
        else:
            if isinstance(exc, (urllib.error.URLError, OSError)) \
                    or "timed out" in text.lower():
                code = "NETWORK"
        if self.api_key:
            text = text.replace(self.api_key, "***")
        return DianError(code, "癫影接口 %s 失败（%s）：%s" % (name, code, text[:300]))

    def _call(self, names, args, read_only_alt=False):
        for name in names:
            fn = getattr(self._client, name, None)
            if not callable(fn):
                continue
            try:
                return fn(*args)
            except TypeError as exc:
                if not read_only_alt:
                    raise DianError(
                        "SDK_SIGNATURE",
                        "SDK 方法 %s 的参数与文档示例不一致：%s" % (name, exc))
                try:
                    return fn({})
                except TypeError as exc2:
                    raise DianError(
                        "SDK_SIGNATURE",
                        "SDK 方法 %s 的参数与文档示例不一致：%s" % (name, exc2))
            except Exception as exc:
                raise self._wrap(exc, name)
        raise DianError(
            "SDK_METHOD",
            "SDK 没有提供方法：%s（请核对 SDK 版本与文档）" % "/".join(names))

    def me(self):
        # 文档没有给 me 的调用示例，只读接口允许两种签名各试一次
        return self._call(("me", "get_me", "profile", "account"), (),
                          read_only_alt=True)

    def signin(self, mode):
        return self._call(("signin",), (mode,))

    def list_shares(self, payload):
        return self._call(("list_shares",), (payload,))

    def unlock(self, payload):
        return self._call(("unlock",), (payload,))


# ---------------------------------------------------------------- 门户链接


def _encode_resource_key(media_type, tmdb_id, season):
    raw = "1|tmdb|%s|%s|%s" % (media_type, int(tmdb_id), int(season or 0))
    buf = bytearray(raw.encode("utf-8"))
    for i in range(len(buf)):
        buf[i] ^= KEY_MASK[i % len(KEY_MASK)]
    return base64.urlsafe_b64encode(bytes(buf)).decode("ascii").rstrip("=")


def _decode_resource_key(key):
    """按癫影文档示例反解 /r/{key}，拿不到合法结构就返回 None。"""
    key = str(key or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,120}", key):
        return None
    try:
        buf = bytearray(base64.urlsafe_b64decode(key + "=" * (-len(key) % 4)))
    except Exception:
        return None
    for i in range(len(buf)):
        buf[i] ^= KEY_MASK[i % len(KEY_MASK)]
    try:
        parts = bytes(buf).decode("utf-8").split("|")
    except UnicodeDecodeError:
        return None
    if len(parts) != 5:
        return None
    version, source, media_type, tmdb_id, season = parts
    if version != "1" or source != "tmdb" or media_type not in ("movie", "tv"):
        return None
    if not tmdb_id.isdigit():
        return None
    return {
        "media_type": media_type,
        "tmdb_id": int(tmdb_id),
        "season": int(season) if season.lstrip("-").isdigit() else None,
    }


def _key_from_link(link):
    match = re.search(r"/r/([A-Za-z0-9_-]{8,120})", str(link or ""))
    return match.group(1) if match else ""


# ---------------------------------------------------------------- 字段映射


def _tag_decoded(row):
    tag = row.get("tag_decoded")
    return tag if isinstance(tag, dict) else {}


def _price(row):
    """返回 (是否已知, 积分数)。字段缺失、为空或不是数字时一律按「未知」处理，
    避免把拿不到的价格当成 0 积分而绕过扣分上限。"""
    raw = row.get("unlock_cost") if isinstance(row, dict) else None
    if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return False, 0
    try:
        price = int(raw)
    except (TypeError, ValueError):
        return False, 0
    if price < 0:
        return False, 0
    return True, price


def _title_of(row):
    tag = _tag_decoded(row)
    name = _pick(row, "file_name", "title", "offline_title", "title_override")
    if not name and isinstance(row.get("file_list"), list) and row["file_list"]:
        name = row["file_list"][0]
    parts = []
    if name:
        parts.append(str(name).strip())
    for value in (tag.get("resolution"), tag.get("source"), tag.get("release_group")):
        if value and str(value) not in " ".join(parts):
            parts.append(str(value))
    seasons = _pick(row, "seasons_csv")
    if seasons:
        parts.append("S%s" % seasons)
    episodes = _pick(row, "episodes_csv")
    if episodes:
        parts.append("E%s" % episodes)
    title = " ".join(part for part in parts if part).strip()
    if not title:
        title = str(row.get("tag") or "癫影资源")
    return title[:500]


def _detail_url(row, params, media):
    direct = _pick(row, "resource_key", "permalink", "detail_url", "url",
                   "share_page")
    if isinstance(direct, str) and direct.startswith("http"):
        return direct[:3000]
    if not params.get("build_detail_url", True):
        return ""
    media = media or {}
    tmdb_id = media.get("tmdb_id") or row.get("tmdb_id")
    media_type = media.get("media_type") or row.get("media_type")
    if not tmdb_id or media_type not in ("movie", "tv"):
        return ""
    season = media.get("season")
    if season is None:
        season = row.get("season") or 0
    try:
        key = _encode_resource_key(media_type, int(tmdb_id), int(season or 0))
    except (TypeError, ValueError):
        return ""
    return "%s/r/%s" % (_base_url(params), key)


def _quote_item(row, params, media):
    """癫影分享行 → 新协议 resolve 条目（只读查价，不解锁不扣分）。"""
    if not isinstance(row, dict):
        return None
    share_id = _pick(row, "share_id", "id")
    if share_id is None or not str(share_id).isdigit():
        return None
    share_id = int(share_id)
    resource_id = _pick(row, "resource_id")
    kind = str(row.get("share_kind") or "115").strip().lower()
    if kind not in ("115", "offline"):
        return None
    if kind == "115" and not params.get("enable_115", True):
        return None
    if kind == "offline" and not params.get("enable_offline", False):
        return None
    tag = _tag_decoded(row)
    owned = bool(row.get("is_unlocked"))
    known, price = _price(row)
    slug = "%s-%s" % (resource_id, share_id) if resource_id is not None \
        else str(share_id)

    bits = []
    if owned:
        bits.append("已解锁")
    elif not known:
        bits.append("积分未知")
    elif price:
        bits.append("解锁需 %s 积分" % price)
    else:
        bits.append("免费")
    bits.append("115 分享" if kind == "115"
                else "离线 %s" % (row.get("offline_type") or "链接"))
    size = _pick(row, "total_size_human", "size_human")
    if size:
        bits.append(str(size))
    subtitle_kind = _pick(row, "subtitle_kind")
    if subtitle_kind:
        bits.append(str(subtitle_kind))
    use_count = row.get("use_count")
    if use_count:
        bits.append("热度 %s" % use_count)

    item = {
        "title": _title_of(row),
        "link_type": "resolve",
        "slug": slug,
        "provider": "115",
        "unlock_points": 0 if owned else price,
        "points_known": bool(known),
        "is_unlocked": owned,
        "remark": " · ".join(bits),
    }
    url = _detail_url(row, params, media)
    if url:
        item["url"] = url
    if size:
        item["size"] = str(size)
    if tag.get("resolution"):
        item["resolution"] = str(tag["resolution"])
    source_tags = []
    for key in ("source", "platform", "video_codec", "video_bit", "hdr",
                "audio_codec", "frame_rate", "effects"):
        value = tag.get(key)
        if isinstance(value, list):
            source_tags.extend(str(v) for v in value if v)
        elif value:
            source_tags.append(str(value))
    if source_tags:
        item["source_tags"] = source_tags
    if row.get("has_chinese_subtitle") or tag.get("chn_sub"):
        item["subtitle_languages"] = ["CHS"]
    if subtitle_kind:
        item["subtitle_types"] = [str(subtitle_kind)]
    if tag.get("release_group"):
        item["release_group"] = str(tag["release_group"])
    sharer = _pick(row, "sharer_name", "sharer", "nickname")
    if sharer:
        item["sharer"] = str(sharer)
    created_at = _pick(row, "created_at")
    if created_at:
        item["published_at"] = str(created_at)
    return item


def _account_view(me):
    """me 接口 → 账号展示字段（字段名待核对，取不到就留空）。"""
    me = me if isinstance(me, dict) else {}
    entitlements = _get(me, "entitlements")
    entitlements = entitlements if isinstance(entitlements, dict) else {}
    return {
        "nickname": _pick(me, "nickname", "nick_name", "name", "username"),
        "points": _pick(me, "points", "point", "balance", "credit"),
        "vip": _pick(me, "is_vip", "vip", "vip_status", "vip_active"),
        "level": _pick(entitlements, "level", "level_name", "grade")
        or _pick(me, "level"),
        "daily_api": _pick(entitlements, "daily_api_remaining",
                           "daily_api_left", "api_daily_remaining",
                           "daily_call_remaining", "daily_api_quota",
                           "daily_call_limit", "api_daily_limit"),
        "unlock_left": _pick(entitlements, "unlock_remaining", "unlock_left",
                             "daily_unlock_remaining", "unlock_quota",
                             "unlock_daily_limit"),
    }


def _points_in(result):
    if not isinstance(result, dict):
        return None
    value = _get(result, "points", "balance", "points_left", "current_points",
                 "remaining_points")
    return _int(value, None) if value is not None else None


def _points_of(me):
    value = _account_view(me).get("points")
    return _int(value, None) if value is not None else None


def _credentials(result):
    url = _get(result, *URL_KEYS)
    if isinstance(url, list):
        url = "\n".join(str(part).strip() for part in url if str(part).strip())
    url = str(url or "").strip()
    password = _get(result, *PWD_KEYS)
    password = str(password).strip() if password not in (None, "") else ""
    return url[:3000], password


# ---------------------------------------------------------------- 本地记录


def _remember_many(context, pairs, media):
    """把「slug → 资源定位」记到本地，解锁时用它回查最新价格。"""
    if not pairs:
        return
    path = _data_dir(context) / "quote_index.json"
    index = _load_json(path, {})
    if not isinstance(index, dict):
        index = {}
    now = int(time.time())
    for slug, row in pairs:
        index[str(slug)] = {
            "resource_id": _pick(row, "resource_id"),
            "tmdb_id": (media or {}).get("tmdb_id") or row.get("tmdb_id"),
            "media_type": (media or {}).get("media_type") or row.get("media_type"),
            "season": (media or {}).get("season"),
            "at": now,
        }
    if len(index) > 500:
        for key in sorted(index, key=lambda k: _int((index[k] or {}).get("at"), 0))[:-500]:
            index.pop(key, None)
    try:
        _save_json(path, index)
    except OSError:
        pass


def _trim(cache, keep):
    if len(cache) > keep:
        for key in sorted(cache, key=lambda k: _int((cache[k] or {}).get("at"), 0))[:-keep]:
            cache.pop(key, None)


# ---------------------------------------------------------------- 影视探索检索


def _tmdb_fallback(query, params):
    """实验性：用本体 /api/media/search 把片名换成 TMDB ID（返回结构未核实）。"""
    token = str((params or {}).get("ttd_token") or "").strip()
    title = str((query or {}).get("title") or "").strip()
    if not token or not title:
        return None
    qs = {"q": title[:100]}
    if query.get("media_type") in ("movie", "tv"):
        qs["media_type"] = query["media_type"]
    url = _ttd_base(params) + "/api/media/search?" + urllib.parse.urlencode(qs)
    try:
        resp = _http_json(
            "GET", url,
            headers={"Authorization": "Bearer " + token,
                     "X-Toolbox-Request": "1"},
            timeout=8)
    except Exception:
        return None
    rows = []
    scopes = [resp]
    if isinstance(resp, dict):
        scopes.append(resp.get("data"))
    for scope in scopes:
        if not isinstance(scope, dict):
            continue
        for key in ("items", "results", "list", "data"):
            value = scope.get(key)
            if isinstance(value, list):
                rows = [row for row in value if isinstance(row, dict)]
                break
        if rows:
            break
    if not rows and isinstance(resp, list):
        rows = [row for row in resp if isinstance(row, dict)]
    names = {title}
    names.update(str(alias).strip() for alias in (query.get("aliases") or [])
                 if str(alias).strip())
    year = str(query.get("year") or "").strip()
    best, best_score = None, 0
    for row in rows[:50]:
        tmdb_id = _pick(row, "tmdb_id", "id")
        media_type = _pick(row, "media_type", "type")
        if tmdb_id is None or media_type not in ("movie", "tv"):
            continue
        name = str(_pick(row, "title", "name", "original_title") or "")
        score = 0
        if name and name in names:
            score += 3
        elif name and any(candidate and candidate in name for candidate in names):
            score += 1
        if year and str(_pick(row, "year", "release_year", "first_air_year") or "") == year:
            score += 2
        if query.get("media_type") in ("movie", "tv") \
                and media_type == query["media_type"]:
            score += 1
        if score > best_score:
            best = {"tmdb_id": _int(tmdb_id, 0), "media_type": media_type}
            best_score = score
    if not best or best_score < 3:
        return None
    return best


def search_resources(query, params, context):
    """只读检索：返回 resolve 条目带积分报价，绝不调用解锁、绝不扣分。

    癫影只支持按 resource_id 或 tmdb_id + media_type 查询，没有关键词搜索；
    缺少 TMDB ID 时返回空列表。
    """
    context = context or {}
    params = _ctx_params(params, context)
    query = query or {}
    if not (params.get("enable_115", True)
            or params.get("enable_offline", False)):
        return {"items": []}
    provider = str(query.get("provider") or "").strip()
    if provider and provider != "115":
        return {"items": []}
    media_type = query.get("media_type") \
        if query.get("media_type") in ("movie", "tv") else ""
    tmdb_id = query.get("tmdb_id")
    season = query.get("season")
    if not tmdb_id and params.get("tmdb_fallback"):
        found = _tmdb_fallback(query, params)
        if found:
            tmdb_id = found.get("tmdb_id") or tmdb_id
            media_type = found.get("media_type") or media_type
    if not tmdb_id or not media_type:
        return {"items": []}

    payload = {"tmdb_id": _int(tmdb_id, 0), "media_type": media_type}
    if media_type == "tv" and season is not None:
        payload["season"] = _int(season, 0)
    payload["size"] = max(1, min(100, _int(params.get("page_size"), 30)))

    cache_key = json.dumps(
        [payload, bool(params.get("enable_115", True)),
         bool(params.get("enable_offline", False)),
         bool(params.get("build_detail_url", True))],
        sort_keys=True, ensure_ascii=False)
    ttl = max(0, _int(params.get("search_cache_ttl"), 300))
    cache_path = _data_dir(context) / "search_cache.json"
    cache = _load_json(cache_path, {})
    if not isinstance(cache, dict):
        cache = {}
    hit = cache.get(cache_key) or {}
    if ttl and hit.get("items") is not None \
            and time.time() - _int(hit.get("at"), 0) < ttl:
        return {"items": hit["items"]}

    client = DianClient(params, context)
    data = None
    last_err = None
    for attempt in (0, 1):
        try:
            data = client.list_shares(dict(payload))
            last_err = None
            break
        except DianError as exc:
            last_err = exc
            if attempt or exc.code not in ("NETWORK", "UNKNOWN"):
                break
            time.sleep(0.6)
    if last_err is not None:
        if hit.get("items") is not None \
                and time.time() - _int(hit.get("at"), 0) < 600:
            return {"items": hit["items"]}
        raise last_err

    media = {"tmdb_id": payload["tmdb_id"], "media_type": media_type,
             "season": payload.get("season")}
    items = []
    pairs = []
    for row in _rows(data)[:100]:
        item = _quote_item(row, params, media)
        if not item:
            continue
        items.append(item)
        pairs.append((item["slug"], row))
    _remember_many(context, pairs, media)
    if ttl:
        cache[cache_key] = {"at": time.time(), "items": items}
        _trim(cache, 30)
        try:
            _save_json(cache_path, cache)
        except OSError:
            pass
    return {"items": items}


# ---------------------------------------------------------------- 按需解锁


def _split_slug(slug):
    """slug 形如 ``{resource_id}-{share_id}`` 或纯 ``share_id``。"""
    slug = str(slug or "").strip()
    if not slug:
        return None, None
    if "-" in slug:
        left, _, right = slug.rpartition("-")
        if left.isdigit() and right.isdigit():
            return int(left), int(right)
    if slug.isdigit():
        return None, int(slug)
    return None, None


def _lookup_payload(entry):
    entry = entry or {}
    if entry.get("resource_id") is not None:
        payload = {"resource_id": _int(entry.get("resource_id"), 0)}
    elif entry.get("tmdb_id") and entry.get("media_type") in ("movie", "tv"):
        payload = {"tmdb_id": _int(entry.get("tmdb_id"), 0),
                   "media_type": entry["media_type"]}
        if entry["media_type"] == "tv" and entry.get("season") is not None:
            payload["season"] = _int(entry.get("season"), 0)
    else:
        return None
    payload["size"] = 100
    return payload


def _find_row(client, entry, share_id):
    payload = _lookup_payload(entry)
    if payload is None:
        return None
    for row in _rows(client.list_shares(payload)):
        sid = _pick(row, "share_id", "id")
        if sid is not None and str(sid) == str(share_id):
            return row
    return None


def resolve_resource(item, action, context):
    """用户点转存 / 复制并确认后才解锁。

    癫影的 unlock 没有「扣分上限」参数，所以这里先回查最新解锁积分：
    超过 context['max_points'] 就返回 price_changed，不解锁不扣分；
    查不到价格或查不到这条分享时同样拒绝，避免超额扣分。
    解锁后按积分差计算实际扣分，并把结果缓存到本地保证幂等。
    """
    context = context or {}
    params = _ctx_params(None, context)
    item = item or {}
    resource_id, share_id = _split_slug(item.get("slug"))
    if share_id is None:
        raise RuntimeError("癫影资源标识缺失，请重新检索后再点转存 / 复制。")
    max_points = _int(context.get("max_points", item.get("max_points", 0)), 0)

    data_dir = _data_dir(context)
    cache_path = data_dir / "unlocked.json"
    cache = _load_json(cache_path, {})
    if not isinstance(cache, dict):
        cache = {}
    hit = cache.get(str(share_id))
    if isinstance(hit, dict) and hit.get("share_url"):
        out = {"share_url": hit["share_url"], "points_spent": 0}
        if hit.get("password"):
            out["password"] = hit["password"]
        if hit.get("balance") is not None:
            out["balance"] = hit["balance"]
        return out

    client = DianClient(params, context)
    index = _load_json(data_dir / "quote_index.json", {})
    entry = index.get(str(item.get("slug"))) if isinstance(index, dict) else None
    if not isinstance(entry, dict):
        entry = {"resource_id": resource_id} if resource_id is not None else None
    row = _find_row(client, entry, share_id)
    if row is None:
        raise RuntimeError(
            "无法核对这条分享的最新解锁积分（缺少检索记录，或分享已不在列表里），"
            "为避免超额扣分已拒绝解锁；请重新检索后再操作。")
    owned = bool(row.get("is_unlocked"))
    known, price = _price(row)
    if not known:
        raise RuntimeError(
            "癫影没有返回这条分享的解锁积分，无法保证扣分上限，已拒绝解锁。")
    if not owned and price > max_points:
        return {"error": "price_changed"}

    balance_before = None
    if not owned and price > 0:
        try:
            balance_before = _points_of(client.me())
        except DianError:
            balance_before = None

    payload = {"share_id": share_id}
    rid = _pick(row, "resource_id")
    if rid is None:
        rid = resource_id
    if rid is not None:
        payload["resource_id"] = _int(rid, 0)
    result = client.unlock(payload)
    share_url, password = _credentials(result)
    if not share_url:
        raise RuntimeError(
            "癫影解锁没有返回分享链接，未转存；请到癫影积分流水确认是否扣分。")
    balance = _points_in(result)
    if balance is None:
        try:
            balance = _points_of(client.me())
        except DianError:
            balance = None
    if owned or price == 0:
        spent = 0
    elif balance_before is not None and balance is not None:
        spent = max(0, balance_before - balance)
    else:
        spent = price

    cache[str(share_id)] = {"share_url": share_url, "password": password,
                            "points_spent": spent, "balance": balance,
                            "at": int(time.time())}
    _trim(cache, 500)
    try:
        _save_json(cache_path, cache)
    except OSError:
        pass
    out = {"share_url": share_url, "points_spent": spent}
    if password:
        out["password"] = password
    if balance is not None:
        out["balance"] = balance
    return out


# ---------------------------------------------------------------- 消息识别


def _share_id_from_text(text):
    for pattern in SHARE_ID_PATTERNS:
        match = pattern.search(text or "")
        if match:
            return int(match.group(1))
    return None


def handle_message(message, context):
    """机器人 / 频道转发癫影链接：只识别查价，不在消息里解锁。

    链接形如 ``/r/{resource_key}``，能反解出 media_type 与 TMDB ID；
    消息正文里的 share_id 用于在候选里定位具体分享，没有 share_id 时
    只有唯一候选（或正文 TAG 精确命中唯一一条）才认领。
    """
    context = context or {}
    params = _ctx_params(None, context)
    message = message or {}
    links = message.get("links") or []
    text = str(message.get("text") or "")

    media = None
    for link in links:
        media = _decode_resource_key(_key_from_link(link))
        if media:
            break
    share_id = _share_id_from_text(text)
    if not media and share_id is None:
        return None

    want = str(message.get("provider") or "").strip()
    if want and want != "115":
        return {"claimed": True,
                "summary": "已识别癫影资源，但频道目标网盘是 %s，插件只提供 115 分享，"
                           "未解锁未扣分。" % want}
    if not media:
        return {"claimed": True,
                "summary": "已识别癫影分享 %s，但链接里没有门户媒体标识（/r/{key}），"
                           "无法核对价格，未解锁未扣分。" % share_id}
    if not (params.get("enable_115", True)
            or params.get("enable_offline", False)):
        return {"claimed": True,
                "summary": "已识别癫影资源，但插件设置已关闭全部分享类型，"
                           "未解锁未扣分。"}
    try:
        client = DianClient(params, context)
    except DianError as exc:
        return {"claimed": True,
                "summary": "已识别癫影资源，但插件不可用（%s），未解锁未扣分。" % exc}

    payload = {"tmdb_id": media["tmdb_id"], "media_type": media["media_type"],
               "size": 100}
    if media["media_type"] == "tv" and media.get("season") is not None:
        payload["season"] = media["season"]
    try:
        rows = _rows(client.list_shares(payload))
    except DianError as exc:
        return {"claimed": True,
                "summary": "已识别癫影资源，但查询分享失败（%s），未解锁未扣分。" % exc}

    candidates = [row for row in rows if _quote_item(row, params, media)]
    if share_id is not None:
        row = next((r for r in candidates
                    if str(_pick(r, "share_id", "id")) == str(share_id)), None)
        if row is None:
            return {"claimed": True,
                    "summary": "已识别癫影分享 %s，但当前列表里查不到它"
                               "（可能已失效，或不是已启用的分享类型），未解锁未扣分。"
                               % share_id}
    else:
        tagged = [r for r in candidates
                  if isinstance(r.get("tag"), str) and r["tag"] and r["tag"] in text]
        pool = tagged or candidates
        if len(pool) != 1:
            return {"claimed": True,
                    "summary": "已识别癫影媒体（TMDB %s），站内有 %d 条候选分不清是哪条，"
                               "未解锁未扣分；请到影视探索搜片名手动选择。"
                               % (media["tmdb_id"], len(pool))}
        row = pool[0]

    item = _quote_item(row, params, media)
    _remember_many(context, [(item["slug"], row)], media)
    return {"claimed": True, "item": item}


# ---------------------------------------------------------------- 签到与通知


def _http_json(method, url, headers=None, body=None, timeout=10):
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    hdrs.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _ttd_base(params):
    return str((params or {}).get("ttd_base") or DEFAULT_TTD_BASE).strip().rstrip("/")


def _send_notify(params, text):
    """用本体已配置的 Telegram 通知机器人推送。返回说明，失败不抛错。"""
    params = params or {}
    if not params.get("notify_checkin", True):
        return "机器人通知已关闭。"
    token = str(params.get("ttd_token") or "").strip()
    if not token:
        return "未填 TTD OpenAPI 令牌，未发机器人通知（结果已记运行记录）。"
    try:
        cfg = _http_json(
            "GET", _ttd_base(params) + "/api/notify-bots",
            headers={"Authorization": "Bearer " + token,
                     "X-Toolbox-Request": "1"})
        cfg = cfg if isinstance(cfg, dict) else {}
        bots = cfg.get("bots") or (cfg.get("data") or {}).get("bots") or []
        bot = next((b for b in bots if b.get("is_system")),
                   bots[0] if bots else None)
        if not bot or not bot.get("bot_token") or not bot.get("admin_user_id"):
            return "本体未配置通知机器人，未发通知。"
        _http_json(
            "POST",
            "https://api.telegram.org/bot%s/sendMessage" % bot["bot_token"],
            body={"chat_id": bot["admin_user_id"], "text": text}, timeout=15)
        return "机器人通知已发送。"
    except Exception as exc:
        return "机器人通知发送失败：%s" % exc


def _notify_text(view, mode, result, already=False, test=False):
    view = view or {}
    result = result if isinstance(result, dict) else {}
    kind = "幸运签到" if mode == "lucky" else "每日签到"
    lines = ["癫影签到成功: OpenAPI Key 账号（%s）" % kind]
    earned = _get(result, "earned", "earn", "points_added", "add_points",
                  "delta", "reward")
    points = _points_in(result)
    if points is None:
        points = view.get("points")
    if test:
        resp = "签到通知测试"
    elif already:
        resp = "今日已签到"
    elif earned is None:
        resp = "签到成功"
    elif _int(earned, 0) >= 0:
        resp = "签到成功，获得 %s 积分" % earned
    else:
        resp = "签到成功，扣除 %s 积分" % abs(_int(earned, 0))
    lines.append("响应: " + resp)
    if view.get("nickname"):
        lines.append("账号: %s" % view["nickname"])
    if view.get("level"):
        lines.append("等级: %s" % view["level"])
    if points is not None:
        lines.append("积分: {:,}".format(points) if isinstance(points, int)
                     else "积分: %s" % points)
    quota = []
    if view.get("daily_api") is not None:
        quota.append("每日 API 剩余 %s" % view["daily_api"])
    if view.get("unlock_left") is not None:
        quota.append("解锁剩余 %s" % view["unlock_left"])
    if quota:
        lines.append("额度: " + "，".join(quota))
    return "\n".join(lines)


def _checkin_time(params):
    raw = str((params or {}).get("checkin_time") or "00:05").strip()
    match = re.match(r"^(\d{1,2}):(\d{2})$", raw)
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        return 0, 5
    return int(match.group(1)), int(match.group(2))


def _checkin(params, context, scheduled=False):
    params = params or {}
    if scheduled and not params.get("auto_checkin", True):
        return "自动签到已关闭，跳过。"
    now = datetime.now(CST)
    today = now.strftime("%Y-%m-%d")
    state_path = _data_dir(context) / "checkin.json"
    state = _load_json(state_path, {})
    if not isinstance(state, dict):
        state = {}
    if scheduled:
        if state.get("last_date") == today:
            return "今日已签到（%s），跳过。" % today
        hour, minute = _checkin_time(params)
        if (now.hour, now.minute) < (hour, minute):
            return "未到签到时间 %02d:%02d，跳过。" % (hour, minute)

    mode = "lucky" if params.get("checkin_mode") == "lucky" else "normal"
    client = DianClient(params, context)
    already = False
    result = {}
    try:
        result = client.signin(mode)
    except DianError as exc:
        if exc.code == "already_signed" or "already_signed" in str(exc):
            already = True
        else:
            raise
    try:
        view = _account_view(client.me())
    except DianError:
        view = {}
    points = _points_in(result)
    if points is None:
        points = view.get("points")
    _save_json(state_path, {"last_date": today, "points": points, "mode": mode,
                            "at": int(time.time())})
    if already:
        return "癫影今日已签到，积分余额 %s。" % (
            points if points is not None else "未知")
    earned = _get(result, "earned", "earn", "points_added", "add_points",
                  "delta", "reward")
    label = "幸运签到" if mode == "lucky" else "签到"
    msg = "癫影%s成功" % label
    if earned is not None:
        msg += "，获得 %s 积分" % earned
    msg += "，余额 %s。" % (points if points is not None else "未知")
    msg += _send_notify(params, _notify_text(view, mode, result))
    return msg


def _test(params, context):
    client = DianClient(params, context)
    view = _account_view(client.me())
    bits = []
    if view.get("nickname"):
        bits.append("账号 %s" % view["nickname"])
    if view.get("level"):
        bits.append("等级 %s" % view["level"])
    if view.get("vip") is not None:
        bits.append("VIP %s" % ("是" if view["vip"] else "否"))
    bits.append("积分 %s" % (view["points"] if view["points"] is not None
                             else "未知"))
    if view.get("daily_api") is not None:
        bits.append("每日 API 剩余 %s" % view["daily_api"])
    if view.get("unlock_left") is not None:
        bits.append("解锁剩余 %s" % view["unlock_left"])
    return "连接正常：" + "，".join(bits) + "。"


def _notify_test(params, context):
    client = DianClient(params, context)
    view = _account_view(client.me())
    mode = "lucky" if (params or {}).get("checkin_mode") == "lucky" else "normal"
    text = _notify_text(view, mode, {}, test=True)
    return "通知测试：" + _send_notify(params, text) + "\n" + text


# ---------------------------------------------------------------- 插件页运行


def run(params, context):
    params = params or {}
    context = context or {}
    action = params.get("action") or "test"
    if action == "checkin":
        msg = _checkin(params, context, scheduled=False)
    elif action == "scheduled":
        msg = _checkin(params, context, scheduled=True)
    elif action == "notify_test":
        msg = _notify_test(params, context)
    else:
        msg = _test(params, context)
    return {"message": msg,
            "ui": [{"type": "alert", "text": msg, "style": {"tone": "success"}}]}

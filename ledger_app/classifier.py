"""Rule and optional OpenAI-compatible classification helpers.

The module deliberately has no local-model dependency.  When an API is not
configured, callers receive ``未分类`` and can continue generating reports.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit


DEFAULT_CATEGORIES = (
    "餐饮",
    "购物",
    "交通",
    "医疗",
    "娱乐/会员",
    "公益",
    "数字服务",
    "转账/红包",
    "退款",
    "其他",
    "未分类",
)
DEFAULT_MODEL_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "model_providers.json"


@dataclass(frozen=True)
class ClassificationResult:
    category: str
    source: str
    confidence: float | None = None
    error: str | None = None


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _normal(value: Any) -> str:
    return re.sub(r"\s+", "", _text(value)).casefold()


def _default_model_profile() -> dict[str, Any]:
    return {
        "id": "default",
        "name": "环境变量默认配置",
        "base_url": (
            os.environ.get("WX_LEDGER_API_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "https://api.openai.com/v1"
        ).rstrip("/"),
        "model": os.environ.get("WX_LEDGER_API_MODEL") or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini",
        "api_key_env": "WX_LEDGER_API_KEY",
        "timeout": _profile_timeout(os.environ.get("WX_LEDGER_API_TIMEOUT", "20")),
    }


def _profile_timeout(value: Any) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        timeout = 20.0
    return max(1.0, min(timeout, 120.0))


def _safe_https_base_url(value: Any) -> str | None:
    """Return a usable HTTPS endpoint or ``None`` for unsafe configuration."""
    base_url = _text(value).rstrip("/")
    try:
        parsed = urlsplit(base_url)
        # Accessing ``port`` validates malformed values such as ``:not-a-port``.
        _ = parsed.port
    except ValueError:
        return None
    # Credentials in a URL can leak through logs/proxies and are never needed
    # because API keys are sent via the Authorization header.
    if (
        parsed.scheme.lower() != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    return base_url


def _safe_api_error(error: Any, *, secret: str = "") -> str:
    """Keep provider errors useful without persisting paths or credentials."""
    message = str(error or "").strip()
    if len(secret) >= 4:
        message = message.replace(secret, "[密钥已隐藏]")
    message = re.sub(r"(?i)\bsk[-_][A-Za-z0-9][A-Za-z0-9_-]{9,}\b", "[密钥已隐藏]", message)
    message = re.sub(
        r"(?i)(bearer\s+|api[_-]?key\s*[:=]\s*)[^\s,;]+",
        r"\1[密钥已隐藏]",
        message,
    )
    message = re.sub(r"(?i)(?:[A-Z]:[\\/]|\\\\)[^\r\n\"']+", "[路径已隐藏]", message)
    message = re.sub(
        r"(?<![\w:])/(?:Users|home|tmp|var|private|mnt)/[^\s\"']+",
        "[路径已隐藏]",
        message,
    )
    return message[:500] or "外部模型请求失败"


def _normalize_model_profile(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    profile_id = _text(raw.get("id"))
    base_url = _safe_https_base_url(raw.get("base_url"))
    model = _text(raw.get("model"))
    api_key_env = _text(raw.get("api_key_env"))
    if not profile_id or not base_url or not model or not api_key_env:
        return None
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", api_key_env):
        return None
    return {
        "id": profile_id[:100],
        "name": (_text(raw.get("name")) or profile_id)[:200],
        "base_url": base_url,
        "model": model[:200],
        "api_key_env": api_key_env,
        "timeout": _profile_timeout(raw.get("timeout", 20)),
    }


def _load_local_model_secrets(source: Path, payload: Mapping[str, Any] | None) -> dict[str, str]:
    configured = _text(payload.get("secrets_file")) if payload else ""
    secrets_path = source.parent / (configured or "model_secrets.json")
    if not secrets_path.is_file():
        return {}
    try:
        secret_payload = json.loads(secrets_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    values = secret_payload.get("keys", secret_payload) if isinstance(secret_payload, Mapping) else {}
    if not isinstance(values, Mapping):
        return {}
    return {
        _text(profile_id): _text(api_key)
        for profile_id, api_key in values.items()
        if _text(profile_id) and _text(api_key)
    }


def load_model_profiles(config_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Load model profiles and merge optional local-only credentials.

    Invalid optional profile entries are ignored so a configuration typo can
    never stop bill imports or offline reports.
    """
    selected = config_path or os.environ.get("WX_LEDGER_MODEL_CONFIG") or DEFAULT_MODEL_CONFIG_PATH
    profiles: list[dict[str, Any]] = []
    source = Path(selected).expanduser()
    payload: Mapping[str, Any] | None = None
    if source.is_file():
        try:
            loaded = json.loads(source.read_text(encoding="utf-8"))
            payload = loaded if isinstance(loaded, Mapping) else None
            values = payload.get("profiles", []) if isinstance(payload, Mapping) else []
            if isinstance(values, list):
                for value in values:
                    if isinstance(value, Mapping):
                        profile = _normalize_model_profile(value)
                        if profile:
                            profiles.append(profile)
        except (OSError, ValueError, TypeError):
            pass
    default_profile = _default_model_profile()
    if (
        _safe_https_base_url(default_profile.get("base_url"))
        and not any(profile["id"] == default_profile["id"] for profile in profiles)
    ):
        profiles.append(default_profile)
    local_secrets = _load_local_model_secrets(source, payload)
    for profile in profiles:
        if local_secrets.get(profile["id"]):
            profile["_api_key"] = local_secrets[profile["id"]]
    # Last declaration wins while retaining deterministic display order.
    unique: dict[str, dict[str, Any]] = {}
    for profile in profiles:
        unique[profile["id"]] = profile
    return list(unique.values())


def public_model_profile(profile: Mapping[str, Any]) -> dict[str, Any]:
    """Return profile metadata without ever resolving or exposing its key."""
    result = {
        "id": _text(profile.get("id")),
        "name": _text(profile.get("name")),
        "base_url": _text(profile.get("base_url")),
        "model": _text(profile.get("model")),
        "api_key_env": _text(profile.get("api_key_env")),
        "timeout": _profile_timeout(profile.get("timeout", 20)),
    }
    result["configured"] = api_is_configured(profile)
    return result


def get_model_profile(profile_id: str, config_path: str | Path | None = None) -> dict[str, Any] | None:
    return next(
        (profile for profile in load_model_profiles(config_path) if profile["id"] == profile_id),
        None,
    )


def load_category_rules(path: str | Path | None = None) -> dict[str, Any]:
    """Load a permissive JSON rule format, falling back to built-in rules."""
    selected = path or os.environ.get("WX_LEDGER_CATEGORY_CONFIG") or os.environ.get("CATEGORY_CONFIG")
    if selected is None:
        candidate = Path.cwd() / "config" / "categories.json"
        if candidate.is_file():
            selected = candidate
    rules: dict[str, Any] = {
        "categories": list(DEFAULT_CATEGORIES),
        "exact_merchants": {},
        "keywords": {
            "餐饮": ["餐厅", "饭店", "咖啡", "奶茶", "美团", "饿了么", "肯德基", "麦当劳"],
            "购物": ["淘宝", "天猫", "京东", "拼多多", "超市", "便利店", "商场"],
            "交通": ["滴滴", "高德", "铁路", "12306", "地铁", "公交", "加油", "停车"],
            "医疗": ["医院", "诊所", "药房", "药店", "医疗"],
            "娱乐/会员": ["会员", "视频", "音乐", "游戏", "电影院", "网吧"],
            "公益": ["基金会", "公益", "慈善", "支教", "捐款"],
            "数字服务": ["话费", "充值", "宽带", "软件", "云服务"],
            "转账/红包": ["转账", "红包", "亲属卡"],
        },
    }
    if selected:
        source = Path(selected).expanduser()
        if source.is_file():
            try:
                loaded = json.loads(source.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping):
                    rules = _merge_rules(rules, dict(loaded))
            except (OSError, ValueError, TypeError):
                # A malformed optional config must not prevent offline analysis.
                pass
    categories = rules.get("categories", DEFAULT_CATEGORIES)
    if isinstance(categories, Mapping):
        categories = list(categories.keys())
    categories = [str(item).strip() for item in categories if str(item).strip()]
    for category in DEFAULT_CATEGORIES:
        if category not in categories:
            categories.append(category)
    rules["categories"] = categories
    return rules


def _merge_rules(base: dict[str, Any], loaded: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in loaded.items():
        if key in {"keywords", "exact_merchants", "merchant_exact", "categories"}:
            old = merged.get(key)
            if isinstance(old, Mapping) and isinstance(value, Mapping):
                combined = dict(old)
                combined.update(value)
                merged[key] = combined
            elif isinstance(old, list) and isinstance(value, list):
                merged[key] = old + value
            else:
                merged[key] = value
        else:
            merged[key] = value
    # A compact ``categories: {name: {keywords: [...]}}`` form is supported.
    category_map = loaded.get("categories")
    if isinstance(category_map, Mapping):
        keyword_map = dict(merged.get("keywords", {}))
        exact_map = dict(merged.get("exact_merchants", {}))
        for category, definition in category_map.items():
            if not isinstance(definition, Mapping):
                continue
            words = list(keyword_map.get(category, []))
            words.extend(definition.get("keywords", []) or [])
            words.extend(definition.get("merchants", []) or [])
            keyword_map[category] = words
            for merchant in definition.get("exact_merchants", []) or []:
                exact_map[_text(merchant)] = category
        merged["keywords"] = keyword_map
        merged["exact_merchants"] = exact_map
        merged["categories"] = list(category_map.keys())
    return merged


def category_names(rules: Mapping[str, Any] | None = None) -> list[str]:
    data = rules or load_category_rules()
    names = data.get("categories", DEFAULT_CATEGORIES)
    if isinstance(names, Mapping):
        names = names.keys()
    return [str(name) for name in names]


def _record_value(record: Any, name: str) -> str:
    if isinstance(record, Mapping):
        return _text(record.get(name, ""))
    return _text(getattr(record, name, ""))


def classify_by_rules(record: Any, rules: Mapping[str, Any] | None = None) -> ClassificationResult | None:
    """Return a local rule match, or ``None`` when no rule matches."""
    data = rules or load_category_rules()
    categories = set(category_names(data))
    merchant = _record_value(record, "counterparty")
    item = _record_value(record, "item")
    transaction_type = _record_value(record, "transaction_type")
    status = _record_value(record, "status")
    haystack = _normal(" ".join((merchant, item, transaction_type, status)))

    # Refund income should not be swallowed by broad rules such as "转账" or
    # "12306". Status-only refunds keep their original spending category and
    # are represented separately by transactions.is_refund.
    if "退款" in _normal(transaction_type) and "退款" in categories:
        return ClassificationResult("退款", "rule", 1.0)

    exact = data.get("exact_merchants", data.get("merchant_exact", {}))
    if isinstance(exact, Mapping):
        for name, category in exact.items():
            if _normal(name) == _normal(merchant) and str(category) in categories:
                return ClassificationResult(str(category), "rule", 1.0)

    keyword_map = data.get("keywords", {})
    if isinstance(keyword_map, Mapping):
        # Preserve JSON insertion order so a user's explicit order is honored.
        for category, words in keyword_map.items():
            if str(category) not in categories or not isinstance(words, (list, tuple, set)):
                continue
            for word in words:
                if _normal(word) and _normal(word) in haystack:
                    return ClassificationResult(str(category), "rule", 0.9)

    return None


def _profile_api_key(profile: Mapping[str, Any] | None = None) -> str | None:
    if profile:
        local_key = _text(profile.get("_api_key"))
        if local_key:
            return local_key
        api_key = os.environ.get(_text(profile.get("api_key_env")))
        if not api_key and _text(profile.get("id")) == "default":
            api_key = os.environ.get("OPENAI_API_KEY")
        return api_key
    return os.environ.get("WX_LEDGER_API_KEY") or os.environ.get("OPENAI_API_KEY")


def api_is_configured(profile: Mapping[str, Any] | None = None) -> bool:
    if not _profile_api_key(profile):
        return False
    if profile is None:
        base_url = (
            os.environ.get("WX_LEDGER_API_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "https://api.openai.com/v1"
        )
        model = os.environ.get("WX_LEDGER_API_MODEL") or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini"
    else:
        base_url = profile.get("base_url")
        model = profile.get("model")
    return bool(_safe_https_base_url(base_url) and _text(model))


def classification_cache_key(
    record: Any,
    provider_id: str | None = None,
    model: str | None = None,
) -> str:
    # Only these three non-sensitive fields are ever sent to the API/cache.
    payload = {
        "transaction_type": _record_value(record, "transaction_type"),
        "counterparty": _record_value(record, "counterparty"),
        "item": _record_value(record, "item"),
    }
    if provider_id is not None or model is not None:
        payload["provider_id"] = _text(provider_id)
        payload["model"] = _text(model)
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def classify_with_api(
    record: Any,
    *,
    categories: list[str] | None = None,
    timeout: float | None = None,
    profile: Mapping[str, Any] | None = None,
) -> ClassificationResult:
    """Classify with an OpenAI-compatible endpoint.

    The request body intentionally contains no amount, timestamps, notes, or
    transaction identifiers.
    """
    api_key = _profile_api_key(profile)
    if not api_key:
        return ClassificationResult("未分类", "unclassified", error="未配置分类 API")
    names = categories or category_names()
    base_url = _text(profile.get("base_url")) if profile else (
        os.environ.get("WX_LEDGER_API_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or "https://api.openai.com/v1"
    )
    base_url = _safe_https_base_url(base_url)
    if not base_url:
        return ClassificationResult("未分类", "unclassified", error="模型地址必须使用 HTTPS")
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    model = _text(profile.get("model")) if profile else (
        os.environ.get("WX_LEDGER_API_MODEL") or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini"
    )
    safe_payload = {
        "transaction_type": _record_value(record, "transaction_type"),
        "counterparty": _record_value(record, "counterparty"),
        "item": _record_value(record, "item"),
    }
    body = {
        "model": model,
        "temperature": 0,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是微信账单分类器。只能从以下类别中选择一个："
                    + "、".join(names)
                    + "。只返回 JSON，例如 {\"category\":\"餐饮\",\"confidence\":0.92}。"
                ),
            },
            {"role": "user", "content": json.dumps(safe_payload, ensure_ascii=False)},
        ],
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        request_timeout = timeout or (
            _profile_timeout(profile.get("timeout", 20))
            if profile
            else _profile_timeout(os.environ.get("WX_LEDGER_API_TIMEOUT", "20"))
        )
        with urllib.request.urlopen(request, timeout=request_timeout) as response:
            raw = response.read().decode("utf-8")
        payload = json.loads(raw)
        content = payload["choices"][0]["message"]["content"]
        if isinstance(content, list):
            content = "".join(part.get("text", "") if isinstance(part, Mapping) else str(part) for part in content)
        if isinstance(content, Mapping):
            result = dict(content)
        else:
            text = str(content).strip()
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
            match = re.search(r"\{.*\}", text, flags=re.DOTALL)
            result = json.loads(match.group(0) if match else text)
        category = str(result.get("category", "")).strip()
        if category not in names:
            raise ValueError("API 返回了未允许的分类")
        try:
            confidence = max(0.0, min(1.0, float(result.get("confidence", 0.5))))
        except (TypeError, ValueError):
            confidence = 0.5
        return ClassificationResult(category, "api", confidence)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, IndexError, json.JSONDecodeError) as exc:
        return ClassificationResult(
            "未分类",
            "unclassified",
            error=_safe_api_error(exc, secret=api_key),
        )


def classify_record(
    record: Any,
    *,
    rules: Mapping[str, Any] | None = None,
    enable_api: bool = False,
    profile: Mapping[str, Any] | None = None,
) -> ClassificationResult:
    local = classify_by_rules(record, rules)
    if local:
        return local
    if enable_api:
        return classify_with_api(record, categories=category_names(rules), profile=profile)
    return ClassificationResult("未分类", "unclassified")


__all__ = [
    "ClassificationResult",
    "DEFAULT_CATEGORIES",
    "DEFAULT_MODEL_CONFIG_PATH",
    "api_is_configured",
    "category_names",
    "classification_cache_key",
    "classify_by_rules",
    "classify_record",
    "classify_with_api",
    "get_model_profile",
    "load_category_rules",
    "load_model_profiles",
    "public_model_profile",
]

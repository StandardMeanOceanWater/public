"""Modality- and CJK-text-aware image generation router for Hermes Agent."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from agent.image_gen_provider import (
        DEFAULT_ASPECT_RATIO,
        ImageGenProvider,
        VALID_ASPECT_RATIOS,
        error_response,
        normalize_reference_images,
        resolve_aspect_ratio,
        save_b64_image,
        save_url_image,
        success_response,
    )
except ImportError:
    VALID_ASPECT_RATIOS: Tuple[str, ...] = ("landscape", "square", "portrait")
    DEFAULT_ASPECT_RATIO = "landscape"

    class ImageGenProvider:  # type: ignore[no-redef]
        """Minimal fallback base class when agent.image_gen_provider is unavailable."""

        name: str = ""
        display_name: str = ""

        def is_available(self) -> bool:
            return True

        def get_setup_schema(self) -> Dict[str, Any]:
            return {}

        def capabilities(self) -> Dict[str, Any]:
            return {"modalities": ["text"], "max_reference_images": 0}

        def default_model(self) -> str:
            return ""

        def list_models(self) -> List[Dict[str, Any]]:
            return []

        def generate(
            self,
            prompt: str,
            aspect_ratio: str = DEFAULT_ASPECT_RATIO,
            *,
            image_url: Optional[str] = None,
            reference_image_urls: Optional[List[str]] = None,
            **kwargs: Any,
        ) -> Dict[str, Any]:
            raise NotImplementedError

    def resolve_aspect_ratio(value: Optional[str]) -> str:
        if not value:
            return DEFAULT_ASPECT_RATIO
        norm = str(value).strip().lower()
        return norm if norm in VALID_ASPECT_RATIOS else DEFAULT_ASPECT_RATIO

    def normalize_reference_images(value: Any) -> Optional[List[str]]:
        if not value:
            return None
        if isinstance(value, str):
            s = value.strip()
            return [s] if s else None
        if isinstance(value, (list, tuple)):
            items = [str(r).strip() for r in value if r and str(r).strip()]
            return items or None
        return None

    def save_b64_image(b64_data: str, *, prefix: str = "image", extension: str = "png") -> Path:
        raw = base64.b64decode(b64_data)
        target_dir = Path(os.getcwd())
        target_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(raw).hexdigest()[:12]
        out_path = target_dir / f"{prefix}_{digest}.{extension}"
        out_path.write_bytes(raw)
        return out_path

    def save_url_image(url: str, *, prefix: str = "image", extension: str = "png") -> Path:
        req = urllib.request.Request(url, headers={"User-Agent": "hermes-image-router/2.0.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
        target_dir = Path(os.getcwd())
        target_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(raw).hexdigest()[:12]
        out_path = target_dir / f"{prefix}_{digest}.{extension}"
        out_path.write_bytes(raw)
        return out_path

    def success_response(
        *,
        image: str,
        model: str,
        prompt: str,
        aspect_ratio: str,
        provider: str,
        modality: str = "text",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "success": True,
            "image": image,
            "model": model,
            "prompt": prompt,
            "aspect_ratio": aspect_ratio,
            "modality": modality,
            "provider": provider,
        }
        for k, v in (extra or {}).items():
            payload.setdefault(k, v)
        return payload

    def error_response(
        *,
        error: str,
        error_type: str = "provider_error",
        provider: str = "",
        model: str = "",
        prompt: str = "",
        aspect_ratio: str = DEFAULT_ASPECT_RATIO,
    ) -> Dict[str, Any]:
        return {
            "success": False,
            "image": None,
            "error": error,
            "error_type": error_type,
            "model": model,
            "prompt": prompt,
            "aspect_ratio": aspect_ratio,
            "provider": provider,
        }


_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_TEXT_INTENT_RE = re.compile(
    r"文字|字樣|字體|寫著|寫上|印著|印上|(?:寫|印)[「『\"'“‘《【]"
    r"|[黑白紅藍綠黃金銀]字|標題|招牌|標語|說明牌|名牌|字幕|看板|告示|提字|題字"
    r"|menu|logo|slogan|title|wordmark",
    re.IGNORECASE,
)
_NO_TEXT_RE = re.compile(
    r"不要文字|不要字|無文字|沒有文字|不需文字|不含文字|純圖"
    r"|no\s+text|without\s+(?:any\s+)?text|text[-\s]?free|no\s+lettering",
    re.IGNORECASE,
)

_PAID_BACKENDS = frozenset({"openrouter", "openai", "fal", "gemini-media", "gemini-image"})
_ROUTER_BACKEND_NAMES = frozenset(
    {"auto", "pollinations", "openai-codex", "gemini", "openrouter", "openai", "fal", "gemini-media", "gemini-image"}
)
_POLLINATIONS_BASE = "https://image.pollinations.ai/prompt/"
_GEMINI_REST_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-image:generateContent"
_CODEX_AUTH_HINT = "Run `hermes auth add openai-codex` to enable free/subscription OAuth image generation and editing."


def needs_text_rendering(prompt: str) -> bool:
    """Return True if prompt contains CJK characters and explicit text-rendering intent without negation."""
    if not prompt or not isinstance(prompt, str):
        return False
    if _NO_TEXT_RE.search(prompt):
        return False
    return bool(_CJK_RE.search(prompt) and _TEXT_INTENT_RE.search(prompt))


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _aspect_to_pollinations_dims(aspect_ratio: Optional[str]) -> Tuple[int, int]:
    raw = str(aspect_ratio or "").strip().lower()
    if raw in {"16:9", "3:2", "4:3", "21:9", "landscape"}:
        return 1344, 768
    if raw in {"9:16", "2:3", "3:4", "portrait"}:
        return 768, 1344
    if raw in {"1:1", "square"}:
        return 1024, 1024
    ratio = resolve_aspect_ratio(aspect_ratio)
    if ratio == "landscape":
        return 1344, 768
    if ratio == "portrait":
        return 768, 1344
    return 1024, 1024


def _classify_failure(backend: str, message: str, status_code: Optional[int] = None) -> Tuple[int, Optional[float]]:
    """Return (tier, cooldown_seconds) where tier 1=auth/quota, 2=rate-limit, 3=transient(0s)."""
    msg = (message or "").lower()

    # Tier 3: transient server/network errors never lock ctx.state
    if status_code in {500, 502, 503, 504}:
        return 3, 0.0
    if any(tok in msg for tok in ("high demand", "service unavailable", "timeouterror", "timed out", "connection")):
        return 3, 0.0

    # Pollinations 402 FREE_LIMIT is Tier 2 (60s)
    if backend == "pollinations" and (status_code == 402 or "free_limit" in msg):
        return 2, 60.0

    # Tier 1: auth / invalid key / hard quota
    if status_code in {401, 403, 402}:
        return 1, None
    if (status_code == 400 or "400" in msg) and ("api_key_invalid" in msg or "api key not valid" in msg):
        return 1, None
    if any(tok in msg for tok in ("401", "403", "unauthorized", "forbidden", "api_key_invalid", "api key not valid")):
        return 1, None
    if ("429" in msg or status_code == 429) and ("free_tier" in msg or "limit: 0" in msg):
        return 1, None

    # Tier 2: general rate limit
    if status_code == 429 or any(tok in msg for tok in ("429", "rate limit", "too many requests", "quota exceeded")):
        return 2, None

    return 3, 0.0


class ImageRouterProvider(ImageGenProvider):
    """Modality- and CJK-text-aware image generation router."""

    name = "image-router"
    display_name = "Smart Image Router (Modality & CJK Aware)"

    def __init__(self, ctx: Any = None, clock: Optional[Callable[[], float]] = None) -> None:
        self.ctx = ctx
        self._clock = clock or time.time

    def is_available(self) -> bool:
        return True

    def get_setup_schema(self) -> Dict[str, Any]:
        return {
            "badge": "free",
            "env_vars": [],
            "description": "Smart image router with keyless Pollinations fallback, paid-API guard, and tiered circuit breaker.",
        }

    def capabilities(self) -> Dict[str, Any]:
        return {"modalities": ["text", "image"], "max_reference_images": 16}

    def default_model(self) -> str:
        return "auto"

    def list_models(self) -> List[Dict[str, Any]]:
        return [
            {"id": "auto", "name": "Auto (Modality & CJK Aware)"},
            {"id": "pollinations", "name": "Pollinations Flux (Keyless)"},
            {"id": "openai-codex", "name": "OpenAI Codex (OAuth)"},
        ]

    def _get_config(self, key: str, default: Any) -> Any:
        if self.ctx is not None and hasattr(self.ctx, "get_config"):
            try:
                val = self.ctx.get_config(key, default)
                return default if val is None else val
            except Exception:
                return default
        return default

    @staticmethod
    def _parse_bool(val: Any, default: bool = False) -> bool:
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            norm = val.strip().lower()
            if norm in ("true", "1", "yes", "on"):
                return True
            if norm in ("false", "0", "no", "off"):
                return False
            return default
        if isinstance(val, (int, float)):
            return bool(val)
        return default

    @staticmethod
    def _parse_float(val: Any, default: float) -> float:
        if val is None or isinstance(val, bool):
            return default
        try:
            return float(val)
        except (TypeError, ValueError):
            return default

    def _settings(self) -> Dict[str, Any]:
        cost_mode = str(self._get_config("cost_mode", "free_first") or "free_first").strip().lower()
        if cost_mode not in {"free_first", "quality_first"}:
            cost_mode = "free_first"
        allow_paid = self._parse_bool(self._get_config("allow_paid_api", False), default=False)
        cjk_routing = self._parse_bool(self._get_config("cjk_text_routing", True), default=True)
        auth_hours = _clamp(self._parse_float(self._get_config("auth_cooldown_hours", 6.0), 6.0), 0.1, 168.0)
        rate_secs = int(_clamp(self._parse_float(self._get_config("rate_limit_cooldown_seconds", 300), 300.0), 5.0, 86400.0))
        return {
            "cost_mode": cost_mode,
            "allow_paid_api": allow_paid,
            "cjk_text_routing": cjk_routing,
            "auth_cooldown_seconds": auth_hours * 3600.0,
            "rate_limit_cooldown_seconds": float(rate_secs),
        }

    def _get_breaker(self, backend: str) -> Optional[Dict[str, Any]]:
        if self.ctx is None:
            return None
        state = getattr(self.ctx, "state", None)
        if state is None:
            return None
        key = f"breaker_{backend}"
        if hasattr(state, "get"):
            entry = state.get(key)
            if isinstance(entry, dict):
                return dict(entry)
            legacy = state.get("breakers")
            if isinstance(legacy, dict) and isinstance(legacy.get(backend), dict):
                return dict(legacy[backend])
        return None

    def _save_breaker(self, backend: str, entry: Dict[str, Any]) -> None:
        if self.ctx is None:
            return
        state = getattr(self.ctx, "state", None)
        if state is None:
            return
        key = f"breaker_{backend}"
        if hasattr(state, "set"):
            state.set(key, entry)
        elif isinstance(state, dict):
            state[key] = entry

    def _is_tripped(self, backend: str) -> bool:
        entry = self._get_breaker(backend)
        if not isinstance(entry, dict):
            return False
        until = self._parse_float(entry.get("until", 0.0), 0.0)
        return self._clock() < until

    def _record_failure(self, backend: str, message: str, status_code: Optional[int], settings: Dict[str, Any]) -> None:
        tier, override_secs = _classify_failure(backend, message, status_code)
        if tier == 3:
            return
        cooldown = override_secs
        if cooldown is None:
            cooldown = settings["auth_cooldown_seconds"] if tier == 1 else settings["rate_limit_cooldown_seconds"]
        if cooldown <= 0:
            return
        self._save_breaker(backend, {
            "tier": tier,
            "until": self._clock() + cooldown,
            "reason": (message or "")[:160],
        })

    def _discover_registry_providers(self) -> Dict[str, Any]:
        discovered: Dict[str, Any] = {}
        try:
            import agent.image_gen_registry as reg  # type: ignore[import-not-found]
        except ImportError:
            return discovered

        candidates: Any = None
        try:
            if hasattr(reg, "_registry") and hasattr(reg._registry, "merged"):
                candidates = reg._registry.merged()
        except Exception:
            candidates = None
        if candidates is None:
            for attr in ("get_providers", "list_providers", "PROVIDERS", "providers"):
                if hasattr(reg, attr):
                    obj = getattr(reg, attr)
                    candidates = obj() if callable(obj) else obj
                    break

        if isinstance(candidates, dict):
            items = candidates.items()
        elif isinstance(candidates, (list, tuple)):
            items = ((getattr(p, "name", ""), p) for p in candidates)
        else:
            return discovered

        for name, prov in items:
            if not name or name == self.name:
                continue
            try:
                if hasattr(prov, "is_available") and not prov.is_available():
                    continue
            except Exception:
                continue
            discovered[name] = prov
        return discovered

    def _gemini_eligible(self, allow_paid: bool, registry: Dict[str, Any]) -> bool:
        if os.environ.get("GEMINI_IMAGE_API_KEY"):
            return True
        if allow_paid and (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
            return "gemini-media" not in registry
        return False

    def _eligible_paid_backends(self, registry: Dict[str, Any], allow_paid: bool, require_i2i: bool) -> List[str]:
        if not allow_paid:
            return []
        out: List[str] = []
        for name, prov in registry.items():
            if name == "openai-codex":
                continue
            if name not in _PAID_BACKENDS:
                continue
            if require_i2i:
                caps = prov.capabilities() if hasattr(prov, "capabilities") else {}
                modalities = caps.get("modalities", []) if isinstance(caps, dict) else []
                if "image" not in modalities:
                    continue
            out.append(name)
        if not require_i2i and "gemini" not in out and self._gemini_eligible(allow_paid, registry):
            out.append("gemini")
        return out

    def _sanitize_kwargs(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        cleaned = dict(kwargs)
        model = cleaned.get("model")
        if model is None or model == "" or str(model).strip().lower() in _ROUTER_BACKEND_NAMES:
            cleaned.pop("model", None)
        return cleaned

    def _run_pollinations(self, prompt: str, aspect_ratio: str, kwargs: Dict[str, Any], allow_paid: bool = False) -> Dict[str, Any]:
        width, height = _aspect_to_pollinations_dims(aspect_ratio)
        encoded = urllib.parse.quote(prompt, safe="")
        url = f"{_POLLINATIONS_BASE}{encoded}?width={width}&height={height}&nologo=true&model=flux"
        headers = {"User-Agent": "hermes-image-router/2.0.0"}
        api_key = os.environ.get("POLLINATIONS_API_KEY") if allow_paid else None
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, headers=headers)
        max_bytes = 25 * 1024 * 1024
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                ctype = str(resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if not ctype.startswith("image/"):
                    return error_response(
                        error=f"Pollinations returned non-image Content-Type: {ctype or 'missing'}",
                        error_type="provider_error",
                        provider="pollinations",
                        prompt=prompt,
                        aspect_ratio=resolve_aspect_ratio(aspect_ratio),
                    )
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    return error_response(
                        error="Pollinations response exceeded 25 MiB limit",
                        error_type="provider_error",
                        provider="pollinations",
                        prompt=prompt,
                        aspect_ratio=resolve_aspect_ratio(aspect_ratio),
                    )
                if not raw:
                    return error_response(
                        error="Pollinations returned empty image body",
                        error_type="provider_error",
                        provider="pollinations",
                        prompt=prompt,
                        aspect_ratio=resolve_aspect_ratio(aspect_ratio),
                    )
            ext = ctype.split("/", 1)[1].split("+", 1)[0] or "png"
            if ext == "jpeg":
                ext = "jpg"
            output_dir = kwargs.get("output_dir")
            if output_dir:
                os.makedirs(output_dir, exist_ok=True)
                digest = hashlib.sha256(raw).hexdigest()[:12]
                out_path: Any = os.path.join(output_dir, f"pollinations_{digest}.{ext}")
                with open(out_path, "wb") as f:
                    f.write(raw)
            else:
                b64 = base64.b64encode(raw).decode("ascii")
                out_path = save_b64_image(b64, prefix="pollinations", extension=ext)
            return success_response(
                image=str(out_path),
                model="flux",
                prompt=prompt,
                aspect_ratio=resolve_aspect_ratio(aspect_ratio),
                provider="pollinations",
            )
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            res = error_response(
                error=f"Pollinations HTTP {exc.code}: {body or exc.reason}",
                error_type="provider_error",
                provider="pollinations",
                prompt=prompt,
                aspect_ratio=resolve_aspect_ratio(aspect_ratio),
            )
            res["status_code"] = exc.code
            return res
        except Exception as exc:
            return error_response(
                error=f"Pollinations error: {type(exc).__name__}: {exc}",
                error_type="provider_error",
                provider="pollinations",
                prompt=prompt,
                aspect_ratio=resolve_aspect_ratio(aspect_ratio),
            )

    def _run_gemini_rest(self, prompt: str, aspect_ratio: str, kwargs: Dict[str, Any], allow_paid: bool) -> Dict[str, Any]:
        api_key = os.environ.get("GEMINI_IMAGE_API_KEY")
        if not api_key and allow_paid:
            api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            return error_response(
                error="Gemini API key not configured",
                error_type="auth_error",
                provider="gemini",
                prompt=prompt,
                aspect_ratio=resolve_aspect_ratio(aspect_ratio),
            )

        gemini_ar_map = {
            "landscape": "16:9",
            "portrait": "9:16",
            "square": "1:1",
            "16:9": "16:9",
            "9:16": "9:16",
            "1:1": "1:1",
        }
        gemini_ar = gemini_ar_map.get(str(aspect_ratio or "").strip().lower())
        gen_cfg: Dict[str, Any] = {"responseModalities": ["IMAGE"]}
        if gemini_ar:
            gen_cfg["imageConfig"] = {"aspectRatio": gemini_ar}
        payload = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": gen_cfg,
        }).encode("utf-8")
        req = urllib.request.Request(
            _GEMINI_REST_URL,
            data=payload,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            b64 = None
            for cand in data.get("candidates") or []:
                parts = (cand.get("content") or {}).get("parts") or []
                for part in parts:
                    inline = part.get("inlineData") or part.get("inline_data") or {}
                    if inline.get("data"):
                        b64 = inline["data"]
                        break
                if b64:
                    break
            if not b64:
                return error_response(
                    error="Gemini returned no image bytes",
                    error_type="provider_error",
                    provider="gemini",
                    prompt=prompt,
                    aspect_ratio=resolve_aspect_ratio(aspect_ratio),
                )
            output_dir = kwargs.get("output_dir")
            if output_dir:
                raw = base64.b64decode(b64)
                os.makedirs(output_dir, exist_ok=True)
                digest = hashlib.sha256(raw).hexdigest()[:12]
                out_path: Any = os.path.join(output_dir, f"gemini_{digest}.png")
                with open(out_path, "wb") as f:
                    f.write(raw)
            else:
                out_path = save_b64_image(b64, prefix="gemini")
            return success_response(
                image=str(out_path),
                model="gemini-2.5-flash-image",
                prompt=prompt,
                aspect_ratio=resolve_aspect_ratio(aspect_ratio),
                provider="gemini",
            )
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            res = error_response(
                error=f"Gemini HTTP {exc.code}: {body or exc.reason}",
                error_type="provider_error",
                provider="gemini",
                prompt=prompt,
                aspect_ratio=resolve_aspect_ratio(aspect_ratio),
            )
            res["status_code"] = exc.code
            return res
        except Exception as exc:
            return error_response(
                error=f"Gemini error: {type(exc).__name__}: {exc}",
                error_type="provider_error",
                provider="gemini",
                prompt=prompt,
                aspect_ratio=resolve_aspect_ratio(aspect_ratio),
            )

    def _invoke_backend(
        self,
        backend: str,
        prompt: str,
        aspect_ratio: str,
        image_url: Optional[str],
        reference_image_urls: Optional[List[str]],
        kwargs: Dict[str, Any],
        registry: Dict[str, Any],
        allow_paid: bool,
    ) -> Dict[str, Any]:
        if backend == "pollinations":
            return self._run_pollinations(prompt, aspect_ratio, kwargs, allow_paid)
        if backend == "gemini" and "gemini" not in registry:
            return self._run_gemini_rest(prompt, aspect_ratio, kwargs, allow_paid)
        prov = registry.get(backend)
        if prov is None:
            return error_response(error=f"Backend '{backend}' unavailable", error_type="provider_error", provider=backend)
        try:
            return prov.generate(
                prompt,
                aspect_ratio=aspect_ratio,
                image_url=image_url,
                reference_image_urls=reference_image_urls,
                **self._sanitize_kwargs(kwargs),
            )
        except Exception as exc:
            return error_response(
                error=f"{backend} error: {type(exc).__name__}: {exc}",
                error_type="provider_error",
                provider=backend,
            )

    def generate(
        self,
        prompt: str,
        aspect_ratio: str = DEFAULT_ASPECT_RATIO,
        *,
        image_url: Optional[str] = None,
        reference_image_urls: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        settings = self._settings()
        registry = self._discover_registry_providers()
        refs: List[str] = []
        for item in (
            normalize_reference_images(image_url),
            normalize_reference_images(reference_image_urls),
            normalize_reference_images(kwargs.get("reference_images")),
        ):
            if item:
                refs.extend(item)
        allow_paid = settings["allow_paid_api"]
        has_codex = "openai-codex" in registry
        explicit_model = str(kwargs.get("model") or "").strip().lower()

        def _promote_explicit(cands: List[str]) -> List[str]:
            if explicit_model and explicit_model != "auto" and explicit_model in cands and not self._is_tripped(explicit_model):
                return [explicit_model] + [c for c in cands if c != explicit_model]
            return cands

        # Scenario C: Image-to-Image (never degrade to keyless pollinations)
        if refs:
            candidates: List[str] = []
            if has_codex:
                candidates.append("openai-codex")
            candidates.extend(self._eligible_paid_backends(registry, allow_paid, require_i2i=True))
            candidates = _promote_explicit(candidates)

            if not candidates:
                return error_response(
                    error=f"No image-editing backend available. {_CODEX_AUTH_HINT}",
                    error_type="modality_unsupported",
                    provider=self.name,
                )
            seen_refs = set(normalize_reference_images(image_url) or [])
            merged_refs: List[str] = []
            for item in (
                normalize_reference_images(reference_image_urls),
                normalize_reference_images(kwargs.get("reference_images")),
            ):
                if item:
                    for u in item:
                        if u not in seen_refs:
                            seen_refs.add(u)
                            merged_refs.append(u)
            forwarded_kwargs = {k: v for k, v in kwargs.items() if k != "reference_images"}
            return self._execute_chain(
                candidates,
                prompt,
                aspect_ratio,
                image_url,
                merged_refs or None,
                forwarded_kwargs,
                registry,
                settings,
                scenario="C",
                degraded_from=False,
                empty_error_type="provider_error",
            )

        prefer_pollinations = explicit_model == "pollinations" and not self._is_tripped("pollinations")

        # Scenario B: CJK text rendering
        if settings["cjk_text_routing"] and needs_text_rendering(prompt):
            candidates = []
            if prefer_pollinations:
                candidates.append("pollinations")
            if has_codex:
                candidates.append("openai-codex")
            candidates.extend(self._eligible_paid_backends(registry, allow_paid, require_i2i=False))
            if not prefer_pollinations:
                candidates.append("pollinations")
            candidates = _promote_explicit(candidates)
            return self._execute_chain(
                candidates,
                prompt,
                aspect_ratio,
                image_url,
                reference_image_urls,
                kwargs,
                registry,
                settings,
                scenario="B",
                degraded_from=not prefer_pollinations,
                empty_error_type="provider_error",
            )

        # Scenario A: General T2I
        paid = self._eligible_paid_backends(registry, allow_paid, require_i2i=False)
        if prefer_pollinations:
            candidates = ["pollinations"] + (["openai-codex"] if has_codex else []) + paid
        elif settings["cost_mode"] == "quality_first":
            candidates = (["openai-codex"] if has_codex else []) + paid + ["pollinations"]
        else:
            candidates = ["pollinations"] + (["openai-codex"] if has_codex else []) + paid
        candidates = _promote_explicit(candidates)

        return self._execute_chain(
            candidates,
            prompt,
            aspect_ratio,
            image_url,
            reference_image_urls,
            kwargs,
            registry,
            settings,
            scenario="A",
            degraded_from=False,
            empty_error_type="provider_error",
        )

    def _execute_chain(
        self,
        candidates: List[str],
        prompt: str,
        aspect_ratio: str,
        image_url: Optional[str],
        reference_image_urls: Optional[List[str]],
        kwargs: Dict[str, Any],
        registry: Dict[str, Any],
        settings: Dict[str, Any],
        *,
        scenario: str,
        degraded_from: bool,
        empty_error_type: str,
    ) -> Dict[str, Any]:
        errors: List[str] = []
        for backend in candidates:
            if self._is_tripped(backend):
                errors.append(f"{backend}: circuit breaker open")
                continue
            res = self._invoke_backend(
                backend,
                prompt,
                aspect_ratio,
                image_url,
                reference_image_urls,
                kwargs,
                registry,
                settings["allow_paid_api"],
            )
            if res.get("success"):
                is_degraded = degraded_from and backend == "pollinations"
                res.setdefault("router", {})
                if isinstance(res["router"], dict):
                    res["router"].update({"scenario": scenario, "backend": backend, "degraded": is_degraded})
                if is_degraded:
                    res["warning"] = (
                        "CJK text rendering degraded to keyless Pollinations Flux; text accuracy may be limited."
                    )
                    res["note"] = _CODEX_AUTH_HINT
                return res

            err_msg = str(res.get("error") or "unknown error")
            status_code = res.get("status_code")
            self._record_failure(backend, err_msg, status_code, settings)
            errors.append(f"{backend}: {err_msg}")

        return error_response(
            error=f"All backends failed ({'; '.join(errors)}). {_CODEX_AUTH_HINT}",
            error_type=empty_error_type,
            provider=self.name,
        )


def register(ctx: Any) -> None:
    """Register ImageRouterProvider with the Hermes plugin context."""
    ctx.register_image_gen_provider(ImageRouterProvider(ctx))

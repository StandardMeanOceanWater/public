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
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from agent.image_gen_provider import (
        DEFAULT_ASPECT_RATIO,
        ImageGenProvider,
        error_response,
        normalize_reference_images,
        resolve_aspect_ratio,
        save_b64_image,
        save_url_image,
        success_response,
    )
except ImportError:
    DEFAULT_ASPECT_RATIO = "1:1"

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

        def generate(self, prompt: str, **kwargs: Any) -> Dict[str, Any]:
            raise NotImplementedError

    def error_response(
        *,
        error: str,
        error_type: str = "provider_error",
        provider: str = "",
        **extra: Any,
    ) -> Dict[str, Any]:
        res: Dict[str, Any] = {
            "success": False,
            "error": error,
            "error_type": error_type,
        }
        if provider:
            res["provider"] = provider
        res.update(extra)
        return res

    def success_response(
        path: str,
        *,
        provider: str = "",
        model: str = "",
        **extra: Any,
    ) -> Dict[str, Any]:
        res: Dict[str, Any] = {
            "success": True,
            "path": path,
            "file_path": path,
        }
        if provider:
            res["provider"] = provider
        if model:
            res["model"] = model
        res.update(extra)
        return res

    def normalize_reference_images(reference_images: Any) -> List[Any]:
        if not reference_images:
            return []
        if isinstance(reference_images, (list, tuple)):
            return [r for r in reference_images if r]
        return [reference_images]

    def resolve_aspect_ratio(aspect_ratio: Optional[str] = None) -> str:
        if not aspect_ratio:
            return DEFAULT_ASPECT_RATIO
        return str(aspect_ratio).strip()

    def save_b64_image(b64_data: str, output_dir: Optional[str] = None, ext: str = "png") -> str:
        raw = base64.b64decode(b64_data)
        target_dir = output_dir or os.getcwd()
        os.makedirs(target_dir, exist_ok=True)
        digest = hashlib.sha256(raw).hexdigest()[:12]
        out_path = os.path.join(target_dir, f"image_{digest}.{ext}")
        with open(out_path, "wb") as f:
            f.write(raw)
        return out_path

    def save_url_image(url: str, output_dir: Optional[str] = None, ext: str = "png") -> str:
        req = urllib.request.Request(url, headers={"User-Agent": "hermes-image-router/2.0.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
        target_dir = output_dir or os.getcwd()
        os.makedirs(target_dir, exist_ok=True)
        digest = hashlib.sha256(raw).hexdigest()[:12]
        out_path = os.path.join(target_dir, f"image_{digest}.{ext}")
        with open(out_path, "wb") as f:
            f.write(raw)
        return out_path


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
_GEMINI_REST_URL = "https://generativelanguage.googleapis.com/v1beta/models/imagen-3.0-generate-002:predict"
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
    ratio = resolve_aspect_ratio(aspect_ratio)
    if ratio in {"16:9", "3:2", "4:3", "21:9", "landscape"}:
        return 1344, 768
    if ratio in {"9:16", "2:3", "3:4", "portrait"}:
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

    def _settings(self) -> Dict[str, Any]:
        cost_mode = str(self._get_config("cost_mode", "free_first") or "free_first").strip().lower()
        if cost_mode not in {"free_first", "quality_first"}:
            cost_mode = "free_first"
        allow_paid = bool(self._get_config("allow_paid_api", False))
        cjk_routing = bool(self._get_config("cjk_text_routing", True))
        auth_hours = _clamp(float(self._get_config("auth_cooldown_hours", 6.0)), 0.1, 168.0)
        rate_secs = int(_clamp(float(self._get_config("rate_limit_cooldown_seconds", 300)), 5.0, 86400.0))
        return {
            "cost_mode": cost_mode,
            "allow_paid_api": allow_paid,
            "cjk_text_routing": cjk_routing,
            "auth_cooldown_seconds": auth_hours * 3600.0,
            "rate_limit_cooldown_seconds": float(rate_secs),
        }

    def _get_breakers(self) -> Dict[str, Dict[str, Any]]:
        if self.ctx is None:
            return {}
        state = getattr(self.ctx, "state", None)
        if not isinstance(state, dict):
            return {}
        breakers = state.get("breakers")
        if not isinstance(breakers, dict):
            breakers = {}
            state["breakers"] = breakers
        return breakers

    def _is_tripped(self, backend: str) -> bool:
        breakers = self._get_breakers()
        entry = breakers.get(backend)
        if not isinstance(entry, dict):
            return False
        until = float(entry.get("until", 0.0))
        now = self._clock()
        if now < until:
            return True
        breakers.pop(backend, None)
        return False

    def _record_failure(self, backend: str, message: str, status_code: Optional[int], settings: Dict[str, Any]) -> None:
        tier, override_secs = _classify_failure(backend, message, status_code)
        if tier == 3:
            return
        cooldown = override_secs
        if cooldown is None:
            cooldown = settings["auth_cooldown_seconds"] if tier == 1 else settings["rate_limit_cooldown_seconds"]
        if cooldown <= 0:
            return
        breakers = self._get_breakers()
        breakers[backend] = {
            "tier": tier,
            "until": self._clock() + cooldown,
            "reason": (message or "")[:160],
        }

    def _discover_registry_providers(self) -> Dict[str, Any]:
        discovered: Dict[str, Any] = {}
        try:
            import agent.image_gen_registry as reg  # type: ignore[import-not-found]
        except ImportError:
            return discovered

        candidates: Any = None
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
            if name not in _PAID_BACKENDS and name == "pollinations":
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

    def _run_pollinations(self, prompt: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        width, height = _aspect_to_pollinations_dims(kwargs.get("aspect_ratio"))
        encoded = urllib.parse.quote(prompt, safe="")
        url = f"{_POLLINATIONS_BASE}{encoded}?width={width}&height={height}&nologo=true&model=flux"
        headers = {"User-Agent": "hermes-image-router/2.0.0"}
        api_key = os.environ.get("POLLINATIONS_API_KEY")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
            target_dir = kwargs.get("output_dir") or os.getcwd()
            os.makedirs(target_dir, exist_ok=True)
            digest = hashlib.sha256(raw).hexdigest()[:12]
            out_path = os.path.join(target_dir, f"pollinations_{digest}.png")
            with open(out_path, "wb") as f:
                f.write(raw)
            return success_response(out_path, provider="pollinations", model="flux")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            return error_response(
                error=f"Pollinations HTTP {exc.code}: {body or exc.reason}",
                error_type="provider_error",
                provider="pollinations",
                status_code=exc.code,
            )
        except Exception as exc:
            return error_response(
                error=f"Pollinations error: {type(exc).__name__}: {exc}",
                error_type="provider_error",
                provider="pollinations",
            )

    def _run_gemini_rest(self, prompt: str, kwargs: Dict[str, Any], allow_paid: bool) -> Dict[str, Any]:
        api_key = os.environ.get("GEMINI_IMAGE_API_KEY")
        if not api_key and allow_paid:
            api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            return error_response(error="Gemini API key not configured", error_type="auth_error", provider="gemini")

        payload = json.dumps({"instances": [{"prompt": prompt}], "parameters": {"sampleCount": 1}}).encode("utf-8")
        req = urllib.request.Request(
            f"{_GEMINI_REST_URL}?key={urllib.parse.quote(api_key, safe='')}",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            preds = data.get("predictions") or []
            b64 = preds[0].get("bytesBase64Encoded") if preds else None
            if not b64:
                return error_response(error="Gemini returned no image bytes", error_type="provider_error", provider="gemini")
            out_path = save_b64_image(b64, output_dir=kwargs.get("output_dir"))
            return success_response(out_path, provider="gemini", model="imagen-3.0-generate-002")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            return error_response(
                error=f"Gemini HTTP {exc.code}: {body or exc.reason}",
                error_type="provider_error",
                provider="gemini",
                status_code=exc.code,
            )
        except Exception as exc:
            return error_response(
                error=f"Gemini error: {type(exc).__name__}: {exc}",
                error_type="provider_error",
                provider="gemini",
            )

    def _invoke_backend(
        self,
        backend: str,
        prompt: str,
        kwargs: Dict[str, Any],
        registry: Dict[str, Any],
        allow_paid: bool,
    ) -> Dict[str, Any]:
        if backend == "pollinations":
            return self._run_pollinations(prompt, kwargs)
        if backend == "gemini" and "gemini" not in registry:
            return self._run_gemini_rest(prompt, kwargs, allow_paid)
        prov = registry.get(backend)
        if prov is None:
            return error_response(error=f"Backend '{backend}' unavailable", error_type="provider_error", provider=backend)
        try:
            return prov.generate(prompt, **self._sanitize_kwargs(kwargs))
        except Exception as exc:
            return error_response(
                error=f"{backend} error: {type(exc).__name__}: {exc}",
                error_type="provider_error",
                provider=backend,
            )

    def generate(self, prompt: str, **kwargs: Any) -> Dict[str, Any]:
        settings = self._settings()
        registry = self._discover_registry_providers()
        refs = normalize_reference_images(kwargs.get("reference_images"))
        allow_paid = settings["allow_paid_api"]
        has_codex = "openai-codex" in registry

        # Scenario C: Image-to-Image (never degrade to keyless pollinations)
        if refs:
            candidates: List[str] = []
            if has_codex:
                candidates.append("openai-codex")
            candidates.extend(self._eligible_paid_backends(registry, allow_paid, require_i2i=True))

            if not candidates:
                return error_response(
                    error=f"No image-editing backend available. {_CODEX_AUTH_HINT}",
                    error_type="modality_unsupported",
                    provider=self.name,
                )
            return self._execute_chain(
                candidates,
                prompt,
                kwargs,
                registry,
                settings,
                scenario="C",
                degraded_from=False,
                empty_error_type="provider_error",
            )

        # Scenario B: CJK text rendering
        if settings["cjk_text_routing"] and needs_text_rendering(prompt):
            candidates = []
            if has_codex:
                candidates.append("openai-codex")
            candidates.extend(self._eligible_paid_backends(registry, allow_paid, require_i2i=False))
            candidates.append("pollinations")
            return self._execute_chain(
                candidates,
                prompt,
                kwargs,
                registry,
                settings,
                scenario="B",
                degraded_from=True,
                empty_error_type="provider_error",
            )

        # Scenario A: General T2I
        paid = self._eligible_paid_backends(registry, allow_paid, require_i2i=False)
        if settings["cost_mode"] == "quality_first":
            candidates = (["openai-codex"] if has_codex else []) + paid + ["pollinations"]
        else:
            candidates = ["pollinations"] + (["openai-codex"] if has_codex else []) + paid

        return self._execute_chain(
            candidates,
            prompt,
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
            res = self._invoke_backend(backend, prompt, kwargs, registry, settings["allow_paid_api"])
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

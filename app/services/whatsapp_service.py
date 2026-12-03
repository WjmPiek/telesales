import os
from dataclasses import dataclass
import requests
from urllib.parse import urlparse


@dataclass
class SendResult:
    ok: bool
    message_id: str | None = None
    error: str | None = None
    response_json: dict | None = None
    uncertain: bool = False


def normalize_phone(value: str) -> str:
    number = "".join(ch for ch in str(value or "") if ch.isdigit())
    if number.startswith("00"):
        number = number[2:]
    if number.startswith("0"):
        number = "27" + number[1:]
    elif len(number) == 9:
        number = "27" + number
    return number


def _valid_phone(number: str) -> bool:
    """Basic E.164 validation; provider payloads omit the leading plus sign."""
    return number.isdigit() and 8 <= len(number) <= 15 and not number.startswith("0")


def _provider() -> str:
    return os.getenv("WHATSAPP_PROVIDER", "meta").strip().lower()




@dataclass
class TemplateListResult:
    ok: bool
    templates: list | None = None
    error: str | None = None
    provider: str | None = None


def list_whatsapp_templates() -> TemplateListResult:
    """Retrieve all templates from the configured WhatsApp provider."""
    if _provider() == "360dialog":
        api_key = os.getenv("D360_API_KEY")
        if not api_key:
            return TemplateListResult(False, error="D360_API_KEY is not configured.", provider="360dialog")
        base = os.getenv("D360_API_BASE_URL", "https://waba-v2.360dialog.io").rstrip("/")
        url = os.getenv("D360_TEMPLATE_API_URL", f"{base}/v1/configs/templates").strip()
        headers = {"D360-API-KEY": api_key, "Accept": "application/json"}
        provider = "360dialog"
    else:
        token = os.getenv("META_ACCESS_TOKEN") or os.getenv("WHATSAPP_ACCESS_TOKEN")
        waba_id = os.getenv("META_WABA_ID") or os.getenv("WHATSAPP_BUSINESS_ACCOUNT_ID")
        if not token or not waba_id:
            return TemplateListResult(False, error="Meta template credentials are incomplete.", provider="meta")
        url = f"https://graph.facebook.com/{os.getenv('META_GRAPH_API_VERSION', 'v25.0')}/{waba_id}/message_templates?limit=250"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        provider = "meta"
    found = []
    try:
        while url:
            response = requests.get(url, headers=headers, timeout=30)
            data = response.json() if response.content else {}
            if response.status_code >= 400:
                message = data.get("error", {}).get("message") if isinstance(data, dict) else None
                return TemplateListResult(False, templates=found, error=message or response.text or f"HTTP {response.status_code}", provider=provider)
            if isinstance(data, list):
                batch = data
                next_url = None
            else:
                batch = data.get("waba_templates") or data.get("templates") or data.get("data") or []
                paging = data.get("paging") or {}
                next_url = paging.get("next")
            found.extend(item for item in batch if isinstance(item, dict))
            url = next_url
            if provider == "360dialog":
                break
        return TemplateListResult(True, templates=found, provider=provider)
    except requests.RequestException as exc:
        return TemplateListResult(False, templates=found, error=f"Template retrieval failed: {exc}", provider=provider)




@dataclass
class MetaConnectionResult:
    ok: bool
    error: str | None = None
    phone: dict | None = None
    business: dict | None = None
    diagnostics: list[dict] | None = None


def _safe_json_response(response) -> tuple[dict | list | None, str]:
    """Parse a provider response without hiding non-JSON error bodies."""
    text = (response.text or "").strip()
    if not text:
        return None, "Empty response body"
    try:
        return response.json(), text
    except ValueError:
        return None, text[:2000]


def _meta_error_message(data, raw_text: str, status_code: int) -> str:
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("error_user_msg")
            code = error.get("code")
            subcode = error.get("error_subcode")
            trace = error.get("fbtrace_id")
            details = []
            if code is not None:
                details.append(f"code {code}")
            if subcode is not None:
                details.append(f"subcode {subcode}")
            if trace:
                details.append(f"trace {trace}")
            suffix = f" ({', '.join(details)})" if details else ""
            if message:
                return f"{message}{suffix}"
        if data.get("message"):
            return str(data["message"])
    body = (raw_text or "").strip()
    return body[:1000] if body else f"HTTP {status_code} with an empty response body"


def _diagnostic_step(name: str, url: str, response) -> tuple[dict, dict | list | None]:
    data, raw = _safe_json_response(response)
    step = {
        "name": name,
        "ok": 200 <= response.status_code < 300,
        "status_code": response.status_code,
        "endpoint": url,
        "response": data if data is not None else raw,
    }
    if not step["ok"]:
        step["error"] = _meta_error_message(data, raw, response.status_code)
    return step, data


def get_meta_connection_status() -> MetaConnectionResult:
    """Run transparent Meta Cloud API diagnostics without exposing the access token."""
    if _provider() == "360dialog":
        base = os.getenv("D360_API_BASE_URL", "https://waba-v2.360dialog.io").rstrip("/")
        endpoint = os.getenv("D360_TEMPLATE_API_URL", f"{base}/v1/configs/templates").strip()
        if not os.getenv("D360_API_KEY"):
            return MetaConnectionResult(False, error="D360_API_KEY is not configured.", diagnostics=[])
        try:
            response = requests.get(endpoint, headers={"D360-API-KEY": os.environ["D360_API_KEY"],
                "Accept": "application/json"}, timeout=25)
            step, _ = _diagnostic_step("360dialog template access (sending is not tested)", endpoint, response)
            # Display only the outcome: provider responses can contain private
            # configuration unrelated to the connection check.
            step.pop("response", None)
            if not step["ok"]:
                return MetaConnectionResult(False, error=step.get("error"), diagnostics=[step])
            profile_endpoint = f"{base}/whatsapp_business_profile"
            profile_response = requests.get(profile_endpoint, params={"fields": "about"},
                headers={"D360-API-KEY": os.environ["D360_API_KEY"], "Accept": "application/json"}, timeout=25)
            profile_step, _ = _diagnostic_step("360dialog sender access (sending is not tested)", profile_endpoint, profile_response)
            profile_step.pop("response", None)
            return MetaConnectionResult(profile_step["ok"], error=profile_step.get("error"), diagnostics=[step, profile_step])
        except requests.RequestException:
            return MetaConnectionResult(False, error="360dialog connection request failed.", diagnostics=[])
    token = os.getenv("META_ACCESS_TOKEN") or os.getenv("WHATSAPP_ACCESS_TOKEN")
    phone_number_id = os.getenv("META_PHONE_NUMBER_ID") or os.getenv("WHATSAPP_PHONE_NUMBER_ID")
    waba_id = os.getenv("META_WABA_ID") or os.getenv("WHATSAPP_BUSINESS_ACCOUNT_ID")
    diagnostics = []
    missing = [name for name, value in (
        ("META_ACCESS_TOKEN / WHATSAPP_ACCESS_TOKEN", token),
        ("META_PHONE_NUMBER_ID / WHATSAPP_PHONE_NUMBER_ID", phone_number_id),
        ("META_WABA_ID / WHATSAPP_BUSINESS_ACCOUNT_ID", waba_id),
    ) if not value]
    if missing:
        return MetaConnectionResult(False, error="Missing Render variables: " + ", ".join(missing), diagnostics=diagnostics)

    version = (os.getenv("META_GRAPH_API_VERSION") or "v25.0").strip()
    if not version.startswith("v"):
        version = "v" + version
    base = f"https://graph.facebook.com/{version}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    checks = [
        ("Access token", f"{base}/me", {"fields": "id,name"}),
        ("Phone number", f"{base}/{phone_number_id}", {"fields": "id,display_phone_number,verified_name,quality_rating"}),
        ("WhatsApp Business Account", f"{base}/{waba_id}", {"fields": "id,name,timezone_id"}),
        ("Template access", f"{base}/{waba_id}/message_templates", {"limit": 1, "fields": "id,name,status,language,category"}),
    ]
    phone_data = None
    waba_data = None
    try:
        for name, url, params in checks:
            response = requests.get(url, params=params, headers=headers, timeout=25)
            step, data = _diagnostic_step(name, url, response)
            diagnostics.append(step)
            if name == "Phone number" and isinstance(data, dict):
                phone_data = data
            elif name == "WhatsApp Business Account" and isinstance(data, dict):
                waba_data = data
            if not step["ok"]:
                return MetaConnectionResult(
                    False,
                    error=f"{name} failed: {step.get('error')}",
                    phone=phone_data,
                    business=waba_data,
                    diagnostics=diagnostics,
                )
        return MetaConnectionResult(True, phone=phone_data, business=waba_data, diagnostics=diagnostics)
    except requests.Timeout:
        diagnostics.append({"name": "Network", "ok": False, "status_code": None, "endpoint": None, "error": "Meta did not respond within 25 seconds."})
        return MetaConnectionResult(False, error="Meta request timed out.", phone=phone_data, business=waba_data, diagnostics=diagnostics)
    except requests.RequestException as exc:
        diagnostics.append({"name": "Network", "ok": False, "status_code": None, "endpoint": None, "error": str(exc)})
        return MetaConnectionResult(False, error=f"Meta connection request failed: {exc}", phone=phone_data, business=waba_data, diagnostics=diagnostics)

def validate_public_image_url(image_url: str) -> tuple[bool, str | None]:
    """Confirm the template example image is publicly reachable by Meta."""
    value = (image_url or "").strip()
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.netloc:
        return False, "The campaign image URL must be a public HTTPS URL."
    try:
        response = requests.get(value, timeout=25, allow_redirects=True, stream=True)
        content_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if response.status_code != 200:
            return False, f"The campaign image URL returned HTTP {response.status_code}."
        if not content_type.startswith("image/"):
            return False, f"The campaign image URL returned {content_type or 'an unknown content type'} instead of an image."
        return True, None
    except requests.RequestException as exc:
        return False, f"The campaign image URL could not be reached: {exc}"


def send_whatsapp_text(to_number: str, message: str, *, link_url=None, link_label=None) -> SendResult:
    to_number = normalize_phone(to_number)
    from app.services.phone_deletion import phone_is_suppressed
    if phone_is_suppressed(to_number):
        return SendResult(False, error="This number has opted out.")
    if not _valid_phone(to_number) or not message.strip():
        return SendResult(False, error="A valid destination number and message are required.")

    if os.getenv("WHATSAPP_ENABLED", "false").lower() not in {"true", "1", "yes", "y"}:
        return SendResult(False, error="WhatsApp is disabled. Set WHATSAPP_ENABLED=true.")

    if _provider() == "360dialog":
        api_key = os.getenv("D360_API_KEY")
        if not api_key:
            return SendResult(False, error="D360_API_KEY is not configured.")
        base_url = os.getenv("D360_API_BASE_URL", "https://waba-v2.360dialog.io").rstrip("/")
        url = f"{base_url}/messages"
        headers = {"D360-API-KEY": api_key, "Content-Type": "application/json"}
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_number,
            "type": "text",
            "text": {"preview_url": True, "body": message.strip()},
        }
    else:
        token = os.getenv("META_ACCESS_TOKEN") or os.getenv("WHATSAPP_ACCESS_TOKEN")
        phone_number_id = os.getenv("META_PHONE_NUMBER_ID") or os.getenv("WHATSAPP_PHONE_NUMBER_ID")
        if not token or not phone_number_id:
            return SendResult(False, error="Meta WhatsApp credentials are incomplete.")
        url = f"https://graph.facebook.com/{os.getenv('META_GRAPH_API_VERSION', 'v25.0')}/{phone_number_id}/messages"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload = {"messaging_product": "whatsapp", "to": to_number, "type": "text", "text": {"preview_url": True, "body": message.strip()}}

    if link_url:
        if not str(link_url).startswith('https://'):
            return SendResult(False, error='Application links require HTTPS.')
        payload['type']='interactive'
        payload.pop('text',None)
        payload['interactive']={'type':'cta_url','body':{'text':message.strip()[:1024]},
          'action':{'name':'cta_url','parameters':{'display_text':(link_label or 'Online application')[:20],'url':link_url}}}

    try:
        response = requests.post(url, json=payload, headers=headers, timeout=25)
        data = response.json() if response.content else {}
        if response.status_code >= 400:
            return SendResult(False, error=data.get("error", {}).get("message") or response.text or f"HTTP {response.status_code}", response_json=data)
        message_id = ((data.get("messages") or [{}])[0]).get("id")
        return SendResult(True, message_id=message_id, response_json=data)
    except requests.RequestException as exc:
        return SendResult(False, error=f"WhatsApp provider request failed: {exc}")


def send_whatsapp_message(to_number: str, message: str) -> bool:
    """Backward-compatible helper used by campaign delivery."""
    return send_whatsapp_text(to_number, message).ok


def order_whatsapp_template_buttons(buttons: list[dict] | None) -> list[dict]:
    """Keep action buttons first and the quick-reply group contiguous."""
    valid = [dict(item) for item in (buttons or []) if isinstance(item, dict)]
    quick = [item for item in valid if str(item.get("type") or "QUICK_REPLY").upper() == "QUICK_REPLY"]
    other = [item for item in valid if str(item.get("type") or "QUICK_REPLY").upper() != "QUICK_REPLY"]

    def quick_rank(item):
        text = str(item.get("text") or "").casefold()
        if "call" in text or "callback" in text:
            return 0
        if any(word in text for word in ("delete", "opt out", "opt-out", "no thanks", "stop")):
            return 1
        return 2

    return other + sorted(quick, key=quick_rank)


def send_whatsapp_template_image(to_number: str, template_name: str, language_code: str, image_url: str, callback_payload: str, optout_payload: str, customer_name: str = "Customer", buttons: list[dict] | None = None, join_token: str | None = None) -> SendResult:
    """Send an approved image template with a recipient-specific application URL."""
    to_number = normalize_phone(to_number)
    from app.services.phone_deletion import phone_is_suppressed
    if phone_is_suppressed(to_number):
        return SendResult(False, error="This number has opted out.")
    if not _valid_phone(to_number) or not template_name or not image_url:
        return SendResult(False, error="Number, approved template name and public image URL are required.")
    if os.getenv("WHATSAPP_ENABLED", "false").lower() not in {"true", "1", "yes", "y"}:
        return SendResult(False, error="WhatsApp is disabled. Set WHATSAPP_ENABLED=true.")

    ordered_buttons = order_whatsapp_template_buttons(buttons or [
        {"type": "QUICK_REPLY", "text": "CALL ME BACK"},
        {"type": "QUICK_REPLY", "text": "DELETE MY NUMBER"},
    ])
    button_components = []
    quick_payloads = [callback_payload, optout_payload]
    quick_index = 0
    for index, item in enumerate(ordered_buttons):
        button_type = str(item.get("type") or "QUICK_REPLY").upper()
        if button_type == "URL" and "{{1}}" in str(item.get("url") or "") and join_token:
            button_components.append({"type": "button", "sub_type": "url", "index": str(index), "parameters": [{"type": "text", "text": join_token}]})
        elif button_type == "QUICK_REPLY":
            reply = quick_payloads[quick_index] if quick_index < len(quick_payloads) else f"reply:{join_token or ''}:{index}"
            quick_index += 1
            button_components.append({"type": "button", "sub_type": "quick_reply", "index": str(index), "parameters": [{"type": "payload", "payload": reply}]})

    payload = {
        "messaging_product": "whatsapp",
        "to": to_number,
        "type": "template",
        "template": {
            "name": template_name.strip(),
            "language": {"code": (language_code or "en_US").strip()},
            "components": [
                {"type": "header", "parameters": [{"type": "image", "image": {"link": image_url}}]},
                {"type": "body", "parameters": [{"type": "text", "text": customer_name or "Customer"}]},
                *button_components,
            ],
        },
    }

    if _provider() == "360dialog":
        api_key = os.getenv("D360_API_KEY")
        if not api_key:
            return SendResult(False, error="D360_API_KEY is not configured.")
        url = f"{os.getenv('D360_API_BASE_URL', 'https://waba-v2.360dialog.io').rstrip('/')}/messages"
        headers = {"D360-API-KEY": api_key, "Content-Type": "application/json"}
    else:
        token = os.getenv("META_ACCESS_TOKEN") or os.getenv("WHATSAPP_ACCESS_TOKEN")
        phone_number_id = os.getenv("META_PHONE_NUMBER_ID") or os.getenv("WHATSAPP_PHONE_NUMBER_ID")
        if not token or not phone_number_id:
            return SendResult(False, error="Meta WhatsApp credentials are incomplete.")
        url = f"https://graph.facebook.com/{os.getenv('META_GRAPH_API_VERSION', 'v25.0')}/{phone_number_id}/messages"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    try:
        response = requests.post(url, json=payload, headers=headers, timeout=(3, 12))
        data, raw = _safe_json_response(response)
        if response.status_code >= 500:
            return SendResult(False, error=f"WhatsApp returned HTTP {response.status_code}. Delivery could not be confirmed.",
                              response_json=data, uncertain=True)
        if response.status_code >= 400:
            return SendResult(False, error=_meta_error_message(data, raw, response.status_code), response_json=data)
        messages = data.get("messages") if isinstance(data, dict) else None
        first = messages[0] if isinstance(messages, list) and messages else None
        message_id = first.get("id") if isinstance(first, dict) else None
        if not message_id:
            return SendResult(False, error="WhatsApp did not return a message ID. Delivery could not be confirmed.",
                              response_json=data, uncertain=True)
        return SendResult(True, message_id=message_id, response_json=data)
    except requests.ConnectTimeout:
        return SendResult(False, error="WhatsApp connection timed out before the message was submitted.")
    except requests.RequestException:
        return SendResult(False, error="WhatsApp did not confirm the message. Check the outcome before retrying.",
                          uncertain=True)


@dataclass
class TemplateStatusResult:
    ok: bool
    status: str = "Unknown"
    raw_status: str | None = None
    error: str | None = None
    template: dict | None = None
    provider: str | None = None
    provider_request_id: str | None = None
    template_id: str | None = None
    category: str | None = None
    language: str | None = None
    rejection_reason: str | None = None
    quality_score: str | None = None


def get_whatsapp_template_status(template_name: str, language_code: str = "en_US") -> TemplateStatusResult:
    """Read the live template state from 360dialog or Meta.

    For 360dialog, D360_TEMPLATE_API_URL can override the default template endpoint.
    The parser accepts the common 360dialog response containers: waba_templates,
    templates, and data.
    """
    name = (template_name or "").strip()
    language = (language_code or "en_US").strip()
    if not name:
        return TemplateStatusResult(False, error="No WhatsApp template name is configured.")

    def normalize(value: str | None) -> str:
        raw = (value or "UNKNOWN").strip().upper().replace("-", "_").replace(" ", "_")
        if raw in {"APPROVED", "ACTIVE"}:
            return "Approved"
        if raw in {"PENDING", "IN_REVIEW", "PENDING_REVIEW", "IN_APPEAL"}:
            return "Pending"
        if raw == "REJECTED":
            return "Rejected"
        if raw == "PAUSED":
            return "Paused"
        if raw == "DISABLED":
            return "Disabled"
        if raw == "DELETED":
            return "Deleted"
        return raw.title().replace("_", " ") if raw else "Unknown"

    if _provider() == "360dialog":
        api_key = os.getenv("D360_API_KEY")
        if not api_key:
            return TemplateStatusResult(False, error="D360_API_KEY is not configured.", provider="360dialog")
        base = os.getenv("D360_API_BASE_URL", "https://waba-v2.360dialog.io").rstrip("/")
        url = os.getenv("D360_TEMPLATE_API_URL", f"{base}/v1/configs/templates").strip()
        headers = {"D360-API-KEY": api_key, "Accept": "application/json"}
    else:
        token = os.getenv("META_ACCESS_TOKEN") or os.getenv("WHATSAPP_ACCESS_TOKEN")
        waba_id = os.getenv("META_WABA_ID") or os.getenv("WHATSAPP_BUSINESS_ACCOUNT_ID")
        if not token or not waba_id:
            return TemplateStatusResult(False, error="Meta template credentials are incomplete. Configure WHATSAPP_ACCESS_TOKEN and WHATSAPP_BUSINESS_ACCOUNT_ID.", provider="meta")
        url = f"https://graph.facebook.com/{os.getenv('META_GRAPH_API_VERSION', 'v25.0')}/{waba_id}/message_templates"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    try:
        response = requests.get(url, headers=headers, timeout=25)
        data = response.json() if response.content else {}
        if response.status_code >= 400:
            message = data.get("error", {}).get("message") if isinstance(data, dict) else None
            return TemplateStatusResult(False, error=message or response.text or f"HTTP {response.status_code}")

        if isinstance(data, list):
            templates = data
        elif isinstance(data, dict):
            templates = data.get("waba_templates") or data.get("templates") or data.get("data") or []
        else:
            templates = []

        def normalized_name(value):
            import re
            return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().casefold()).strip("_")

        def normalized_language(value):
            return str(value or "").strip().replace("-", "_").casefold()

        wanted_name = normalized_name(name)
        wanted_language = normalized_language(language)
        same_name = []
        available = []
        for item in templates:
            if not isinstance(item, dict):
                continue
            item_name = str(item.get("name") or item.get("template_name") or "").strip()
            item_language = item.get("language") or item.get("language_code") or item.get("languageCode") or ""
            if isinstance(item_language, dict):
                item_language = item_language.get("code") or item_language.get("language_code") or ""
            if item_name:
                available.append(f"{item_name} ({item_language or 'language not supplied'})")
            if normalized_name(item_name) != wanted_name:
                continue
            same_name.append((item, str(item_language or "")))
            actual_language = normalized_language(item_language)
            exact_language = not actual_language or actual_language == wanted_language
            same_base_language = actual_language.split("_")[0] == wanted_language.split("_")[0]
            if exact_language:
                raw_status = item.get("status") or item.get("state") or item.get("template_status")
                reason = (
                    item.get("rejected_reason") or item.get("rejection_reason") or
                    item.get("reason") or item.get("status_reason") or
                    item.get("last_error")
                )
                if isinstance(reason, dict):
                    reason = reason.get("message") or reason.get("reason") or str(reason)
                quality = item.get("quality_score") or item.get("quality_rating") or item.get("quality")
                if isinstance(quality, dict):
                    quality = quality.get("score") or quality.get("rating") or str(quality)
                request_id = (
                    response.headers.get("x-request-id") or
                    response.headers.get("x-fb-trace-id") or
                    response.headers.get("x-business-use-case-usage")
                )
                return TemplateStatusResult(
                    True,
                    status=normalize(raw_status),
                    raw_status=str(raw_status or "UNKNOWN"),
                    template=item,
                    provider=_provider(),
                    provider_request_id=request_id,
                    template_id=str(item.get("id") or item.get("template_id") or item.get("message_template_id") or "") or None,
                    category=str(item.get("category") or "") or None,
                    language=str(item_language or "") or None,
                    rejection_reason=str(reason or "") or None,
                    quality_score=str(quality or "") or None,
                )

        if same_name:
            langs = ", ".join(sorted({lang or "unspecified" for _, lang in same_name}))
            return TemplateStatusResult(True, status="Not found", error=f"Template '{name}' exists, but not for language '{language}'. Available language(s): {langs}.")
        suggestions = ", ".join(available[:8])
        suffix = f" Available templates: {suggestions}." if suggestions else " No templates were returned by the connected account."
        return TemplateStatusResult(True, status="Not found", error=f"Template '{name}' ({language}) was not found in the connected WhatsApp Business Account.{suffix}")
    except requests.RequestException as exc:
        return TemplateStatusResult(False, error=f"Template status request failed: {exc}")

@dataclass
class TemplateCreateResult:
    ok: bool
    status: str = "Unknown"
    template_id: str | None = None
    error: str | None = None
    response_json: dict | None = None


def create_whatsapp_image_template(
    template_name: str,
    language_code: str,
    body_text: str,
    image_example_url: str,
    category: str = "MARKETING",
    footer_text: str | None = None,
    buttons: list[dict] | None = None,
    allow_category_change: bool = True,
    image_data: bytes | None = None,
    image_mimetype: str | None = None,
) -> TemplateCreateResult:
    """Submit an image template using the Meta message-template components schema."""
    import re
    name = (template_name or "").strip().lower()
    language = (language_code or "en").strip()
    language = language.replace("-", "_")
    body = (body_text or "").strip()
    image_example_url = (image_example_url or "").strip()
    category = (category or "MARKETING").strip().upper()
    if category not in {"MARKETING", "UTILITY", "AUTHENTICATION"}:
        return TemplateCreateResult(False, error="Template category must be Marketing, Utility or Authentication.")
    if not name or not body or not image_example_url:
        return TemplateCreateResult(False, error="Template name, body text and a public example image are required.")
    if not image_example_url.lower().startswith("https://"):
        return TemplateCreateResult(False, error="The template header image must use a public HTTPS URL.")
    if not re.fullmatch(r"[a-z0-9_]+", name):
        return TemplateCreateResult(False, error="Template name may contain only lowercase letters, numbers and underscores.")

    variable_numbers = sorted({int(v) for v in re.findall(r"\{\{(\d+)\}\}", body)})
    if variable_numbers != [1]:
        return TemplateCreateResult(False, error="Use exactly one customer-name variable, {{1}}, in this campaign template.")
    if variable_numbers and variable_numbers != list(range(1, max(variable_numbers) + 1)):
        return TemplateCreateResult(False, error="Template variables must be sequential: {{1}}, {{2}}, {{3}}.")
    examples = []
    defaults = ["Wjm", "Policy quotation", "July 2026", "R250"]
    for i in range(len(variable_numbers)):
        examples.append(defaults[i] if i < len(defaults) else f"Example {i+1}")

    header_handle = image_example_url
    if _provider() == "meta":
        token = os.getenv("META_ACCESS_TOKEN") or os.getenv("WHATSAPP_ACCESS_TOKEN")
        app_id = os.getenv("META_APP_ID")
        if not token or not app_id or not image_data:
            return TemplateCreateResult(False, error="Meta template creation needs META_APP_ID, an access token and an uploaded campaign image. Upload the image in the campaign form.")
        mime = image_mimetype or "image/jpeg"
        if mime not in {"image/jpeg", "image/png"} or len(image_data) > 5 * 1024 * 1024:
            return TemplateCreateResult(False, error="Use a JPEG or PNG image no larger than 5 MB.")
        base = f"https://graph.facebook.com/{os.getenv('META_GRAPH_API_VERSION', 'v25.0')}"
        try:
            session_response = requests.post(f"{base}/{app_id}/uploads", params={"file_length": len(image_data), "file_type": mime, "file_name": "campaign.png" if mime == "image/png" else "campaign.jpg"}, headers={"Authorization": f"Bearer {token}"}, timeout=30)
            session_response.raise_for_status()
            session_id = session_response.json()["id"]
            upload_response = requests.post(f"{base}/{session_id}", data=image_data, headers={"Authorization": f"OAuth {token}", "file_offset": "0", "Content-Type": mime}, timeout=40)
            upload_response.raise_for_status()
            header_handle = upload_response.json()["h"]
        except (requests.RequestException, ValueError, KeyError):
            return TemplateCreateResult(False, error="Meta image upload failed. Check the app ID, token permissions and image format.")
    components = [
        {"type": "HEADER", "format": "IMAGE", "example": {"header_handle": [header_handle]}},
        {"type": "BODY", "text": body},
    ]
    if examples:
        components[1]["example"] = {"body_text": [examples]}
    footer = (footer_text or "").strip()[:60]
    if footer:
        components.append({"type": "FOOTER", "text": footer})

    normalized_buttons = []
    for item in order_whatsapp_template_buttons(buttons):
        if not isinstance(item, dict):
            continue
        btype = str(item.get("type") or "QUICK_REPLY").upper()
        text = str(item.get("text") or "").strip()[:25]
        if not text:
            continue
        if btype == "URL" and item.get("url"):
            button_url = str(item["url"]).strip()
            button = {"type": "URL", "text": text, "url": button_url}
            if "{{1}}" in button_url:
                button["example"] = [button_url.replace("{{1}}", "example-token")]
            normalized_buttons.append(button)
        elif btype == "PHONE_NUMBER" and item.get("phone_number"):
            normalized_buttons.append({"type": "PHONE_NUMBER", "text": text, "phone_number": str(item["phone_number"]).strip()})
        else:
            normalized_buttons.append({"type": "QUICK_REPLY", "text": text})
    if not normalized_buttons:
        normalized_buttons = [
            {"type": "QUICK_REPLY", "text": "Call me back"},
            {"type": "QUICK_REPLY", "text": "Delete my number"},
        ]
    components.append({"type": "BUTTONS", "buttons": normalized_buttons[:10]})

    payload = {
        "name": name,
        "category": category,
        "language": language,
        "allow_category_change": bool(allow_category_change),
        "components": components,
    }
    if _provider() == "360dialog":
        api_key = os.getenv("D360_API_KEY")
        if not api_key:
            return TemplateCreateResult(False, error="D360_API_KEY is not configured.")
        base = os.getenv("D360_API_BASE_URL", "https://waba-v2.360dialog.io").rstrip("/")
        url = os.getenv("D360_TEMPLATE_API_URL", f"{base}/v1/configs/templates").strip()
        headers = {"D360-API-KEY": api_key, "Content-Type": "application/json", "Accept": "application/json"}
    else:
        token = os.getenv("META_ACCESS_TOKEN") or os.getenv("WHATSAPP_ACCESS_TOKEN")
        waba_id = os.getenv("META_WABA_ID") or os.getenv("WHATSAPP_BUSINESS_ACCOUNT_ID")
        if not token or not waba_id:
            return TemplateCreateResult(False, error="Meta template credentials are incomplete.")
        url = f"https://graph.facebook.com/{os.getenv('META_GRAPH_API_VERSION', 'v25.0')}/{waba_id}/message_templates"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"}
    try:
        response = requests.post(url, json=payload, headers=headers, timeout=40)
        data = response.json() if response.content else {}
        if response.status_code >= 400:
            error = data.get("error") if isinstance(data, dict) else None
            message = (error.get("message") or error.get("error_user_msg")) if isinstance(error, dict) else str(error or "")
            return TemplateCreateResult(False, error=message or response.text or f"HTTP {response.status_code}", response_json=data)
        template_id = str(data.get("id") or data.get("template_id") or data.get("message_template_id") or "") or None
        raw_status = str(data.get("status") or data.get("state") or "PENDING").upper()
        status = "Approved" if raw_status in {"APPROVED", "ACTIVE"} else "Pending"
        if isinstance(data, dict):
            data.setdefault("submitted_header_image_url", image_example_url)
            data.setdefault("submitted_payload", payload)
        return TemplateCreateResult(True, status=status, template_id=template_id, response_json=data)
    except requests.RequestException as exc:
        return TemplateCreateResult(False, error=f"Template submission failed: {exc}")


def send_application_link(application, link, body):
    name=' '.join(filter(None,[application.first_names,application.surname])) or 'Online application'
    message=body.replace(link,'Open the named application button below.')
    result=send_whatsapp_text(application.cell_number,message,link_url=link,link_label=name)
    from app.services.conversation_history import record_communication
    record_communication('WhatsApp',message,'Sent' if result.ok else 'Failed',application_id=application.id)
    return result


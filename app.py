import hmac
import os
import urllib.parse

from flask import Flask, jsonify, render_template, request

import metrics

app = Flask(__name__)

CSP_POLICY = (
    "default-src 'none'; "
    "script-src 'self' 'wasm-unsafe-eval'; "
    "worker-src 'self'; "
    "style-src 'self'; "
    "font-src 'self'; "
    "img-src 'self'; "
    "connect-src 'self' https://huggingface.co https://*.hf.co https://*.huggingface.co https://cdn.jsdelivr.net; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


def _db_path():
    return metrics.resolve_db_path(app.instance_path)


def _is_same_origin_post() -> bool:
    sec_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_site and sec_site != "same-origin":
        return False
    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        try:
            origin_host = (urllib.parse.urlsplit(origin).netloc or "").lower()
        except ValueError:
            return False
        if origin_host != (request.host or "").lower():
            return False
    return True


def _has_valid_metrics_token() -> bool:
    expected = os.environ.get("METRICS_TOKEN", "").strip()
    if not expected:
        return False
    auth = (request.headers.get("Authorization") or "").strip()
    provided = auth[7:].strip() if auth.lower().startswith("bearer ") else (request.args.get("token") or "").strip()
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


def _media_origins(*urls: str) -> list[str]:
    origins = []
    for raw in urls:
        u = (raw or "").strip()
        if not u:
            continue
        parsed = urllib.parse.urlsplit(u)
        if parsed.scheme == "https" and parsed.netloc:
            origin = f"https://{parsed.netloc}"
            if origin not in origins:
                origins.append(origin)
    return origins


@app.after_request
def set_security_headers(response):
    if "Content-Security-Policy" not in response.headers:
        response.headers["Content-Security-Policy"] = CSP_POLICY
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = (
        "accelerometer=(), camera=(), geolocation=(), gyroscope=(), "
        "magnetometer=(), microphone=(), payment=(), usb=()"
    )
    return response


@app.route("/")
@app.route("/index")
def index():
    try:
        metrics.record_pageview(request.headers, request.remote_addr, request.host, _db_path())
    except Exception as exc:
        app.logger.warning("Metrics pageview write skipped: %s", exc)
    return render_template("index.html")


@app.route("/api/event", methods=["POST"])
def api_event():
    if not _is_same_origin_post():
        return ("", 403)
    if (request.content_length or 0) > 256:
        return ("", 400)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("event"), str):
        return ("", 400)
    event_name = payload["event"].strip()
    if event_name not in metrics.EVENT_COLUMNS:
        return ("", 400)
    try:
        metrics.record_event(request.headers, request.remote_addr, event_name, _db_path())
    except Exception as exc:
        app.logger.warning("Metrics event write skipped: %s", exc)
    resp = app.make_response(("", 204))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/stats", methods=["GET"])
def api_stats():
    try:
        data = metrics.get_stats_summary(_db_path(), include_private=_has_valid_metrics_token())
    except Exception as exc:
        app.logger.warning("Metrics read failed: %s", exc)
        return (jsonify({"error": "metrics_unavailable"}), 503)
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/demos/<slug>", methods=["GET"])
def tripwire_demo(slug):
    expected = os.environ.get("TRIPWIRE_DEMO_SLUG", "").strip()
    hype_url = os.environ.get("TRIPWIRE_HYPE_URL", "").strip()
    demo_url = os.environ.get("TRIPWIRE_DEMO_URL", "").strip()
    if not expected or not (hype_url or demo_url) or not hmac.compare_digest(slug, expected):
        return ("Not Found", 404)
    resp = app.make_response(render_template("tripwire_demo.html", hype_url=hype_url, demo_url=demo_url))
    origins = _media_origins(hype_url, demo_url)
    media_src = " ".join(["'self'", *origins])
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; "
        "style-src 'self'; "
        "font-src 'self'; "
        "img-src 'self'; "
        f"media-src {media_src}; "
        "base-uri 'none'; "
        "form-action 'none'; "
        "frame-ancestors 'none'"
    )
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


if __name__ == "__main__":
    app.run()

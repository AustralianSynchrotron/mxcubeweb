import logging

from flask import jsonify, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import current_user


class CSPMiddleware:
    def __init__(self, app, policy, report_only=False, report_uri=""):
        self.app = app
        self.policy = policy
        self.report_only = report_only
        self.report_uri = report_uri

    def __call__(self, environ, start_response):
        keywords = {
            "self",
            "unsafe-inline",
            "unsafe-eval",
            "none",
            "strict-dynamic",
            "unsafe-hashes",
            "report-sample",
            "wasm-unsafe-eval",
            "script",
        }
        parts = []
        for directive, sources in self.policy.items():
            if sources:
                values = [f"'{s}'" if s in keywords else s for s in sources]
                parts.append(f"{directive} {' '.join(values)}")
        if self.report_uri:
            parts.append(f"report-uri {self.report_uri}")
        policy = "; ".join(parts)
        name = (
            "Content-Security-Policy-Report-Only"
            if self.report_only
            else "Content-Security-Policy"
        )

        def add_header(status, headers, exc_info=None):
            headers.append((name, policy))
            return start_response(status, headers, exc_info)

        return self.app(environ, add_header)


def rate_limit_error_handler(_error):
    logging.getLogger("MX3.HWR").warning("Rate limit exceeded")
    return jsonify({"error": "Too many requests"}), 429


def init_security(app, config):
    if config.ACCESS_LOG_ENABLED:
        @app.after_request
        def log_authenticated_request(response):
            ignored_paths = {
                "/mxcube/api/v0.1/login/login_info",
                "/mxcube/api/v0.1/login/refresh_session",
            }
            if (
                current_user.is_authenticated
                and request.path not in ignored_paths
                and request.endpoint != "static"
            ):
                logging.getLogger("server_access").info(
                    "[REQUEST] user=%s ip=%s method=%s path=%s status=%s",
                    current_user.username,
                    request.remote_addr,
                    request.method,
                    request.path,
                    response.status_code,
                )
            return response

    if config.CSP_ENABLED:
        app.wsgi_app = CSPMiddleware(
            app.wsgi_app,
            config.CSP_POLICY,
            config.CSP_REPORT_ONLY,
            config.CSP_REPORT_URI,
        )

    if config.RATE_LIMITER_ENABLED:
        limiter = Limiter(
            app=app,
            key_func=get_remote_address,
            default_limits=config.RATELIMIT_DEFAULT.split(";"),
            storage_uri=config.RATELIMIT_STORAGE_URI,
        )
        app.register_error_handler(429, rate_limit_error_handler)
        return limiter
    return None

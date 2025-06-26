import logging
import sys
from types import SimpleNamespace

import pytest
from flask import Flask
from flask_socketio import SocketIO
from flask_login import LoginManager, UserMixin, login_user

from mxcubeweb.core.models.configmodels import FlaskConfigModel
from mxcubeweb.core.security import init_security
from mxcubeweb.server import Server


def make_app(**settings):
    config = FlaskConfigModel(PERMANENT_SESSION_LIFETIME=60, **settings)
    app = Flask(__name__)
    app.config.from_object(config)
    init_security(app, config)

    @app.route("/test")
    def endpoint():
        return "ok"

    return app


def test_security_features_are_opt_in():
    app = make_app(RATELIMIT_DEFAULT="1 per minute")
    client = app.test_client()
    assert client.get("/test").status_code == 200
    response = client.get("/test")
    assert response.status_code == 200
    assert "Content-Security-Policy" not in response.headers


def test_rate_limit_returns_429():
    app = make_app(RATE_LIMITER_ENABLED=True, RATELIMIT_DEFAULT="2 per minute")
    client = app.test_client()
    assert client.get("/test").status_code == 200
    assert client.get("/test").status_code == 200
    response = client.get("/test")
    assert response.status_code == 429
    assert response.json["error"] == "Too many requests"


@pytest.mark.parametrize("report_only", [False, True])
def test_content_security_policy(report_only):
    app = make_app(
        CSP_ENABLED=True,
        CSP_REPORT_ONLY=report_only,
        CSP_POLICY={"default-src": ["self"], "img-src": ["'none'"]},
        CSP_REPORT_URI="/reports",
    )
    response = app.test_client().get("/test")
    header = "Content-Security-Policy"
    if report_only:
        header += "-Report-Only"
    assert response.headers[header] == (
        "default-src 'self'; img-src 'none'; report-uri /reports"
    )


def test_same_origin_socketio_setting():
    config = FlaskConfigModel(PERMANENT_SESSION_LIFETIME=60, ALLOWED_CORS_ORIGINS=None)
    app = Flask(__name__)
    SocketIO(app, cors_allowed_origins=config.ALLOWED_CORS_ORIGINS)
    client = app.test_client()
    url = "/socket.io/?EIO=4&transport=polling"
    assert client.get(url, headers={"Origin": "http://localhost"}).status_code == 200
    assert client.get(url, headers={"Origin": "http://other.example"}).status_code == 400


@pytest.mark.parametrize("enabled", [False, True])
def test_authenticated_access_log_is_opt_in(caplog, enabled):
    app = make_app(ACCESS_LOG_ENABLED=enabled)
    app.secret_key = "test-key"
    login_manager = LoginManager(app)

    class User(UserMixin):
        id = "1"
        username = "test-user"

    @login_manager.user_loader
    def load_user(_user_id):
        return User()

    @app.route("/sign-in")
    def sign_in():
        login_user(User())
        return "ok"

    @app.route("/mxcube/api/v0.1/login/login_info")
    def login_info():
        return "ok"

    caplog.set_level(logging.INFO, logger="server_access")
    client = app.test_client()
    client.get("/test")
    assert not caplog.records
    client.get("/sign-in")
    caplog.clear()
    client.get("/test?secret=not-logged")
    client.get("/mxcube/api/v0.1/login/login_info")
    assert len(caplog.records) == int(enabled)
    if enabled:
        assert "user=test-user" in caplog.text
        assert "path=/test" in caplog.text
    assert "not-logged" not in caplog.text


def test_errors_do_not_expose_tracebacks():
    app = Flask(__name__)
    app.register_error_handler(Exception, Server.exception_handler)

    @app.route("/error")
    def error():
        raise ValueError("sensitive exception details")

    client = app.test_client()
    response = client.get("/error")
    assert response.status_code == 500
    assert response.json == {"error": "Server error"}
    assert b"sensitive exception details" not in response.data
    assert client.get("/missing").status_code == 404


def test_server_initializes_opted_in_protections(monkeypatch, tmp_path):
    server_module = sys.modules[Server.__module__]
    monkeypatch.delenv("WERKZEUG_RUN_MAIN", raising=False)
    monkeypatch.setattr(server_module, "init_db", lambda _path: None)
    monkeypatch.setattr(server_module, "UserDatastore", lambda *args, **kwargs: None)
    config = FlaskConfigModel(
        PERMANENT_SESSION_LIFETIME=60,
        DEBUG=True,
        RATE_LIMITER_ENABLED=True,
        RATELIMIT_DEFAULT="1 per minute",
        CSP_ENABLED=True,
    )
    Server.init(
        SimpleNamespace(static_folder=str(tmp_path)), SimpleNamespace(flask=config)
    )

    @Server.flask.route("/security-test")
    def endpoint():
        return "ok"

    client = Server.flask.test_client()
    first = client.get("/security-test")
    assert first.status_code == 200
    assert "default-src 'self'" in first.headers["Content-Security-Policy"]
    assert client.get("/security-test").status_code == 429

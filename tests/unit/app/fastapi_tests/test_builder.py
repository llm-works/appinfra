# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for FastAPI ServerBuilder."""

from unittest.mock import MagicMock, patch

import pytest

from appinfra.app.fastapi.config.api import ApiConfig
from appinfra.app.fastapi.config.ipc import IPCConfig
from appinfra.app.fastapi.config.uvicorn import UvicornConfig
from appinfra.app.fastapi.errors import ConfigError
from appinfra.runtime import InboxConfig, Target


@pytest.fixture
def mock_lg():
    """Mock logger for ServerBuilder."""
    return MagicMock()


class TestServerBuilder:
    """Tests for ServerBuilder fluent interface."""

    def test_basic_configuration(self, mock_lg):
        """Test basic server configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.with_host("127.0.0.1").with_port(9000)

        assert builder._api.host == "127.0.0.1"
        assert builder._api.port == 9000

    def test_metadata_configuration(self, mock_lg):
        """Test API metadata configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = (
            ServerBuilder(mock_lg, "test-api")
            .with_title("My API")
            .with_description("Test description")
            .with_version("2.0.0")
        )

        assert builder._api.title == "My API"
        assert builder._api.description == "Test description"
        assert builder._api.version == "2.0.0"

    def test_docs_off_by_default(self, mock_lg):
        """A new builder serves no docs pages and no OpenAPI schema."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        api = ServerBuilder(mock_lg, "test-api")._api
        assert (api.docs_url, api.redoc_url, api.openapi_url) == (None, None, None)

    def test_with_docs_toggles_all_three(self, mock_lg):
        """with_docs() sets FastAPI's default paths; with_docs(False) clears them."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api").with_docs()
        api = builder._api
        assert (api.docs_url, api.redoc_url, api.openapi_url) == (
            "/docs",
            "/redoc",
            "/openapi.json",
        )

        builder.with_docs(False)
        assert (api.docs_url, api.redoc_url, api.openapi_url) == (None, None, None)

    def test_timeout_configuration(self, mock_lg):
        """Test timeout configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api").with_timeout(120.0)
        assert builder._api.response_timeout == 120.0

    def test_with_config(self, mock_lg):
        """Test bulk configuration via ApiConfig."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        config = ApiConfig(
            host="192.168.1.1",
            port=8080,
            title="Bulk Config API",
            version="3.0.0",
            auto_restart=False,
        )

        builder = ServerBuilder(mock_lg, "test-api").with_config(config)

        assert builder._api.host == "192.168.1.1"
        assert builder._api.port == 8080
        assert builder._api.title == "Bulk Config API"
        assert builder._api.version == "3.0.0"
        assert builder._api.auto_restart is False

    def test_fluent_chaining(self, mock_lg):
        """Test method chaining returns builder."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")

        result = builder.with_host("localhost")
        assert result is builder

        result = builder.with_port(8000)
        assert result is builder

        result = builder.with_title("API")
        assert result is builder

    def test_with_config_including_ipc(self, mock_lg):
        """Test with_config with IPC configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        config = ApiConfig(
            host="192.168.1.1",
            port=8080,
            ipc=IPCConfig(max_pending=200),
        )

        builder = ServerBuilder(mock_lg, "test-api").with_config(config)

        assert builder._api.ipc is not None
        assert builder._api.ipc.max_pending == 200

    def test_build_creates_server(self, mock_lg):
        """Test build() creates a Server instance."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        def handler():
            return {"status": "ok"}

        builder = (
            ServerBuilder(mock_lg, "test-api")
            .with_host("127.0.0.1")
            .with_port(9000)
            .routes.with_route("/health", handler)
            .with_cors(origins=["*"])
            .done()
        )

        with patch("appinfra.app.fastapi.builder.server.Server") as mock_server:
            builder.build()
        builder.routes.with_route("/later", handler)

        kwargs = mock_server.call_args.kwargs
        assert (kwargs["lg"], kwargs["name"]) == (mock_lg, "test-api")
        assert (kwargs["config"].host, kwargs["config"].port) == ("127.0.0.1", 9000)
        # Its own copy of the steps: a later builder call does not reach it
        assert [s.call for s in kwargs["steps"]] == ["add_api_route", "add_middleware"]


class TestRouteConfigurer:
    """Tests for RouteConfigurer."""

    def test_each_call_is_recorded_as_the_fastapi_call_it_replays(self, mock_lg):
        from appinfra.app.fastapi.builder.server import ServerBuilder

        router, handler, middleware = MagicMock(), MagicMock(), MagicMock()
        builder = ServerBuilder(mock_lg, "test-api")
        builder.routes.with_route("/a", handler, status_code=201).with_router(
            router, prefix="/v1", tags=["v1"]
        ).with_exception_handler(ValueError, handler).with_middleware(
            middleware, timeout=30
        )

        route = {"methods": ["GET"], "response_model": None, "tags": None}
        assert [(s.call, s.args, s.kwargs) for s in builder._steps] == [
            ("add_api_route", ("/a", handler), {**route, "status_code": 201}),
            ("include_router", (router,), {"prefix": "/v1", "tags": ["v1"]}),
            ("add_exception_handler", (ValueError, handler), {}),
            ("add_middleware", (middleware,), {"timeout": 30}),
        ]

    def test_cors_defaults_to_any_method_and_header(self, mock_lg):
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.routes.with_cors(origins=["http://a"], allow_credentials=True)

        (step,) = builder._steps
        assert step.kwargs == {
            "allow_origins": ["http://a"],
            "allow_credentials": True,
            "allow_methods": ["*"],
            "allow_headers": ["*"],
        }

    def test_done_returns_builder(self, mock_lg):
        """Test that done() returns parent builder."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        result = builder.routes.done()
        assert result is builder


class TestSubprocessConfigurer:
    """Tests for SubprocessConfigurer."""

    def test_with_ipc_the_inbox_has_the_limits_set(self, mock_lg):
        from appinfra.app.fastapi.builder.server import ServerBuilder

        subprocess = ServerBuilder(mock_lg, "test-api").subprocess.with_ipc()
        subprocess.with_max_pending(7).with_max_unread(None)
        server = subprocess.with_response_timeout(5.0).done().build()

        assert server.inbox.client().config == InboxConfig(
            max_unread=None, max_pending=7, response_timeout=5.0
        )

    def test_a_limit_that_is_not_positive_is_refused(self, mock_lg):
        """In the parent, not by every request in the subprocess."""
        from appinfra.app.fastapi.builder.server import ServerBuilder
        from appinfra.app.fastapi.errors import ConfigError

        builder = ServerBuilder(mock_lg, "test-api")
        builder.subprocess.with_ipc().with_max_unread(0).done()

        with pytest.raises(ConfigError, match="max_unread must be a positive int"):
            builder.build()

    def test_a_reply_key_without_ipc_is_refused(self, mock_lg):
        from appinfra.app.fastapi.builder.server import ServerBuilder
        from appinfra.app.fastapi.errors import ConfigError

        builder = ServerBuilder(mock_lg, "test-api")
        builder.subprocess.with_reply_key(str.upper).done()

        with pytest.raises(ConfigError, match="with_ipc"):
            builder.build()

    def test_with_ipc_alone_the_inbox_has_the_defaults(self, mock_lg):
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.subprocess.with_ipc().done()
        server = builder.build()

        assert server.config.ipc == IPCConfig()
        assert server.inbox.client().config == InboxConfig()

    def test_without_ipc_the_server_has_no_inbox(self, mock_lg):
        from appinfra.app.fastapi.builder.server import ServerBuilder

        assert ServerBuilder(mock_lg, "test-api").build().inbox is None

    def test_auto_restart_configuration(self, mock_lg):
        """Test auto-restart configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.with_auto_restart(True).with_restart_delay(2.0).with_max_restarts(10)

        assert builder._api.auto_restart is True
        assert builder._api.restart_delay == 2.0
        assert builder._api.max_restarts == 10

    def test_a_service_is_as_configured(self, mock_lg):
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "api").with_max_restarts(3)
        here = builder.build_service(depends_on=("db",))
        apart = builder.with_auto_restart(False).subprocess.with_ipc().done()
        apart = apart.build_service()

        assert (here.name, here.depends_on) == ("api", ("db",))
        assert here.restart_policy.max_restarts == 3
        assert (here.default_target, here.inbox) == (Target.LOCAL, None)
        assert apart.restart_policy is None
        assert apart.default_target is Target.ISOLATED
        assert apart.inbox.client().config == InboxConfig()

    @pytest.mark.parametrize(
        ("configure", "why"),
        [
            (lambda b: b.with_port(-1), "Invalid port"),
            (lambda b: b.with_max_restarts(-1), "invalid restart policy"),
            (lambda b: b.subprocess.with_runtime(MagicMock()).done(), "with_runtime"),
        ],
    )
    def test_a_service_that_cannot_be_is_refused(self, mock_lg, configure, why):
        from appinfra.app.fastapi.builder.server import ServerBuilder

        with pytest.raises(ConfigError, match=why):
            configure(ServerBuilder(mock_lg, "api")).build_service()

    def test_with_runtime_reaches_the_server(self, mock_lg):
        """The runtime given is the one the built server spawns into."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        runtime = MagicMock()
        server = (
            ServerBuilder(mock_lg, "test-api")
            .subprocess.with_ipc()
            .with_runtime(runtime)
            .done()
            .build()
        )

        assert server._runtime is runtime

    def test_no_runtime_by_default(self, mock_lg):
        from appinfra.app.fastapi.builder.server import ServerBuilder

        server = ServerBuilder(mock_lg, "test-api").subprocess.with_ipc().done().build()

        assert server._runtime is None

    def test_toggling_auto_restart_keeps_delay_and_limit(self, mock_lg):
        """Each restart setting is its own setter; toggling one leaves the others."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api").with_config(
            ApiConfig(restart_delay=5.0, max_restarts=20)
        )
        builder.with_auto_restart(True)

        assert builder._api.restart_delay == 5.0
        assert builder._api.max_restarts == 20

    def test_log_file_configuration(self, mock_lg):
        """Test log file configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.subprocess.with_log_file("/var/log/server.log").done()

        assert builder._api.log_file == "/var/log/server.log"

    def test_ipc_stays_unset_until_an_ipc_setting(self, mock_lg):
        """Opening the facet keeps the direct-mode ipc value of None."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.subprocess.with_log_file("/var/log/api.log").done()

        assert builder._api.ipc is None

        builder.subprocess.with_response_timeout(5.0).done()

        assert builder._api.ipc is not None
        assert builder._api.ipc.response_timeout == 5.0

    def test_ipc_config(self, mock_lg):
        """Test IPCConfig configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        ipc_config = IPCConfig(max_pending=500, response_timeout=120.0)

        builder = ServerBuilder(mock_lg, "test-api")
        # Must enable subprocess mode with_ipc() before with_config() takes effect
        builder.subprocess.with_ipc().with_config(ipc_config).done()

        assert builder._api.ipc == ipc_config
        assert builder._api.ipc is not ipc_config
        assert builder._api.ipc.max_pending == 500

    def test_reopening_facet_keeps_earlier_settings(self, mock_lg):
        """A setting of one opening survives another's."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.subprocess.with_log_file("/var/log/server.log").done()
        builder.subprocess.with_max_pending(7).done()
        builder.subprocess.with_response_timeout(5.0).done()

        assert builder._api.log_file == "/var/log/server.log"
        assert builder._api.ipc == IPCConfig(max_pending=7, response_timeout=5.0)

    def test_response_timeout(self, mock_lg):
        """Test response timeout configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.subprocess.with_ipc().with_response_timeout(30.0).done()

        assert builder._api.ipc.response_timeout == 30.0

    def test_start_timeout(self, mock_lg):
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.with_start_timeout(7.0)

        assert builder._api.start_timeout == 7.0

    def test_max_pending(self, mock_lg):
        """Test max pending configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.subprocess.with_ipc().with_max_pending(200).done()

        assert builder._api.ipc.max_pending == 200

    def test_reply_key(self, mock_lg):
        """The built server's inbox takes each request under that key."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.subprocess.with_ipc().with_reply_key(str.upper).done()

        assert builder.build().inbox._key is str.upper  # Private

    def test_health_reporting(self, mock_lg):
        """Test health reporting configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.subprocess.with_ipc().with_health_reporting(False).done()

        assert builder._api.ipc.enable_health_reporting is False


class TestUvicornConfigurer:
    """Tests for UvicornConfigurer."""

    def test_workers_configuration(self, mock_lg):
        """Test workers configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_workers(4).done()

        assert builder._api.uvicorn.workers == 4

    @pytest.mark.parametrize(
        "workers, target, apart",
        [(1, "isolated", False), (2, "isolated", True), (2, "local", False)],
    )
    def test_where_the_workers_run(self, mock_lg, workers, target, apart):
        """Several run in processes of their own, unless on threads."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_workers(workers, target=Target(target)).done()

        assert builder.build().is_subprocess_mode is apart
        name = "Uvicorn" if workers == 1 else "Workers"
        assert type(builder.build_service()).__name__ == name

    def test_workers_run_isolated_or_local_only(self, mock_lg):
        from appinfra.app.fastapi.builder.server import ServerBuilder

        with pytest.raises(ConfigError, match="isolated or local"):
            ServerBuilder(mock_lg, "a").uvicorn.with_workers(2, target=Target.SCHED)

    @pytest.mark.parametrize("build", ["build", "build_service"])
    def test_worker_threads_with_ipc_are_refused(self, mock_lg, build):
        """A thread's routes reach the program's objects without it."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api").subprocess.with_ipc().done()
        builder.uvicorn.with_workers(2, target=Target.LOCAL).done()

        with pytest.raises(ConfigError, match="processes of their own"):
            getattr(builder, build)()

    def test_keyword_form_sets_fields_and_returns_parent(self, mock_lg):
        """Calling the block with keywords sets fields and returns the ServerBuilder."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        result = builder.uvicorn(workers=4, access_log=True, log_level="debug")

        assert result is builder
        assert builder._api.uvicorn.workers == 4
        assert builder._api.uvicorn.access_log is True
        assert builder._api.uvicorn.log_level == "debug"

    def test_reopening_facet_keeps_earlier_settings(self, mock_lg):
        """The facet is a view on the builder's config, so nothing resets."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_workers(4).done()
        builder.uvicorn(access_log=False)

        assert builder._api.uvicorn.workers == 4
        assert builder._api.uvicorn.access_log is False
        assert builder._build_config().uvicorn.workers == 4

    def test_with_config_leaves_the_callers_object_alone(self, mock_lg):
        """Two builders can share one loaded config without cross-talk."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        shared = ApiConfig(port=8000)
        first = ServerBuilder(mock_lg, "a").with_config(shared).with_port(8001)
        second = ServerBuilder(mock_lg, "b").with_config(shared).with_port(8002)
        first.uvicorn.with_workers(9).done()

        assert shared.port == 8000
        assert shared.uvicorn.workers == 1
        assert first._build_config().port == 8001
        assert second._build_config().port == 8002
        assert second._build_config().uvicorn.workers == 1

    def test_built_config_is_independent_of_later_facet_calls(self, mock_lg):
        """The built config owns its nested objects; the builder stays mutable."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_workers(4).done()
        built = builder._build_config()

        builder.uvicorn.with_workers(8).done()

        assert built.uvicorn.workers == 4
        assert built.uvicorn is not builder._api.uvicorn

    def test_keyword_form_rejects_unknown_field(self, mock_lg):
        """A keyword that is not a UvicornConfig field is a TypeError."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")

        with pytest.raises(TypeError, match="unknown uvicorn field"):
            builder.uvicorn(threads=4)  # type: ignore[call-arg]

    def test_keyword_fields_match_uvicorn_config(self):
        """UvicornFields keys equal UvicornConfig's fields, so the two cannot drift."""
        from dataclasses import fields

        from appinfra.app.fastapi.builder.uvicorn import UvicornFields

        assert set(UvicornFields.__annotations__) == {
            f.name for f in fields(UvicornConfig)
        }

    def test_log_level_configuration(self, mock_lg):
        """Test log level configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_log_level("debug").done()

        assert builder._api.uvicorn.log_level == "debug"

    def test_ssl_configuration(self, mock_lg):
        """Test SSL configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_ssl("/key.pem", "/cert.pem").done()

        assert builder._api.uvicorn.ssl_keyfile == "/key.pem"
        assert builder._api.uvicorn.ssl_certfile == "/cert.pem"

    def test_access_log_configuration(self, mock_lg):
        """Test access log configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_access_log(True).done()

        assert builder._api.uvicorn.access_log is True

    def test_full_config(self, mock_lg):
        """Test setting full UvicornConfig."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        config = UvicornConfig(workers=8, log_level="info")

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_config(config).done()

        assert builder._api.uvicorn == config
        assert builder._api.uvicorn is not config

    def test_timeout_keep_alive(self, mock_lg):
        """Test timeout_keep_alive configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_timeout_keep_alive(30).done()

        assert builder._api.uvicorn.timeout_keep_alive == 30

    @pytest.mark.parametrize("timeout", [4, None])
    def test_timeout_graceful_shutdown(self, mock_lg, timeout: int | None):
        """Test timeout_graceful_shutdown configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_timeout_graceful_shutdown(timeout).done()

        assert builder._api.uvicorn.timeout_graceful_shutdown == timeout

    def test_limit_concurrency(self, mock_lg):
        """Test limit_concurrency configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_limit_concurrency(100).done()

        assert builder._api.uvicorn.limit_concurrency == 100

    def test_limit_max_requests(self, mock_lg):
        """Test limit_max_requests configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_limit_max_requests(1000).done()

        assert builder._api.uvicorn.limit_max_requests == 1000

    def test_backlog(self, mock_lg):
        """Test backlog configuration."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        builder = ServerBuilder(mock_lg, "test-api")
        builder.uvicorn.with_backlog(4096).done()

        assert builder._api.uvicorn.backlog == 4096


class TestServerBuilderLifecycleCallbacks:
    """Tests for ServerBuilder lifecycle callback methods."""

    @pytest.mark.parametrize(
        ("method", "hook"),
        [
            ("with_on_startup", "startup"),
            ("with_on_shutdown", "shutdown"),
            ("with_on_request", "request"),
            ("with_on_response", "response"),
            ("with_on_response_sent", "sent"),
            ("with_on_exception", "exception"),
        ],
    )
    def test_each_callback_is_recorded_with_its_name(self, mock_lg, method, hook):
        """Their order and effect: test_app.py."""
        from appinfra.app.fastapi.builder.server import ServerBuilder

        async def callback(*_args):
            pass

        builder = getattr(ServerBuilder(mock_lg, "test-api"), method)(callback, "cb")

        assert [(s.call, s.args) for s in builder._steps] == [(hook, (callback, "cb"))]

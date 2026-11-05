import os
import sys

# Add pylon_questionnaire/ to sys.path so `plugins.questionnaire_plugin.*` resolves
_pylon_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _pylon_root not in sys.path:
    sys.path.insert(0, _pylon_root)


# ---------------------------------------------------------------------------
# Pylon stub: the tests run without the Pylon runtime. ``web.route`` records the
# rules exactly like the real decorator (``pylon/pylon/core/tools/web.py``), and
# ``make_plugin_app`` registers them on a plain Flask app the way
# ``descriptor.init_blueprint`` does.
# ---------------------------------------------------------------------------

import functools
import logging
import types

import pytest


def _install_pylon_stub() -> None:
    if "pylon" in sys.modules:
        return
    pylon = types.ModuleType("pylon")
    core = types.ModuleType("pylon.core")
    tools = types.ModuleType("pylon.core.tools")
    web = types.ModuleType("pylon.core.tools.web")
    web.routes_registry = {}

    def route(rule, **options):
        def _decorator(obj):
            module_name = ".".join(obj.__module__.split(".")[:2])
            endpoint = options.pop("endpoint", obj.__name__)
            web.routes_registry.setdefault(module_name, []).append((rule, endpoint, obj, options))
            return obj
        return _decorator

    def _passthrough(*_args, **_kwargs):
        def _decorator(obj):
            return obj
        return _decorator

    web.route = route
    web.method = _passthrough
    web.event = _passthrough
    web.init = _passthrough
    web.rpc = _passthrough
    web.sio = _passthrough
    tools.web = web
    tools.log = logging.getLogger("pylon-stub")
    module = types.ModuleType("pylon.core.tools.module")

    class ModuleModel:  # noqa: D401 - stub
        pass

    module.ModuleModel = ModuleModel
    tools.module = module
    core.tools = tools
    pylon.core = core
    for name, mod in {
        "pylon": pylon, "pylon.core": core, "pylon.core.tools": tools,
        "pylon.core.tools.web": web, "pylon.core.tools.module": module,
    }.items():
        sys.modules[name] = mod


_install_pylon_stub()


@pytest.fixture
def sqlite_url(tmp_path):
    return f"sqlite:///{tmp_path / 'test.db'}"


@pytest.fixture
def session_factory(sqlite_url):
    from plugins.questionnaire_plugin.core.db.base import Base, make_engine, make_session_factory
    engine = make_engine(sqlite_url)
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


def make_plugin_app(session_factory, settings, role_resolver):
    """Flask app with the plugin's real routes and guard, bound to a fake Module."""
    import flask
    from pylon.core.tools import web as web_stub
    from plugins.questionnaire_plugin.routes import api, health, ui, descriptor as descriptor_route  # noqa: F401
    from plugins.questionnaire_plugin.methods.descriptor import Method as DescriptorMethod
    from plugins.questionnaire_plugin.web.auth import install_guard

    class FakeModule(DescriptorMethod):
        pass

    module = FakeModule()
    module.settings = settings
    module.session_factory = session_factory
    module.engine = session_factory.kw["bind"]
    module.start_time = 0
    for name in ("api_me", "api_runs_list", "api_runs_create", "api_run_get", "api_run_delete",
                 "api_settings_list", "api_settings_put", "api_settings_reset"):
        setattr(module, name, functools.partial(getattr(api.Route, name), module))
    app = flask.Flask("questionnaire-test")
    app.config["TESTING"] = True
    for rule, endpoint, obj, options in web_stub.routes_registry.get("plugins.questionnaire_plugin", []):
        app.add_url_rule(rule, endpoint, functools.partial(obj, module), **options)
    install_guard(app, settings, role_resolver)
    return app, module

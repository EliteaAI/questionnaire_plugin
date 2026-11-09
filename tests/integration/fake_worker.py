"""Test-only worker launcher: the production entrypoint with the scripted fake platform and model.

Run as ``python -m plugins.questionnaire_plugin.tests.integration.fake_worker`` by the integration
tests (so the process can be SIGKILLed). The tests package is excluded from the worker image
(``.dockerignore``), and the production entrypoint imports nothing named by the environment.
"""

from plugins.questionnaire_plugin.tests.fakes import services_from_env
from plugins.questionnaire_plugin.worker.main import main

if __name__ == "__main__":
    raise SystemExit(main(services_factory=lambda _settings: services_from_env()))

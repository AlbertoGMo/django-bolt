"""runbolt answers each parity case as TestClient does.

``test_testclient_production_parity.py`` sends the same cases through
TestClient. If runbolt changes how it reads a setting, this file fails.
"""

from __future__ import annotations

import pytest

from .apps import app_module
from .helpers import create_server_project
from .parity_cases import CASES, ParityCase


@pytest.fixture(scope="module")
def default_parity_server(tmp_path_factory):
    project = create_server_project(
        tmp_path_factory.mktemp("default_parity_server"),
        api_module=app_module("testclient_parity"),
        settings_extra="",
    )
    with project.start() as server:
        yield server


@pytest.fixture
def parity_server(request, case: ParityCase, make_server_project, tmp_path):
    if not case.settings and not case.files:
        yield request.getfixturevalue("default_parity_server")
        return
    settings = case.prepare(tmp_path)
    settings_extra = "\n".join(f"{name} = {value!r}" for name, value in settings.items())
    project = make_server_project(api_module=app_module("testclient_parity"), settings_extra=settings_extra)
    with project.start() as server:
        yield server


@pytest.mark.server_integration
@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_runbolt_answers_as_testclient(case: ParityCase, parity_server):
    case.check(parity_server.request(case.method, case.path, headers=case.headers, content=case.body))

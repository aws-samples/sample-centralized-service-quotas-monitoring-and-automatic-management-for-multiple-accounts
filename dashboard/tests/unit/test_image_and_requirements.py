"""Pinned runtime requirements, digest-pinned image, gunicorn sizing."""
import re
import runpy

import pytest

from tests.unit.test_web_tier_isolation import REPO, _template

DOCKERFILE = REPO / "deploy" / "Dockerfile"
GUNICORN = REPO / "deploy" / "gunicorn.conf.py"
REQ = REPO / "dashboard" / "requirements.txt"
REQ_DEV = REPO / "dashboard" / "requirements-dev.txt"
LICENSES = REPO / "THIRD-PARTY-LICENSES"
BUILD = REPO / "deploy" / "scripts" / "build-and-push.sh"

_TEST_ONLY = ("pytest", "moto", "hypothesis", "pyyaml", "defusedxml")


def _req_lines(path):
    out = []
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def _runtime_names():
    return [re.split(r"[\[=]", line, 1)[0].lower() for line in _req_lines(REQ)]


def test_from_lines_are_digest_pinned():
    froms = [l for l in DOCKERFILE.read_text().splitlines() if l.startswith("FROM ")]
    # python builder, Lambda Web Adapter, python runtime
    assert len(froms) == 3
    assert any("aws-lambda-adapter" in line for line in froms)
    for line in froms:
        assert re.search(r"@sha256:[0-9a-f]{64}\b", line), line


def test_image_installs_runtime_requirements_only():
    text = DOCKERFILE.read_text()
    installs = [l for l in text.splitlines() if "pip install" in l]
    assert installs == ["RUN pip install --prefix=/install -r requirements.txt"]
    code = [l for l in text.splitlines() if not l.lstrip().startswith("#")]
    assert not any("requirements-dev" in l for l in code)
    assert "RUN python -m pip check" in text


def test_image_has_licenses_and_writable_tmp_volume():
    text = DOCKERFILE.read_text()
    assert "COPY THIRD-PARTY-LICENSES ./" in text
    assert 'VOLUME ["/tmp"]' in text
    assert text.index("chmod 1777 /tmp") < text.index("USER app")
    assert "--uid 10001" in text


def test_app_tree_is_world_readable_for_the_lambda_uid():
    # Lambda ignores USER and COPY keeps the build machine's file modes, so a
    # 0600 file in the working tree must still be readable in the image.
    text = DOCKERFILE.read_text()
    assert (text.index("COPY dashboard/app/ ./app/")
            < text.index("chmod -R a+rX,go-w /app")
            < text.index("USER app"))


def test_runtime_requirements_are_exact_pins_without_test_tools():
    lines = _req_lines(REQ)
    assert lines
    for line in lines:
        assert re.fullmatch(r"[A-Za-z0-9._-]+(\[[A-Za-z0-9,_-]+\])?==[A-Za-z0-9.+-]+", line), line
    names = _runtime_names()
    for tool in _TEST_ONLY:
        assert tool not in names
    assert "gunicorn==23.0.0" in lines
    assert any(l.startswith("requests==") for l in lines)


def test_dev_requirements_extend_runtime():
    lines = _req_lines(REQ_DEV)
    assert lines[0] == "-r requirements.txt"
    names = [re.split(r"[\[=]", l, 1)[0].lower() for l in lines[1:]]
    assert set(names) == set(_TEST_ONLY)


def test_every_runtime_package_has_a_license_entry():
    text = LICENSES.read_text()
    pins = dict(re.split(r"(?:\[[^\]]*\])?==", l, 1) for l in _req_lines(REQ))
    for name, version in pins.items():
        assert re.search(rf"^{re.escape(name.lower())} {re.escape(version)}$", text, re.M), name
    assert "  License: " in text


def test_licenses_file_is_an_image_source():
    text = BUILD.read_text()
    sources = text[text.index("IMAGE_SOURCES=("):text.index("default_tag()")]
    assert "THIRD-PARTY-LICENSES" in sources
    assert "deploy/secret_env.py" in sources


def _gunicorn(monkeypatch, **env):
    for key in ("ENABLE_SCHEDULER", "GUNICORN_WORKERS", "GUNICORN_THREADS", "PORT",
                "GUNICORN_BIND_HOST", "GUNICORN_WORKER_TMP_DIR"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return runpy.run_path(str(GUNICORN))


@pytest.mark.parametrize("env,workers", [
    ({"ENABLE_SCHEDULER": "false"}, 2),
    ({"ENABLE_SCHEDULER": "false", "GUNICORN_WORKERS": "4"}, 4),
    ({"ENABLE_SCHEDULER": "true", "GUNICORN_WORKERS": "4"}, 1),
    ({}, 1),
])
def test_gunicorn_workers(monkeypatch, env, workers):
    assert _gunicorn(monkeypatch, **env)["workers"] == workers


def test_gunicorn_timeouts_fit_the_proxy_chain(monkeypatch):
    conf = _gunicorn(monkeypatch, ENABLE_SCHEDULER="false")
    assert conf["threads"] == 8
    assert conf["worker_class"] == "gthread"
    assert conf["worker_tmp_dir"] == "/dev/shm"  # nosec B108 - test temp path
    assert conf["bind"] == "127.0.0.1:5000"
    fn = _template("04-service.yaml")["Resources"]["WebFunction"]["Properties"]
    assert conf["timeout"] == 55 < int(fn["Timeout"])
    # Lambda has no /dev/shm: the function points the heartbeat files at its /tmp.
    lambda_tmp = fn["Environment"]["Variables"]["GUNICORN_WORKER_TMP_DIR"]
    assert lambda_tmp == fn["Environment"]["Variables"]["GUNICORN_WORKER_TMP_DIR"].rstrip("/") and lambda_tmp.endswith("tmp")
    assert _gunicorn(monkeypatch, ENABLE_SCHEDULER="false",
                     GUNICORN_WORKER_TMP_DIR=lambda_tmp)["worker_tmp_dir"] == lambda_tmp

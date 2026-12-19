import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ztally_report import build_report

SVC = {"id": "a", "name": "Gemini", "url": "https://gemini.google.com/app"}


def test_qt_uses_current_url_and_exact_title():
    r = build_report("Ink Boss - Gemini", 10, 10, 20, SVC, "https://gemini.google.com/app/xyz")
    assert r["url"] == "https://gemini.google.com/app/xyz"
    assert r["title"] == "Ink Boss - Gemini"
    assert r["browser"] == "chromium"


def test_qt_without_service_title_is_skipped():
    assert build_report("Ink Boss", 10, 10, 20, SVC, None) is None


def test_electron_uses_service_url_and_page_title():
    r = build_report("Qwen", 20, 10, 20, {"url": "https://chat.qwen.ai/"}, None)
    assert r["url"] == "https://chat.qwen.ai/"
    assert r["title"] == "Qwen"


def test_other_apps_and_missing_info_are_skipped():
    assert build_report("Firefox", 99, 10, 20, SVC, None) is None
    assert build_report(None, 10, 10, 20, SVC, None) is None
    assert build_report("Qwen", None, 10, 20, SVC, None) is None
    assert build_report("Ink Boss - X", 10, 10, 20, None, None) is None


def test_non_http_url_is_skipped():
    assert build_report("Ink Boss - X", 10, 10, 20, {"url": "about:blank"}, "about:blank") is None

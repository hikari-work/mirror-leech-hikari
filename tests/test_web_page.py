"""Static contracts for the torrent selector page template."""

from __future__ import annotations

import pathlib
import re

import pytest
from lxml import html as lxml_html

PAGE = pathlib.Path(__file__).resolve().parents[1] / "web" / "templates" / "page.html"

BUTTON_IDS = (
    "submitPin",
    "submitBtn",
    "selectAllBtn",
    "invertSelectionBtn",
    "selectEverythingBtn",
)

CONTRAST_PAIRS = (
    ("fg", "bg", 4.5),
    ("fg", "surface", 4.5),
    ("muted", "surface", 4.5),
    ("muted", "bg", 4.5),
    ("accent-fg", "accent", 4.5),
    ("link", "surface", 4.5),
    ("ring", "surface", 3.0),
)


@pytest.fixture(scope="module")
def doc() -> lxml_html.HtmlElement:
    """Parsed template document."""
    return lxml_html.fromstring(PAGE.read_text(encoding="utf-8"))


def _channel(value: float) -> float:
    return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4


def _relative_luminance(hex_color: str) -> float:
    r, g, b = (
        _channel(int(hex_color[i : i + 2], 16) / 255) for i in (1, 3, 5)
    )
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a: str, b: str) -> float:
    light, dark = sorted(
        (_relative_luminance(a), _relative_luminance(b)), reverse=True
    )
    return (light + 0.05) / (dark + 0.05)


def _tokens(style: str, scope: str) -> dict[str, str]:
    block = re.search(rf"{re.escape(scope)}\s*\{{([^}}]*)\}}", style)
    if block is None:
        return {}
    return dict(re.findall(r"--([a-z-]+):\s*(#[0-9a-fA-F]{6})", block.group(1)))


def test_head_makes_no_external_requests(doc: lxml_html.HtmlElement) -> None:
    assert not doc.xpath('//link[@rel="stylesheet"]')
    assert not doc.xpath("//script[@src]")
    style = doc.xpath("//style")[0].text or ""
    assert "@import" not in style
    assert "http" not in style


def test_action_buttons_declare_type_button(doc: lxml_html.HtmlElement) -> None:
    for button_id in BUTTON_IDS:
        assert (
            len(doc.xpath(f'//button[@id="{button_id}" and @type="button"]')) == 1
        ), button_id
    assert not doc.xpath("//*[@onclick]")


def test_inputs_have_visible_labels(doc: lxml_html.HtmlElement) -> None:
    labels = doc.xpath('//label[@for="pinInput"]') + doc.xpath(
        '//label[@for="themeToggle"]'
    )
    assert len(labels) == 2
    assert " ".join(label.text_content() for label in labels).strip()


def test_modal_is_a_labelled_dialog(doc: lxml_html.HtmlElement) -> None:
    modal = doc.xpath('//*[@id="reusableModal"]')
    assert len(modal) == 1
    assert modal[0].get("role") == "dialog"
    assert modal[0].get("aria-modal") == "true"
    assert modal[0].get("aria-labelledby") == "modalTitle"
    assert doc.xpath('//*[@id="modalTitle"]')


def test_theme_tokens_meet_wcag_aa(doc: lxml_html.HtmlElement) -> None:
    style = doc.xpath("//style")[0].text or ""
    for scope in ("body.dark", "body.light"):
        tokens = _tokens(style, scope)
        for fg_name, bg_name, minimum in CONTRAST_PAIRS:
            if fg_name not in tokens or bg_name not in tokens:
                pytest.fail(f"{scope}: missing token {fg_name} or {bg_name}")
            ratio = _contrast(tokens[fg_name], tokens[bg_name])
            assert ratio >= minimum, f"{scope}: {fg_name} on {bg_name} is {ratio:.2f}"

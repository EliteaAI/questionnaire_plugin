"""The UI theme and shell keep the look of the Wiki and Inventory apps.

The UI has no JavaScript test runner, so this reads the source of the theme and the shell."""

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "static" / "ui" / "template" / "src"


def ui_source(relative):
    path = SRC / relative
    if not path.exists():
        pytest.skip("UI source is not part of this deployment")
    return path.read_text(encoding="utf-8")


def test_buttons_are_forty_pixels_high_pills():
    source = ui_source("theme.js")
    assert "const BUTTON_RADIUS = 28" in source
    root = re.search(r"MuiButton:.*?root: \{(.*?)\n\s*// aria-disabled", source, re.DOTALL)
    assert root, "the button root style is missing"
    assert "height: 40" in root.group(1)
    assert "borderRadius: BUTTON_RADIUS" in root.group(1)


def test_light_page_background_is_the_shared_light_blue():
    source = ui_source("theme.js")
    assert re.search(r"background: \{ default: '#F8FCFF', paper: '#FFFFFF' \}", source)


def test_sidebar_is_280_pixels_wide():
    source = ui_source("App.jsx")
    assert "gridTemplateColumns: '280px minmax(0, 1fr)'" in source


def test_primary_color_stays_the_elitea_blue():
    source = ui_source("theme.js")
    assert "primary: { main: '#006DD1'" in source

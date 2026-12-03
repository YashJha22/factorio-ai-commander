"""Unit tests for L0 core utilities in server/core/utils.py."""

from __future__ import annotations

from pathlib import Path

from server.core.utils import Box, atomic_write_text, lua_list, mods_str


def test_box_dimensions_and_center() -> None:
    box = Box(x0=2, y0=4, x1=6, y1=10)
    assert box.width == 4
    assert box.height == 6
    assert box.center == (4.0, 7.0)

    inverted = Box(x0=10, y0=8, x1=4, y1=2)
    assert inverted.width == 0
    assert inverted.height == 0


def test_box_overlaps_half_open_edges() -> None:
    base = Box(x0=0, y0=0, x1=4, y1=4)
    # Touching on right or bottom edge must not overlap
    touching_right = Box(x0=4, y0=0, x1=8, y1=4)
    touching_bottom = Box(x0=0, y0=4, x1=4, y1=8)
    assert base.overlaps(touching_right) is False
    assert base.overlaps(touching_bottom) is False

    # Overlapping interior
    interior = Box(x0=3, y0=3, x1=6, y1=6)
    assert base.overlaps(interior) is True
    assert interior.overlaps(base) is True


def test_box_contains_tile_half_open_bounds() -> None:
    box = Box(x0=1, y0=2, x1=4, y1=5)
    # Lower bounds are inclusive
    assert box.contains_tile((1, 2)) is True
    assert box.contains_tile((3, 4)) is True
    # Upper bounds are exclusive
    assert box.contains_tile((4, 2)) is False
    assert box.contains_tile((1, 5)) is False
    assert box.contains_tile((4, 5)) is False
    assert box.contains_tile((0, 2)) is False


def test_box_expanded_and_tuple_conversions() -> None:
    box = Box.from_tuple((1.9, 2.1, 5.8, 7.2))
    assert box.as_tuple() == (1, 2, 5, 7)

    expanded = box.expanded(2)
    assert expanded.as_tuple() == (-1, 0, 7, 9)


def test_lua_list_normalization() -> None:
    assert lua_list({}) == []
    assert lua_list(None) == []
    assert lua_list("not-a-list") == []
    assert lua_list(42) == []

    items = [1, "iron-plate", {"a": 2}]
    assert lua_list(items) == items


def test_mods_str_formatting() -> None:
    assert mods_str([]) == "-"
    assert mods_str(["", ""]) == "-"
    assert mods_str(["speed-module-2", "speed-module-2", ""]) == "2×speed-module-2"
    assert (
        mods_str(["productivity-module-3", "speed-module-2", "productivity-module-3"])
        == "2×productivity-module-3+1×speed-module-2"
    )


def test_atomic_write_text_creates_parents_replaces_and_cleans_tmp(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "dir" / "state.json"
    atomic_write_text(target, '{"ok": 1}')
    assert target.read_text(encoding="utf-8") == '{"ok": 1}'
    assert list(target.parent.glob("*.tmp")) == []

    atomic_write_text(target, '{"ok": 2}')
    assert target.read_text(encoding="utf-8") == '{"ok": 2}'
    assert list(target.parent.glob("*.tmp")) == []

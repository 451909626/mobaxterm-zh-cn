"""Exact native UI helper locations, selected only after input verification."""
from typing import NamedTuple


class NativeUI(NamedTuple):
    getter: int
    setter: int
    find_text: int
    input_label: int


UI_266 = NativeUI(0x893FC, 0x8942C, 0x6B1F5C, 0x64D1A8)
UI_267 = NativeUI(0x89424, 0x89454, 0x6A48B0, 0x63E9C4)
BUILDS = {"26.6.0.5560": UI_266, "26.7.0.5580": UI_267}


def native_ui(version):
    try:
        return BUILDS[version]
    except KeyError as exc:
        raise ValueError("Unreviewed native UI build: " + version) from exc

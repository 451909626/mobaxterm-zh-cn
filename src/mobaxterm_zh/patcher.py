"""Version-aware local UI reconstruction; upstream binaries are not distributed."""
from pathlib import Path
from ctypes import wintypes
import ctypes
import hashlib
import json
import os
import re
import struct
import tempfile

from .dfm import Reader, encode_text
from .upstream import manifests, plugin_names, select_upstream


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load_spec(repo, upstream_version=None):
    reviewed = manifests(repo)
    if upstream_version is None:
        upstream_version = reviewed[-1]["upstream_version"]
    if upstream_version not in {v["upstream_version"] for v in reviewed}:
        raise ValueError("No reviewed patches for " + upstream_version)
    directory = Path(repo) / "patches" / upstream_version
    return tuple(json.loads((directory / name).read_text(encoding="utf-8"))
                 for name in ("version.json", "forms.json", "literals.json"))


def resources(pe):
    return {(str(t.name) if t.name else t.id, str(n.name) if n.name else n.id, l.id):
            pe.get_data(l.data.struct.OffsetToData, l.data.struct.Size)
            for t in pe.DIRECTORY_ENTRY_RESOURCE.entries
            for n in t.directory.entries for l in n.directory.entries}


PROMPT_FIELDS = {
    ("TFORMXTERM", "FormXterm.PanIce1.sPanel12.EdSearch"),
    ("TFRAMEHOME", "FrameHome.sPanel1.PanelHome.Panel1.EdSearch"),
}
DISPLAY_LISTS = {
    ("TFORMADVANCEDTERMSETTINGS", "FormAdvancedTermSettings.sGroupBox2.ChkListFeatures", "Items.Strings[]"),
    ("TFORMPASTESETTINGS", "FormPasteSettings.ChkList", "Items.Strings[]"),
    ("TFORMMASTERPASSWORD", "FormMasterPassword.sRadioGroup1", "Items.Strings[]"),
    ("TFORMSYNTAX", "FormSyntax.sTabControl1", "Tabs.Strings[]"),
}
LIST_HEIGHT = ("TFORMADVANCEDTERMSETTINGS", "FormAdvancedTermSettings.sGroupBox2.ChkListFeatures", "Height")
MOBAPT_DISPLAY_FIELDS = {
    # The form and the runtime filter handler must use the same placeholder.
    ("FormMobApt.sPanel2.sPanel3.sPanel1.EdSearch", "Text"): ("<Filter packages>", "<筛选软件包>"),
    ("FormMobApt.sPanel2.sGauge2", "Suffix"): ("%  (Updating packages list)", "%（正在更新软件包列表）"),
}
COMMAND_HINTS = {"ctris", "TCPCapture --showdata yes", "MobaTaskList", "dwm", "fvwm", "twm",
                 "MobaHwInfo", "MobaSwInfo", "cmd.exe", "powershell.exe", "vim", "ascii",
                 "mathomatic", "nedit", "soliterm", "termwalk", "sudoku", "nimesweeper",
                 "ninvaders", "greed", "typespeed", "net", "mines", "solo", "guess", "map",
                 "untangle", "MobApt"}


def permitted(form, value, target):
    component, prop = value["component"], value["property"]
    if type(target) is int:
        return (form, component, prop) == LIST_HEIGHT and value["value"] == 70 and target == 67
    if not isinstance(target, str) or value["type"] not in (6, 12, 18, 20):
        return False
    if form == "TFORMMOBAPT" and (component, prop) in MOBAPT_DISPLAY_FIELDS:
        return (value["value"], target) == MOBAPT_DISPLAY_FIELDS[(component, prop)]
    if prop == "Hint" and value["value"] in COMMAND_HINTS:
        return False
    if (form == "TFORMCOLORSSELECTOR" and prop == "Hint"
            and re.fullmatch(r"Col\d+", component.rsplit(".", 1)[-1])):
        return False
    if (form, component) == ("TFORMADVANCEDTERMSETTINGS", "FormAdvancedTermSettings.sGroupBox1.sComboBox1"):
        # OSC 52 is a fixed, index-based list. Keep its default at Prompt.
        if prop == "Text":
            return (value["value"], target) == ("Prompt", "询问")
        if prop == "Items.Strings[]":
            return (value["value"], target) in {("Disable", "禁用"), ("Prompt", "询问"), ("Enable", "启用")}
    if prop in ("Text", "Items.Strings[]"):
        from .session_options import LABELS, permitted as permitted_session_option
        if (form, component) in LABELS:
            return permitted_session_option(form, value, target)
    if form == "TFORMPARAMS" and prop in ("Text", "Items.Strings[]"):
        from .settings import permitted as permitted_setting
        return permitted_setting(form, value, target)
    if prop == "Text":
        return (form, component) in PROMPT_FIELDS
    if prop == "HelpKeyword":
        # Toolbar customization persists and resolves these values as keys.
        # They are also used to restore captions, but are not display-only.
        return False
    return (prop in {"Caption", "Hint", "TextHint", "Title"} or prop.endswith(".Caption")
            or prop.endswith(".Hint") or (form, component, prop) in DISPLAY_LISTS)


def patch_form(raw, form):
    if digest(raw) != form["source_sha256"]:
        raise ValueError("Unexpected original form: " + form["name"])
    reader = Reader(raw).read()
    edits = []
    seen = set()
    for item in form["patches"]:
        index = item["index"]
        if index in seen:
            raise ValueError("Duplicate form patch")
        seen.add(index)
        value = reader.values[index]
        if ((value["component"], value["property"], value["type"])
                != (item["component"], item["property"], item["source_type"])):
            raise ValueError("Form location mismatch")
        original = raw[value["start"]:value["end"]]
        if digest(original) != item["source_value_sha256"]:
            raise ValueError("Original property hash mismatch")
        if not permitted(form["name"], value, item["target"]):
            raise ValueError("Protected property is not a display label")
        if isinstance(item["target"], str):
            encoded = encode_text(item["target"])
        else:
            width = {2: 1, 3: 2, 4: 4}[value["type"]]
            encoded = bytes([value["type"]]) + item["target"].to_bytes(width, "little", signed=True)
        edits.append((value["start"], value["end"], encoded))
    patched = raw
    for start, end, encoded in sorted(edits, reverse=True):
        patched = patched[:start] + encoded + patched[end:]
    check = Reader(patched).read()
    if check.components != reader.components or len(check.values) != len(reader.values):
        raise ValueError("Form structure changed")
    if digest(patched) != form["target_sha256"]:
        raise ValueError("Translated form hash mismatch")
    return patched


def patch_literals(data, pe, spec):
    result = bytearray(data)
    spans = []
    for item in spec["literals"]:
        start = item["offset"]
        before, after = bytes.fromhex(item["before_hex"]), bytes.fromhex(item["after_hex"])
        if len(before) != len(after) or data[start:start + len(before)] != before:
            raise ValueError("Runtime label location mismatch")
        section = pe.get_section_by_offset(start)
        if section.Name.rstrip(b"\0") != b"CODE":
            raise ValueError("Runtime text is outside the reviewed section")
        storage = item.get("storage", "ansistring")
        if storage not in ("ansistring", "pansichar"):
            raise ValueError("Unknown runtime label storage")
        pointer_offset = 0 if storage == "pansichar" else 4
        pointer = struct.pack("<I", pe.OPTIONAL_HEADER.ImageBase + pe.get_rva_from_offset(start + pointer_offset))
        actual = [match.start() for match in re.finditer(re.escape(pointer), data)]
        if actual != item["references"]:
            raise ValueError("Runtime label references changed")
        if any(start < b and a < start + len(before) for a, b in spans):
            raise ValueError("Overlapping literal patches")
        spans.append((start, start + len(before)))
        result[start:start + len(before)] = after
    return bytes(result)


def update_resources(destination, patches):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.BeginUpdateResourceW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL]
    kernel.BeginUpdateResourceW.restype = wintypes.HANDLE
    kernel.UpdateResourceW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                     wintypes.WORD, ctypes.c_void_p, wintypes.DWORD]
    kernel.UpdateResourceW.restype = wintypes.BOOL
    kernel.EndUpdateResourceW.argtypes = [wintypes.HANDLE, wintypes.BOOL]
    kernel.EndUpdateResourceW.restype = wintypes.BOOL
    handle = kernel.BeginUpdateResourceW(str(destination), False)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        for (resource_type, name, language), data in patches.items():
            name_pointer = ctypes.c_wchar_p(name) if isinstance(name, str) else ctypes.c_void_p(name)
            blob = ctypes.create_string_buffer(data)
            if not kernel.UpdateResourceW(handle, ctypes.c_void_p(resource_type),
                                          ctypes.cast(name_pointer, ctypes.c_void_p), language, blob, len(data)):
                raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        kernel.EndUpdateResourceW(handle, True)
        raise
    if not kernel.EndUpdateResourceW(handle, False):
        raise ctypes.WinError(ctypes.get_last_error())


def build_local_ui(repo, output, source_zip=None, source_dir=None):
    """Build to a new local directory; never modify the supplied original files."""
    if os.name != "nt":
        raise RuntimeError("PE resource updates require Windows")
    import pefile
    version, files = select_upstream(repo, source_zip, source_dir)
    _, forms, literals = load_spec(repo, version["upstream_version"])
    original = files[version["upstream_main_name"]]
    p0 = pefile.PE(data=original)
    before = resources(p0)
    patches = {}
    for form in forms["forms"]:
        key = (10, form["name"], form["language"])
        patches[key] = patch_form(before[key], form)
    expected_code = patch_literals(original, p0, literals)
    data = bytearray(expected_code)
    security = p0.OPTIONAL_HEADER.DATA_DIRECTORY[4]
    if security.VirtualAddress:
        if security.VirtualAddress + security.Size != len(data):
            raise ValueError("Unexpected certificate/overlay layout")
        data = data[:security.VirtualAddress]
        data[security.get_file_offset():security.get_file_offset() + 8] = b"\0" * 8
    output = Path(output).resolve()
    if output.exists() and any(output.iterdir()):
        raise FileExistsError("Output must be empty; existing programs/configuration are preserved")
    # Update in a local temporary directory: cloud-synced folders may reject PE
    # resource commits. Publish only the fully verified result to the output.
    with tempfile.TemporaryDirectory(prefix="moba-zh-") as temporary:
        candidate = Path(temporary) / version["main_output_name"]
        candidate.write_bytes(data)
        update_resources(candidate, patches)
        data = bytearray(candidate.read_bytes())
    toolbar_report = None
    if version.get("toolbar_caption_labels", 0):
        from .toolbar import patch as patch_toolbar
        data, toolbar_report = patch_toolbar(bytes(data), version["upstream_version"])
        data = bytearray(data)
        if toolbar_report["translated_labels"] != version["toolbar_caption_labels"]:
            raise ValueError("Toolbar label count differs from the reviewed version")
        # The existing-code allowance is limited to the three guarded calls.
        expected_code = bytearray(expected_code)
        hook_pe = pefile.PE(data=bytes(data))
        call_rvas = [toolbar_report["call_rva"], *toolbar_report["layout_getter_calls"]]
        for rva in call_rvas:
            old_offset = p0.get_offset_from_rva(rva)
            new_offset = hook_pe.get_offset_from_rva(rva)
            expected_code[old_offset:old_offset + 5] = data[new_offset:new_offset + 5]
    settings_report = None
    if version.get("settings_combo_controls", 0):
        from .settings import COMBO_LABELS, patch as patch_settings
        if len(COMBO_LABELS) != version["settings_combo_controls"]:
            raise ValueError("Settings control count differs from the reviewed version")
        data, settings_report = patch_settings(bytes(data), version["upstream_version"])
        data = bytearray(data)
        expected_code = bytearray(expected_code)
        hook_pe = pefile.PE(data=bytes(data))
        for rva in settings_report["call_rvas"]:
            old_offset = p0.get_offset_from_rva(rva)
            new_offset = hook_pe.get_offset_from_rva(rva)
            expected_code[old_offset:old_offset + 5] = data[new_offset:new_offset + 5]
    session_report = None
    if version.get("session_combo_controls", 0):
        from .session_options import LABELS, patch as patch_session_options
        if len(LABELS) != version["session_combo_controls"] + version.get("secondary_combo_controls", 0):
            raise ValueError("Session option control count differs from the reviewed version")
        session_spec = json.loads((Path(repo) / "patches" / version["upstream_version"] / "session-values.json").read_text(encoding="utf-8"))
        if (session_spec["upstream_version"] != version["upstream_version"]
                or session_spec["source_sha256"] != version["files"][version["upstream_main_name"]]):
            raise ValueError("Session value recipe belongs to a different source executable")
        if len(session_spec["sites"]) != version["session_value_sites"]:
            raise ValueError("Session value call count differs from the reviewed version")
        data, session_report = patch_session_options(bytes(data), session_spec)
        data = bytearray(data)
        expected_code = bytearray(expected_code)
        hook_pe = pefile.PE(data=bytes(data))
        for rva in session_report["call_rvas"]:
            old_offset = p0.get_offset_from_rva(rva)
            new_offset = hook_pe.get_offset_from_rva(rva)
            expected_code[old_offset:old_offset + 5] = data[new_offset:new_offset + 5]
    prompt_report = None
    if version.get("connection_prompt_rules", 0):
        from .prompts import patch as patch_prompts
        folder = Path(repo) / "patches" / version["upstream_version"]
        catalog = json.loads((folder / "connection-prompts.json").read_text(encoding="utf-8"))
        prompt_spec = json.loads((folder / "prompt-sites.json").read_text(encoding="utf-8"))
        source_hash = version["files"][version["upstream_main_name"]]
        if any(row["upstream_version"] != version["upstream_version"] or row["source_sha256"] != source_hash
               for row in (catalog, prompt_spec)):
            raise ValueError("Connection prompt recipe belongs to a different source executable")
        if len(catalog["rules"]) != version["connection_prompt_rules"] or len(prompt_spec["sites"]) != version["connection_prompt_sites"]:
            raise ValueError("Connection prompt scope differs from the reviewed version")
        data, prompt_report = patch_prompts(bytes(data), catalog, prompt_spec)
        data = bytearray(data)
        hook_pe = pefile.PE(data=bytes(data))
        for call, size in prompt_report["call_spans"].items():
            rva = int(call)
            old_offset, new_offset = p0.get_offset_from_rva(rva), hook_pe.get_offset_from_rva(rva)
            expected_code[old_offset:old_offset + size] = data[new_offset:new_offset + size]
    p1 = pefile.PE(data=bytes(data))
    struct.pack_into("<I", data, p1.OPTIONAL_HEADER.get_field_absolute_offset("CheckSum"), p1.generate_checksum())
    p1 = pefile.PE(data=bytes(data))
    if not p1.verify_checksum():
        raise ValueError("PE checksum verification failed")
    after = resources(p1)
    if before.keys() != after.keys() or {k for k in before if before[k] != after[k]} != patches.keys():
        raise ValueError("Unexpected resource change")
    added_sections = (([b".zhui"] if toolbar_report else []) + ([b".zhset"] if settings_report else [])
                      + ([b".zhss"] if session_report else []) + ([b".zhpr"] if prompt_report else []))
    if len(p1.sections) != len(p0.sections) + len(added_sections):
        raise ValueError("Unexpected number of PE sections")
    for section, name in zip(p1.sections[len(p0.sections):], added_sections):
        if section.Name.rstrip(b"\0") != name or section.Characteristics != 0x60000020:
            raise ValueError("Unexpected display adapter section or permissions")
    for old, new in zip(p0.sections, p1.sections):
        if old.Name != new.Name or old.VirtualAddress != new.VirtualAddress:
            raise ValueError("Unexpected section layout")
        if old.Name.rstrip(b"\0") != b".rsrc":
            start = old.PointerToRawData
            if new.get_data() != expected_code[start:start + old.SizeOfRawData]:
                raise ValueError("Unexpected non-resource bytes changed")
    if digest(data) != version["localized_exe_sha256"]:
        raise ValueError("Local reconstruction differs from the reviewed " + version["upstream_version"] + " result")
    output.mkdir(parents=True, exist_ok=True)
    destination = output / version["main_output_name"]
    destination.write_bytes(data)
    for name in plugin_names(version):
        (output / name).write_bytes(files[name])
    (output / "MobaXterm.ini").write_bytes(b"[Misc]\r\n")
    return {"release": version["localization_release"], "upstream_version": version["upstream_version"],
            "source_sha256": digest(original), "localized_exe_sha256": digest(data),
            "resource_forms": len(patches), "resource_strings": version["resource_display_locations"],
            "runtime_literals": len(literals["literals"]), "main_file": destination.name,
            "toolbar_caption_labels": version.get("toolbar_caption_labels", 0),
            "toolbar_display_adapter": toolbar_report,
            "settings_combo_controls": version.get("settings_combo_controls", 0),
            "settings_value_adapter": settings_report,
            "session_combo_controls": version.get("session_combo_controls", 0),
            "secondary_combo_controls": version.get("secondary_combo_controls", 0),
            "session_value_adapter": session_report,
            "connection_prompt_adapter": prompt_report}

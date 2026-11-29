"""Static scanner for PyQGIS / Qt spellings that break on QGIS 4 (Qt6) or are deprecated since 3.x.

Usage:  python tests/pyqgis_compat_scan.py <plugin_dir>      (exit code 1 if findings)

Pure-stdlib (``ast``) so it runs anywhere, without QGIS installed.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

# attribute chain -> replacement hint (matched as dotted-name prefix)
LEGACY_PYQGIS: dict[str, str] = {
    "QgsWkbTypes.Type": "Qgis.WkbType",
    "QgsWkbTypes.Point": "Qgis.WkbType.Point (and friends)",
    "QgsProcessing.SourceType": "Qgis.ProcessingSourceType",
    "QgsProcessing.TypeVector": "Qgis.ProcessingSourceType.Vector*",
    "QgsProcessingParameterNumber.Type": "Qgis.ProcessingNumberParameterType",
    "QgsProcessingParameterNumber.Double": "Qgis.ProcessingNumberParameterType.Double",
    "QgsProcessingParameterNumber.Integer": "Qgis.ProcessingNumberParameterType.Integer",
    "QgsProcessingParameterFile.Behavior": "Qgis.ProcessingFileParameterBehavior",
    "QgsProcessingParameterDefinition.Flag": "Qgis.ProcessingParameterFlag",
    "QgsProcessingParameterDefinition.FlagOptional": "Qgis.ProcessingParameterFlag.Optional",
    "QgsMapLayerProxyModel.Filter": "Qgis.LayerFilter",
    "QgsMapLayerProxyModel.VectorLayer": "Qgis.LayerFilter.VectorLayer",
    "QgsMapLayerProxyModel.RasterLayer": "Qgis.LayerFilter.RasterLayer",
    "QgsMapLayerProxyModel.PolygonLayer": "Qgis.LayerFilter.PolygonLayer",
    "QgsTask.CanCancel": "QgsTask.Flag.CanCancel",
    "Qgis.Info": "Qgis.MessageLevel.Info",
    "Qgis.Warning": "Qgis.MessageLevel.Warning",
    "Qgis.Critical": "Qgis.MessageLevel.Critical",
    "Qgis.Success": "Qgis.MessageLevel.Success",
    "QVariant.": "QMetaType.Type.* (QgsField types)",
    "QgsMapLayerRegistry": "QgsProject.instance()",
    "QgsMapLayer.VectorLayer": "Qgis.LayerType.Vector",
    "QgsFileWidget.GetDirectory": "QgsFileWidget.StorageMode.GetDirectory",
    "QgsFileWidget.GetFile": "QgsFileWidget.StorageMode.GetFile",
    "QgsFileWidget.SaveFile": "QgsFileWidget.StorageMode.SaveFile",
    "QgsProject.instance().ellipsoid": None,  # fine - listed so reviewers know it was considered
}
LEGACY_PYQGIS = {k: v for k, v in LEGACY_PYQGIS.items() if v}

# Unscoped Qt enum members that PyQt6 no longer exposes on the class.
UNSCOPED_QT_MEMBERS = {
    "Qt": {
        "UserRole", "DisplayRole", "Checked", "Unchecked", "PartiallyChecked", "Window", "Dialog", "Tool",
        "AlignCenter", "AlignLeft", "AlignRight", "AlignTop", "AlignBottom", "AlignVCenter", "AlignHCenter",
        "DashLine", "DotLine", "SolidLine", "LeftDockWidgetArea", "RightDockWidgetArea", "TopDockWidgetArea",
        "BottomDockWidgetArea", "ItemIsUserCheckable", "ItemIsEnabled", "ItemIsSelectable", "Horizontal",
        "Vertical", "WaitCursor", "PointingHandCursor", "ArrowCursor", "ScrollBarAlwaysOff", "NoPen", "NoBrush",
        "ElideRight", "RichText", "PlainText", "StrongFocus", "NoFocus", "ApplicationModal", "WindowModal",
    },
    "QAbstractItemView": {
        "SelectRows", "ExtendedSelection", "SingleSelection", "NoEditTriggers", "NoSelection", "MultiSelection",
    },
    "QHeaderView": {"Stretch", "ResizeToContents", "Interactive", "Fixed"},
    "QLineEdit": {"Password", "Normal", "NoEcho"},
    "QDialog": {"Accepted", "Rejected"},
    "QSizePolicy": {"Expanding", "Fixed", "Minimum", "Maximum", "Preferred", "MinimumExpanding", "Ignored"},
    "QFrame": {"StyledPanel", "NoFrame", "Box", "HLine", "VLine", "Sunken", "Raised", "Plain"},
    "QMessageBox": {"Ok", "Cancel", "Yes", "No", "Close", "Information", "Warning", "Critical", "Question"},
    "QDialogButtonBox": {"Ok", "Cancel", "Close", "Save", "Apply"},
    "QPainter": {"Antialiasing", "TextAntialiasing", "SmoothPixmapTransform"},
    "QFont": {"Bold", "Normal", "Light"},
}


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: [{self.code}] {self.message}"


def _dotted(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    if isinstance(node, ast.Call):  # e.g. QgsProject.instance().ellipsoid
        inner = _dotted(node.func)
        if inner:
            return ".".join([inner + "()"] + list(reversed(parts)))
    return None


def scan_source(source: str, filename: str = "<src>") -> list[Finding]:
    findings: list[Finding] = []
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [Finding(filename, exc.lineno or 0, "SYNTAX", str(exc))]

    # Only inspect the outermost attribute of a chain (``A.B.C`` also contains ``A.B``).
    inner_attrs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute)}

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and id(node) in inner_attrs:
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in {"PyQt5", "PyQt6", "sip"}:
                    findings.append(Finding(filename, node.lineno, "RAW_QT_IMPORT",
                                            f"import {alias.name}: import Qt via qgis.PyQt instead"))
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in {"PyQt5", "PyQt6", "sip"}:
                findings.append(Finding(filename, node.lineno, "RAW_QT_IMPORT",
                                        f"from {node.module} import ...: use qgis.PyQt"))
            if node.module == "qgis.PyQt.QtWidgets":
                for alias in node.names:
                    if alias.name in {"QAction", "QShortcut", "QActionGroup"}:
                        findings.append(Finding(filename, node.lineno, "MOVED_CLASS",
                                                f"{alias.name} lives in QtGui on Qt6: import from core.compat"))
            if node.module == "qgis.core":
                for alias in node.names:
                    if alias.name == "QgsWkbTypes":
                        findings.append(Finding(filename, node.lineno, "LEGACY_PYQGIS",
                                                "QgsWkbTypes is legacy: use Qgis.WkbType / QgsWkbTypes only for helpers"))
        elif isinstance(node, ast.Attribute):
            name = _dotted(node)
            if not name:
                continue
            for legacy, hint in LEGACY_PYQGIS.items():
                if name == legacy or name.startswith(legacy + ".") or (legacy.endswith(".") and name.startswith(legacy)):
                    if legacy in {"Qgis.Info", "Qgis.Warning", "Qgis.Critical", "Qgis.Success"} and name != legacy:
                        continue
                    findings.append(Finding(filename, node.lineno, "LEGACY_PYQGIS", f"{name} -> {hint}"))
                    break
            head, _, rest = name.partition(".")
            member = rest.split(".")[0]
            if head in UNSCOPED_QT_MEMBERS and member in UNSCOPED_QT_MEMBERS[head] and "." not in rest:
                findings.append(Finding(filename, node.lineno, "UNSCOPED_QT_ENUM",
                                        f"{name}: use the fully scoped enum (e.g. Qt.ItemDataRole.UserRole)"))
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and fn.attr in {"exec_", "exec_loop"}:
                findings.append(Finding(filename, node.lineno, "EXEC_UNDERSCORE", ".exec_() was removed in Qt6: use .exec()"))
            if isinstance(fn, ast.Name) and fn.id in {"QRegExp", "QRegExpValidator", "QDesktopWidget"}:
                findings.append(Finding(filename, node.lineno, "REMOVED_QT_CLASS", f"{fn.id} does not exist in Qt6"))
        elif isinstance(node, ast.Try):
            # try: <Qt enum> / except AttributeError: <legacy enum> compat shims are no longer needed
            handlers = [h for h in node.handlers if h.type is not None and "AttributeError" in ast.unparse(h.type)]
            if handlers:
                body_src = "\n".join(ast.unparse(b) for b in node.body)
                if re.search(r"\b(Qt|Qgs\w+|Qgis)\.\w+\.\w+", body_src):
                    findings.append(Finding(filename, node.lineno, "ENUM_SHIM",
                                            "try/except AttributeError enum shim: use the scoped enum directly"))
    # Lines carrying the marker ``# compat-ok`` are deliberate (e.g. the QAction import fallback).
    allowed = {i for i, line in enumerate(source.splitlines(), start=1) if "compat-ok" in line}
    return [f for f in findings if f.line not in allowed]


def scan_tree(root: Path, exclude: tuple[str, ...] = ("tests", "__pycache__")) -> list[Finding]:
    out: list[Finding] = []
    for py in sorted(root.rglob("*.py")):
        rel = py.relative_to(root)
        if rel.parts and rel.parts[0] in exclude:
            continue
        out.extend(scan_source(py.read_text(encoding="utf-8"), str(rel)))
    return out


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else ".").resolve()
    findings = scan_tree(root)
    for f in findings:
        print(f)
    print(f"\n{len(findings)} finding(s) in {root}")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

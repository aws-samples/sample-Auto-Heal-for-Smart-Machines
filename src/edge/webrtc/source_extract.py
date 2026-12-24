"""Load selected statements of a Python source file as a module, for offline tests.

gst_webrtc_master.py needs ROS 2 and GStreamer to import, so its tests pull out only the
functions, classes and constants they exercise. The statements are written to a temporary
module, padded to their original line numbers, and imported with importlib; nothing is
evaluated from strings. The module file is kept until the test process exits, so a traceback
shows the source line and, for non-tolerant statements, the line number in the original file
(each tolerant statement is wrapped in try/except, which can push later lines down).
"""
import ast
import atexit
import importlib.util
import itertools
import os
import shutil
import tempfile
import textwrap

_counter = itertools.count()
_tmpdir = None


def _module_dir():
    global _tmpdir
    if _tmpdir is None:
        _tmpdir = tempfile.mkdtemp(prefix="source_extract_")
        atexit.register(shutil.rmtree, _tmpdir, True)
    return _tmpdir


def _segment(source_lines, node, tolerant):
    """Source text of `node`, dedented; wrapped in try/except Exception when `tolerant`."""
    start = node.lineno - 1
    if getattr(node, "decorator_list", None):
        start = min(d.lineno for d in node.decorator_list) - 1
    text = textwrap.dedent("".join(source_lines[start:node.end_lineno]))
    if tolerant:
        text = "try:\n" + textwrap.indent(text, "    ") + "except Exception:\n    pass\n"
        start -= 1  # the "try:" line takes the line above the statement
    return start, text


def load_statements(nodes, namespace, tolerant=(), name="extracted", *, source_path):
    """Import `nodes` (AST statements of `source_path`, in file order) as one module whose
    globals start as a copy of `namespace`. Statements listed in `tolerant` that raise are
    skipped. Returns the module's globals dict."""
    with open(source_path) as f:
        source_lines = f.readlines()
    tolerant_ids = {id(n) for n in tolerant}
    out = [f"# Extracted from {source_path} for offline tests.\n"]
    line = 1  # lines written so far
    for node in sorted(nodes, key=lambda n: n.lineno):
        start, text = _segment(source_lines, node, id(node) in tolerant_ids)
        if not text.endswith("\n"):
            text += "\n"
        if start > line:  # pad so the statement sits at its original line number
            out.append("\n" * (start - line))
            line = start
        out.append(text)
        line += text.count("\n")
    module_name = f"_{name}_{next(_counter)}"
    path = os.path.join(_module_dir(), module_name + ".py")
    with open(path, "w") as f:
        f.write("".join(out))
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    module.__dict__.update(namespace)
    spec.loader.exec_module(module)
    return module.__dict__

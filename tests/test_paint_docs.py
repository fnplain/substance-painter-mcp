import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


def test_every_mask_operator_is_documented_in_the_paint_tool():
    """The model only learns mask operators from the painter_surface_paint docstring:
    every operator the compiler accepts must be listed there."""
    from substance_painter_mcp import server
    from substance_painter_mcp.surface import compose, generators

    src = open(compose.__file__).read()
    ops = set(re.findall(r'op == "([a-z_]+)"', src))
    ops |= {o for grp in re.findall(r'op in \(([^)]*)\)', src) for o in re.findall(r'"([a-z_]+)"', grp)}
    ops |= set(generators.OPS)
    ops.discard("project")       # written as {"reference": ..} in documents
    ops.add("reference")
    fn = getattr(server.painter_surface_paint, "fn", server.painter_surface_paint)
    doc = fn.__doc__ or ""
    missing = sorted(o for o in ops if f'"{o}"' not in doc)
    assert not missing, f"painter_surface_paint does not document: {missing}"

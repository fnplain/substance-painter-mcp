"""Surface engine: paint as functions of 3D surface position, evaluated per texel.

Runs in the MCP server process (numpy), never inside Painter. Painter only
receives finished PNGs. See atlas.py (geometry per texel) and fields.py
(paint primitives and the layer document compiler).
"""

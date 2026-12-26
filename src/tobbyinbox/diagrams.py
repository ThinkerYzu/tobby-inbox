"""Recognize standalone SVG blocks without enabling raw Markdown HTML."""

import base64
import re
from html import escape
from xml.etree import ElementTree as ET

from markdown_it.rules_block import StateBlock

SVG_NS = "http://www.w3.org/2000/svg"
ELEMENTS = set("""
svg title desc g path rect circle ellipse line polyline polygon text tspan
defs marker linearGradient radialGradient stop clipPath
""".split())
ATTRIBUTES = set("""
viewBox width height preserveAspectRatio id transform x y x1 y1 x2 y2 dx dy
cx cy r rx ry fx fy d points fill fill-opacity fill-rule opacity stroke
stroke-width stroke-linecap stroke-linejoin stroke-dasharray stroke-dashoffset
stroke-opacity font-family font-size font-weight font-style text-anchor
dominant-baseline marker-start marker-mid marker-end markerWidth markerHeight
markerUnits orient refX refY gradientUnits gradientTransform offset stop-color
stop-opacity clip-path role aria-label
""".split())


def svg_block(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    def line(i):
        return state.src[state.bMarks[i] + state.tShift[i]:state.eMarks[i]]

    if state.is_code_block(start) or not re.match(r"<svg(?:\s|>|$)", line(start)):
        return False
    if silent:
        return True
    stop = start + 1
    first_blank = None
    while stop < end and "</svg>" not in line(stop - 1):
        if not line(stop).strip() and first_blank is None:
            first_blank = stop
        if line(stop).startswith(("<svg", "```", "~~~")):
            break
        stop += 1
    if first_blank and "</svg>" not in line(stop - 1):
        stop = first_blank
    token = state.push("svg_block", "", 0)
    token.content = state.getLines(start, stop, state.blkIndent, False)
    token.map = [start, stop]
    state.line = stop
    return True


def static_svg(source: str) -> str:
    if len(source) > 100_000 or "<!" in source or "<?" in source:
        raise ValueError
    root = ET.fromstring(source)
    for node in root.iter():
        node.tag = node.tag.removeprefix("{" + SVG_NS + "}")
        if node.tag not in ELEMENTS or not node.attrib.keys() <= ATTRIBUTES:
            raise ValueError
        for value in node.attrib.values():
            if re.fullmatch(r"url\(#[\w.-]+\)", value):
                continue
            if re.search(r"url\s*\(|[\\/]|:", value, re.I):
                raise ValueError
    if root.tag != "svg":
        raise ValueError
    root.set("xmlns", SVG_NS)
    label = (root.findtext("title") or root.get("aria-label")
             or root.findtext("desc", "").strip() or "Diagram")
    data = base64.b64encode(ET.tostring(root, encoding="utf-8")).decode()
    return f'<img class="library-diagram" alt="{escape(label)}" src="data:image/svg+xml;base64,{data}">'


def render_svg(tokens, index, options, env):
    source = tokens[index].content
    try:
        return static_svg(source) + "\n"
    except (ValueError, ET.ParseError, RecursionError):
        return f"<pre><code>{escape(source)}</code></pre>\n"

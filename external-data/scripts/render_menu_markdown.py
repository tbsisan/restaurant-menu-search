#!/usr/bin/env python3
"""Render a parsed marketplace/POS menu JSON as a readable Markdown menu."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def money(value: Any) -> str:
    try:
        return f"${float(value):.2f}"
    except (TypeError, ValueError):
        return ""


def option_lines(groups: list[dict[str, Any]], indent: str = "") -> list[str]:
    lines: list[str] = []
    for group in groups:
        name = group.get("group") or "Options"
        required = group.get("required")
        selection = group.get("selection")
        qualifier = "required" if required else "optional"
        minimum = group.get("min_select")
        maximum = group.get("max_select")
        if selection == "single_select":
            qualifier += ", choose one"
        elif selection == "multi_select":
            if isinstance(maximum, int) and maximum > 0:
                qualifier += f", choose up to {maximum}"
            elif isinstance(minimum, int) and minimum > 0:
                qualifier += f", choose at least {minimum}"
            else:
                qualifier += ", choose any"
        lines.append(f"{indent}- **{name}** ({qualifier})")
        for option in group.get("options") or []:
            label = str(option.get("name") or "")
            price = money(option.get("price"))
            suffix = f" — {price}" if price and price != "$0.00" else ""
            description = str(option.get("description") or "").strip()
            if description:
                suffix += f" — {description}"
            lines.append(f"{indent}  - {label}{suffix}")
            nested = option.get("nested_groups") or option.get("nestedExtrasList") or []
            if nested:
                lines.extend(option_lines(nested, indent + "    "))
    return lines


def render(doc: dict[str, Any], title: str) -> str:
    lines = [f"# {title}", ""]
    source = doc.get("source") or {}
    if source.get("url") or source.get("response_path"):
        lines.append(f"Source: {source.get('url') or source.get('response_path')}")
        lines.append("")
    for section in doc.get("menu_sections") or []:
        lines.extend([f"## {section.get('section') or 'Menu'}", ""])
        for item in section.get("items") or []:
            price = item.get("price") or money(item.get("price_min"))
            heading = str(item.get("title") or "Untitled item")
            lines.append(f"### {heading}{f' — {price}' if price else ''}")
            description = str(item.get("ingredients_or_description") or "").strip()
            if description:
                lines.extend([description, ""])
            options = item.get("options") or item.get("option_groups") or []
            if options:
                lines.extend(option_lines(options))
                lines.append("")
            else:
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--title", required=True)
    args = parser.parse_args()
    doc = json.loads(args.input.read_text(encoding="utf-8"))
    args.output.write_text(render(doc, args.title), encoding="utf-8")
    print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()

"""Read a complete pinned goal graph and render it without terminal controls."""

from .client import TaskClientError


_EDGE_TYPES = {"blocks", "parent_child"}


def _invalid_graph():
    return TaskClientError("invalid_response", "Task service returned an inconsistent goal graph")


def read_graph(client, goal_id):
    nodes, edges, cursors = {}, set(), set()
    cursor = None
    first = None
    capture_keys = ("snapshot_id", "node_count", "edge_count")
    while True:
        page = client.call_tool("mptask_graph", {
            "goal_id": goal_id, "limit": 500, **({"cursor": cursor} if cursor else {}),
        })
        if (page.get("goal_id") != goal_id
                or not isinstance(page.get("snapshot_id"), str) or not page["snapshot_id"]
                or type(page.get("node_count")) is not int or page["node_count"] < 1
                or type(page.get("edge_count")) is not int or page["edge_count"] < 0
                or not isinstance(page.get("nodes"), list) or not page["nodes"]
                or not isinstance(page.get("edges"), list) or "next_cursor" not in page):
            raise _invalid_graph()
        if first is None:
            if (type(page.get("fresh")) is not bool
                    or not all(page.get(key) is None or isinstance(page[key], str)
                               for key in ("last_verified_at", "reason"))):
                raise _invalid_graph()
            first = page
        elif any(page[key] != first[key] for key in capture_keys):
            raise _invalid_graph()

        page_ids = set()
        for node in page["nodes"]:
            if (not isinstance(node, dict)
                    or not all(isinstance(node.get(key), str) and node[key]
                               for key in ("id", "status", "title"))
                    or node["id"] in nodes):
                raise _invalid_graph()
            nodes[node["id"]] = node
            page_ids.add(node["id"])
        for edge in page["edges"]:
            if (not isinstance(edge, dict)
                    or not all(isinstance(edge.get(key), str) for key in ("edge_type", "source", "target"))
                    or edge["edge_type"] not in _EDGE_TYPES or edge["target"] not in page_ids):
                raise _invalid_graph()
            item = (edge["edge_type"], edge["source"], edge["target"])
            if item in edges:
                raise _invalid_graph()
            edges.add(item)

        cursor = page["next_cursor"]
        if cursor is None:
            if (len(nodes) != first["node_count"] or len(edges) != first["edge_count"]
                    or goal_id not in nodes or any(source not in nodes for _, source, _ in edges)):
                raise _invalid_graph()
            return first, nodes, edges
        if (not isinstance(cursor, str) or not cursor or cursor in cursors
                or len(nodes) >= first["node_count"] or len(edges) > first["edge_count"]):
            raise _invalid_graph()
        cursors.add(cursor)


def _plain(value):
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in value)


def _dot(value):
    escapes = {"\\": r"\\", '"': r'\"', "\n": r"\n", "\r": r"\\r", "\t": r"\\t"}
    return "".join(escapes.get(char, char if char.isprintable() else
                               (r"\\u" if ord(char) <= 0xffff else r"\\U")
                               + format(ord(char), "04x" if ord(char) <= 0xffff else "08x"))
                   for char in value)


def _mermaid(value):
    return "".join("<br/>" if char == "\n" else "#quot;" if char == '"' else
                   f"#{ord(char)};" if char in '&<>[]|#`\\%' or not char.isprintable() else char
                   for char in value)


def render_graph(first, nodes, edges, format_name, *, show_titles=False):
    goal_id = first["goal_id"]
    goal = nodes[goal_id]
    ordered = [nodes[tid] for tid in sorted(nodes, key=lambda tid: (tid != goal_id, tid))]
    freshness = "CURRENT" if first["fresh"] else "STALE"
    verified = first.get("last_verified_at") or "unknown"
    reason = "" if first["fresh"] else f" ({first.get('reason') or 'unverified'})"
    capture = _plain(f"{freshness}{reason} | verified: {verified}")
    if format_name == "text":
        lines = [f"Goal: {_plain(goal['title'])} ({_plain(goal_id)})",
                 f"{capture} | {len(nodes)} tasks, {len(edges)} edges", "", "Tasks:"]
        lines.extend(f"  {_plain(node['status'].upper())}  {_plain(node['title'])}"
                     f"  [{_plain(node['id'])}]" for node in ordered)
        if edges:
            labels = {tid: f"{_plain(node['title'])} [{_plain(tid)}]" if show_titles else _plain(tid)
                      for tid, node in nodes.items()}
            lines.extend(("", "Edges:"))
            lines.extend(f"  {labels[source]} --{edge_type}--> {labels[target]}"
                         for edge_type, source, target in sorted(edges))
        return "\n".join(lines)

    dot = format_name == "dot"
    symbols = {node["id"]: f"n{i}" for i, node in enumerate(ordered)}
    escape = _dot if dot else _mermaid
    lines = ["digraph goal {", f"  // {capture}"] if dot else ["flowchart TD", f"  %% {capture}"]
    for node in ordered:
        symbol = symbols[node["id"]]
        label = escape(f"{node['title']}\n{node['status']} | {node['id']}")
        lines.append(f'  {symbol} [label="{label}"];' if dot else f'  {symbol}["{label}"]')
    for edge_type, source, target in sorted(edges):
        a, b = symbols[source], symbols[target]
        lines.append(f'  {a} -> {b} [label="{edge_type}"];' if dot else f"  {a} -->|{edge_type}| {b}")
    if dot:
        lines.append("}")
    return "\n".join(lines)

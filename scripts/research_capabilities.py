"""Check the operator research inventory from source without starting Forven or opening a profile."""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
MAP = ROOT / "docs/agent-research/operator-capabilities.json"
HTTP = {"get", "post", "put", "patch", "delete", "head", "options", "websocket"}


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))


def _values(tree: ast.Module) -> dict[str, ast.expr]:
    result = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            result[node.target.id] = node.value
        if isinstance(node, ast.Assign):
            for name in node.targets:
                if isinstance(name, ast.Name):
                    result[name.id] = node.value
    return result


def _dependencies(node: ast.AST) -> list[str]:
    return sorted(ast.unparse(call.args[0]) for call in ast.walk(node)
                  if isinstance(call, ast.Call) and ast.unparse(call.func) == "Depends" and call.args)


def endpoints(root: Path) -> dict[str, list[str]]:
    """Include optional mounts and internal routers. Check static method, path, handler and dependencies."""
    api = _tree(root / "forven/api.py")
    imports = {
        name.asname or name.name: (node.module.split(".")[-1], name.name)
        for node in api.body if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("forven.routers.")
        for name in node.names
    }
    mounted = {("api", "app")}
    conditions = {
        id(call): ast.unparse(branch.test)
        for branch in api.body if isinstance(branch, ast.If)
        for call in ast.walk(branch) if isinstance(call, ast.Call)
    }
    gates = {}
    for node in ast.walk(api):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "app.include_router":
            if node.keywords or not isinstance(node.args[0], ast.Name) or node.args[0].id not in imports:
                raise ValueError("Review the new router mount before adding it to the inventory.")
            identity = imports[node.args[0].id]
            mounted.add(identity)
            if id(node) in conditions:
                gates[identity] = f" if {conditions[id(node)]}"
    result = defaultdict(list)
    files = [root / "forven/api.py", *sorted((root / "forven/routers").glob("*.py"))]
    for path in files:
        tree = _tree(path)
        routers = {"app": ("", [])} if path.stem == "api" else {}
        for name, call in _values(tree).items():
            if isinstance(call, ast.Call) and ast.unparse(call.func) == "APIRouter":
                opts = {k.arg: k.value for k in call.keywords}
                routers[name] = (ast.literal_eval(opts["prefix"]) if "prefix" in opts else "", _dependencies(call))
        for router in routers:
            if (path.stem, router) not in mounted:
                raise ValueError(f"Unregistered router {path.stem}.{router}")
            mounted.remove((path.stem, router))
        for item in ast.walk(tree):
            if isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute) and item.func.attr in {
                "add_api_route", "include_router", "api_route", "add_api_websocket_route", "add_route"
            } and ast.unparse(item.func) != "app.include_router":
                raise ValueError(f"Review dynamic route registration in {path.name}")
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in item.decorator_list:
                if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute) or dec.func.attr not in HTTP:
                    continue
                router = ast.unparse(dec.func.value)
                prefix, deps = routers[router]
                endpoint = prefix + ast.literal_eval(dec.args[0])
                dependency = ",".join(deps + _dependencies(dec) + _dependencies(item.args)) or "see-handler"
                gate = gates.get((path.stem, router), "")
                result[path.stem].append(f"{dec.func.attr.upper()} {endpoint} {router}.{item.name} [{dependency}]{gate}")
    if mounted:
        raise ValueError(f"Missing router definitions {sorted(mounted)}")
    return dict(result)


def tools(root: Path) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Mirror built-in decorator defaults only. Personal overrides and individual MCP servers are out of scope."""
    folder = root / "forven/agents"
    registry = _values(_tree(folder / "tool_registry.py"))
    patterns = ast.literal_eval(registry["_DEFAULT_CATEGORY_PATTERNS"])
    inventory = {}
    for path in sorted(folder.glob("tools_*.py")):
        for call in ast.walk(_tree(path)):
            if not isinstance(call, ast.Call) or ast.unparse(call.func) != "register_tool":
                continue
            kwargs = {k.arg: k.value for k in call.keywords}
            name = ast.literal_eval(call.args[0] if call.args else kwargs["name"])
            if name in inventory:
                raise ValueError(f"Duplicate built-in tool {name}")
            grants = ast.literal_eval(kwargs["permissions"]) if "permissions" in kwargs else None
            category = ast.literal_eval(kwargs["category"]) if "category" in kwargs else "general"
            if category == "general":
                category = next((c for prefix, c in patterns if name.startswith(prefix)), category)
            permission = ",".join(sorted(map(str, grants or {"*"})))
            inventory[name] = f"{path.stem} {category} [{permission}]"
    definitions = _values(_tree(folder / "tool_definitions.py"))
    roster = _values(_tree(root / "forven/roster.py"))
    groups = {
        "contexts": [f"{k} {ast.unparse(registry[k])}" for k in (
            "CONFIGURABLE_CONTEXTS", "VALID_CONTEXTS", "_CONTEXT_DEFAULT_DENY", "_TOOL_ALIASES",
        )],
        "roles": [f"{k} {ast.unparse(roster[k])}" for k in (
            "BRAIN_AGENT_IDS", "LIVE_AGENTS", "SCOPED_AGENTS", "SKEPTIC_ID", "SKEPTIC_IDENTITIES",
            "REVIEW_TASK_TYPE", "CANONICAL_AGENT_ROLES", "STRATEGY_OWNER_IDS", "VALID_APPROVAL_OWNERS",
        )],
        "chat": [f"{k} {ast.unparse(v)}" for k, v in definitions.items() if k.startswith("CHAT_")],
    }
    return inventory, groups


def stdio_tools(root: Path) -> set[str]:
    """Separate external harness. Some names overlap the in-app tools but have different callers."""
    tree = _tree(root / "forven/mcp_server/server.py")
    return {
        ast.literal_eval(next(k.value for k in call.keywords if k.arg == "name"))
        for call in ast.walk(tree) if isinstance(call, ast.Call) and ast.unparse(call.func) == "server.tool"
    }


def _stamp(lines: list[str]) -> str:
    checksum = hashlib.sha256("\n".join(sorted(lines)).encode("utf-8")).hexdigest()
    return f"{len(lines)} {checksum[:24]}"


def inventory(root: Path, workflows: dict[str, dict[str, list[str]]]) -> tuple[dict, dict, list[str]]:
    routes = endpoints(root)
    registry, grants = tools(root)
    exports = re.compile(r"^export\s+(?:async\s+)?(?:function|const)\s+(\w+)", re.M)
    client_exports = {
        f"{module.stem}.{name}" for module in (root / "frontend/src/lib/api").glob("*.ts")
        for name in exports.findall(module.read_text(encoding="utf-8"))
    }
    route_dir = root / "frontend/src/routes"
    pages = {"/" + "/".join(p.parent.relative_to(route_dir).parts)
             for p in route_dir.rglob("+page.svelte")}
    errors = []
    for key, actual in (("screens", pages), ("routers", set(routes)), ("tools", set(registry)),
                        ("stdio", stdio_tools(root))):
        assigned = {name for row in workflows.values() for name in row.get(key, [])}
        errors.extend(f"Unmapped {key} entry {value}" for value in sorted(actual - assigned))
        errors.extend(f"Missing {key} entry {value}" for value in sorted(assigned - actual))
    details = {}
    stamps = {f"api/{name}": _stamp(items) for name, items in routes.items()}
    for key, values in grants.items():
        stamps[f"policy/{key}"] = _stamp(values)
    for name, row in workflows.items():
        if not all(row[k] for k in ("screens", "routers", "services", "clients", "examples")):
            errors.append(f"Missing workflow mapping for {name}")
        for client in row["clients"]:
            if client not in client_exports:
                errors.append(f"Missing API client {client} for {name}")
        for service in row["services"]:
            if not (root / "forven" / (service + ".py")).is_file():
                errors.append(f"Missing service {service} for {name}")
        actions = [f"{module} {entry}" for module in row["routers"] for entry in routes.get(module, [])]
        for example in row["examples"]:
            if not any(item.split(" ", 1)[1].startswith(example + " ") for item in actions):
                errors.append(f"Missing action {example} for {name}")
        items = [f"{tool} {registry[tool]}" for tool in row["tools"] if tool in registry]
        stamps[f"tools/{name}"] = _stamp(items)
        details[name] = [
            "Operator pages", *row["screens"], "Typed client exports", *row["clients"],
            "Service modules", *row["services"],
            "Representative actions", *row["examples"], "Built-in tools", *(sorted(items) or ["None"]),
            "External MCP stdio tools", *(row.get("stdio") or ["None"]),
            "All declared actions in the referenced routers, including shared workflows", *sorted(actions),
        ]
    return stamps, details, errors


def check(reviewed: dict[str, str], current: dict[str, str]) -> list[str]:
    return [f"Review {key} (recorded {reviewed.get(key)}, observed {current.get(key)})"
            for key in sorted(set(current) | set(reviewed)) if reviewed.get(key) != current.get(key)]


def main() -> int:
    manifest = json.loads(MAP.read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--show", choices=sorted(manifest["workflows"]), help="List a workflow's contracts")
    output.add_argument("--signatures", action="store_true", help="Print current signatures for manual review")
    args = parser.parse_args()
    stamps, details, errors = inventory(ROOT, manifest["workflows"])
    errors.extend(check(manifest["reviewed"], stamps))
    if args.show:
        print("\n".join(details[args.show]))
    elif args.signatures:
        print(json.dumps(stamps, indent=2, sort_keys=True))
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    if not args.signatures:
        print(f"Checked {len(details)} workflows against operator pages, mounted actions and built-in grants.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

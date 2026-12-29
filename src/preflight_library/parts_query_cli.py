"""parts-query command line entry point."""

import argparse
import json
from schemas.errors import SimulatorError
from .parts_pipeline import build_verified_parts_library
from .parts_query import query_parts, get_part_bundle, catalog_stats


def main(argv=None):
    parser = argparse.ArgumentParser(prog="parts-query")
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    for p in (parser, common):
        p.add_argument("--json", action="store_true")
        p.add_argument("--catalog", "--catalog-path", default=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="action", required=True)
    build = commands.add_parser("build", parents=[common])
    build.add_argument("directory", nargs="?")
    build.add_argument("--pcb-data-dir")
    build.add_argument("--out-dir")
    get = commands.add_parser("get", parents=[common])
    get.add_argument("part_id", nargs="?")
    get.add_argument("--mpn")
    for cmd in ("list", "search", "stats"):
        sub = commands.add_parser(cmd, parents=[common])
        if cmd == "search":
            sub.add_argument("search", nargs="?")
        for name in ("mpn", "category", "verdict", "provenance"):
            sub.add_argument("--" + name)
        for name in ("spice", "ibis", "touchstone", "datasheet"):
            sub.add_argument("--has-" + name, action="store_true", default=None)
    args = vars(parser.parse_args(argv))
    action = args.pop("action")
    as_json = args.pop("json", False)
    catalog = args.pop("catalog", None)
    try:
        if action == "build":
            manifest = build_verified_parts_library(
                args["pcb_data_dir"] or args["directory"] or "pcb-data", out_dir=args["out_dir"] or catalog
            )
            result = manifest.model_dump()
            if not as_json:
                result.pop("entries")
        elif action == "get":
            key = args["part_id"] or args["mpn"]
            if not key:
                parser.error("get requires a part ID or --mpn")
            result = get_part_bundle(catalog or "pcb-data/parts_library", key).model_dump()
        elif action == "stats":
            result = catalog_stats(catalog or "pcb-data/parts_library", **args)
        else:
            result = [e.model_dump() for e in query_parts(catalog or "pcb-data/parts_library", **args)]
    except (KeyError, ValueError, OSError, SimulatorError) as exc:
        parser.error(str(exc))
    if isinstance(result, list) and not as_json:
        print("PART ID\tMPN\tCATEGORY\tVERDICT")
        for e in result:
            print(e["part_id"], e["mpn"], e["category"], e["overall_verdict"], sep="\t")
    else:
        print(json.dumps(result, indent=None if as_json else 2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

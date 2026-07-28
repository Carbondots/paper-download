import argparse
import json
import pathlib


ROUTES = (
    pathlib.Path(__file__).resolve().parent.parent
    / "references"
    / "publisher-pdf-routes-20260724.json"
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("publisher", nargs="?")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    data = json.loads(ROUTES.read_text(encoding="utf-8"))
    publishers = data["publishers"]
    if args.list:
        print(json.dumps(sorted(publishers), ensure_ascii=False))
        return 0
    if not args.publisher:
        parser.error("publisher is required unless --list is used")
    key = args.publisher.casefold()
    if key not in publishers:
        parser.error("unknown publisher: " + args.publisher)
    print(json.dumps(publishers[key], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

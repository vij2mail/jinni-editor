"""``python -m shree_jobs <name>``: placeholder until M2 wires the real jobs."""

import sys


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: python -m shree_jobs <intake|analyze|assets|render|qc> [args]")
        return 2
    print(f"job '{argv[0]}' is not implemented yet (milestone M2)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

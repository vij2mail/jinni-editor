"""``python -m shree_jobs <name>``: the entry point of every Cloud Run Job in the shree-media image.

``smoke`` is the image's offline self-check (shree_jobs.smoke); run it on Cloud Run with
``gcloud run jobs execute analyze-job --args=smoke``. The real jobs arrive in M2-03..M2-06.
"""

import sys

JOBS = ("intake", "analyze", "assets", "render", "qc")


def main(argv: list[str]) -> int:
    if not argv:
        print(f"usage: python -m shree_jobs <{'|'.join(JOBS)}|smoke> [args]")
        return 2
    if argv[0] == "smoke":
        from shree_jobs.smoke import main as smoke

        return smoke()
    print(f"job '{argv[0]}' is not implemented yet (milestone M2)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

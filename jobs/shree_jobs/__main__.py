"""``python -m shree_jobs <name>``: the entry point of every Cloud Run Job in the shree-media image.

``smoke`` is the image's offline self-check (shree_jobs.smoke); run it on Cloud Run with
``gcloud run jobs execute analyze-job --args=smoke``.

A real job reads its JobArgs from ``--args-json '<json>'`` or the SHREE_JOB_ARGS variable (the
orchestrator sets it per execution) and runs through shree_jobs.runtime.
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
    if argv[0] == "intake":
        from shree_jobs import intake
        from shree_jobs.runtime import run

        return run(argv[1:], intake.work)
    if argv[0] == "analyze":
        from shree_jobs import analyze
        from shree_jobs.runtime import run

        return run(argv[1:], analyze.work)
    if argv[0] == "assets":
        from shree_jobs import assets
        from shree_jobs.runtime import run

        return run(argv[1:], assets.work)
    if argv[0] == "render":
        from shree_jobs import render
        from shree_jobs.runtime import run

        return run(argv[1:], render.work)
    if argv[0] == "qc":
        from shree_jobs import qc
        from shree_jobs.runtime import run

        return run(argv[1:], qc.work)
    print(f"job '{argv[0]}' is not implemented yet (milestone M2)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

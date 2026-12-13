"""Command line probe for :mod:`ovb_rc003.app_voice_targets`.

Run it from ``apps/windows/rc003`` with the project's virtualenv:

    python scripts/app_voice_probe.py list
    python scripts/app_voice_probe.py status dsh
    python scripts/app_voice_probe.py cycle dsh --seconds 1.5
    python scripts/app_voice_probe.py session dsh --query "价格"

``cycle`` is the real-device check: it presses the target's own voice entry,
waits, then releases, printing why anything failed instead of raising.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ovb_rc003 import app_voice_targets as targets  # noqa: E402


def _session(args: argparse.Namespace) -> targets.AppVoiceSession:
    overrides = {}
    if args.override:
        overrides = json.loads(Path(args.override).read_text(encoding="utf-8"))
    return targets.AppVoiceSession(overrides)


def _print_result(ok: bool, session: targets.AppVoiceSession) -> int:
    payload = {
        "ok": ok,
        "launched": session.last_launched,
        "target": session.active_target.target_id if session.active_target else None,
        "error": None,
    }
    if session.last_error is not None:
        payload["error"] = {
            "type": type(session.last_error).__name__,
            "message": str(session.last_error),
        }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--override", help="JSON file with per-target overrides")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="list known targets")

    status = sub.add_parser("status", help="is the target running, and on which window")
    status.add_argument("target")

    press = sub.add_parser("press", help="start the target's voice entry")
    press.add_argument("target")

    sub.add_parser("release", help="release whatever the last press started")

    cycle = sub.add_parser("cycle", help="press, hold, release")
    cycle.add_argument("target")
    cycle.add_argument("--seconds", type=float, default=1.5)

    session = sub.add_parser("session", help="open the target's conversation search")
    session.add_argument("target")
    session.add_argument("--query", default="")
    session.add_argument("--submit", action="store_true")

    step = sub.add_parser("step", help="flip to the previous/next conversation")
    step.add_argument("target")
    step.add_argument("direction", choices=("prev", "next"))

    args = parser.parse_args(argv)
    session_state = _session(args)

    if args.command == "list":
        for target in targets.TARGETS:
            print(
                f"{target.target_id:<14} {target.display_name:<16} "
                f"trigger={target.trigger:<6} hotkey={target.hotkey or '-':<12} "
                f"controls={','.join(target.control_names) or '-'}"
            )
        return 0

    if args.command == "status":
        print(json.dumps(session_state.status(args.target), ensure_ascii=False, indent=2))
        return 0

    if args.command == "press":
        return _print_result(session_state.press(args.target), session_state)

    if args.command == "release":
        return _print_result(session_state.release(), session_state)

    if args.command == "cycle":
        ok = session_state.press(args.target)
        if ok:
            time.sleep(max(0.2, args.seconds))
        released = session_state.release()
        return _print_result(ok and released, session_state)

    if args.command == "session":
        target = session_state.target(args.target)
        ok = session_state.open_session_search(target, args.query, submit=args.submit)
        return _print_result(ok, session_state)

    if args.command == "step":
        return _print_result(
            session_state.step_session(args.target, args.direction), session_state
        )

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

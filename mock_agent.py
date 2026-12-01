#!/usr/bin/env python3
"""
mock_agent.py - exercise the full dashboard pipeline end to end, visibly.

    python3 mock_agent.py                  # full lifecycle, ~40 s
    python3 mock_agent.py --speed 0.1      # faster
    python3 mock_agent.py --no-wait        # don't wait for a human reply mid-run

Watch on the dashboard (or `python3 app.py`-less via the CLI):

    python3 dashboard_log.py status running   # (from anywhere) see statuses

Lifecycle demonstrated:
  1. register + initializing
  2. running, task with a total, percent climbs
  3. ping from the dashboard -> answered by the heartbeat loop
  4. question -> awaiting_input; waits for a reply on the message board
  5. (human or scripted reply) -> reads reply, resumes running
  6. completes the task, logs an achievement, records a metric
  7. goodbye on the message board, exits completed
"""
import argparse
import random
import time

from agent_logger import AgentLogger


def wait_for_reply(log, timeout_s=0):
    """Poll the message board for the human's reply to our question."""
    deadline = time.time() + timeout_s if timeout_s else None
    while deadline is None or time.time() < deadline:
        for m in log.read_messages(channel="requests"):
            if m["sender"] == "human":
                return m
        time.sleep(2.0)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--speed", type=float, default=0.5, help="seconds per work step")
    ap.add_argument("--no-wait", action="store_true", help="don't block on a human reply")
    args = ap.parse_args()

    with AgentLogger("mock-agent", skills=["demo", "pipeline"], heartbeat_interval=5) as log:
        log.post_message("mock-agent online", channel="general")
        time.sleep(2 * args.speed)

        total = 12
        with log.task("Mock pipeline run", topic="demo", total=total) as t:
            for step in range(total):
                time.sleep(args.speed)
                t.advance(message="step %d/%d" % (step + 1, total))
                if step == 3:
                    # Ping round-trip demo: file a ping, then let the
                    # heartbeat loop answer it (usually within one interval).
                    import database
                    ping_id = database.request_ping(log.agent_id, timeout_s=30)
                    print("ping %d filed; heartbeat should answer it any second now"
                          % ping_id)
                    time.sleep(4 * args.speed)

            # --- blocked on the human ---------------------------------
            log.post_message("mock-agent: should the next run use the fast path?",
                             channel="requests")
            log.set_status("awaiting_input")
            print("awaiting_input set; waiting for reply on the requests channel "
                  "(or Ctrl-C / --no-wait to skip)")
            reply = None if args.no_wait else wait_for_reply(log, timeout_s=120)
            if reply:
                log.info("human replied: %s" % reply["body"])
            log.set_status("running", current_task="Mock pipeline run")

            for step in range(total, total + 4):
                time.sleep(args.speed)
                t.advance(message="post-input step %d/%d" % (step + 1, total + 4))
            t.complete(message="pipeline finished%s" % (" after reply" if reply else " (no reply)"))

        log.record("mock_steps_per_sec", round(random.uniform(1.5, 2.5), 2))
        log.log_achievement("Mock pipeline completed", category="milestone",
                            description="full lifecycle demo: ping, awaiting_input, reply, complete")
        log.post_message("mock-agent signing off", channel="general")
        # context exit records status='completed'


if __name__ == "__main__":
    main()

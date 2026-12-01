#!/usr/bin/env python3
"""
demo_agents.py - spawn a few fake agents so you can see the dashboard move.

    python3 demo_agents.py            # 3 agents, ~2 minutes
    python3 demo_agents.py -n 5 -s 0.2
"""
import argparse
import random
import threading
import time

from agent_logger import AgentLogger

TOPICS = {
    "FUN3D": ["Mesh adaptation", "Mach sweep", "Convergence check"],
    "parsing": ["Parse input decks", "Index output logs"],
    "docs": ["Summarize papers", "Draft README"],
}


def fake_agent(i, speed, failure_rate):
    with AgentLogger("demo-agent-%d" % i, skills=random.sample(list(TOPICS), 2), heartbeat_interval=5) as log:
        log.post_message("demo-agent-%d online" % i)
        for _ in range(random.randint(2, 4)):
            topic = random.choice(list(TOPICS))
            total = random.randint(20, 60)
            t0 = time.time()
            try:
                with log.task(random.choice(TOPICS[topic]), topic=topic, total=total) as t:
                    for step in range(total):
                        time.sleep(speed * random.uniform(0.5, 1.5))
                        if random.random() < failure_rate / total:
                            raise RuntimeError("simulated failure at step %d" % step)
                        t.advance(message="step %d/%d" % (step + 1, total) if step % 10 == 0 else None)
                rate = total / (time.time() - t0)
                log.record("%s_units_per_sec" % topic, round(rate, 2))
                if total > 50:
                    log.log_achievement("Crushed a %d-step %s task" % (total, topic), category="complex_task")
            except RuntimeError as e:
                log.error(str(e))
        for m in log.read_messages():
            log.info("got message from %s: %s" % (m["sender"], m["body"]))
        log.log_achievement("demo-agent-%d finished its shift" % i, category="milestone")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=3, help="number of agents")
    ap.add_argument("-s", "--speed", type=float, default=0.5, help="seconds per step")
    ap.add_argument("--failure-rate", type=float, default=0.3)
    a = ap.parse_args()
    threads = [threading.Thread(target=fake_agent, args=(i, a.speed, a.failure_rate)) for i in range(a.n)]
    for th in threads:
        th.start()
        time.sleep(0.5)
    for th in threads:
        th.join()
    print("demo done")

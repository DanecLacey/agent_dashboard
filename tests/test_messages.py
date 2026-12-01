"""Message board round-trip: agent post -> human reply -> agent read."""
import time

from agent_logger import AgentLogger
import database


def test_agent_post_then_human_reply_then_read():
    with AgentLogger("talker", heartbeat_interval=0) as log:
        log.post_message("anyone awake?", channel="general")
        # Human replies via the dashboard / CLI / API -> direct insert.
        database.execute_write(
            "INSERT INTO messages (ts, sender, agent_id, channel, body) VALUES (?,?,?,?,?)",
            (time.time(), "human", None, "general", "yes, proceed"))
        replies = log.read_messages(channel="general")
        assert [m["body"] for m in replies] == ["yes, proceed"]
        assert [m["sender"] for m in replies] == ["human"]


def test_read_filters_own_messages_and_tracks_highwater():
    with AgentLogger("echo", heartbeat_interval=0) as log:
        log.post_message("self message")
        database.execute_write(
            "INSERT INTO messages (ts, sender, agent_id, channel, body) VALUES (?,?,?,?,?)",
            (time.time(), "human", None, "general", "for you"))
        first = log.read_messages()
        assert [m["body"] for m in first] == ["for you"]
        # Nothing new since the last read -> empty on the next poll.
        assert log.read_messages() == []


def test_requests_channel_carries_the_awaiting_input_question():
    with AgentLogger("asker", heartbeat_interval=0) as log:
        log.set_status("awaiting_input")
        log.post_message("which branch?", channel="requests")
        conn = database.connect()
        try:
            row = conn.execute("SELECT sender, body FROM messages WHERE channel='requests'").fetchone()
            assert (row["sender"], row["body"]) == ("asker", "which branch?")
            status = conn.execute("SELECT status FROM agents WHERE agent_id=?",
                                  (log.agent_id,)).fetchone()["status"]
            assert status == "awaiting_input"
        finally:
            conn.close()

import streamlit as st
import json
import time

st.title("🤖 My Agent Dashboard")

# Read what the agents are doing
with open("status.json", "r") as f:
        status_data = json.load(f)

        # Display it
        for agent, status in status_data.items():
                st.metric(label=agent, value=status["current_task"])

                # Add an interactive button to do something
                if st.button("Wake up Agent 2"):
                        st.success("Sent wake command to Agent 2!")
                            # add python code here to trigger your agent

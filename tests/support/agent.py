"""Build and drive the agent loop with a scripted provider and observable events."""

import time
from pathlib import Path

from virgo import ai
from virgo.agent import Agent, AgentConfig, AgentTool
from virgo.ai.providers import faux


def make_agent(tools, *responses, **cfg) -> tuple[Agent, list]:
    faux.script("loop", *responses)
    model = ai.resolve_model("faux/loop")
    events = []

    def call(msgs, sig):
        return ai.stream(
            model, ai.Context("sys", msgs, [t.spec() for t in tools]), ai.StreamOptions(signal=sig)
        )

    agent = Agent(AgentConfig(tools=tools, call_model=call, cwd=Path.cwd(), **cfg))
    agent.subscribe(events.append)
    return agent, events


def run_agent(tools, *responses, **cfg):
    agent, events = make_agent(tools, *responses, **cfg)
    agent.prompt("go")
    return agent, events


def echo_tool(name="echo", delay=0.0, sequential=False, log=None):
    def run(args, ctx):
        if log is not None:
            log.append(("start", name))
        time.sleep(delay)
        if log is not None:
            log.append(("end", name))
        return f"{name}:{args.get('x', '')}"

    return AgentTool(
        name, "echo", {"type": "object", "properties": {"x": {"type": "string"}}}, run, sequential=sequential
    )

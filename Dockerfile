FROM python:3.12-slim

# Node is only needed for the two backend CLIs; libmagic for neonize.
RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs npm libmagic1 ca-certificates git tzdata \
    && npm install -g @anthropic-ai/claude-code @openai/codex \
    && npm cache clean --force \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

# Everything stateful lives under /state: tinyagent data, WhatsApp link,
# and the CLIs' own logins. Mount one directory and you can move the agent.
RUN useradd --create-home --uid 1000 agent && mkdir /state && chown agent /state
USER agent
ENV HOME=/state \
    TINYAGENT_HOME=/state/tinyagent \
    CLAUDE_CONFIG_DIR=/state/.claude \
    CODEX_HOME=/state/.codex
VOLUME /state
WORKDIR /state

ENTRYPOINT ["tinyagent"]
CMD ["run"]

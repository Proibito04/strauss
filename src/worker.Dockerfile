FROM oven/bun:1.3.14 AS bun
FROM node:24-trixie-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git python3 socat build-essential \
    && rm -rf /var/lib/apt/lists/*
COPY --from=bun /usr/local/bin/bun /usr/local/bin/bun
RUN ln -s bun /usr/local/bin/bunx && install -d -m 0755 /opt/strauss
COPY --chmod=0444 worktree_mcp.py /opt/strauss/worktree_mcp.py
WORKDIR /work
USER node
ENTRYPOINT ["python3", "-I", "/opt/strauss/worktree_mcp.py"]

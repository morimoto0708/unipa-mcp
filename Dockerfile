FROM python:3.14-slim-trixie AS build
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# The dependencies come first, so that a change of the program does not install them again.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.14-slim-trixie
COPY --from=build /app/.venv /app/.venv
RUN install -d -m 0700 -o 10001 -g 10001 /data /config
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# No USER: the program itself leaves root for user 10001, after it has taken over new directories.
EXPOSE 8000
ENTRYPOINT ["python", "-m", "notices_mcp"]
# Inside the container every address is fine; docker-compose.yml decides who can connect.
CMD ["serve", "--host", "0.0.0.0"]

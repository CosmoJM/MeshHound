FROM python:3.12-slim
RUN pip install --no-cache-dir meshcore fastapi "uvicorn[standard]" jinja2 apprise aiosqlite argon2-cffi pyyaml \
    python-multipart httpx pytest pytest-asyncio dnspython itsdangerous
WORKDIR /src

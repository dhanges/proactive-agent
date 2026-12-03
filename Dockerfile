FROM python:3.11-slim

WORKDIR /app

# git: the branch conflict check reads branches with git diff / cat-file
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc git \
    && rm -rf /var/lib/apt/lists/*

# dependencies first so this layer stays cached when only source changes
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Runs as a non-root user by default (CI tests and the smoke test).
# docker-compose.yml overrides this with `user: root` for local use, because
# the validator needs the Docker socket and fsutil.match_owner needs chown.
RUN useradd --create-home --uid 10001 app && chown -R app:app /app
USER app

EXPOSE 8000
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000"]

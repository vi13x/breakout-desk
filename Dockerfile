FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps . && useradd --uid 10001 --create-home bot
COPY config ./config
RUN mkdir -p /app/data /app/logs && chown -R bot:bot /app/data /app/logs
USER bot
STOPSIGNAL SIGTERM
CMD ["walt-breakout", "--config", "config/paper.toml", "run"]

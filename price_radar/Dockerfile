ARG BUILD_FROM=ghcr.io/home-assistant/base:3.22
FROM ${BUILD_FROM}

ENV PYTHONUNBUFFERED=1

RUN apk add --no-cache python3 py3-aiohttp py3-asyncpg 'py3-cryptography>=42' py3-pillow font-dejavu tzdata

COPY app /app
COPY integration /integration
COPY run.sh /run.sh
RUN chmod +x /run.sh
CMD ["/run.sh"]

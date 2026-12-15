FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm git curl ca-certificates && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
    && cd /opt/bgutil/server \
    && npm ci \
    && npx tsc

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .

ENV PORT=7860
EXPOSE 7860

CMD sh -c "node /opt/bgutil/server/build/main.js --port 4416 & exec python server.py"

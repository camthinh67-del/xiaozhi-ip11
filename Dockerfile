FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends libopus0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY opus_codec.py server.py ./
RUN mkdir -p static
COPY index.html manifest.json icon.svg ./static/

ENV PORT=8770
EXPOSE 8770

CMD ["python", "server.py"]

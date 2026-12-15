FROM docker.io/library/python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY proxy.py /app/proxy.py
ENV DATA_DIR=/data PYTHONUNBUFFERED=1
CMD ["python3", "/app/proxy.py"]

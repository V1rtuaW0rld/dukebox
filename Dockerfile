FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    MUSIC_FOLDER=/music \
    DB_PATH=/data/jukebox.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY db_config.py server.py fastReIndex.py indexMusicinDB.py tag.py infopipeline.py ./
COPY static ./static

RUN mkdir -p /data /music

EXPOSE 8000

VOLUME ["/music", "/data"]

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]

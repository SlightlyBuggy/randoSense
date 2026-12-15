# Pipeline jobs image (garmin_sync now; ingest and the map later). Build from the repo root (see
# pipeline/Makefile); the root .dockerignore keeps ride data and credentials out of the build.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
# osmium (network building) links against expat.
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 && rm -rf /var/lib/apt/lists/*
COPY pipeline/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY pipeline/*.py pipeline/
COPY pipeline/db pipeline/db

USER 65534:65534
ENTRYPOINT ["python", "-m"]
CMD ["pipeline.garmin_sync", "--help"]

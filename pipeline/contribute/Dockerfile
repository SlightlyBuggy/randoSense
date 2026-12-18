# Contributor page image. Build from the repo root (see pipeline/contribute/Makefile):
#   docker build -f pipeline/contribute/Dockerfile --platform linux/amd64 .
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pipeline/contribute/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY pipeline/__init__.py pipeline/__init__.py
COPY pipeline/db/__init__.py pipeline/db/__init__.py
COPY pipeline/access.py pipeline/contrib.py pipeline/r2.py pipeline/setup_store.py pipeline/
COPY pipeline/contribute pipeline/contribute
RUN rm -f pipeline/contribute/Dockerfile pipeline/contribute/Makefile

USER 65534:65534
EXPOSE 8080
CMD ["python", "-m", "pipeline.contribute", "--port", "8080"]

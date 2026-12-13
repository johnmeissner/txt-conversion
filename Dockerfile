FROM python:3.12-slim-bookworm

# libmagic: file-type detection. pango/harfbuzz/fonts: WeasyPrint HTML -> PDF.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      libmagic1 libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
      fonts-dejavu-core fonts-liberation \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/importer.py .

RUN useradd --uid 1000 --create-home importer \
 && mkdir -p /data /source && chown importer /data
USER importer

ENV PYTHONUNBUFFERED=1 \
    SOURCE_DIR=/source \
    STATE_DIR=/data

VOLUME ["/data"]
ENTRYPOINT ["python", "/app/importer.py"]

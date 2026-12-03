# KnitWell feed loader (retail vertical, profile: retail-dataobs). Upserts the
# retail-warehouse feeds once a minute and reports each run to Datadog Data
# Observability as OpenLineage jobs. The warehouse itself is stock postgres:16.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY feed_loader.py /app/
ENV PYTHONUNBUFFERED=1
CMD ["python", "feed_loader.py"]

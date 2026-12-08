# KnitWell store POS (retail vertical): the RUM-instrumented cloud POS pilot and
# the legacy Xstore lanes. The cashier driver (cashier.py) runs in the
# traffic_generator image, mounted in like shopper.py.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY stores.py pos.py xstore_lanes.py /app/
COPY static /app/static
EXPOSE 8080
CMD ["ddtrace-run", "uvicorn", "pos:app", "--host", "0.0.0.0", "--port", "8080"]

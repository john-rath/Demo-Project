# KnitWell multi-brand storefront (retail vertical). Serves a RUM-instrumented
# single-page shop; the Playwright shopper runs in the traffic_generator image.
# The same image runs the flag controller (flag_controller.py).

# Stage 1: bundle the Datadog Feature Flags browser SDK (OpenFeature) to ff.js.
FROM node:20-slim AS ff
WORKDIR /build
RUN npm init -y >/dev/null \
    && npm install --no-audit --no-fund \
       @datadog/openfeature-browser@2.3.0 @openfeature/web-sdk@1.10.0 \
       @openfeature/core@1.12.0 esbuild@0.28.2
COPY ff/ff-entry.js .
RUN npx esbuild ff-entry.js --bundle --format=iife --global-name=KWFlags \
      --target=es2019 --minify --outfile=ff.js

# Stage 2: the storefront.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY storefront.py vercel_drain.py assistant.py flag_controller.py bits_investigator.py aap_controller.py recs_fallback.py /app/
COPY static /app/static
COPY --from=ff /build/ff.js /app/static/ff.js

EXPOSE 8080
# The retail-storefront compose service wraps this in `ddtrace-run` (APM, App &
# API Protection, LLM Observability); the image's other services run plain.
CMD ["uvicorn", "storefront:app", "--host", "0.0.0.0", "--port", "8080"]

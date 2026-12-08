# Fabric commerce stand-ins (cart, OMS, PIM) and the KnitWell product-content
# agent. One image; compose picks the role (FABRIC_ROLE) or the agent command.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY catalog.py content_lib.py fabric.py content_agent.py /app/
EXPOSE 8080
CMD ["ddtrace-run", "uvicorn", "fabric:app", "--host", "0.0.0.0", "--port", "8080"]

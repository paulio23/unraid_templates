FROM python:3.12-slim AS runtime
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY screentime.py web.py ./
COPY static/ static/

FROM runtime AS test
RUN pip install --no-cache-dir pytest
COPY config/config.example.yml config/
COPY tests/ tests/
RUN pytest -q -p no:cacheprovider tests

FROM runtime
RUN mkdir -p /config /data
ENV DB_PATH=/data/usage.db
EXPOSE 8080
CMD ["python", "-u", "screentime.py", "--config", "/config/config.yml"]

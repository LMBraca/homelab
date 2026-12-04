FROM python:3.12-slim
WORKDIR /app

# tzdata is needed so zoneinfo can resolve America/New_York inside the container;
# all market logic is computed in ET regardless of the host/container timezone.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py .
COPY dashboard.html .

# Persisted SQLite lives here (mounted as a volume in compose).
RUN mkdir -p /app/data
ENV DAYTRADER_DB=/app/data/daytrader.db

EXPOSE 8800
CMD ["python", "server.py"]

FROM python:3.12-slim
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY sniper/ ./sniper/
COPY config.yaml .

# SQLite (every launch, snapshot, gate outcome and fill) and the deployer
# blocklist live here; both are mounted as volumes in compose so a rebuild
# never throws away the dataset the phase gates are computed from.
RUN mkdir -p /app/data /app/logs

# Phase 2. Paper mode never reads a wallet key - there is no path from here to
# a real transaction. Switch to `live` only after `status` shows the Phase 2
# gates green, and read the README before you do.
CMD ["python", "-m", "sniper.cli", "paper"]

FROM postgres:18-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends age python3 ca-certificates && rm -rf /var/lib/apt/lists/*
COPY ops/weekly-backup/backup.py /opt/optionpilot/backup.py
USER postgres
ENTRYPOINT []
CMD ["python3", "/opt/optionpilot/backup.py"]

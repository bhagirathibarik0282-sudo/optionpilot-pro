FROM postgres:18-bookworm
# Railway target: linux/amd64. Pin official PQ-capable release and its published SHA256.
RUN test "$(dpkg --print-architecture)" = amd64 && apt-get update && apt-get install -y --no-install-recommends python3 python3-cryptography ca-certificates curl && \
    curl --fail --silent --show-error --location https://github.com/FiloSottile/age/releases/download/v1.3.1/age-v1.3.1-linux-amd64.tar.gz -o /tmp/age.tar.gz && \
    echo 'bdc69c09cbdd6cf8b1f333d372a1f58247b3a33146406333e30c0f26e8f51377  /tmp/age.tar.gz' | sha256sum -c - && \
    tar -xzf /tmp/age.tar.gz -C /tmp && install -m 0755 /tmp/age/age /tmp/age/age-keygen /usr/local/bin/ && \
    rm -rf /tmp/age /tmp/age.tar.gz /var/lib/apt/lists/*
COPY ops/weekly-backup/backup.py /opt/optionpilot/backup.py
USER postgres
ENTRYPOINT []
CMD ["python3", "/opt/optionpilot/backup.py"]

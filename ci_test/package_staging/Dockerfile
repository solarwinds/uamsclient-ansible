FROM python:3.12-slim-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-apt passwd \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir ansible-core==2.16.16 \
    && useradd --uid 1002 attacker
WORKDIR /source
CMD ["python", "ci_test/package_staging/test_staging.py"]

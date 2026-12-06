FROM python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 MPLCONFIGDIR=/tmp/mpl
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/* && groupadd -g 10001 research && useradd -u 10001 -g 10001 -M -s /usr/sbin/nologin research && mkdir /data && chown 10001:10001 /data
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=10001:10001 discovery.py edge.py lab.py minute_data.py evolution.py micro.py micro_seeds.json control.py session_safety.py telegram_service.py stream.py /app/
COPY --chown=10001:10001 strategy_d /app/strategy_d
COPY --chown=10001:10001 tests /app/tests
USER 10001:10001
ENTRYPOINT ["python","-m","micro"]
CMD ["selftest"]

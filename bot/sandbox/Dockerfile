FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends libseccomp2 && rm -rf /var/lib/apt/lists/* && mkdir -p /ipc/run && chown 65534:65534 /ipc/run
COPY worker.py server.py /
USER 65534:65534
CMD ["python", "-ISB", "/server.py"]

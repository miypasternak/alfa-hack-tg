FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/models \
    HF_HUB_DISABLE_TELEMETRY=1 \
    TOKENIZERS_PARALLELISM=false \
    PYTHONPATH=/app/src \
    GIGACHAT_CA_BUNDLE_FILE=/app/ca-bundle.pem

WORKDIR /app

# torch ставим из CPU-индекса: без CUDA образ меньше на несколько гигабайт.
COPY requirements.txt .
RUN pip install --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.txt

# Корневой сертификат НУЦ Минцифры для GigaChat API (см. docker/install_ru_ca.py).
COPY docker ./docker
COPY certs ./certs
RUN python docker/install_ru_ca.py /app/ca-bundle.pem /app/certs

COPY config ./config
COPY src ./src
COPY tests ./tests
COPY eval ./eval

RUN useradd --create-home --uid 1000 app && mkdir -p /models && chown -R app /models /app
USER app

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["python", "-m", "shturman.cli", "--help"]

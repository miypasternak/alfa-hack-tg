FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/models \
    PYTHONPATH=/app/src

WORKDIR /app

# torch ставим из CPU-индекса: без CUDA образ меньше на несколько гигабайт.
COPY requirements.txt .
RUN pip install --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.txt

COPY config ./config
COPY src ./src
COPY tests ./tests
COPY eval ./eval

RUN useradd --create-home --uid 1000 app && mkdir -p /models && chown -R app /models /app
USER app

CMD ["python", "-m", "shturman.cli", "--help"]

FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 POETRY_VIRTUALENVS_CREATE=false POETRY_NO_INTERACTION=1
RUN pip install --no-cache-dir poetry==2.2.1
COPY pyproject.toml poetry.lock ./
RUN poetry install --only main --no-root
COPY monitor monitor
COPY config.yaml .
USER 10001
CMD ["python", "-m", "monitor"]

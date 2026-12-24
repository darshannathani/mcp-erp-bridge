FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1
RUN useradd --system bridge
WORKDIR /app
COPY pyproject.toml .
COPY src src
RUN pip install --no-cache-dir --root-user-action=ignore .
USER bridge
EXPOSE 8080
# One process: there must be only one worker.
CMD ["python", "-m", "bridge"]
